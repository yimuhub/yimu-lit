# -*- coding: utf-8 -*-
# app_sections/06_maintenance.py —— 由 app.py（v5.9.4 拆分，修复审查报告 D-13）切出。
# 本文件不是独立模块：由 app.py 的装配器按序 exec 到 app 模块的全局命名空间，
# 因此分片之间互相引用符号无需 import，tests 的 monkeypatch.setattr(app, ...) 仍然生效。
# 职责：v2.3.0 一致性体检、v4.15.11 一键修复、v4.15.17 应用内自更新、v4.19.0 系统操作日志。

# ---------- v2.3.0：标题体系 + 一致性体检 ----------

@app.post("/api/title/set")
def api_title_set(payload: dict):
    key = str(payload.get("key") or "")
    if not _get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    res = _apply_title(key, str(payload.get("title") or ""))
    if not res.get("ok"):
        return JSONResponse({"error": res.get("error") or "改名失败"}, status_code=400)
    return res

@app.post("/api/title/generate")
def api_title_generate(payload: dict):
    key = str(payload.get("key") or "")
    if not _get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    try:
        n = min(max(int(payload.get("n") or 5), 1), 10)
    except (TypeError, ValueError):
        n = 5
    items = _generate_title_candidates(key, n=n)
    return {"ok": bool(items), "items": items}

@app.get("/api/title/candidates")
def api_title_candidates(key: str):
    if not _get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return {"items": _read_title_items(key)}

# ---------- v4.15.11：一致性一键修复（全部一键修复） ----------

_FIXABLE_REWRITE_RE = re.compile(r"第(\d+)章")


@app.post("/api/providers/fetch-models")
def api_providers_fetch_models(payload: dict):
    """拉取供应商的可用模型列表（GET {base_url}/models）。
    添加/编辑供应商时，填完地址与密钥即可一键拉取。
    v4.19.1 修复：编辑已保存供应商时密钥框按设计不回显（留空=不修改），
    此前把空密钥直接发给接口导致 401，用户误以为密钥丢失。现在留空且带
    provider_id 时自动回落到该供应商已保存的密钥（明文不回显但服务端可复用）。"""
    import urllib.request as _ur
    base = str(payload.get("base_url") or "").strip().rstrip("/")
    key = str(payload.get("api_key") or "").strip()
    pid = str(payload.get("provider_id") or "").strip()
    used_saved_key = False
    if not key and pid:
        try:
            _p = providers._require_id(providers.load_data(), pid)
            key = providers.key_of(_p)
            used_saved_key = bool(key)
        except providers.ProviderError:
            pass
    if not base:
        return JSONResponse({"error": "请先填写接口地址"}, status_code=400)
    url = f"{base}/models"
    req = _ur.Request(url, headers={
        "Authorization": f"Bearer {key}" if key else "",
        "User-Agent": "yimu-lit",
        "Accept": "application/json"})
    try:
        with _ur.urlopen(req, timeout=12) as resp:
            data = json.load(resp)
        ids = [str(m.get("id")) for m in (data.get("data") or []) if m.get("id")]
        if not ids:
            # 兼容 {"models":[...]} 形态（Ollama 原生）
            ids = [str(m.get("name") or m.get("model")) for m in (data.get("models") or []) if (m.get("name") or m.get("model"))]
        return {"ok": True, "models": sorted(set(ids)), "count": len(set(ids)),
                "used_saved_key": used_saved_key}
    except Exception as e:
        return JSONResponse({"error": f"拉取失败（{type(e).__name__}）：请检查接口地址与密钥"}, status_code=502)


# ---------- v4.15.17：应用内一键自更新（弹窗确认 → 拉取 → 覆盖 → 重启） ----------

# 更新时覆盖的白名单（源码与对外文件）；用户数据（projects/config/providers/data/usage）一律不动
_UPDATE_SYNC = [
    "app.py", "run.py", "VERSION", "requirements.txt", "requirements-dev.txt",
    "pyproject.toml", "package.json", "config.example.json",
    "CHANGELOG.md", "README.md", "README_EN.md", "LICENSE", "NOTICE.md",
    "start.sh", "start.bat", "build.py",
    "bot", "static", "skillkit", "tests", "tools", "docs",
    ".github", "Dockerfile", "docker-compose.yml", ".dockerignore",
]

_UPDATE_LOCK = threading.Lock()
_UPDATING = False


@app.middleware("http")
async def _update_maintenance_guard(request: Request, call_next):
    if _UPDATING and request.method not in {"GET", "HEAD", "OPTIONS"} and request.url.path != "/api/self-update":
        return JSONResponse({"error": "正在更新，请稍后再试", "code": "updating"}, status_code=409)
    return await call_next(request)


@app.post("/api/self-update")
def api_self_update(payload: dict | None = None):
    global _UPDATING
    if not _UPDATE_LOCK.acquire(blocking=False):
        return JSONResponse({"error": "更新正在进行中，请勿重复提交", "code": "updating"}, status_code=409)
    _UPDATING = True
    try:
        return _api_self_update_impl(payload)
    finally:
        _UPDATING = False
        _UPDATE_LOCK.release()


def _api_self_update_impl(payload: dict | None = None):
    """一键自更新：下载 GitHub 最新 release 源码 → 白名单覆盖 → 返回需重启。
    v4.28.0：桌面版（PyInstaller 冻结包）源码覆盖无效——改走 overlay 更新：
    下载新版代码包解压到数据目录 runtime 层，重启进程即从新代码启动（v4.29.0）。
    v5.9.1：有作品正在创作/改写时拒绝（覆盖代码会打断在途线程），busy 列出书名；
    force=true 可强行更新（调用方须先让用户确认）。"""
    _busy = writer.inflight_books()
    if _busy and not _force(payload):
        return JSONResponse({"error": f"有 {_busy[0] if len(_busy) == 1 else len(_busy)} 部作品正在创作，更新会中断它们。请先暂停并等线程收尾，或选择「仍然更新」。",
                             "code": "busy", "busy": _busy}, status_code=409)
    if os.environ.get("YIMU_DESKTOP") == "1" or getattr(sys, "frozen", False):
        from bot import updater as _upd
        try:
            res = _upd.desktop_update()
        except Exception as e:
            rollback = isinstance(e, _upd.UpdateRollbackError)
            suffix = "" if rollback else "；旧 runtime 未被覆盖"
            return JSONResponse({"error": f"桌面更新失败（{type(e).__name__}）：{e}{suffix}"}, status_code=500)
        if res.get("updated"):
            res["need_restart"] = True
        return res
    import zipfile, io, shutil
    repo = "yimuhub/yimu-lit"
    token = None
    try:
        import subprocess as _sp
        _out = _sp.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\n",
                       capture_output=True, text=True, timeout=8).stdout
        for _line in _out.splitlines():
            if _line.startswith("password="):
                token = _line.split("=", 1)[1]
    except Exception:
        pass
    # 1. 最新版本
    try:
        rel = _gh_fetch(f"https://api.github.com/repos/{repo}/releases/latest", token=token, timeout=12)
        remote = str(rel.get("tag_name") or "").lstrip("v")
    except Exception as e:
        return JSONResponse({"error": f"获取最新版本失败（{type(e).__name__}）"}, status_code=502)
    local = version.current()
    def _vk(v):
        try:
            return [int(x) for x in str(v).split(".")]
        except Exception:
            return [0]
    if not remote or _vk(remote) <= _vk(local):
        return {"ok": True, "updated": False, "version": local, "msg": f"已是最新版本 v{local}"}
    # 2. 下载 zipball（tag）；读取时即限额，避免异常大包耗尽内存。
    try:
        from bot import updater as _upd
        url = f"https://api.github.com/repos/{repo}/zipball/v{remote}"
        blob = _gh_fetch(url, token=token, timeout=120, retries=2, binary=True,
                         max_bytes=_upd.MAX_DOWNLOAD_BYTES)
    except Exception as e:
        return JSONResponse({"error": f"下载新版本失败（{type(e).__name__}）"}, status_code=502)
    # 3. 安全解压到同盘暂存目录，再事务式替换；任一失败自动回滚已覆盖项。
    root = ROOT
    backup_dir = os.path.join(root, "data", "update_backup", f"v{local}-{int(time.time())}")
    try:
        import tempfile as _tf
        with _tf.TemporaryDirectory(prefix=".update-", dir=root) as staging:
            count = _upd.extract_zip_bytes(blob, staging, _UPDATE_SYNC)
            if not count:
                raise RuntimeError("更新包没有白名单代码")
            _upd._validate_staging(staging)
            try:
                replaced_items = _upd.install_staged(staging, root, _UPDATE_SYNC, backup_dir)
            except Exception as e:
                if isinstance(e, _upd.UpdateRollbackError):
                    error = f"代码覆盖失败（{type(e.original).__name__}）：{e.original}；{e}"
                else:
                    error = f"代码覆盖失败（{type(e).__name__}）：{e}；已回滚原版本，备份在 {backup_dir}"
                return JSONResponse({"error": error}, status_code=500)
            replaced = len(replaced_items)
    except Exception as e:
        return JSONResponse({"error": f"更新包校验失败（{type(e).__name__}）：{e}"}, status_code=502)
    new_version = version.current()
    return {"ok": True, "updated": True, "from": local, "to": new_version,
            "replaced": replaced, "need_restart": True,
            "msg": f"已更新 v{local} → v{new_version}（覆盖 {replaced} 项），需重启服务生效"}


def _force(payload) -> bool:
    """v5.9.1：重启/自更新的「仍然执行」开关（请求体 force=true）。"""
    return bool((payload or {}).get("force"))


def _original_server_args() -> tuple[str, list[str]]:
    """v5.9.1：重启要沿用本次进程的启动参数，返回 (host, 透传给新进程的 reload 参数)。

    host 取自本进程命令行里的 --host（run.py 与 Dockerfile 的 CMD 都是
    `uvicorn app:app --host X --port N`，-m 方式下 sys.argv 即 uvicorn 的参数）；
    命令行没有时退回环境变量 YIMU_HOST，再退回容器内 0.0.0.0 / 本机 127.0.0.1。
    此前重启写死 127.0.0.1：Docker 里原本监听 0.0.0.0，点一次重启端口映射就失效；
    局域网部署重启后其他设备连不上。"""
    argv = sys.argv[1:]
    host, reload_args = "", []
    valued = {"--reload-dir", "--reload-include", "--reload-exclude", "--reload-delay"}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--host" and i + 1 < len(argv):
            host = argv[i + 1]
        elif a.startswith("--host="):
            host = a.split("=", 1)[1]
        elif a == "--reload" or a in valued:
            reload_args.append(a)
            if a in valued and i + 1 < len(argv):
                i += 1
                reload_args.append(argv[i])
        i += 1
    if not host:
        host = (os.environ.get("UVICORN_HOST") or os.environ.get("YIMU_HOST")
                or ("0.0.0.0" if os.path.exists("/.dockerenv") else "127.0.0.1"))
    reload_env = str(os.environ.get("UVICORN_RELOAD") or "").strip().lower()
    if reload_env in {"1", "true", "yes", "on"} and "--reload" not in reload_args:
        reload_args.append("--reload")
    reload_dirs = os.environ.get("UVICORN_RELOAD_DIR") or os.environ.get("UVICORN_RELOAD_DIRS")
    if reload_dirs and not any(a == "--reload-dir" or a.startswith("--reload-dir=") for a in reload_args):
        for item in re.split(r"[,:;]", reload_dirs):
            if item.strip():
                reload_args.extend(["--reload-dir", item.strip()])
    return host, reload_args


@app.post("/api/restart")
def api_restart(request: Request, payload: dict | None = None):
    """重启服务（自更新后调用）。v4.15.18：-m uvicorn 方式（脚本路径方式会遮蔽标准库）+ 端口取自当前请求。
    v4.29.0：桌面版（冻结包/overlay）→ 重启整个应用进程（新进程带 YIMU_OVERLAY 加载新代码）。
    v5.9.1：有作品在创作时拒绝（写作线程是 daemon 线程，进程一退正在生成的章节就断了），
    force=true 强行重启；新进程沿用原始 --host 与 --reload 参数。"""
    _busy = writer.inflight_books()
    if _busy and not _force(payload):
        return JSONResponse({"error": f"有 {_busy[0] if len(_busy) == 1 else len(_busy)} 部作品正在创作，重启会中断它们。请先暂停并等线程收尾，或选择「仍然重启」。",
                             "code": "busy", "busy": _busy}, status_code=409)
    if os.environ.get("YIMU_DESKTOP") == "1" or getattr(sys, "frozen", False):
        from bot import updater as _upd
        syslog_mod.log_event("system", "桌面应用重启", {}, "自动更新后重启桌面进程")
        threading.Timer(0.8, _upd.desktop_restart).start()
        return {"ok": True, "msg": "应用正在重启，窗口将自动恢复；稍后自动刷新页面"}
    import sys as _sys, subprocess as _sp
    _port = request.url.port or int(os.environ.get("NOVEL_BOT_PORT") or 46821)
    _host, _reload = _original_server_args()
    syslog_mod.log_event("system", "重启服务", {"port": _port, "host": _host, "reload": bool(_reload)}, "手动重启服务")
    _uv = [ _sys.executable, "-m", "uvicorn", "app:app", "--host", _host, "--port", str(_port), *_reload ]
    # v4.15.18：新进程延迟 2.5 秒再绑定端口——旧进程 timer 0.6s 后退出，避免 address in use 竞争
    if _sys.platform == "win32":
        _sp.Popen(_uv, cwd=ROOT, creationflags=_sp.CREATE_NEW_PROCESS_GROUP | _sp.DETACHED_PROCESS)
    else:
        _sh = [_sys.executable, "-c",
               "import os,sys,time; time.sleep(2.5); os.execv(sys.argv[1], sys.argv[1:])", *_uv]
        _sp.Popen(_sh, cwd=ROOT, start_new_session=True,
                  stdout=open(os.path.join(ROOT, "nb46831.log"), "ab"), stderr=_sp.STDOUT)
    if _reload:
        # --reload 模式下我们是 uvicorn 监督进程的 worker：只退 worker 监督进程不会拉起新的
        # （它只在文件变更时重启），必须把监督进程一起换掉，否则留一个空壳占着。
        _ppid = os.getppid()
        if _ppid > 1:
            try:
                _cmd = _sp.run(["ps", "-p", str(_ppid), "-o", "command="],
                               capture_output=True, text=True, timeout=2).stdout
                if "uvicorn" in _cmd.lower():
                    os.kill(_ppid, 15)
            except OSError:
                pass
    threading.Timer(0.6, lambda: os._exit(0)).start()
    return {"ok": True, "msg": "服务正在重启，约 5 秒后自动恢复；页面稍后自动刷新"}


@app.get("/api/diagnostics")
def api_diagnostics():
    """v4.16.0：系统日志聚合——每本书的创作日志（走到哪/卡多久/最后发生了什么）、
    服务日志尾部、模型调用状态。供「设置→系统日志」展示与一键导出诊断包。"""
    import time as _t
    now = int(_t.time())
    books = []
    if os.path.isdir(writer.PROJECTS_DIR):
        for d in sorted(os.listdir(writer.PROJECTS_DIR), reverse=True)[:60]:
            pdir = os.path.join(writer.PROJECTS_DIR, d)
            if not os.path.isdir(pdir):
                continue
            med, pj, plan = writer._plan_of(pdir)
            if not med:
                continue
            log_path = os.path.join(pdir, "运行日志.txt")
            tail_lines, last_line, stalled = [], "", 0
            if os.path.exists(log_path):
                try:
                    with open(log_path, encoding="utf-8", errors="replace") as f:
                        tail_lines = [l.rstrip() for l in f.readlines()[-40:]]
                    if tail_lines:
                        last_line = tail_lines[-1]
                        m = re.match(r"\[(\d{2}:\d{2}:\d{2})\]", last_line)
                        # 卡住判断：日志文件 mtime 距今超 10 分钟且书未完结
                        age = int(now - os.path.getmtime(log_path))
                        state = (plan.get("status") or "unknown")
                        if state in ("in_progress", "writing", "planning") and age > 600:
                            stalled = age
                except Exception:
                    pass
            books.append({
                "key": d,
                "name": plan.get("novelName") or plan.get("scriptName") or plan.get("otherName")
                        or plan.get("bookName") or plan.get("newsName") or plan.get("copyName") or d,
                "medium": med,
                "state": plan.get("status") or "unknown",
                "done": writer.done_chapters(plan, pdir),
                "total": len(plan.get("chapters") or []),
                "stalled_seconds": stalled,
                "last_line": last_line[-160:],
                "tail": tail_lines,
            })
    # 服务端日志（nb*.log 取最新的）
    server_tail = []
    try:
        nb = sorted([f for f in os.listdir(ROOT) if f.startswith("nb") and f.endswith(".log")],
                    key=lambda f: os.path.getmtime(os.path.join(ROOT, f)))
        if nb:
            with open(os.path.join(ROOT, nb[-1]), encoding="utf-8", errors="replace") as f:
                server_tail = [l.rstrip() for l in f.readlines()[-60:]]
    except Exception:
        pass
    # 模型调用状态
    llm_state = {}
    try:
        from bot import llm as _llm
        llm_state = {"last_call_at": int(getattr(_llm, "_last_call", {}).get("ts") or 0),
                     "ago_seconds": int(now - getattr(_llm, "_last_call", {}).get("ts", 0)) if getattr(_llm, "_last_call", {}).get("ts") else None}
    except Exception:
        pass
    # v4.16.8：供应商配置脱敏摘要（一眼看出 key 未配/供应商未启用——401 排查无需猜）
    prov_summary = []
    try:
        pv = json.load(open(os.path.join(_DATA_ROOT, "providers.json"), encoding="utf-8"))
        for p in (pv.get("providers") or []):
            k = str(p.get("api_key") or "")
            prov_summary.append({"name": p.get("id") or p.get("name"), "base_url": p.get("base_url"),
                                 "has_key": bool(k), "key_len": len(k), "key_prefix": k[:6] + "***" if k else "",
                                 "timeout": p.get("timeout"), "models": (p.get("models") or [])[:5]})
        prov_summary.append({"default_provider": pv.get("default_provider")})
    except Exception:
        prov_summary = [{"error": "providers.json 读取失败"}]
    # v4.16.8：模型调用错误日志尾部（llm_errors.jsonl）
    llm_errors = []
    try:
        _el = os.path.join(ROOT, "data", "llm_errors.jsonl")
        if os.path.exists(_el):
            with open(_el, encoding="utf-8", errors="replace") as f:
                llm_errors = [l.rstrip() for l in f.readlines()[-40:]]
    except Exception:
        pass
    return {"ok": True, "now": now, "version": version.current(),
            "platform": f"{os.name}/{sys.platform}",
            "books": books, "server_tail": server_tail, "llm_state": llm_state,
            "providers": prov_summary, "llm_errors": llm_errors}


# ---------- v4.19.0：系统级操作日志（设置/供应商/技能/岗位/启停等系统侧流水） ----------

@app.get("/api/syslog")
def api_syslog(kind: str = "", q: str = "", limit: int = 300):
    """系统级操作日志：最新在前。kind 过滤一类；q 关键词过滤。"""
    return {"ok": True, "total": syslog_mod.count(), "items": syslog_mod.tail(limit=limit, kind=kind, q=q)}


@app.post("/api/syslog/clear")
def api_syslog_clear():
    # 先删文件、再重新落一条「清空」留痕（先记会被 clear 一起删掉）
    syslog_mod.clear()
    syslog_mod.log_event("system", "清空日志", None, "清空系统操作日志")
    return {"ok": True}
