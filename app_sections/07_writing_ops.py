# -*- coding: utf-8 -*-
# app_sections/07_writing_ops.py —— 由 app.py（v5.9.4 拆分，修复审查报告 D-13）切出。
# 本文件不是独立模块：由 app.py 的装配器按序 exec 到 app 模块的全局命名空间，
# 因此分片之间互相引用符号无需 import，tests 的 monkeypatch.setattr(app, ...) 仍然生效。
# 职责：v4.19.0 会话级创作日志、v0.2.1 重写并行、导出收尾（/api/export/finish）、诊断包导出、更新检查、审计与 book-live。

# ---------- v4.19.0：会话级创作日志（原有 运行日志.txt / chat_log.jsonl）的统一说明见 /api/diagnostics ----------

_PARA_RW_RUNNING: dict = {}
_RW_JOBS: dict = {}          # key -> 当前改写 job id（旧 job 收尾时不得清掉新 job 的运行标志）


def _rw_claim(key):
    """登记一次新的改写 job，返回 job id。"""
    jid = uuid.uuid4().hex
    _RW_JOBS[key] = jid
    _PARA_RW_RUNNING[key] = {"running": True, "job": jid, "started_at": int(time.time())}
    return jid


def _rw_release(key, jid, res):
    """只允许 job 自己收尾——防止被取代的旧 job 把新 job 标成「没在跑」。"""
    if _RW_JOBS.get(key) == jid:
        _PARA_RW_RUNNING[key] = {"running": False, "job": jid, "result": res}


def _rw_batch(key, todo, running_map, target=None, workers=3, max_rounds=2, job=None):
    """跑一批并行改写，并保证运行标志一定被清掉（异常时照样清，否则该书永远「在跑」）。"""
    try:
        res = writer.run_parallel_rewrite(key, chapters=todo, workers=workers,
                                          max_rounds=max_rounds, target=target)
        if job:
            _rw_release(key, job, res)
        else:
            running_map[key] = {"running": False, "result": res}
        return res
    except Exception as e:
        if job:
            _rw_release(key, job, {"error": str(e)})
        else:
            running_map[key] = {"running": False, "result": {"error": str(e)}}
        raise


def _rw_short_batch(key, todo, below_words, job):
    """按字数补字批次；job id 保证被新指令取代后不会误清新任务的运行标志。"""
    try:
        res = writer.run_short_expand(key, chapters=todo, below_words=int(below_words), workers=2)
        _rw_release(key, job, res)
        return res
    except Exception as e:
        _rw_release(key, job, {"error": str(e)})
        raise


def _rw_finish_batch(key, todo, target_words, job):
    """N03 截断补写专用批次（v4.41.4）。

    v4.41.1 用 expand_short_chapter 直接扩写，结果模型被要求「输出完整章节」，
    六七千字的章只回两千多字、结尾仍未收全，三轮全废。现在改为
    finish_truncated_chapter：从真实断点续写，只补结尾、不整章重写，
    并且只在结尾完整时保留——这是硬伤修复，不再拿评分当保留条件。
    """
    try:
        from concurrent.futures import ThreadPoolExecutor
        proj = writer.Project(writer._project_dir(key), key)

        def one(n):
            try:
                return writer.finish_truncated_chapter(proj, n, max_rounds=2)
            except Exception as e:
                return {"ch": n, "kept": False, "note": f"异常：{e}"}

        with ThreadPoolExecutor(max_workers=2) as ex:
            res = list(ex.map(one, todo))
        _rw_release(key, job, res)
        return res
    except Exception as e:
        _rw_release(key, job, {"error": str(e)})
        raise


def _model_probe_error(proj) -> str:
    """开大批量改写前先探一次模型连接（v4.41.4）。

    作者实拍：点「重新写」后每章都失败，日志全是 401 / timed out / 404，
    系统仍然一轮一轮重试——重试不会成功，只会白烧时间。这里在开跑前拦住。
    """
    try:
        from bot import providers as _pv
        cfg = (proj.plan() or {}).get("config") or {}
        _p, _m = _pv.resolve(cfg)
        r = _pv.test_provider(_p.get("id"), probe_chat=False)
        if r.get("ok"):
            return ""
        d = str(r.get("detail") or "")
        if "鉴权" in d or "无法连接" in d:
            return (f"模型连接不可用：{d}。请到「设置 → 模型与供应商」点「测试连接」修好后再重写；"
                    f"这次可以直接导出原稿，硬伤章留到连接恢复后再补。")
    except Exception:
        return ""
    return ""


@app.post("/api/rewrite-parallel")
def api_rewrite_parallel(payload: dict):
    """v4.17.2：多岗位并行改写——审稿问题一次性下发，每章独立改写。
    v4.23.0：登记任务档案，中途被打断也能「继续」接着改剩下的。
    v4.41.4：①没指定章号时只挑「硬伤章（半句截断）」，不再默认把 <80 分的章全部重写；
             ②开跑前探活模型，连接坏了立刻说清楚；③已有任务在跑时返回现状，不报失败。"""
    key = str(payload.get("key") or "")
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    key = os.path.basename(proj.path)
    if _PARA_RW_RUNNING.get(key, {}).get("running"):
        prog = writer._PARA_RW_PROGRESS.get(key) or {}
        return {"ok": True, "started": False, "running": True,
                "msg": (f"✅ 改写任务已经在跑（{prog.get('done', 0)}/{prog.get('total', 0)} 章），"
                        f"不用重复点；跑完会自动收尾。")}
    _probe = _model_probe_error(proj)
    if _probe:
        return JSONResponse({"error": _probe, "code": "provider_down"}, status_code=400)
    chapters = payload.get("chapters")
    workers = max(1, min(8, int(payload.get("workers") or 3)))
    _target = payload.get("target")
    if not chapters:
        # v4.41.4：作者显式要求冲高分（带 target，来自「强制高分」）才按分数选章；
        # 普通「重新写」只修硬伤（N03 半句截断），绝不默认把 <80 分的章全部重写。
        if _target:
            try:
                _pl_t = int(_target)
            except (TypeError, ValueError):
                _pl_t = writer._pass_line()
            chapters = [p["ch"] for p in writer.per_chapter_scores(proj)
                        if isinstance(p.get("score"), (int, float)) and p["score"] < _pl_t]
            if not chapters:
                return {"ok": True, "started": False,
                        "msg": f"✅ 所有已评分章节都达到 {_pl_t} 分，不需要再重写。"}
        else:
            try:
                from bot import delivery_gate as _dg, export as _ex
                _chs = _ex.novel_chapters(proj)
                _rep = _dg.check_delivery(_chs, title=proj.name, kind="novel")
                chapters = sorted({int(str(f.get("location") or "").replace("第", "").replace("章", ""))
                                   for f in (_rep.get("findings") or [])
                                   if f.get("code") == "N03" and str(f.get("location") or "").startswith("第")})
            except Exception:
                chapters = []
            if not chapters:
                return {"ok": True, "started": False,
                        "msg": ("✅ 没有需要重写的硬伤章。低分章节不再强制重写："
                                "直接导出即可；要冲高分请在导出时勾选「强制高分」。")}
    _PARA_RW_RUNNING[key] = {"running": True, "started_at": int(time.time())}
    writer.start_task(
        key, "rewrite", f"并行改写《{proj.name}》相关章节", chapters or [],
        batch=lambda todo: _rw_batch(key, todo, _PARA_RW_RUNNING,
                                     target=_target, workers=workers, max_rounds=1),
        params={"workers": workers, "max_rounds": 1,
                **({"target": _target} if _target else {})})
    return {"ok": True, "started": True, "workers": workers,
            "msg": f"⚡ 多岗位并行改写已启动：{len(chapters)} 章（同时 {workers} 个岗位）"}


@app.get("/api/rewrite-parallel/progress")
def api_rewrite_parallel_progress(key: str):
    st = _PARA_RW_RUNNING.get(key) or {}
    prog = writer._PARA_RW_PROGRESS.get(key) or {}
    return {"ok": True, **st, **{k: prog.get(k) for k in ("done", "total", "results") if k in prog},
            "rw_running": prog.get("running", False)}


@app.post("/api/export/finish")
def api_export_finish(payload: dict):
    """v4.41.0：导出被「半句截断（N03）」拦下时，走补写收尾而不是整章重写。

    整章重写会把已经合格的章节再写一遍，评分没提高就被回滚，于是导出永远
    看到同一份内容。截断章需要的是「接着写完整」，本端点对指定章直接调用
    expand_short_chapter：先还原版本库完整旧稿，没有旧稿才请模型续写收尾。
    """
    key = str(payload.get("key") or "")
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    key = os.path.basename(proj.path)
    if _PARA_RW_RUNNING.get(key, {}).get("running"):
        return {"ok": True, "started": False, "running": True,
                "msg": "已有补写/改写任务在跑，等它完成后会自动重试导出。"}
    _probe = _model_probe_error(proj)
    if _probe:
        return JSONResponse({"error": _probe, "code": "provider_down"}, status_code=400)
    chapters = payload.get("chapters")
    if not isinstance(chapters, list):
        chapters = []
    chapters = sorted({int(c) for c in chapters if str(c).strip().isdigit()})
    if not chapters:
        try:
            pf = writer.book_health.preflight(proj, "导出前补全截断")
            chapters = sorted({x["ch"] for x in (pf.get("audit") or {}).get("truncated", [])}
                              | set((pf.get("repair") or {}).get("needs_finish") or []))
        except Exception:
            chapters = []
    if not chapters:
        return {"ok": True, "started": False, "msg": "没有需要补写的截断章节"}
    writer.supersede_rewrites(key)
    writer.clear_pause(key)
    jid = _rw_claim(key)
    writer.start_task(
        key, "rewrite", f"补全《{proj.name}》导出前截断章节", chapters,
        batch=lambda todo: _rw_finish_batch(key, todo, writer.book_health.target_words(proj), jid),
        params={"mode": "finish_truncated", "workers": 2})
    return {"ok": True, "started": True, "chapters": chapters, "workers": 2,
            "msg": f"✍️ 正在补全 {len(chapters)} 个截断章节，完成后会自动重试导出"}


@app.get("/api/canon")
def api_canon(key: str, run: int = 1):
    """正典体检：书名承诺 / 人物登记 / 对手 / 章卡结构（零 token）。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    try:
        from bot import canon
        data = canon.run(proj, quiet=True) if run else canon.scan(proj)
        return {"ok": True, "key": key, **data}
    except Exception as e:
        return JSONResponse({"error": f"正典体检失败：{e}"}, status_code=500)


@app.get("/api/engine-check")
def api_engine_check(key: str):
    """故事引擎对账：章卡字段 → 正文证据（零 token）。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    try:
        from bot import engine_check
        data = engine_check.run(proj, quiet=True)
        return {"ok": True, "key": key, **data}
    except Exception as e:
        return JSONResponse({"error": f"故事引擎体检失败：{e}"}, status_code=500)


@app.get("/api/retrofit")
def api_retrofit(key: str):
    """旧书整改方案：先改哪 20 章 + 书名处置（零 token）。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    try:
        from bot import retrofit
        data = retrofit.run(proj, quiet=True)
        return {"ok": True, "key": key, **data}
    except Exception as e:
        return JSONResponse({"error": f"旧书整改扫描失败：{e}"}, status_code=500)


@app.get("/api/chapter-scores")
def api_chapter_scores(key: str):
    """逐章评分列表（多岗位并行改写弹窗数据源）。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return {"ok": True, "key": key, "scores": writer.per_chapter_scores(proj),
            "pass_line": writer._pass_line()}


# v4.24.11：key 前缀 → 各文体计划文件名（绑定岗位/技能这类「本书配置」必须读写
# 各自文体的计划，而不是往剧本目录里塞一份 02-写作计划.json）
_BOOK_PLAN_BY_PREFIX = {
    "s_": "剧本计划.json", "p_": "诗词计划.json", "e_": "散文计划.json",
    "t_": "论文计划.json", "c_": "儿童文学计划.json", "n_": "新闻稿计划.json",
    "k_": "文案计划.json", "o_": "其他创作计划.json",
}


def _read_book_plan(key: str) -> dict:
    """按 key 前缀读对应文体的计划文件；缺失/损坏返回 {}。"""
    import json as _json
    try:
        fp = os.path.join(writer._project_dir(key),
                          _BOOK_PLAN_BY_PREFIX.get(str(key)[:2], "02-写作计划.json"))
        with open(fp, encoding="utf-8") as f:
            d = _json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_book_plan(key: str, plan: dict) -> bool:
    """按 key 前缀写回对应文体的计划文件（原子写）。"""
    from bot.safeio import atomic_write_json as _aw
    try:
        fp = os.path.join(writer._project_dir(key),
                          _BOOK_PLAN_BY_PREFIX.get(str(key)[:2], "02-写作计划.json"))
        _aw(fp, plan)
        return True
    except Exception:
        return False


def _book_plan_exists(key: str) -> bool:
    try:
        return bool(key) and os.path.isdir(writer._project_dir(key))
    except Exception:
        return False


@app.get("/api/book-agents")
def api_book_agents(key: str = ""):
    """本书绑定的创作岗位（plan.config.agents）。v4.24.11：全文体通用——按前缀读各自计划文件。"""
    if not _book_plan_exists(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    plan = _read_book_plan(key)
    agents = (plan.get("config") or {}).get("agents") or []
    from bot import agents as _ag
    _merged = _ag._all_agents()   # v4.20：内置 + 自定义岗位都能正确显示 label/stage/desc
    return {"ok": True, "key": key, "agents": [
        {"agent": a, "label": _merged.get(a, {}).get("label", a),
         "stage": _merged.get(a, {}).get("stage", ""),
         "desc": _merged.get(a, {}).get("desc", "")} for a in agents if isinstance(a, str)]}


@app.post("/api/book-agents")
def api_book_agents_set(payload: dict):
    """设置本书创作岗位（真正参与创作：并行领章署名、写作日志展示）。
    v4.24.11：全文体通用——非小说写各自计划文件，不再误建 02-写作计划.json。"""
    key = str(payload.get("key") or "")
    if not _book_plan_exists(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    from bot import agents as _ag
    raw = payload.get("agents")
    if not isinstance(raw, list):
        return JSONResponse({"error": "agents 必须是数组"}, status_code=400)
    cleaned = []
    for a in raw:
        a = str(a or "").strip()
        # v4.20：is_known_agent 覆盖内置 + 自定义岗位（此前自定义岗位加不进本书名单）
        if a and (_ag.is_known_agent(a) or str(key)[:2] == "s_"):
            cleaned.append(a)
    # v4.24.12：读-改-写纳入按书串行原语——协作页签连点/双端并发改同一本书时不再互相覆盖；
    # 读失败时绝不整文件覆盖写（否则一次瞬时读错误就会把整本计划清成只剩 config.agents）。
    with writer._acq_book(key):
        fp = os.path.join(writer._project_dir(key),
                          _BOOK_PLAN_BY_PREFIX.get(str(key)[:2], "02-写作计划.json"))
        plan, read_ok = _read_book_plan(key), False
        try:
            with open(fp, encoding="utf-8") as f:
                import json as _json
                read_ok = isinstance(_json.load(f), dict)
        except Exception:
            read_ok = False
        if not read_ok:
            return JSONResponse({"error": "计划文件不可读，已拒绝写入（防止覆盖整本计划）"}, status_code=409)
        plan.setdefault("config", {})["agents"] = cleaned
        if not _write_book_plan(key, plan):
            return JSONResponse({"error": "计划文件写入失败"}, status_code=500)
    return {"ok": True, "key": key, "agents": cleaned}


def _build_diagnostics_text(payload: dict = None):
    """生成诊断包纯文本，返回 (text, scope)。

    v4.32.2：浏览器下载（/api/diagnostics/export）与桌面原生保存（/api/save
    kind=diagnostics）必须产出同一份内容，故把文本生成从路由里抽出来共用。
    payload 可选 {sections:[works|sysops|server|llm|providers], logs:bool}；
    sections 缺省=全部；logs=True 附日志全文（服务端 2000 行 / 每本运行日志
    800 行 / 系统操作日志 2000 条，截断防爆）。"""
    import datetime as _dt
    body = payload if isinstance(payload, dict) else {}
    sections = body.get("sections") if isinstance(body.get("sections"), list) else None
    want = set(sections) if sections else {"works", "sysops", "server", "llm", "providers"}
    logs_full = bool(body.get("logs"))
    d = api_diagnostics()
    lines = [f"# 一幕·YIMU 神笔 诊断包",
             f"- 导出时间: {_dt.datetime.now().isoformat(timespec='seconds')}",
             f"- 版本: {d['version']} | 平台: {d['platform']}",
             f"- 范围: {'、'.join(sorted(want)) or '（无）'}{' + 日志全文' if logs_full else ''}",
             f"- 模型最近调用: {d.get('llm_state')}", ""]

    if "providers" in want:
        lines.append("== 模型供应商配置（脱敏） ==")
        for p in (d.get("providers") or []):
            lines.append(json.dumps(p, ensure_ascii=False))
        lines.append("")

    if "llm" in want:
        if d.get("llm_errors"):
            lines.append("== 模型调用错误日志（尾40） ==")
            lines.extend(d["llm_errors"])
            lines.append("")

    if "works" in want:
        lines.append("== 各作品状态 ==")
        for b in d["books"]:
            flag = f"  ⚠️ 疑似卡住 {b['stalled_seconds']//60} 分钟" if b.get("stalled_seconds") else ""
            lines.append(f"[{b['name']}] {b['medium']} {b['state']} {b['done']}/{b['total']}{flag}")
            lines.append(f"  最后日志: {b['last_line']}")
        lines.append("")
        for b in d["books"]:
            lines.append(f"===== {b['name']} 运行日志（尾40行）=====")
            lines.extend(b["tail"])
            lines.append("")

    if "sysops" in want:
        lines.append("== 系统操作日志（最新在前，尾 500 条） ==")
        for e in syslog_mod.tail(limit=500):
            lines.append(f"[{e.get('time')}] [{e.get('kind')}] {e.get('summary') or e.get('action')}")
            det = e.get("detail")
            if det not in (None, {}, [], ""):
                lines.append(f"    详情: {json.dumps(det, ensure_ascii=False, default=str)[:400]}")
        lines.append("")

    if "server" in want and d.get("server_tail"):
        lines.append("== 服务端日志（尾60行） ==")
        lines.extend(d["server_tail"])
        lines.append("")

    # v4.20.0：日志全文（可读、截断防爆）
    if logs_full:
        try:
            nb = sorted([f for f in os.listdir(ROOT) if f.startswith("nb") and f.endswith(".log")],
                        key=lambda f: os.path.getmtime(os.path.join(ROOT, f)))
            if nb:
                with open(os.path.join(ROOT, nb[-1]), encoding="utf-8", errors="replace") as f:
                    srv_all = [l.rstrip() for l in f.readlines()[-2000:]]
                lines.append(f"== 服务端日志全文（{nb[-1]} 尾 2000 行） ==")
                lines.extend(srv_all)
                lines.append("")
        except Exception:
            pass
        for b in d["books"]:
            log_path = os.path.join(writer.PROJECTS_DIR, b["key"], "运行日志.txt")
            try:
                if os.path.exists(log_path):
                    with open(log_path, encoding="utf-8", errors="replace") as f:
                        full = [l.rstrip() for l in f.readlines()[-800:]]
                    lines.append(f"===== {b['name']} 运行日志全文（尾 800 行）=====")
                    lines.extend(full)
                    lines.append("")
            except Exception:
                continue
        lines.append("== 系统操作日志全文（最新在前，尾 2000 条） ==")
        for e in syslog_mod.tail(limit=2000):
            lines.append(f"[{e.get('time')}] [{e.get('kind')}] {e.get('summary') or e.get('action')}")
            det = e.get("detail")
            if det not in (None, {}, [], ""):
                lines.append(f"    详情: {json.dumps(det, ensure_ascii=False, default=str)[:400]}")
        lines.append("")

    scope = "all" if not sections else "-".join(sorted(want))
    return "\n".join(lines), scope


@app.post("/api/diagnostics/export")
def api_diagnostics_export(payload: dict = None):
    """浏览器端导出诊断包（纯文本，不含密钥/作品正文）。

    v4.32.2：桌面客户端不要走这里——webview 会把 attachment 响应当成页面导航。
    桌面统一走 /api/save（弹原生「存储」对话框，服务端写盘）。"""
    text, scope = _build_diagnostics_text(payload)
    return Response(text, media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename=yimu-lit-diagnostics-{scope}.txt"})


def _gh_fetch(url: str, token: str | None = None, timeout: int = 15, retries: int = 3,
              binary: bool = False, max_bytes: int | None = None):
    """v4.16.4：GitHub 请求重试——大陆网络到 api.github.com 间歇性抖动（实测 3 连发失败 1 次），
    此前单次失败直接报「联网错误」。binary=True 返回 bytes。"""
    import urllib.request as _ur
    last = None
    for i in range(retries):
        try:
            req = _ur.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "yimu-lit",
                                            **({"Authorization": f"Bearer {token}"} if token else {})})
            with _ur.urlopen(req, timeout=timeout) as r:
                if not binary:
                    return json.load(r)
                if max_bytes is None:
                    return r.read()
                data = r.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ValueError("下载内容超过大小上限")
                return data
        except Exception as e:
            last = e
            time.sleep(1.2 * (i + 1))
    raise last


@app.get("/api/check-update")
def api_check_update():
    """v4.15.12：检查 GitHub 仓库最新 release——前端版本号点击时调用（此前端点缺失 → 404「网络错误」）。
    GitHub 仓库是唯一更新来源：有新版提示拉取；无新版/网络不通都如实返回。"""
    local = version.current()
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
        token = None
    try:
        data = _gh_fetch(f"https://api.github.com/repos/{repo}/releases/latest", token=token, timeout=12)
        remote = str(data.get("tag_name") or "").lstrip("v")
        def _vkey(v):
            try:
                return [int(x) for x in str(v).split(".")]
            except Exception:
                return [0]
        has_update = bool(remote) and _vkey(remote) > _vkey(local)
        return {"ok": True, "local": local, "remote": remote or "",
                "has_update": has_update,
                "release_url": data.get("html_url") or f"https://github.com/{repo}/releases",
                "notes": str(data.get("body") or "")[:400]}
    except Exception as e:
        return {"ok": False, "local": local, "remote": "", "has_update": False,
                "error": f"GitHub 访问失败（{type(e).__name__}）；当前版本 {local}"}


@app.post("/api/fix-consistency-all")
def api_fix_consistency_all(payload: dict):
    """全部一键修复：确定性修复批量执行；改稿类合并为一次定向重写（后台）。"""
    key = str(payload.get("key") or "")
    # v4.17.4：修复引用未定义的 _current_proj（缺 key 明确报错）
    proj = _get_project(key) if key else None
    if not proj:
        return JSONResponse({"error": "作品不存在或缺少 key"}, status_code=404)
    key = os.path.basename(proj.path)
    fp = os.path.join(proj.path, "22-规划体检.json")
    issues: list[str] = []
    handled: set = set()
    try:
        audit = json.load(open(fp, encoding="utf-8")) or {}
        issues = [str(x) for x in (audit.get("issues") or [])]
        handled = set(audit.get("handled") or [])
    except Exception:
        pass
    pending = [x for x in issues if x not in handled]
    if not pending:
        return {"ok": True, "key": key, "fixed_count": 0, "rewrite_started": False,
                "msg": "没有待修复的问题", "results": []}
    from bot import continuity as _cont
    results, rewrite_chapters, rewrite_dims = [], [], []
    fixed_count = 0
    for issue in pending:
        res = _cont.fix(proj.path, issue)   # 确定性修复 + 标记 handled
        if res.get("fixed"):
            fixed_count += 1
            results.append({"issue": issue, "fixed": True, "actions": res.get("actions") or []})
            continue
        m = _FIXABLE_REWRITE_RE.search(issue)
        plan = proj.plan() or {}
        no = int(m.group(1)) if m else max(
            [c.get("chapterNumber") or 0 for c in (plan.get("chapters") or [])
             if c.get("status") == "completed"] or [0])
        if no:
            rewrite_chapters.append(no)
            rewrite_dims.append(issue)
        results.append({"issue": issue, "fixed": False, "queued_rewrite": no})
    rewrite_started = False
    if rewrite_chapters:
        rewrite_started = _start_rewrite(key, chapters=sorted(set(rewrite_chapters)),
                                         dimensions=rewrite_dims, max_rounds=1)
    return {"ok": True, "key": key, "fixed_count": fixed_count,
            "rewrite_started": rewrite_started,
            "rewrite_chapters": sorted(set(rewrite_chapters)),
            "msg": (f"确定性修复 {fixed_count} 项" +
                    (f"；已启动 {len(set(rewrite_chapters))} 章 LLM 定向重写（后台）" if rewrite_chapters else "")),
            "results": results}


@app.post("/api/audit")
def api_audit(payload: dict):
    """确定性一致性体检：arc/volume/book 三档，结果落 22-规划体检.json 供状态 pane 复读。"""
    key = str(payload.get("key") or "")
    proj = _get_project(key)
    if not proj:
        # 内存中未命中时尝试从磁盘加载
        try:
            pdir = writer._project_dir(key)
            if os.path.isdir(pdir):
                PROJECT_INDEX[key] = writer.Project(pdir, key)
                proj = PROJECT_INDEX[key]
        except ValueError:
            pass
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    scope = str(payload.get("scope") or "book")
    from bot import longform as _lf
    if scope.startswith("arc:"):
        issues = _lf.audit_arc(proj, scope.split(":", 1)[1])
    elif scope.startswith("volume:"):
        issues = _lf.audit_volume(proj, scope.split(":", 1)[1])
    else:
        scope, issues = "book", _lf.audit_book(proj)
    at = time.strftime("%Y-%m-%dT%H:%M:%S")
    atomic_write_json(os.path.join(proj.path, "22-规划体检.json"),
                      {"at": at, "scope": scope, "issues": list(issues or [])[:50]})
    return {"ok": True, "at": at, "scope": scope, "issues": list(issues or [])[:50]}

@app.get("/api/job")
def api_job(key: str):
    """v4.33.1：当前作品的后台作业快照。

    点「继续」后前端立刻轮询这里：接口在起线程前就 `livejob.begin()`，所以
    200ms 内就能显示「谁在工作、做到哪一步、已经多久」，不再出现「点了没反应」。
    """
    row = livejob.get(key)
    if row and not row.get("finished") and float(row.get("elapsed") or 0) > 12:
        # 线程异常退出没走到 mark_pipeline 的兜底：项目确实不在跑就收口，别让前端永远转圈
        if not _medium_running(key):
            livejob.finish(key, ok=True, detail="本轮已结束")
            row = livejob.get(key)
    return {"ok": True, "key": key, "job": row}


_JOURNAL_STAGE_LABEL = {
    "planning": "规划中", "writing": "写作中", "expanding": "扩写中",
    "scoring": "评分中", "rewriting": "重写中", "deslopping": "去 AI 味",
    "verifying": "校验中", "reviewing": "全书终审中", "exporting": "导出中",
    "plan_blocked": "等补规划", "interrupted": "已中断",
}


def _journal_view(pdir: str) -> dict:
    """任务档案 → 前端状态条可直接显示的一句话（真实进度，不靠推断）。

    v4.38.0：切书回来时「现在到底在做什么」必须来自存档事实：
    journal 记录的是「哪个任务 / 第几章 / 哪个阶段 / 是否暂停」，
    前端状态条与 /api/book-live 共用这一份，避免各入口各说各话。
    """
    try:
        from bot import journal as _journal
        view = _journal.summary(pdir)
    except Exception:
        return {}
    act = view.get("active") or {}
    if not act:
        return {"journal": view}
    stage = str(act.get("stage") or "")
    stage_label = _JOURNAL_STAGE_LABEL.get(stage, stage)
    cur = act.get("current")
    paused = act.get("status") == "paused"
    label = act.get("label") or act.get("kind") or "创作"
    bits = [f"已暂停 · {label}" if paused else f"正在{label}"]
    if cur:
        bits.append(f"第 {cur} 章")
    if stage_label and stage_label not in label:
        bits.append(stage_label)
    if act.get("total"):
        bits.append(f"{act.get('done') or 0}/{act.get('total')}")
    activity = {
        "kind": act.get("kind"), "label": label, "title": act.get("title"),
        "stage": stage, "stage_label": stage_label,
        "current": cur, "done": act.get("done") or 0, "total": act.get("total"),
        "paused": paused, "status": act.get("status"),
        "text": " · ".join(bits),
    }
    return {"journal": view, "activity": activity}


@app.get("/api/book-live")
def api_book_live(key: str, request: Request):
    """v0.7 R4：对话区「本书在干什么」live 卡数据源（纯读、无 LLM、按书隔离）。
    聚合 阶段/当前章/进度/实时日志，前端 1.5s 轮询原地刷新（Hermes 式 live 工具步骤）。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    st = proj.status()
    if st.get("state") in ("missing", "", "unknown"):
        # v4.13.0：非小说文体没有 02-写作计划.json，Project.status 误报 → 回退 library_item
        it = writer.library_item(key)
        if it:
            st["state"] = it.get("state") or "planning"
            st["name"] = it.get("name") or st.get("name")
            st["medium"] = it.get("medium")
            st["status_label"] = it.get("status_label")
            st["done"] = it.get("done", 0)
            st["total"] = it.get("total", 0)
            st["words"] = it.get("total_words", 0)
            st["running"] = bool(it.get("running"))
            # v4.24.12：非小说回退分支漏传 paused —— 「暂停中…」永远不出现，
            # 界面上就只剩「继续」，看不出线程其实还活着。
            st["paused"] = bool(it.get("paused"))
    plan = proj.plan() or {}
    chs = plan.get("chapters") or []
    inprog = [c.get("chapterNumber") for c in chs if c.get("status") == "in_progress"]
    # v4.38.0：当前章以任务档案为第一事实源——切书回来时计划里的 in_progress
    # 可能滞后一整轮，档案里的 current 才是「此刻正在写第几章」。
    jv = _journal_view(proj.path)
    act = jv.get("activity") or {}
    stream_info = steps_mod.stream_state(key, _q_int(request, "stream_offset"),
                                         _q_int(request, "stream_think_offset"))
    _act_ch = 0
    try:
        _act_ch = int(act.get("current") or 0)
    except (TypeError, ValueError):
        _act_ch = 0
    _stream_ch = int(stream_info.get("chapter") or 0) if stream_info.get("active") else 0
    cur_ch = (_act_ch or _stream_ch
              or (max(inprog) if inprog else min(st.get("done", 0) + 1, st.get("total", 0))))
    par = _PARALLEL_RUNNING.get(key, {}).get("running")
    rw = _REWRITING.get(key, {}).get("running")
    rel = _RELEASE_RUNNING.get(key, {}).get("running")
    osh = _ONESHOT_RUNNING.get(key, {}).get("running")
    state = st.get("state")
    if act.get("kind") == "review":
        phase = "reviewing"
    elif osh:
        phase = "one_shot"
    elif par:
        phase = "parallel"
    elif rw:
        phase = "rewriting"
    elif rel or state in ("validating", "releasing"):
        phase = "releasing"
    elif st.get("running") and state in ("in_progress", "unknown"):
        phase = "writing"
    elif state == "completed":
        phase = "done"
    elif state == "failed":
        phase = "failed"
    else:
        phase = "idle"
    total = st.get("total", 0) or 0
    done = st.get("done", 0) or 0
    # R4：live_log 优先持久化 运行日志.txt（跨重启可用），无则内存 events
    live = []
    try:
        lf = os.path.join(proj.path, "运行日志.txt")
        if os.path.exists(lf):
            live = open(lf, encoding="utf-8").read().splitlines()[-8:]
    except Exception:
        live = []
    if not live:
        live = (proj.events or [])[-8:]
    _journal_running = bool(act.get("status") == "running")
    _running = bool(st.get("running") or par or rw or rel or osh or _journal_running
                    or livejob.is_active(key))
    _paused = bool(st.get("paused"))
    # v4.38.0：档案与按钮同源——档案已暂停就不再报 running，避免「已暂停」
    # 状态条和「创作中」按钮同时出现。
    if act.get("status") == "paused":
        _running, _paused = False, True
    elif act.get("status") == "running":
        _running, _paused = True, False
    return {
        "key": key, "name": st.get("name"), "phase": phase, "state": state,
        "current_chapter": cur_ch,
        # v4.38.0：活着的工作台状态（档案说真话）——前端状态条 + 「正在写第 N 章」
        "activity": act,
        "journal": jv.get("journal"),
        "stage": act.get("stage") or "",
        "progress": {"done": done, "total": total, "pct": round(done / total * 100, 1) if total else 0},
        "running": _running,
        "paused": _paused, "parallel": bool(par), "rewriting": bool(rw), "releasing": bool(rel),
        "live_log": live,
        "updated_at": int(time.time()),
        # v4.33.1：当前后台作业（谁在工作/做到哪一步）——前端据此渲染「正在工作」卡
        "job": livejob.get(key),
        # v4.21.0：创作活动流增量 + 当前流式步骤（对话内 Agent 逐条动作/思考/产出）
        # v4.24.16：stream_think_offset 透传——stream_state 早就设计了独立的思维链
        # 增量游标，但 HTTP 层从未接（B 支持的字段 A 不传），思维链每 1.5s 全量重发
        "steps": steps_mod.since(key, _q_int(request, "steps_cursor"), _q_int(request, "steps_limit")),
        "stream": stream_info,
    }


def _q_int(request: Request, name: str) -> int:
    try:
        return int(request.query_params.get(name) or 0)
    except (TypeError, ValueError):
        return 0


@app.post("/api/chat/note")
def api_chat_note(payload: dict):
    """v4.21.3：创作按钮（继续/暂停）的气泡永久入库——写入 chat_log.jsonl，
    刷新/重开后对话流原样回放。payload: {key, text, note}"""
    key = str(payload.get("key") or "")
    text = str(payload.get("text") or "").strip()[:60]
    note = str(payload.get("note") or "来自创作按钮").strip()[:30]
    if not key or not text:
        return JSONResponse({"error": "缺少 key 或 text"}, status_code=400)
    from bot.v2api import _save_chat_msg
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    _save_chat_msg(proj, "user", text, {"note": note})
    return {"ok": True}


@app.post("/api/express-toggle")
def api_express_toggle(payload: dict):
    """v4.22.2：已有书的极速开关（向导只在开书时能选，此端点让任何书随时切换）。

    v4.24.13：与「⚡ 极速续写」(POST /api/express-write) 合并成**同一个写入口**
    `express.set_plan_flag`。此前开关写 `config.express` + 顶层 `plan["express"]`，
    续写写 `config.express` + `config.mode`，两个入口各写一半，同一本书的字段会
    互相矛盾（顶层说开、config 说关），界面标签和实际行为也会分叉。

    **小说：运行中也能切，下一章生效。** 写作循环每章都重读 `config.express`
    （`_write_loop._live_express()`），所以切档只影响还没写的章：一章写到一半
    不会换档（换档会把同章的字数线与评分逻辑撕成两半）。开关是**动态**的——
    用户随时可以开启或关闭，不需要先暂停。
    非小说仍拒绝运行中切换：那 7 个引擎在启动时就把要跑的阶段算定了，
    中途改只会「标签变了、阶段没变」，宁可说清楚。

    非小说也支持：走各自引擎的 project（不能落到 `Project` 上——那会往
    剧本/诗词目录里写一份 02-写作计划.json）。
    """
    key = str(payload.get("key") or "")
    on = bool(payload.get("on"))
    running = False   # v4.24.15：回给前端，决定提示语是「立即」还是「下一章起」
    paused = False
    mod = _nonnovel_module(key)
    if mod is not None:
        try:
            proj = mod.get_project(key)
        except Exception:
            proj = None
        if not proj:
            return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
        plan = proj.plan() or {}
        if not plan:
            # 目录在、计划文件缺失（删过/损坏）：不能凭空 save 一份只有 express 的计划，
            # 那会把这本书的状态彻底弄脏，且引擎读不到任何创作字段。
            return JSONResponse({"error": "该作品的计划文件缺失，请先从作品库恢复"}, status_code=404)
        running = bool(writer.pipeline_running(key))
        if not running:
            try:
                st = proj.status() if callable(getattr(proj, "status", None)) else {}
                running = bool((st or {}).get("running"))
            except Exception:
                running = False
        if running:
            return {"ok": False, "express": express.plan_flag(plan), "running": True,
                    "msg": "该文体的写作按阶段一口气调度，运行中切换不会生效——先暂停再切。"}
        express.set_plan_flag(plan, on, sync_mode=False)
        try:
            proj.save_plan(plan)
        except Exception as e:
            return JSONResponse({"error": f"写入极速开关失败：{e}"}, status_code=500)
    else:
        proj = _get_project(key)
        if not proj:
            return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
        st = proj.status()
        # v4.24.15：小说**运行中也能切**。写作线程每章重读 config.express，
        # 切档只影响还没写的章；拦下来只会让用户在「正在写」时无法改速度。
        running = bool(st.get("running"))
        paused = bool(st.get("paused"))
        with proj.lock:
            plan = proj.plan() or {}
            if not plan:
                return JSONResponse({"error": "该作品的写作计划缺失，先从作品库恢复"}, status_code=404)
            express.set_plan_flag(plan, on)
            proj.save_plan(plan)

    writer._evt(key, "system", "done" if on else "warn",
                title="⚡ 极速模式" + ("开启" if on else "关闭"),
                output="后续章节不评分、不重写、字数验收降至60%" if on else "恢复正常验收标准")
    syslog_mod.log_event("system", "极速模式", {"key": key, "on": on},
                         f"{'开启' if on else '关闭'}极速模式（{key[:24]}）")
    _tail = "（当前这一章写完即生效，不会打断）" if running else ""
    return {"ok": True, "express": on, "running": running, "paused": paused,
            "msg": ("⚡ 极速模式已开启：后续章节不评分、不重写、字数验收降至 60%" + _tail if on
                    else "已关闭极速模式：后续章节恢复评分 + 90% 字数线" + _tail)}


@app.get("/api/consistency-audit")
def api_consistency_audit(key: str):
    """v4.24.4：读取最新一致性巡检报告（22-巡检报告.json）。"""
    return {"ok": True, "report": audit_mod.read_report(key)}


@app.post("/api/consistency-audit/run")
def api_consistency_audit_run(payload: dict):
    """v4.24.4：手动触发一致性巡检。
    v4.24.16 修复：docstring 写着「异步线程」实际是同步执行——run_audit 内含分钟级
    LLM 仲裁（审稿人岗 chat_json），请求线程会挂住数分钟占用 uvicorn worker。
    对齐 chat 意图路径：防重入检查 + 后台线程，接口立即返回。"""
    key = str((payload or {}).get("key") or "")
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    if audit_mod._RUNNING.get(key):
        return {"ok": True, "running": True, "msg": "巡检已在进行中，请稍候"}

    def _job():
        try:
            audit_mod.run_audit(key, "manual")
        except Exception as e:
            try:
                proj.log(f"⚠️ 巡检异常：{e}")
            except Exception:
                pass

    threading.Thread(target=_job, daemon=True).start()
    return {"ok": True, "running": True, "msg": "已启动一致性巡检：完成后活动流会汇报，报告可在右栏查看。"}


@app.get("/api/chapter-tokens")
def api_chapter_tokens(key: str, no: int):
    """v4.22.1：本章 token 消耗明细（按阶段细分：正文/评分/去味/重写等）。
    数据源 usage.json by_chapter[no]（llm.set_chapter 归账）。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    try:
        u = llm.read_usage(key)
    except Exception:
        u = {}
    cb = ((u.get("by_chapter") or {}).get(str(no)) or {})
    return {"ok": True, "no": no, "total": int(cb.get("total") or 0),
            "calls": int(cb.get("calls") or 0), "by_stage": cb.get("by_stage") or {}}


@app.get("/api/chapter-steps")
def api_chapter_steps(key: str, chapter: int = 0, limit: int = 400):
    """v4.21.0：本章创作档案——该章的全部创作事件（岗位/思考/产出，新→旧）。
    内存 ring + 历史 JSONL 去重合并，跨重启可查。"""
    if _get_project(key) is None:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return {"ok": True, "items": steps_mod.chapter_events(key, chapter, limit=limit)}

@app.post("/api/cmd")
def api_cmd(payload: dict):
    """v0.5 M3：把中间台自然语言指令解析成结构化动作，前端照做（改写某段/某章/全书/看评分/聊天）。"""
    key = payload.get("key"); text = (payload.get("text") or "").strip()
    out = {"key": key, "text": text}
    if not text:
        out["action"] = "chat"; return out
    mch = re.search(r"第\s*(\d+)\s*章", text)
    chap = int(mch.group(1)) if mch else 0
    if re.search(r"全书|整本|全部.{0,4}重写|重写全书|重写整本", text):
        out["action"] = "rewrite_all"
    elif re.search(r"看评分|评分表|各章评分|每章.{0,3}分|评分怎么样", text):
        out["action"] = "scores"
    elif re.search(r"段", text) and chap:
        out["action"] = "rewrite_section"; out["chapter"] = chap
    elif chap:
        out["action"] = "rewrite_chapter"; out["chapter"] = chap
    elif re.search(r"重写|改写", text):
        out["action"] = "rewrite_default"
    else:
        out["action"] = "chat"
    return out

@app.post("/api/rewrite-section")
def api_rewrite_section(payload: dict):
    """v0.5 M3：改写某一段（正文里的一个自然段）。match=定位文本片段 或 para=第N段；instruction=改写要求。"""
    key = payload.get("key")
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    ch_no = int(payload.get("chapter") or 0)
    match = (payload.get("match") or "").strip()
    para = int(payload.get("para") or 0)
    instr = payload.get("instruction") or "把这一段写得更抓人，去掉 AI 腔，加细节与张力"
    plan = proj.plan()
    ch = next((c for c in plan.get("chapters", []) if c.get("chapterNumber") == ch_no), None)
    if not ch:
        return JSONResponse({"error": f"第{ch_no}章不存在"}, status_code=404)
    fp = _chapter_path(proj, ch)
    if not fp or not os.path.exists(fp):
        return JSONResponse({"error": "章节文件不存在"}, status_code=404)
    body = open(fp, encoding="utf-8").read()
    mm = re.search(r"(##\s*正文[^\n]*\n)(.*?)(\n##|\Z)", body, re.S)
    sec = mm.group(2) if mm else body
    paras = [p for p in re.split(r"\n\s*\n", sec) if p.strip()]
    target = None
    if match:
        target = next((p for p in paras if match in p), None)
    elif 1 <= para <= len(paras):
        target = paras[para - 1]
    if not target:
        return JSONResponse({"error": "未定位到该段（试试给更多定位文字或段落序号）"}, status_code=404)
    cfg = plan.get("config") or {}
    # v2.3.0：段级改写也吃连续性上下文（人物/世界观/设定/线索），改一段不许跑偏
    cons = "全书约束：保持人物/设定一致，只改这一段"
    try:
        ctx = writer._build_ctx(proj, ch)
        cons += (f"\n人物：{(ctx.get('characters_text') or '')[:1200]}"
                 f"\n世界观/故事圣经：{(ctx.get('story_bible') or '')[:800]}"
                 f"\n设定词典（本章相关）：{(ctx.get('lore_relevant') or '')[:800]}"
                 f"\n线索账本（须兑现/不得乱揭）：{(ctx.get('clue_ledger') or '')[:600]}")
    except Exception:
        pass
    new = workflow.guided_rewrite(target, instr, cons, cfg)
    new = (new or "").strip()
    if new:
        versions.snapshot(proj.path, ch_no, body, label="局部改写前")
        atomic_write_text(fp, body.replace(target, new, 1))
        proj.log(f"✒️ 第{ch_no}章改写一段（{instr[:24]}…）")
    return {"ok": True, "chapter": ch_no, "orig": target, "new": new}
