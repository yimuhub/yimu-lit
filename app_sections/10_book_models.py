# -*- coding: utf-8 -*-
# app_sections/10_book_models.py —— 由 app.py（v5.9.4 拆分，修复审查报告 D-13）切出。
# 本文件不是独立模块：由 app.py 的装配器按序 exec 到 app 模块的全局命名空间，
# 因此分片之间互相引用符号无需 import，tests 的 monkeypatch.setattr(app, ...) 仍然生效。
# 职责：v5.9.0 书级模型绑定、v0.6 B 并行章节创作、v0.7 R5 一键完稿与工作室总览、v5.1.0 编辑器内核、分层审稿与版本。

# ---------- v5.9.0：每本书单独绑定创作大模型（死规律） ----------
# 作者铁律：每一本书/每一篇内容都可以单独选择一个大模型来创作；选择后即自动绑定，
# 创作全程（规划/写章/审校/重写/并行改写/章名/评分）一律用这个模型，不能随意更改回落。
# 实现：绑定写入 <书>/02-写作计划.json 的 config._provider_id / config._model——
# bot/providers.py::resolve(cfg) 的第一优先级就是这对键，而引擎（writer/longform/
# workflow/各文体 writer）所有 LLM 调用都传 plan.config 作 cfg，因此写入即全链生效；
# 顶栏在「有打开的书」时选择模型 → 调 POST /api/book-model 落本书绑定（死规律），
# 「无书（首页/全局态）」时才走 /api/global-model 设全局默认。

def _book_binding_of(plan) -> dict:
    """读 plan.config 里的书级绑定 {provider_id, model, bound}。计划缺失/无绑定 → bound=False。"""
    cfg = plan.get("config") if isinstance(plan, dict) and isinstance(plan.get("config"), dict) else {}
    pid = str((cfg or {}).get("_provider_id") or "").strip()
    mid = str((cfg or {}).get("_model") or "").strip()
    return {"provider_id": pid, "model": mid, "bound": bool(pid or mid),
            "strict": bool((cfg or {}).get("_model_bound"))}


def _book_plan_of(proj):
    """(文体, 计划文件路径, plan)。全书体通用：小说读 02-写作计划.json，剧本读
    剧本计划.json……与 writer._plan_of / 各文体引擎同一事实源——
    死规律覆盖「每一篇小说、每一篇内容」，不限于小说。"""
    try:
        return writer._plan_of(proj.path)
    except Exception:
        return "", "", {}


def _provider_and_model_checked(provider_id, model):
    """绑定校验（死规律的闸门）：供应商必须存在且 active，model 必须在其 models 列表。
    model 留空取该供应商 default_model。返回 (provider, model)；非法抛 providers.ProviderError（400 中文报错）。"""
    data = providers.load_data()
    pid = str(provider_id or "").strip()
    p = next((x for x in (data.get("providers") or []) if x.get("id") == pid), None)
    if not p:
        raise providers.ProviderError("供应商不存在：%s（请先在「设置 → 模型与供应商」添加）" % pid)
    if p.get("kind") == "image":
        raise providers.ProviderError("图像供应商不能用于文本创作，请选择文本供应商")
    if not p.get("active"):
        raise providers.ProviderError("供应商「%s」已停用，不能绑定为本书创作模型" % (p.get("name") or pid))
    models = p.get("models") or []
    m = str(model or "").strip()
    if not m:
        m = p.get("default_model") or (models or [""])[0]
    if not m:
        raise providers.ProviderError("供应商「%s」没有可选模型，请先在供应商里添加模型" % (p.get("name") or pid))
    if m not in models:
        raise providers.ProviderError("模型 %s 不在供应商「%s」的模型列表里" % (m, p.get("name") or pid))
    return p, m


def _save_book_plan(proj, med, plan_path, plan) -> None:
    """书级绑定写盘：小说走 proj.save_plan（含交付规格章），其余文体按各自计划文件原子写。
    统一在调用方的 proj.lock 临界区里执行，与写作线程串行化。"""
    if med == "novel" and plan_path.endswith("02-写作计划.json"):
        proj.save_plan(plan)
        return
    plan["updatedAt"] = __import__("datetime").datetime.now().isoformat()
    atomic_write_json(plan_path, plan)


def _book_model_display(proj) -> dict:
    """/api/status 用：严格绑定失效时保留原绑定并明确标记不可用，绝不伪装成全局回落。"""
    _med, _ppath, plan = _book_plan_of(proj)
    b = _book_binding_of(plan)
    g = providers.global_model()
    if not b["bound"]:
        return {"model": g.get("model") or "", "model_provider_id": g.get("provider_id") or "",
                "model_provider_name": _provider_name_of(g.get("provider_id")),
                "model_bound": False, "model_source": "global"}
    p = next((x for x in (providers.load_data().get("providers") or [])
              if x.get("id") == b["provider_id"]), None)
    ok = bool(p) and p.get("kind") != "image" and bool(p.get("active")) \
        and bool(b["model"]) and b["model"] in (p.get("models") or [])
    if not ok:
        if b["strict"]:
            return {"model": b["model"], "model_provider_id": b["provider_id"],
                    "model_provider_name": (p or {}).get("name") or b["provider_id"],
                    "model_bound": True, "model_source": "book", "model_unavailable": True,
                    "model_note": f"本书绑定模型不可用（{b['provider_id']} · {b['model'] or '—'}），请更换绑定模型"}
        try:
            with proj.lock:
                _m2, pp2, pl2 = _book_plan_of(proj)
                if isinstance(pl2, dict) and pl2:
                    cfg = pl2.get("config")
                    if isinstance(cfg, dict) and ("_provider_id" in cfg or "_model" in cfg):
                        cfg.pop("_provider_id", None)
                        cfg.pop("_model", None)
                        _save_book_plan(proj, _m2, pp2, pl2)
        except Exception:
            pass
        return {"model": g.get("model") or "", "model_provider_id": g.get("provider_id") or "",
                "model_provider_name": _provider_name_of(g.get("provider_id")),
                "model_bound": False, "model_source": "global",
                "model_fallback": True,
                "model_note": f"本书旧绑定的供应商/模型已不可用（{b['provider_id']} · {b['model'] or '—'}），已回落全局默认"}
    return {"model": b["model"], "model_provider_id": b["provider_id"],
            "model_provider_name": p.get("name") or b["provider_id"],
            "model_bound": True, "model_source": "book"}


def _provider_name_of(pid) -> str:
    if not pid:
        return ""
    try:
        p = next((x for x in (providers.load_data().get("providers") or []) if x.get("id") == pid), None)
        return (p or {}).get("name") or pid
    except Exception:
        return pid or ""


@app.get("/api/book-model")
def api_book_model_get(key: str):
    """v5.9.0：读某本书/某篇内容的创作模型绑定（全书体通用）。
    source=book 表示已绑定（创作全程用该模型）；source=global 表示未绑定。
    严格绑定失效时保留 source=book 并带 model_unavailable=true。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"ok": False, "error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    bkey = os.path.basename(proj.path)
    _med, _ppath, plan = _book_plan_of(proj)
    b = _book_binding_of(plan if isinstance(plan, dict) else {})
    g = providers.global_model()
    if b["bound"]:
        try:
            p = next((x for x in (providers.load_data().get("providers") or [])
                      if x.get("id") == b["provider_id"]), None)
        except Exception:
            p = None
        if p and p.get("active") and p.get("kind") != "image" \
                and b["model"] and b["model"] in (p.get("models") or []):
            return {"ok": True, "key": bkey, "bound": True, "source": "book",
                    "provider_id": b["provider_id"], "model": b["model"],
                    "provider_name": p.get("name") or b["provider_id"], "global": g}
        if b["strict"]:
            return {"ok": True, "key": bkey, "bound": True, "source": "book",
                    "provider_id": b["provider_id"], "model": b["model"],
                    "provider_name": (p or {}).get("name") or b["provider_id"], "global": g,
                    "model_unavailable": True,
                    "note": f"本书绑定模型不可用（{b['provider_id']} · {b['model'] or '—'}），请更换绑定模型"}
    return {"ok": True, "key": bkey, "bound": False, "source": "global",
            "provider_id": "", "model": "", "global": g,
            **({"fallback": True, "stale_provider_id": b["provider_id"], "stale_model": b["model"],
                "note": "本书绑定的供应商/模型已不可用，已回落全局默认"}
               if b["bound"] else {})}


@app.post("/api/book-model")
def api_book_model_set(payload: dict):
    """v5.9.0（死规律）：给一本书/一篇内容绑定创作大模型（全书体通用）。
    POST {key, provider_id, model} → 写该书计划 config._provider_id/_model（resolve 第一优先级，
    整条创作链下一章/下一阶段起生效）。provider_id 传空 = 清除本书绑定，创作回落全局默认。
    校验失败 400 中文报错，绝不写入半绑状态。"""
    key = str(payload.get("key") or "")
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"ok": False, "error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    bkey = os.path.basename(proj.path)
    pid = str(payload.get("provider_id") or "").strip()
    mid = str(payload.get("model") or "").strip()

    def _plan_name(pl):
        for k in ("novelName", "scriptName", "bookName", "newsName", "copyName",
                  "proseName", "poemName", "thesisName", "otherName"):
            if isinstance(pl, dict) and pl.get(k):
                return str(pl[k])
        return bkey

    if not pid:
        # 清除绑定：回落全局默认（响应里说明）
        cleared = False
        _name0 = bkey
        try:
            with proj.lock:
                _m0, pp0, pl0 = _book_plan_of(proj)
                if isinstance(pl0, dict) and pl0:
                    _name0 = _plan_name(pl0)
                    cfg = pl0.get("config")
                    if isinstance(cfg, dict) and ("_provider_id" in cfg or "_model" in cfg or "_model_bound" in cfg):
                        cfg.pop("_provider_id", None)
                        cfg.pop("_model", None)
                        cfg.pop("_model_bound", None)
                        _save_book_plan(proj, _m0, pp0, pl0)
                        cleared = True
        except Exception as e:
            return JSONResponse({"ok": False, "error": f"清除绑定失败：{e}"}, status_code=500)
        syslog_mod.log_event("provider", "解除本书模型绑定", {"key": bkey},
                             f"《{_name0}》已解除书级模型绑定，创作回落全局默认模型")
        return {"ok": True, "key": bkey, "bound": False, "source": "global", "cleared": cleared,
                "global": providers.global_model(),
                "msg": "已解除本书绑定，创作回落全局默认模型"}
    try:
        p, m = _provider_and_model_checked(pid, mid)
    except providers.ProviderError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    with proj.lock:   # 临界区：与写作线程的 save_plan 串行化，绑定绝不丢写
        med, ppath, plan = _book_plan_of(proj)
        if not isinstance(plan, dict) or not plan:
            return JSONResponse({"ok": False,
                                 "error": "写作计划缺失，无法绑定（本书尚未完成规划，稍后再试）"},
                                status_code=400)
        cfg = plan.get("config")
        if not isinstance(cfg, dict):
            cfg = {}
            plan["config"] = cfg
        cfg["_provider_id"] = p.get("id")
        cfg["_model"] = m
        cfg["_model_bound"] = True
        _save_book_plan(proj, med, ppath, plan)
    pname = p.get("name") or p.get("id")
    syslog_mod.log_event("provider", "绑定本书创作模型",
                         {"key": bkey, "provider_id": p.get("id"), "model": m},
                         f"《{_plan_name(plan)}》已绑定 {pname} · {m}，创作全程使用（死规律）")
    return {"ok": True, "key": bkey, "bound": True, "source": "book",
            "provider_id": p.get("id"), "provider_name": pname, "model": m,
            "msg": f"本书已绑定 {pname} · {m}，创作全程使用"}


# ---------- v0.6 B：并行章节创作（单本书内 N 个 Agent 分章齐写 + 总架构对齐） ----------
_PARALLEL_RUNNING = {}
# v4.24.16：运行标志注册表的检查-置位互斥（_PARALLEL_RUNNING/_REWRITING/_ONESHOT_RUNNING 共用）
_RUNNING_REG_LOCK = threading.Lock()

@app.post("/api/parallel-write")
def api_parallel_write(payload: dict):
    """v0.6 B：单本书内 N 个 worker 分章齐写（先熔炼总架构，写完一个立即取下一章）。后台线程跑，立即返回。"""
    key = payload.get("key")
    default_workers = max(1, min(8, int(writer._cfg_defaults().get("chapter_workers") or 5)))
    nworkers = max(1, min(8, int(payload.get("workers") or default_workers)))
    proj = _get_project(key)
    if not proj or not proj.plan():
        return JSONResponse({"ok": False, "error": "项目不存在或未创建"}, status_code=404)
    # v4.24.16 修复 TOCTOU：检查+置位之间无锁——两个并发请求都能过检查，
    # 同一本书起两条并行写作线程（v4.7.1 已给 /api/release 修过同款，这里补齐）。
    with _RUNNING_REG_LOCK:
        if _PARALLEL_RUNNING.get(key, {}).get("running"):
            return {"ok": True, "running": True, "msg": "该书并行创作进行中…"}
        _PARALLEL_RUNNING[key] = {"running": True, "result": None, "workers": nworkers}
    def _job():
        try:
            if key.startswith("s_"):
                # v4.16.7：剧本走多岗位并行分场齐写（场次结构独立引擎）
                # v4.24.12 修复：此前在后台线程里再起一个嵌套线程然后直接 return——
                # 内层线程跑完没人收尾，_PARALLEL_RUNNING[key] 永远 running=True，
                # /api/parallel-log 和书页活动阶段会永久误报「并行创作进行中」；
                # 且项目缺失时在线程里 return JSONResponse 无人接收，用户仍被告知「创作中」。
                # 现在 _job 本身就是后台线程，直接同步跑完并收尾。
                import script_writer as _sw
                sproj = _sw.get_project(key)
                if not sproj:
                    _PARALLEL_RUNNING[key] = {"running": False, "result": {"error": "剧本项目不存在"}, "workers": nworkers}
                    return
                _sw._write_loop_parallel_scenes(sproj, n_workers=nworkers, rounds=payload.get("rounds"))
                _PARALLEL_RUNNING[key] = {"running": False, "result": "ok", "workers": nworkers}
                return
            writer._write_loop_parallel(proj, n_workers=nworkers, rounds=payload.get("rounds"))
            _PARALLEL_RUNNING[key] = {"running": False, "result": "ok", "workers": nworkers}
        except Exception as e:
            _PARALLEL_RUNNING[key] = {"running": False, "result": {"error": str(e)}, "workers": nworkers}
        finally:
            writer.release_inflight(key, threading.current_thread())
    th = threading.Thread(target=_job, daemon=True)
    writer.register_inflight(key, th)
    th.start()
    return {"ok": True, "running": True, "workers": nworkers,
            "msg": f"⚡ 并行创作中：先熔炼总架构，{nworkers} 个 Agent 分章齐写（写完一个立即取下一章）"}

@app.get("/api/parallel-log")
def api_parallel_log(key: str):
    """v0.6 B：该书并行创作进度（是否仍在跑 + 结果）。"""
    return {"running": bool(_PARALLEL_RUNNING.get(key, {}).get("running")),
            "result": _PARALLEL_RUNNING.get(key, {}).get("result")}

# ---------- v0.7 R5：一键完稿（小白）+ 工作室总览（重度） ----------
_ONESHOT_RUNNING = {}

@app.post("/api/one-shot")
def api_one_shot(payload: dict):
    """v0.7 R5 一键完稿：熔炼总架构 → 写剩余章节 → 逐章评分 → 不达标自动重写(保留更好守护) → 放行门禁。
    全程后台跑，实时进度看 /api/book-live「本书在干什么」活动卡。auto_rewrite/auto_release 可关。"""
    key = payload.get("key"); proj = _get_project(key)
    if not proj or not proj.plan():
        return JSONResponse({"ok": False, "error": "项目不存在或未创建"}, status_code=404)
    # v4.24.16：检查+置位加注册表互斥（TOCTOU，同 /api/parallel-write）
    with _RUNNING_REG_LOCK:
        if _ONESHOT_RUNNING.get(key, {}).get("running"):
            return {"ok": True, "running": True, "msg": "✨ 一键完稿进行中（看对话区本书活动卡）"}
        auto_rw = bool(payload.get("auto_rewrite", True)); auto_rel = bool(payload.get("auto_release", True))
        _ONESHOT_RUNNING[key] = {"running": True}
    def _job():
        try:
            writer.one_shot_begin(key)   # v0.7：期间 成书 不再二次自动门控
            proj.log("✨ 一键完稿 ① 熔炼总架构…")
            try: writer.ensure_blueprint(proj)
            except Exception as e: proj.log("⚠️ 总架构熔炼失败(继续)：" + str(e))
            proj.log("✨ ② 写剩余章节…")
            try: writer._write_loop_safe(proj)
            except Exception as e: proj.log("⚠️ 写章节中断：" + str(e))
            proj.log("✨ ③ 逐章评分…")
            for c in (proj.plan().get("chapters") or []):
                try: writer.score_chapter(proj, c.get("chapterNumber"))
                except Exception: pass
            below = [x["ch"] for x in writer.per_chapter_scores(proj) if x.get("status") == "below"]
            if auto_rw and below:
                proj.log(f"✨ ④ 不达标自动重写（{len(below)} 章，含『保留更好』守护）…")
                try: writer.run_guided_rewrite(key, chapters=below, max_rounds=2)
                except Exception as e: proj.log("⚠️ 自动重写中断：" + str(e))
            elif auto_rw:
                proj.log("✨ ④ 全部达标，跳过自动重写")
            if auto_rel:
                proj.log("✨ ⑤ 放行门禁…")
                try: writer.run_release_gate(key)
                except Exception as e: proj.log("⚠️ 放行门禁中断：" + str(e))
            _ONESHOT_RUNNING[key] = {"running": False, "result": "ok"}
            proj.log("✅ 一键完稿完成")
        except Exception as e:
            _ONESHOT_RUNNING[key] = {"running": False, "result": str(e)}
            proj.log("⚠️ 一键完稿中断：" + str(e))
        finally:
            writer.one_shot_end(key)   # v0.7：释放驱动标记（无论成败，恢复成书自动门控）
            writer.release_inflight(key, threading.current_thread())
    th = threading.Thread(target=_job, daemon=True)
    writer.register_inflight(key, th)
    th.start()
    return {"ok": True, "running": True,
            "msg": "✨ 一键完稿启动：熔炼→写剩余→逐章评分→不达标自动重写→放行门禁（全程看对话区「本书在干什么」活动卡）"}

@app.get("/api/skeleton")
def api_skeleton(key: str, regen: int = 0):
    """v0.9.0：该书『写作骨架』（17-写作骨架.md）——写到哪/多少/重点/为何/续写提示。
    纯文件聚合，不花 LLM；regen=1 立即重新生成（也可由写作/重写/放行自动刷新）。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    if regen:
        try:
            skeleton.build(key)
        except Exception:
            pass
    md = skeleton.read(key, cap=8000)
    meta = (writer.library_item(key, with_quality=False) or {})
    return {"key": key, "exists": bool(md.strip()), "md": md,
            "updated": meta.get("skeleton") or (proj.plan() or {}).get("meta", {}).get("skeleton"),
            "skeleton_file": "17-写作骨架.md"}

def _chapter_entry(proj, n):
    """按 1-based 章序取章节记录与最新计划；越界返回 (None, plan)。"""
    plan = proj.plan() or {}
    chs = plan.get("chapters") or []
    try:
        n = int(n)
    except (TypeError, ValueError):
        return None, plan
    if n < 1 or n > len(chs):
        return None, plan
    return chs[n - 1], plan


_EDIT_FB_AT: dict[tuple, float] = {}


def _project_medium(proj) -> str:
    cfg = (proj.plan() or {}).get("config") or {}
    med = str(cfg.get("medium") or "").strip()
    if medium_mod.is_medium(med):
        return med
    for name, mod in (("script", script_writer), ("poetry", poetry_writer), ("prose", prose_writer)):
        if os.path.exists(os.path.join(proj.path, mod.F_PLAN)):
            return name
    return "novel"


def _capture_edit_feedback(proj, n: int, before: str, after: str) -> None:
    """把改稿差异沉淀为反馈（去抖 90 秒/章），供技能自我蒸馏。"""
    if not before or not after or before == after:
        return
    if abs(len(after) - len(before)) < 20 and before[:120] == after[:120]:
        return
    key = (proj.path, int(n))
    now = time.time()
    if now - _EDIT_FB_AT.get(key, 0) < 90:
        return
    _EDIT_FB_AT[key] = now
    try:
        from bot import feedback
        feedback.capture_edit(os.path.basename(proj.path), n, before, after,
                              medium=_project_medium(proj), stage="edit",
                              tags=["manual_edit"])
    except Exception:
        pass


def _apply_chapter_text(proj, n, text: str, label: str = "编辑前") -> int:
    """写章节正文：统一走 book_health 门禁（校验→快照→落盘→同步字数）。"""
    ch, plan = _chapter_entry(proj, n)
    if ch is None:
        raise ValueError("章节不存在")
    fp = _chapter_path(proj, ch)
    old = open(fp, encoding="utf-8").read() if os.path.exists(fp) else ""
    res = writer.book_health.save_chapter(proj, n, text, label=label, kind="manual")
    if not res.get("ok"):
        raise ValueError(res.get("reason") or "正文写入被拒绝")
    if old != text:
        _capture_edit_feedback(proj, n, old, text)
    words = int(res.get("words") or 0)
    with proj.lock:
        latest = proj.plan() or plan
        chs = latest.get("chapters") or []
        if not (1 <= n <= len(chs)):
            raise ValueError("章节不存在")
        target = chs[n - 1]
        if text.strip() and target.get("status") != "completed":
            target["status"] = "completed"
        latest["totalWords"] = sum(int(c.get("wordCount") or 0) for c in chs)
        proj.save_plan(latest)
    try:
        writer.rebuild_book(proj)
    except Exception:
        pass
    return words


@app.get("/api/chapter")
def api_chapter(key: str, n: int):
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    ch, _plan = _chapter_entry(proj, n)
    if ch is None:
        return JSONResponse({"error": "章节不存在"}, status_code=404)
    fp = _chapter_path(proj, ch)
    text = open(fp, encoding="utf-8").read() if os.path.exists(fp) else ""
    return {"chapter": n, "title": ch.get("title") or "", "text": text,
            # v3.1.0：cleanText = 章题+引子+正文（剥本章概要/章节备注），复制与对外分享用；
            # text 保留原结构供编辑器与 PUT 回写
            "cleanText": writer._clean_chapter_text(text, fallback_title=ch.get("title") or ""),
            # v4.22.2：rawText —— 工作文件原文（含概要/备注/可能的历史污染），仅供「工作文件」视图核对
            "rawText": text,
            "words": ch.get("wordCount") or 0,
            "updatedAt": ch.get("editedAt") or "",
            "versions": len(versions.list_versions(proj.path, n))}


@app.put("/api/chapter")
def api_chapter_save(payload: dict):
    """手动编辑 / 自动保存：写正文 + 词数 + 重建成书 + 版本快照。"""
    proj = _get_project(payload.get("key"))
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    text = payload.get("text")
    if not isinstance(text, str):
        return JSONResponse({"error": "正文必须是字符串"}, status_code=400)
    if len(text) > 2_000_000:
        return JSONResponse({"error": "单章超过 200 万字符，请分段保存"}, status_code=413)
    # v4.22.2：编辑器默认只显示纯净正文（章题+引子+正文）。此时保存要把旧文件里的
    # 「本章概要 / 章节备注」补回去，否则工作文件会丢规划元信息；旧文件里的修改说明/
    # 评分等污染不会被回填。
    if str(payload.get("mode") or "") == "prose":
        try:
            _old = ""
            _ch0, _ = _chapter_entry(proj, payload.get("n"))
            _fp0 = _chapter_path(proj, _ch0) if _ch0 else ""
            if _fp0 and os.path.exists(_fp0):
                _old = open(_fp0, encoding="utf-8").read()
            if _old:
                text = purity.merge_meta(text, _old)
        except Exception:
            pass
    else:
        # 未声明 mode（旧客户端/接口调用）→ 按整文件处理，但必须去污染。
        # 本就干净的正文保持原样（不做无意义的尾换行改写，避免影响按字节比对的调用方）。
        try:
            _s = purity.sanitize_chapter(text)
            if _s.strip() != text.strip():
                text = _s
        except Exception:
            pass
    try:
        words = _apply_chapter_text(proj, payload.get("n"), text)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    # v5.1.0 边写边存的节流快照：距上次自动快照 ≥5 分钟或字数变化 ≥200 才落
    # （首版 ≥50 字、auto 类每章上限 20 版）。失败不影响保存主链路（降级不静默分叉）。
    try:
        versions.throttled_snapshot(proj.path, int(payload.get("n")), text, label="自动保存")
    except Exception:
        pass
    return {"ok": True, "chapter": int(payload.get("n")), "words": words,
            "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%S")}


@app.get("/api/chapter/versions")
def api_chapter_versions(key: str, n: int):
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    ch, _ = _chapter_entry(proj, n)
    if ch is None:
        return JSONResponse({"error": "章节不存在"}, status_code=404)
    return {"chapter": n, "items": versions.list_versions(proj.path, n)}


@app.get("/api/chapter/version")
def api_chapter_version(key: str, n: int, id: str):
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    try:
        text = versions.read_version(proj.path, n, id)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"chapter": n, "id": id, "text": text}


@app.get("/api/chapter/diff")
def api_chapter_diff(key: str, n: int, id: str):
    """历史版本 → 当前正文 的 unified diff。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    ch, _ = _chapter_entry(proj, n)
    if ch is None:
        return JSONResponse({"error": "章节不存在"}, status_code=404)
    try:
        old = versions.read_version(proj.path, n, id)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    fp = _chapter_path(proj, ch)
    cur = open(fp, encoding="utf-8").read() if os.path.exists(fp) else ""
    return {"diff": versions.diff_text(old, cur)}


@app.post("/api/chapter/restore")
def api_chapter_restore(payload: dict):
    """回滚到某个历史版本（当前内容会先自动存一份快照，可再滚回来）。"""
    proj = _get_project(payload.get("key"))
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    n = payload.get("n")
    try:
        text = versions.read_version(proj.path, n, payload.get("id"))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    try:
        words = _apply_chapter_text(proj, n, text, label="回滚前")
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    return {"ok": True, "chapter": int(n), "words": words}


# ---------- v5.1.0 写作台编辑器内核：新端点全部增量，不改既有路由语义 ----------

def _chapter_versions_restore_impl(payload: dict):
    """v5.1.0 恢复历史版本（新路径，与旧 /api/chapter/restore 并存）：
    恢复前先把当前稿存为 label=恢复前 的快照（versions.restore_version），
    再写盘目标版本；写盘仍走 _apply_chapter_text 的统一门禁（校验→快照→落盘→字数）。
    PUT/POST 双方法注册：前端按语义用 PUT，脚本/兼容习惯用 POST。"""
    proj = _get_project(payload.get("key"))
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    n = payload.get("n")
    ch, _ = _chapter_entry(proj, n)
    if ch is None:
        return JSONResponse({"error": "章节不存在"}, status_code=404)
    fp = _chapter_path(proj, ch)
    cur = open(fp, encoding="utf-8").read() if fp and os.path.exists(fp) else ""
    try:
        text = versions.restore_version(proj.path, n, payload.get("id"), cur)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    try:
        words = _apply_chapter_text(proj, n, text, label="恢复前")
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    return {"ok": True, "chapter": int(n), "words": words,
            "snapshot_before": "恢复前"}


@app.put("/api/chapter/versions/restore")
def api_chapter_versions_restore_put(payload: dict):
    return _chapter_versions_restore_impl(payload)


@app.post("/api/chapter/versions/restore")
def api_chapter_versions_restore_post(payload: dict):
    return _chapter_versions_restore_impl(payload)


@app.get("/api/selection-ai/actions")
def api_selection_ai_actions():
    """划词 AI 动作元信息（label/温度/选区上限）——前端气泡按它渲染，不硬编码。"""
    try:
        from bot import selection_ai
        return {"ok": True, "actions": selection_ai.selection_ai_meta()}
    except Exception as e:
        return JSONResponse({"error": f"动作表读取失败：{e}"}, status_code=500)


@app.post("/api/chapter/selection-ai")
async def api_chapter_selection_ai(request: Request):
    """v5.1.0 划词 AI（SSE 流式）。

    入参：{action, selection, before?, after?, title?, summary?, instruction?,
           persona?, key?, n?}——选区与前后文由前端从编辑器现算后传来，
    后端再按 220 字窗口钳制。出参（SSE）：start → delta*(增量) → done{text}；
    失败：error 帧 + done{ok:false}。**不落稿**：替换由前端在校验原选区未变后执行。
    """
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "请求体必须是 JSON"}, status_code=400)
    payload = payload or {}
    from bot import selection_ai
    action = str(payload.get("action") or "")
    if action not in selection_ai.ACTIONS:
        return JSONResponse(
            {"error": f"未知动作：{action}（可用：{'/'.join(selection_ai.ACTIONS)}）"},
            status_code=400)
    selection = str(payload.get("selection") or "")
    if not selection.strip():
        return JSONResponse({"error": "选区为空，请先在正文里选中一段文字"}, status_code=400)
    key = str(payload.get("key") or "")
    n = payload.get("n")
    ctx = {
        "before": str(payload.get("before") or ""),
        "after": str(payload.get("after") or ""),
        "title": str(payload.get("title") or ""),
        "summary": str(payload.get("summary") or ""),
        "instruction": str(payload.get("instruction") or ""),
        "persona": str(payload.get("persona") or ""),
        "key": key,
        "chapter_no": n if isinstance(n, int) else None,
    }
    try:
        ctx["cfg"] = writer._book_cfg(key) if key else {}
    except FileNotFoundError:
        return JSONResponse({"error": "作品不存在或已被删除"}, status_code=404)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=409)

    import asyncio as _asyncio
    import queue as _queue

    async def gen():
        t0 = time.time()
        yield _sse("start", {"action": action, "ts": int(t0)})
        q: _queue.Queue = _queue.Queue()
        box: list = []

        def _work():
            try:
                text = selection_ai.run_stream(
                    action, selection, on_delta=lambda piece: q.put(("delta", piece)), **ctx)
                box.append((True, text))
                q.put(("done", None))
            except BaseException as e:   # LLMError/入参错误都进 error 帧，绝不 500 中断流
                box.append((False, str(e)))
                q.put(("error", None))

        threading.Thread(target=_work, daemon=True).start()
        # 逐帧转发：线程队列 → SSE（delta 实时、done 带全文与耗时）
        while True:
            kind, _val = await _asyncio.to_thread(q.get)
            if kind == "delta":
                yield _sse("delta", {"text": _val})
            elif kind == "done":
                ok, text = box[0] if box else (False, "划词结果为空")
                if ok:
                    yield _sse("done", {"ok": True, "text": text, "action": action,
                                        "elapsed": round(time.time() - t0, 2)})
                else:
                    yield _sse("error", {"error": text})
                    yield _sse("done", {"ok": False, "error": text,
                                        "elapsed": round(time.time() - t0, 2)})
                return
            else:  # error
                err = box[0][1] if box else "划词调用失败"
                yield _sse("error", {"error": err})
                yield _sse("done", {"ok": False, "error": err,
                                    "elapsed": round(time.time() - t0, 2)})
                return

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

def _preview_pass_line(plan):
    try:
        return int(((plan.get("config") or {}).get("defaults") or {}).get("validation", {}).get("pass_line", 90))
    except (ValueError, TypeError):
        return 90

@app.get("/api/preview")
def api_preview(key: str):
    """预览：返回已写章节拼接（去噪后的正文）+ 章节清单 + 逐章评分。点开作品即可看内容。

    v4.22.1：不再优先读「成书-*.md」——成书是构建产物，可能是旧版清洗逻辑生成的
    （含本章概要/修改说明/评分表），也可能在重写后过期。预览一律以章节文件为准，
    每章都过 writer._clean_chapter_text（正文纯净域）：章题 + 章首引子 + 正文。
    """
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    plan = proj.plan() or {}
    book_path = os.path.join(proj.path, f"成书-{plan.get('novelName', '')}.md")
    has_book = os.path.exists(book_path)
    parts, chapters_full = [], []
    for ch in plan.get("chapters", []):
        fp = _chapter_path(proj, ch)
        if not fp or not os.path.exists(fp):
            continue
        try:
            clean = writer._clean_chapter_text(open(fp, encoding="utf-8").read())
        except OSError:
            continue
        if not clean.strip():
            continue
        parts.append(clean)
        # 逐章原文（对话区「逐章直播打字机」一章一条气泡）：同样只给去噪正文
        chapters_full.append({"n": ch.get("chapterNumber"), "title": ch.get("title"),
                              "status": ch.get("status"), "text": clean})
    text = "\n\n---\n\n".join(parts)
    chapters = [{"n": c.get("chapterNumber"), "title": c.get("title"),
                 "status": c.get("status"), "words": c.get("wordCount"),
                 "continuation": bool(c.get("continuation"))}
                for c in plan.get("chapters", [])]
    # v0.5 M1：逐章评分（meta.chapter_scores）挂到每章 + 单独字段
    cs = (plan.get("meta") or {}).get("chapter_scores", {}) or {}
    pl = _preview_pass_line(plan)
    for c in chapters:
        rec = cs.get(str(c["n"])) or {}
        c["score"] = rec.get("score"); c["weak"] = rec.get("weak", []); c["ch_status"] = rec.get("status", "unscored")
        c["evidence"] = rec.get("evidence") or []
    per_chapter = [{"ch": int(k), "score": v.get("score"), "weak": v.get("weak", []),
                    "status": v.get("status", "unscored"), "verdict": v.get("verdict", ""),
                    "evidence": v.get("evidence") or []}
                   for k, v in sorted(cs.items(), key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 9999)]
    return {"key": key, "name": plan.get("novelName", key), "has_book": has_book,
            "total_words": plan.get("totalWords", 0), "text": text, "chapters": chapters,
            "chapters_full": chapters_full, "per_chapter": per_chapter, "pass_line": pl}

# ---------- 分层审稿（五角色 + 百分制）/ 版本 ----------
@app.post("/api/validate")
async def api_validate(payload: dict):
    key = payload.get("key")
    mode = str(payload.get("mode", "report"))
    max_rounds = int(payload.get("max_rounds", 2))
    proj = _get_project(key)
    if not proj:
        raise HTTPException(404, "项目不存在")
    st = proj.status()
    if st.get("state") not in ("idle", "completed", "failed"):
        raise HTTPException(409, "项目正在创作中，请完成后再审稿")
    def _job():
        writer.validate_project(proj, mode=mode, max_rounds=max_rounds)
    threading.Thread(target=_job, daemon=True).start()
    return {"status": "started", "key": key, "mode": mode}

@app.get("/api/review")
def api_review(key: str):
    """返回 13-修订记录.md（五角色审校产物）；无则空。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    fp = os.path.join(proj.path, "13-修订记录.md")
    return {"key": key, "text": open(fp, encoding="utf-8").read() if os.path.exists(fp) else ""}

@app.get("/api/quality")
def api_quality(key: str):
    """返回 14-质量报告.md（确定性引擎 + 五角色 + 百分制达标判定）；无则空。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    fp = os.path.join(proj.path, "14-质量报告.md")
    return {"key": key, "text": open(fp, encoding="utf-8").read() if os.path.exists(fp) else ""}

@app.get("/api/version")
async def api_version():
    # v4.32.0：desktop 标志——前端据此决定导出走原生保存对话框还是浏览器下载
    return {"version": version.current(), "desktop": desktop_bridge.is_desktop()}
