# -*- coding: utf-8 -*-
# app_sections/09_chapters_export.py —— 由 app.py（v5.9.4 拆分，修复审查报告 D-13）切出。
# 本文件不是独立模块：由 app.py 的装配器按序 exec 到 app 模块的全局命名空间，
# 因此分片之间互相引用符号无需 import，tests 的 monkeypatch.setattr(app, ...) 仍然生效。
# 职责：v4.24.12 极速续写、/api/continue、/api/branch、书级技能、任务列表、整本下载、导出内核（_export_build）、保存/agents/全局模型。

# ---------- v4.24.12：未完成章节直接用极速模式续写 ----------

#: key 前缀 → 非小说引擎模块名。api_continue / api_express_write 共用这一份，
#: 免得加文体时漏改一处（漏改的后果是该文体的入口静默走到小说分支，行为完全不对）。
_NONNOVEL_MODS = {
    "s_": "script_writer", "p_": "poetry_writer", "e_": "prose_writer",
    "t_": "thesis_writer", "c_": "children_writer",
    "n_": "news_writer", "k_": "copy_writer", "o_": "other_writer",
}


_MODULES_BY_NAME = {
    "script_writer": script_writer, "poetry_writer": poetry_writer,
    "prose_writer": prose_writer, "thesis_writer": thesis_writer,
    "children_writer": children_writer, "news_writer": news_writer,
    "copy_writer": copy_writer, "other_writer": other_writer,
}
_MEDIUM_TO_MODULE = {"script": "script_writer", "poetry": "poetry_writer",
                     "prose": "prose_writer", "thesis": "thesis_writer",
                     "children": "children_writer", "news": "news_writer",
                     "copy": "copy_writer", "other": "other_writer"}


def _nonnovel_module(key):
    """取非小说引擎模块；小说 / 不存在的 key 返回 None。

    v4.32.3：先按 key 前缀（新建作品的命名约定），前缀不认时再按磁盘计划文件
    判定文体。小说转短剧生成的 key「<小说key>-短剧」没有 s_ 前缀，只认前缀会把
    它当小说，导致「继续」报「没有未完成的任务」、暂停/极速开关写错计划文件。
    """
    name = _NONNOVEL_MODS.get(str(key)[:2])
    if not name:
        med = writer.medium_of_key(key)
        if med and med != "novel":
            name = _MEDIUM_TO_MODULE.get(med)
    return _MODULES_BY_NAME.get(name) if name else None


@app.post("/api/express-write")
def api_express_write(payload: dict):
    """v4.24.12：未完成章节直接用极速模式续写。

    需求原文：「在极速模式和普通模式下还未完成的章节也可以直接采用极速模式进行创作」。

    **与「极速开关」的关系（v4.24.13 明确）**：两者共用同一个 `config.express`，
    不是两套并行逻辑。区别只有动作范围：
    - 极速开关（/api/express-toggle）：只改速度，不开写；
    - 极速续写（本接口）：改速度 **并** 立刻开写。
    因此「极速续写」会把这本书切成极速模式，写完后保持极速，直到用户点
    「切回标准」或关掉开关。前端菜单文案已按这个语义写明，不再暗示「只对这一批生效」。

    mode="express"（默认）：切极速 + 立即开写剩余章节（一口气写完）。
    mode="standard"：只切回标准，**不启动写作**。

    开关落在 plan.config.express（与 bot/express.on 同一口径），由
    express.set_plan_flag 单点写入；小说另有 config.mode（创作模式卡片）同步。
    """
    key = str(payload.get("key") or "").strip()
    mode = str(payload.get("mode") or "express").strip().lower()
    if not key:
        return JSONResponse({"error": "缺少作品 key"}, status_code=400)
    if mode not in ("express", "standard"):
        return JSONResponse({"error": "mode 只支持 express / standard"}, status_code=400)

    # ---- 非小说文体：走各自引擎的断点恢复，开关写进 plan.config（引擎自己读它）----
    mod = _nonnovel_module(key)
    if mod is not None:
        try:
            proj = mod.get_project(key)
        except Exception:
            proj = None
        if not proj:
            return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
        try:
            plan = proj.plan() or {}
        except Exception:
            plan = {}
        if not plan:
            return JSONResponse({"error": "该作品的计划文件缺失，请先从作品库恢复"}, status_code=404)
        # v4.24.13：运行中拒绝切速度（与 /api/express-toggle 同一口径）。
        # 引擎在启动时就算好了要跑哪些阶段，中途改开关只会让界面与实际分叉。
        if writer.pipeline_running(key):
            return {"ok": False, "express": express.plan_flag(plan), "running": True,
                    "msg": "正在创作中，先暂停再切换速度。"}
        # v4.24.13：先判「有没有活」，再改开关——已定稿的书不该被切成极速。
        if mode == "express" and str(plan.get("status") or "") == "completed":
            return {"ok": False, "express": express.plan_flag(plan), "running": False,
                    "msg": "该作品已定稿，没有待写的阶段。"}
        express.set_plan_flag(plan, mode == "express", sync_mode=False)
        # 只有「极速续写」才清暂停位（要立刻开写）；「切回标准」只改速度，
        # 不替用户解除暂停——否则界面显示在跑、实际没有线程，比不改更糟。
        if mode == "express":
            plan.setdefault("meta", {})["paused"] = False
            if plan.get("status") == "paused":
                plan["status"] = "in_progress"
        try:
            proj.save_plan(plan)
        except Exception as e:
            return JSONResponse({"error": f"写入极速开关失败：{e}"}, status_code=500)
        if mode == "standard":
            return {"ok": True, "mode": "standard", "express": False, "running": False,
                    "paused": bool((plan.get("meta") or {}).get("paused")),
                    "msg": "已切回标准模式：后续写作恢复逐章审校与打磨。"}
        # v4.33.6：改编剧走集级续跑，不能套常规剧本的「按场批量写」
        # （那条路会被守卫拒绝，用户点了两次只看到两行「已拒绝」）。
        if mod is script_writer:
            adapt = _resume_novel_to_drama(key)
            if adapt is not None:
                return adapt
        fn = getattr(mod, "resume_project", None)
        if not callable(fn):
            return JSONResponse({"error": "该文体暂不支持断点恢复"}, status_code=501)
        # v4.24.13：7 个引擎的 resume_project 是**同步**的（docstring 写明「调用方放后台线程」）。
        # 原实现在请求线程里直接调，一本书写完前 HTTP 都不返回 → 按钮像卡死、
        # 期间 running 还是 false（没走 mark_pipeline），用户再点一次就是两条流水线
        # 同时改同一批文件。这里与 /api/continue 对齐：后台线程 + 运行标记。
        import threading as _th

        def _bg():
            try:
                fn(key)
            except Exception as e:
                print(f"[bg] {mod.__name__} 极速续写失败: {e}", flush=True)
            finally:
                writer.mark_pipeline(key, False)

        if not writer.claim_pipeline(key):
            return _job_payload(key, {"ok": True, "mode": "express", "express": True,
                    "running": True, "paused": False, "state": "in_progress",
                    "msg": "创作线程继续运行，进度见工作台运行日志。"}, started=False)
        # v4.33.1：起线程前登记，点「极速续写」也立刻有「谁在工作」反馈
        _job_start(key, kind="express", detail="⚡ 极速续写启动，正在准备剩余的场次…")
        try:
            _th.Thread(target=_bg, daemon=True).start()
        except Exception as e:
            writer.mark_pipeline(key, False)
            livejob.finish(key, ok=False, detail=f"极速续写启动失败：{e}", error=str(e)[:300])
            return JSONResponse({"error": f"极速续写启动失败：{e}"}, status_code=500)
        return _job_payload(key, {"ok": True, "mode": "express", "express": True, "running": True,
                "paused": False,
                "msg": "⚡ 已切到极速模式，正在一口气写完剩余阶段（不评分、不重写）。"}, started=True)

    # ---- 小说 ----
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    try:
        plan = proj.plan()
    except Exception:
        plan = None
    if not plan:
        return JSONResponse({"error": "该作品还没有写作计划，先点「继续」生成一次"}, status_code=404)
    st = proj.status()
    _name = proj.name or key
    if st.get("running"):
        # v4.24.15：速度已经可以运行中切换（开关入口），这里拒绝的只是「再起一条写作线程」。
        return {"ok": False, "running": True, "paused": st.get("paused"), "state": st.get("state"),
                "msg": f"《{_name}》正在创作中——切速度用「⚡ 极速」开关（下一章起生效），不会再起一条写作线程。"}
    _chs = plan.get("chapters") or []
    # v4.32.2：按磁盘正文判定，避免把「正文齐备但被看护打回状态」的章
    # 当成待写章，启动极速续写后覆盖已有好稿、重复计费。
    _done = writer.done_chapters(plan, proj.path)
    _left = len(_chs) - _done
    if mode == "standard":
        express.set_plan_flag(plan, False)
        proj.save_plan(plan)
        return {"ok": True, "mode": "standard", "express": False, "running": False,
                "paused": bool((plan.get("meta") or {}).get("paused")),
                "state": plan.get("status"),
                "msg": "已切回标准模式：后续写作恢复逐章审校与打磨。"}
    # v4.24.13：先判「有没有活」，再改开关。原顺序会把一本已写完的书切成极速模式，
    # 然后回一句「没有待写的章节了」——操作失败了，状态却变了。
    if _left <= 0:
        _job_done(key, f"《{_name}》没有待写的章节了")
        return _job_payload(key, {"ok": False, "running": False, "paused": False,
                "state": plan.get("status"),
                "express": express.plan_flag(plan),
                "msg": f"《{_name}》没有待写的章节了。" if _chs else f"《{_name}》还没有章节规划。"},
                started=False)
    _prev_cfg = dict(plan.get("config") or {})   # 启动失败要原样退回去，别顺带改了速度
    express.set_plan_flag(plan, True)
    # 极速续写：清暂停位并开写。completed 的书也允许续写（规划在、章节没写完是常态），
    # 状态先改回进行中，否则 writer.resume_book 会以「该作品已完成」为由拒绝启动。
    plan.setdefault("meta", {})["paused"] = False
    if plan.get("status") in ("paused", "completed"):
        plan["status"] = "in_progress"
    proj.save_plan(plan)
    # v4.33.1：起线程前登记 + 写日志，点下去立刻显示「极速续写正在跑」
    _job_start(key, kind="express", detail=f"⚡ 极速续写：一口气写完剩余 {_left} 章…",
               total=len(_chs), done=_done)
    ok = writer.resume_book(key, batch_size="all")
    if not ok:
        # 启动失败（并发抢跑 / 线程已存在）：把速度开关退回原样。
        # 否则用户看到「无法启动」，书却已经被切成极速，下一次「继续」会被静默降级。
        livejob.finish(key, ok=False, detail="无法启动极速续写（该作品已在创作中）")
        try:
            _p2 = proj.plan() or {}
            _p2["config"] = _prev_cfg
            _p2["express"] = express.plan_flag(_p2)
            proj.save_plan(_p2)
        except Exception:
            pass
        return _job_payload(key, {"ok": False, "running": True, "paused": False, "state": st.get("state"),
                "express": express.plan_flag({"config": _prev_cfg}),
                "msg": "无法启动极速续写（该作品已在创作中）。"}, started=False)
    return _job_payload(key, {"ok": True, "mode": "express", "express": True, "running": True,
            "paused": False, "state": "in_progress",
            "msg": f"⚡ 已切到极速模式，正在一口气写完剩余 {_left} 章（不评分、不重写）。"},
            started=True)


@app.post("/api/continue")
def api_continue(payload: dict):
    key = payload.get("key")
    try:
        extra = max(0, int(payload.get("extra") or 0))
    except (ValueError, TypeError):
        extra = 0
    # v4.33.6：人已经手动点了「继续」，把总编辑的自动恢复断路器清零——
    # 否则 24h 内 3 次额度一旦用光，之后任何停滞都不会再自愈。
    if key:
        try:
            from bot import supervisor as _sv
            _sv.reset_resume_budget_by_key(key)
        except Exception:
            pass
    # ---- 非小说文体：走各自引擎的断点恢复（服务重启/线程中断后的唯一续跑通道）----
    # v4.24.12：前缀映射抽成 _nonnovel_module()，与 /api/express-write 共用一份。
    # 此前这里内联了一份，加文体时漏改一处 → 该文体的「继续」静默走小说分支。
    mod = _nonnovel_module(key)
    if mod is not None:
        import threading as _th
        # v4.32.3：小说改编出来的短剧有 adaptedFrom，必须走改编专用断点恢复
        # （续跑缺的集 / 补分镜），不能套常规剧本流水线把 12 集重写一遍。
        if mod is script_writer:
            adapt = _resume_novel_to_drama(key)
            if adapt is not None:
                return adapt
        fn = getattr(mod, "resume_project", None)
        if not callable(fn):
            return JSONResponse({"error": "该文体暂不支持断点恢复"}, status_code=501)
        # v4.24.16 修复：无防重入——对比 chat 意图路径与 /api/express-write 都有
        # pipeline_running 守卫，唯独这里没有；双击「继续」会起两条恢复流水线
        # 并发写同一本书的场次/阶段文件。
        if writer.pipeline_running(key):
            _nonnovel_set_paused(key, False)
            _job_start(key, kind="resume", detail="创作线程继续运行，进度见运行日志…")
            return _job_payload(key, {"ok": True, "msg": "创作线程继续运行，进度见工作台运行日志。",
                    "running": True, "paused": False, "state": "in_progress"}, started=False)
        if not writer.claim_pipeline(key):
            _job_start(key, kind="resume", detail="创作线程正在运行，进度见运行日志…")
            return _job_payload(key, {"ok": True, "msg": "该书正在创作中，进度见工作台运行日志。",
                    "running": True, "paused": False, "state": "in_progress"}, started=False)
        _nonnovel_set_paused(key, False)   # v4.20.0：继续前清掉暂停位（统一「继续=接着跑」语义）
        # v4.33.1：起线程前先登记 + 写日志——接口返回的同一秒，界面就能说「谁在工作」
        _job_start(key, kind="resume", detail="正在恢复创作，准备本批次内容…")
        def _bg():
            try:
                fn(key)
            except Exception as e:
                livejob.finish(key, ok=False, detail=f"恢复失败：{type(e).__name__}",
                               error=str(e)[:300])
                _job_log(key, f"💥 恢复失败：{type(e).__name__}: {e}")
                print(f"[bg] {mod.__name__} 断点恢复失败: {e}", flush=True)
            finally:
                writer.mark_pipeline(key, False)
        _th.Thread(target=_bg, daemon=True).start()
        return _job_payload(key, {"ok": True, "msg": "已从中断处恢复创作，工作台轮询可见进度。",
                "running": True, "paused": False, "state": "in_progress"}, started=True)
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
    st = proj.status()
    if st.get("running"):
        cancelled = writer.cancel_pause(key) if st.get("paused") else False
        waiting = bool(st.get("paused") and not cancelled)
        _job_start(key, kind="resume", detail=("已撤销暂停，当前创作继续" if cancelled
                                              else "当前章节正在收尾，完成后可继续采用" if waiting
                                              else "小说引擎正在写作，进度见运行日志…"),
                   total=int(st.get("total") or 0), done=int(st.get("done") or 0))
        return _job_payload(key, {"ok": True,
                                  "msg": ("已撤销暂停，当前创作继续。" if cancelled else
                                          "当前章节正在收尾，完成后请再点「继续」采用。" if waiting else
                                          f"《{proj.name}》正在创作中，请稍候。"),
                                  "running": True, "paused": waiting,
                                  "state": "paused" if waiting else "in_progress"},
                            started=False)
    awaiting = writer.await_collab_no(st.get("pausedReason")) if st.get("paused") else 0
    if awaiting:
        if extra > 0:
            writer.append_chapters(proj, extra)
        _batch = (proj.plan().get("config") or {}).get("batch_size")
        _job_start(key, kind="resume", detail=f"第 {awaiting} 章已确认，继续第 {awaiting + 1} 章…")
        started = writer.resume_book(key, batch_size=_batch)
        return _job_payload(key, {"ok": True,
                "msg": (f"第 {awaiting} 章已按你确认采用，继续第 {awaiting + 1} 章…" if started
                        else "暂时无法继续，请检查作品状态后再试。"),
                "running": bool(started), "paused": not started,
                "state": "in_progress" if started else "paused"}, started=started)
    if extra > 0:
        # 续写：追加 extra 章（对已完成/未完成都适用），复用作品的默认供应商/模型
        writer.append_chapters(proj, extra)
        _job_start(key, kind="append", detail=f"正在续写 {extra} 章…",
                   total=int(st.get("total") or 0) + extra, done=int(st.get("done") or 0))
        started = writer.start_writing(proj, batch_size=extra)
        if not started:
            now = proj.status()
            if not now.get("running"):
                _job_fail(key, "暂时无法启动续写，请检查作品状态后再试")
            return _job_payload(key, {"ok": False,
                    "msg": ("创作线程已在运行，无需重复启动。" if now.get("running")
                            else "暂时无法启动续写，请检查作品状态后再试。"),
                    "running": bool(now.get("running")), "paused": bool(now.get("paused")),
                    "state": now.get("state") or st.get("state")}, started=False)
        return _job_payload(key, {"ok": True,
                "msg": f"《{proj.name}》续写 {extra} 章中…（已完成 {st.get('done')}/{st.get('total')} 章）",
                "running": True, "paused": False, "state": "in_progress"}, started=True)
    if st.get("state") == "completed":
        _job_done(key, f"《{proj.name}》已完成，没有待写的章节")
        return _job_payload(key, {"ok": True,
                "msg": f"《{proj.name}》已完成。想加章请在作品上点「▶ 续写」。"}, started=False)
    # v4.20.0：按开书时设置的「一次写几张」（plan.config.batch_size）写，写完一批自动暂停；
    # 设了「全部写完」才一口气写到底。此前这里漏传批量 → 点一次继续就全书写完。
    _batch = (proj.plan().get("config") or {}).get("batch_size")
    _job_start(key, kind="resume", detail=f"正在继续写作《{proj.name}》…",
               total=int(st.get("total") or 0), done=int(st.get("done") or 0))
    started = writer.start_writing(proj, batch_size=_batch)
    if not started:
        now = proj.status()
        if not now.get("running"):
            _job_fail(key, "暂时无法继续写作，请检查作品状态后再试")
        return _job_payload(key, {"ok": False,
                "msg": ("创作线程已在运行，无需重复启动。" if now.get("running")
                        else "暂时无法继续写作，请检查作品状态后再试。"),
                "running": bool(now.get("running")), "paused": bool(now.get("paused")),
                "state": now.get("state") or st.get("state")}, started=False)
    return _job_payload(key, {"ok": True,
            "msg": f"继续写作《{proj.name}》…（本批 {_batch or '全部'} 章，写完自动暂停）",
            "running": True, "paused": False, "state": "in_progress"}, started=True)

@app.post("/api/branch")
def api_branch(payload: dict):
    """v2.9.0：从第 N 章分支出一本新书（复制 1..N 章与全部设定，从 N+1 章按新思路续写）。
    payload: {key, chapter}。原书完全不受影响；新书 key 加「-分支N」后缀。"""
    import shutil as _shutil
    from datetime import datetime as _dt
    key = str(payload.get("key") or "")
    try:
        ch = int(payload.get("chapter") or 0)
    except (TypeError, ValueError):
        ch = 0
    if not key or ch <= 0:
        return JSONResponse({"error": "缺少 key 或章节号"}, status_code=400)
    src = _get_project(key)
    if not src:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    # v4.24.16 修复：创作中的书直接 copytree 会产生撕裂副本（计划说完成、章节文件是半截）。
    # 与 /api/express-write 对运行中的口径一致：要求先暂停。
    if writer.pipeline_running(key):
        return JSONResponse({"error": "该书正在创作中，请先暂停再分支"}, status_code=409)
    plan = src.plan()
    if not plan:
        return JSONResponse({"error": "仅支持小说作品的分支"}, status_code=400)
    name = plan.get("novelName") or key
    safe_name = re.sub(r'[\\/:*?"<>|\s]+', "", f"{name}·分支{ch}")[:40] or f"分支{ch}"
    # 目录名带时间戳避免冲突；同秒重名递增后缀
    stamp = _dt.now().strftime("%Y%m%d-%H%M%S")
    n = 0
    while True:
        cand = f"{stamp}-{safe_name}{f'-{n}' if n else ''}"
        new_pdir = os.path.join(writer.PROJECTS_DIR, cand)
        if not os.path.exists(new_pdir):
            break
        n += 1
    try:
        _shutil.copytree(src.path, new_pdir)
    except Exception as e:
        return JSONResponse({"error": f"复制作品失败：{e}"}, status_code=500)

    # 新计划：截断到第 ch 章，之后全部回 pending，状态 in_progress 等待新思路
    plan_path = os.path.join(new_pdir, "02-写作计划.json")
    try:
        new_plan = json.load(open(plan_path, encoding="utf-8"))
        new_plan["novelName"] = f"{name}·分支{ch}"
        new_plan["meta"] = {k: v for k, v in (new_plan.get("meta") or {}).items()
                            if k in ("favorite", "tags", "agent_skills")}
        for c in new_plan.get("chapters") or []:
            if isinstance(c, dict) and isinstance(c.get("chapterNumber"), int) and c["chapterNumber"] > ch:
                c["status"] = "pending"
                c["wordCount"] = None
                c["wordCountPass"] = None
                c["retryCount"] = 0
                c.pop("tokens", None)
                c.pop("completedAt", None)
        new_plan["status"] = "in_progress"
        new_plan["branchedFrom"] = {"key": key, "chapter": ch,
                                    "at": _dt.now().isoformat(timespec="seconds")}
        atomic_write_json(plan_path, new_plan)
    except Exception as e:
        return JSONResponse({"error": f"重置分支计划失败：{e}"}, status_code=500)

    # 分支是对话的新起点：清掉原书聊天留档与候选书名等会话性文件
    for junk in ("chat_log.jsonl", "05-标题候选.json", "22-规划体检.json"):
        p = os.path.join(new_pdir, junk)
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass
    for extra in os.listdir(new_pdir):
        if extra.startswith("chat-") and extra.endswith(".json"):
            try:
                os.remove(os.path.join(new_pdir, extra))
            except OSError:
                pass

    # 状态库裁剪到第 ch 章（时间线/最近章回退），best-effort
    try:
        stp = os.path.join(new_pdir, "18-状态库.json")
        if os.path.exists(stp):
            st = json.load(open(stp, encoding="utf-8")) or {}
            st["timeline"] = [t for t in (st.get("timeline") or [])
                              if isinstance(t, dict) and (t.get("chapter") or 0) <= ch]
            m = st.get("metrics") or {}
            m["last_chapter"] = ch
            st["metrics"] = m
            atomic_write_json(stp, st)
    except Exception:
        pass

    # 成书文件按 1..N 章重建（原成书含后续章节）
    new_proj = writer.Project(new_pdir, new_plan.get("novelName", safe_name))
    try:
        writer.rebuild_book(new_proj)
    except Exception:
        pass
    new_proj.log(f"🌿 已从《{name}》第{ch}章分支创建本书；第{ch + 1}章起按新思路创作。")
    PROJECT_INDEX[os.path.basename(new_pdir)] = new_proj
    return {"ok": True, "key": os.path.basename(new_pdir),
            "name": new_plan.get("novelName"), "from": key, "chapter": ch}


@app.get("/api/book-skills")
def api_book_skills(key: str):
    """v3.0.0：某本书的按岗位技能绑定 + 全局绑定（前端合并展示来源徽标）。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    from bot import agents as _ag
    return {"ok": True, "key": key,
            "book": _ag.book_skill_bindings(proj.path),
            "global": _ag.get_skill_bindings()}


@app.post("/api/book-skills")
def api_book_skills_set(payload: dict):
    """v3.0.0：设置某本书某岗位的技能绑定（仅本书生效；空列表=清空回落全局）。"""
    key = str(payload.get("key") or "")
    agent = str(payload.get("agent") or "")
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    if agent not in agents.AGENTS and agent not in (agents.get_skill_bindings() or {}):
        return JSONResponse({"error": f"未知岗位：{agent}"}, status_code=400)
    try:
        binds = agents.set_book_skills(proj.path, agent, payload.get("skills") or [])
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"ok": True, "key": key, "agent": agent, "book": binds}


@app.post("/api/chapter-names/backfill")
def api_chapter_names_backfill(payload: dict):
    """v3.1.0：老书一次性章名回填——把仍是「第N章」的已完成章用章节摘要批量起名（后台线程）。"""
    key = str(payload.get("key") or "")
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    import threading as _th

    def _run():
        # v4.1.0：一轮跑完所有默认标题章（每轮 1 次 LLM 批量调用，直到无默认章）
        try:
            total = 0
            while True:
                n = writer._backfill_chapter_names(proj, limit=60)
                total += n
                if n == 0:
                    break
            if total:
                print(f"[bg] 章名回填完成：共 {total} 章定名", flush=True)
        except Exception as e:
            print(f"[bg] 章名回填失败: {e}", flush=True)
    _th.Thread(target=_run, daemon=True).start()
    return {"ok": True, "msg": "章名回填已后台启动，每次最多处理 60 章；再点可继续。"}


@app.get("/api/jobs")
def api_jobs(key: str = "", kind: str = "", limit: int = 50):
    """后台任务表（排队/运行/完成/失败），支持按作品/类型过滤。"""
    return {"items": jobs.list_jobs(limit=limit, key=key, kind=kind)}


@app.get("/api/live/{key}")
def api_live(key: str):
    """SSE：把写作/审稿/门禁的进程日志与状态变化实时推给前端（替代高频轮询）。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)

    def _active():
        for table in (_RELEASE_RUNNING, _ONESHOT_RUNNING, _PARALLEL_RUNNING, _REWRITING):
            v = table.get(key)
            if isinstance(v, dict) and v.get("running"):
                return True
        return False

    def _gen():
        import time as _t
        # 连接建立时先补发最近日志（进程重启后内存事件为空，文件里仍有历史）
        try:
            hist = open(os.path.join(proj.path, "运行日志.txt"), encoding="utf-8").read().splitlines()[-50:]
        except Exception:
            hist = []
        for line in hist:
            yield "event: log\ndata: " + json.dumps({"line": line}, ensure_ascii=False) + "\n\n"
        seen = len(list(proj.events))
        last = None
        deadline = _t.time() + 1800   # 单连接最长 30 分钟，前端会自动重连
        while _t.time() < deadline:
            evs = list(proj.events)
            for e in evs[seen:]:
                yield "event: log\ndata: " + json.dumps({"line": e}, ensure_ascii=False) + "\n\n"
            seen = len(evs)
            st = proj.status()
            snap = {"state": st.get("state"), "done": st.get("done"), "total": st.get("total"),
                    "words": st.get("words"), "running": st.get("running")}
            if snap != last:
                last = snap
                yield "event: status\ndata: " + json.dumps(snap, ensure_ascii=False) + "\n\n"
            if snap["state"] in ("completed", "failed", "awaiting_title") and not snap["running"] and not _active():
                yield "event: done\ndata: " + json.dumps(snap, ensure_ascii=False) + "\n\n"
                break
            yield ": ping\n\n"
            _t.sleep(1)

    return StreamingResponse(_gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

def _build_download(key: str):
    """拼装整本 Markdown，返回 (bytes, 书名)。桌面保存与浏览器下载共用。

    v4.22.1：一律以章节文件为准（章题 + 引子 + 正文），绝不回落 01-大纲.md；
    v4.32.2：原 /api/download 的主体抽到这里，避免两条导出链路产出不一致。"""
    proj = _get_project(key)
    if not proj:
        raise _ExportError("项目不存在或未加载，请刷新作品库", 404)
    plan = proj.plan() or {}
    if not (plan.get("chapters") or []) and not export_mod.is_script(proj):
        raise _ExportError("还没有可下载的正文")
    name = plan.get("novelName") or plan.get("scriptName") or proj.name
    text = export_mod.markdown(proj)
    if not (text or "").strip():
        raise _ExportError("还没有可下载的正文")
    meta = (plan.get("meta") or {})
    if "gate_rounds" in meta or meta.get("released") is not None:
        pl = int(((plan.get("config") or {}).get("defaults") or {}).get("validation", {}).get("pass_line", 90))
        fq = meta.get("final_quality")
        if meta.get("released"):
            text = f"> ✅ **已放行**（质量 {fq}/{pl}，达到放行线，可出书）\n\n" + text
        else:
            text = f"> ⚠️ **beta·未放行**（质量 {fq}/{pl}，未达放行线，仅供内部阅读）\n\n" + text
    return text.encode("utf-8"), name


@app.get("/api/download")
def api_download(key: str):
    """浏览器端下载整本（Markdown）；桌面端统一走 /api/save。"""
    from urllib.parse import quote
    try:
        data, name = _build_download(key)
    except _ExportError as e:
        return JSONResponse(e.body(), status_code=e.status)
    disp = f"attachment; filename=\"novel.md\"; filename*=UTF-8''{quote(name + '.md')}"
    return Response(data, media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": disp})

class _ExportError(Exception):
    """导出失败。v4.35.0：带结构化 code/extra，前端据此弹「强制导出 / 重写低分章」
    ——此前只回一句 error 文案，用户看到「成书未过放行门禁」却没有任何出口，
    被闸门永久卡在导出页（《复仇太妃》实拍）。"""

    def __init__(self, msg, status=400, code="", extra=None):
        super().__init__(msg)
        self.msg = msg
        self.status = status
        self.code = code
        self.extra = extra or {}

    def body(self) -> dict:
        d = {"error": self.msg}
        if self.code:
            d["code"] = self.code
        d.update(self.extra)
        return d


def _delivery_checklist(plan: dict, chapters: list[dict], rep: dict, *, kind: str,
                        forced: bool = False, ranged: bool = False) -> list[dict]:
    """可执行的交付状态清单：每一项都有真实值，不是“已完成”三个字。

    v5 走查里 22-交付就绪报告只列 N01/N07 告警，不回答“这本书到底能不能交”。
    这里把商务交付必须核对的 8 项固化成机器可读清单，导出报告与 API 共用。
    """
    cfg = (plan.get("config") or {}) if isinstance(plan, dict) else {}
    meta = (plan.get("meta") or {}) if isinstance(plan, dict) else {}
    min_w = int(plan.get("minWordsPerChapter") or 0) or int(cfg.get("minWordsPerChapter") or 0) or 0
    # 终审有自己的全书线（默认 75），与逐章 validation.pass_line（80）不是一个尺；
    # 交付清单以终审实际使用的那条线为准，避免“61.5/80”与“61.5/75”两套结论。
    pass_line = int(((meta.get("final_review") or {}).get("book") or {}).get("pass_line")
                    or (cfg.get("validation") or {}).get("pass_line") or 80)
    fq = meta.get("final_quality")
    try:
        fq = float(fq) if fq is not None else None
    except (TypeError, ValueError):
        fq = None
    rows = []
    rows.append({"item": "章节完整", "ok": len(chapters) >= int(plan.get("totalChapters") or plan.get("chapterCount") or cfg.get("defaults", {}).get("chapters") or len(chapters)),
                 "value": f"{len(chapters)} 章", "detail": "计划章节全部落盘" if len(chapters) else "没有可导出章节"})
    if min_w:
        short = []
        for c in chapters:
            wc = purity._cn_len(c.get("text") or "")
            if wc < int(min_w * 0.7):
                short.append(f"第{c.get('n')}章 {wc}")
        rows.append({"item": "逐章字数", "ok": not short, "value": f"下限 {int(min_w*0.7)} 字",
                     "detail": "全部达标" if not short else "、".join(short[:8])})
    else:
        rows.append({"item": "逐章字数", "ok": True, "value": "未设下限", "detail": "作品未设单章下限"})
    rows.append({"item": "终审评分", "ok": (fq is not None and fq >= pass_line),
                 "value": f"{fq if fq is not None else '未评'} / {pass_line}",
                 "detail": "达到放行线" if (fq is not None and fq >= pass_line) else "低于放行线，只能作为初稿"})
    counts = (rep or {}).get("counts") or {}
    rows.append({"item": "交付禁止项", "ok": int(counts.get("block") or 0) == 0,
                 "value": f"{counts.get('block', 0)} 项阻断 / {counts.get('warn', 0)} 项告警",
                 "detail": "无硬阻断" if not counts.get("block") else "存在阻断，投稿会被拒"})
    # 标题/文件一致性（计划 filePath 是否等于规范名）
    try:
        from bot import chapter_identity as _ci
        bad = []
        for ch in (plan.get("chapters") or []):
            if not isinstance(ch, dict):
                continue
            fp = str(ch.get("filePath") or "")
            want = _ci.canonical_name(int(ch.get("chapterNumber") or 0), str(ch.get("title") or ""))
            if fp and os.path.basename(fp) != want:
                bad.append(f"第{ch.get('chapterNumber')}章")
        rows.append({"item": "标题/文件一致", "ok": not bad, "value": f"{len(bad)} 章漂移",
                     "detail": "计划=文件名=正文题头" if not bad else "、".join(bad[:8])})
    except Exception:
        rows.append({"item": "标题/文件一致", "ok": False, "value": "未校验", "detail": "identity 模块异常"})
    # 生产标记泄漏
    leak = 0
    for c in chapters:
        t = c.get("text") or ""
        if any(k in t for k in ("本章概要", "章节备注", "创作说明", "写作说明")):
            leak += 1
    rows.append({"item": "生产标记泄漏", "ok": leak == 0, "value": f"{leak} 章", "detail": "正文纯净" if not leak else "含生产小节，需清理"})
    # 平台规格（有配置才算）
    platform = str(cfg.get("platform") or plan.get("platform") or "")
    rows.append({"item": "平台规格", "ok": True, "value": platform or "通用",
                 "detail": "已绑定平台" if platform else "未绑定平台，按通用稿导出"})
    rows.append({"item": "导出模式", "ok": not forced,
                 "value": "强制内部稿" if forced else ("分章" if ranged else "整书"),
                 "detail": "force=1 仅供内部审阅，不能对外投稿" if forced else "按当前闸门口径导出"})
    return rows


def _checklist_markdown(rows: list[dict], verdict: str) -> str:
    out = ["", "## 交付状态清单（机器可读）", "",
           f"**结论：{verdict}**", "",
           "| 项 | 状态 | 实测 | 说明 |", "|---|---|---|---|"]
    for r in rows:
        out.append(f"| {r['item']} | {'通过' if r.get('ok') else '未通过'} | {r.get('value','')} | {r.get('detail','')} |")
    return "\n".join(out) + "\n"


def _export_busy_reason(key: str) -> str:
    """整书导出前必须没有写/审作业在跑。

    v5 走查实证：终审正在重写第 3 章（中间态 880 字）时点导出，闸门读到的是
    “1,218→880 的短章”，同一章随后回到 1,942 字——导出读到了撕裂的中间态。
    这里直接拒绝并给用户明确状态，不再赌“读的时候刚好写完”。
    """
    try:
        from bot import livejob as _lj
        row = _lj.get(key) or {}
        if row and not row.get("finished"):
            kind = str(row.get("kind") or "")
            if kind in ("planning", "resume", "review", "rewrite", "release", "export"):
                label = {"planning": "规划中", "resume": "创作中", "review": "终审中",
                         "rewrite": "改写中", "release": "放行重写中", "export": "导出中"}.get(kind, kind)
                return f"《{os.path.basename(str(key))}》正在{label}，请等本轮结束后再导出"
    except Exception:
        pass
    try:
        if writer.pipeline_running(key):
            return "该书正在写作/终审，章节处于中间态，暂不能导出"
    except Exception:
        pass
    return ""


def _export_build(key: str, fmt: str = "docx", frm: int = 0, to: int = 0, force: int = 0,
                  strict_high: int = 0, mode: str = ""):
    """构建导出产物（v4.32.0 从 GET /api/export 抽出，桌面保存对话框复用）。

    v4.41.4 交付口径：
    · 整书导出只拦「硬伤」（N03 半句截断/没写完），修完即可导原稿；
    · 评分低于达标线不再阻断，只把结果放进 notice 让界面提醒；
    · strict_high=1（作者勾选「强制高分」）才要求重写至 ≥ 达标线；
    · force=1 任何时候都能导出（不给理由，也不被硬伤拦住）。
    返回 (data, media, ext, title, notice:list[str])；错误抛 _ExportError。"""
    proj = _get_project(key)
    if not proj:
        raise _ExportError("项目不存在或未加载，请刷新作品库", 404)
    _busy = _export_busy_reason(key)
    if _busy:
        raise _ExportError(_busy, 409, "busy", {"state": "busy"})
    fmt = (fmt or "docx").lower()
    # v4.31.0：文体三分类——此前非小说一律按剧本取场次，散文/诗词/论文等
    # 单文档文体导出必 400（用户点导出即见裸 JSON 错误页）。
    is_script = os.path.exists(os.path.join(proj.path, script_writer.F_PLAN))
    # 注意排除小说自己的 02-写作计划.json，否则小说会被误判成单文档文体
    _plan_files = [f for f in glob.glob(os.path.join(proj.path, "*计划.json"))
                   if os.path.basename(f) != "02-写作计划.json"]
    _finals = sorted(glob.glob(os.path.join(proj.path, "04-*定稿.md")))
    _drafts = sorted(glob.glob(os.path.join(proj.path, "02-*稿.md")))
    is_mini = (not is_script) and bool(_plan_files)
    novel = not is_script and not is_mini
    plan = proj.plan() or {}
    sproj = None
    _clean = {}
    if novel:
        title = plan.get("novelName") or proj.name
        if not (frm or to):
            # v4.39.0：整书导出前统一体检——坏稿/半句稿先从版本库还原，
            # 保证交付文件里不会出现模型说明或半句截断。
            try:
                writer.book_health.preflight(proj, "导出前体检")
            except Exception:
                pass
        chapters = export_mod.novel_chapters(proj)
        # v4.41.0：闸门前先做确定性清理（标签/章题回显/章节号引用/排版残留）。
        # 这些是纯格式问题，整章重写既浪费 token，又会因「新稿分数没更高」被回滚，
        # 于是每次导出都看到同一批禁止项。能规则修掉的必须在这里修掉。
        try:
            from bot import export_repair as _export_repair
            _clean = _export_repair.repair(proj)
            # v5.1：导出前把章节身份对齐到计划标题（文件名/正文 H1 同一事实源）；
            # 这一步是确定性迁移，失败不阻断导出，只记录。
            try:
                # 只对已盖交付规格章的新作品做身份迁移；历史作品保持旧文件名，
                # 避免“打开旧书导出一次就批量改名”的不可预期副作用。
                if plan.get("deliverySpecVersion"):
                    from bot import chapter_identity as _identity
                    _identity.sync_project(proj, rename=True, persist=True)
            except Exception as _ie:
                proj.log(f"⚠️ 章节身份对齐失败：{_ie}")
            if _clean.get("changed"):
                chapters = export_mod.novel_chapters(proj)
            else:
                chapters = export_mod.novel_chapters(proj)
        except Exception as _e:
            _clean = {}
            try:
                proj.log(f"⚠️ 导出前确定性清理失败：{_e}")
            except Exception:
                pass
    elif is_script:
        sproj = script_writer.ScriptProject(proj.path, proj.name)
        plan = sproj.plan() or plan
        title = plan.get("scriptName") or proj.name
        # v5.2：场景不再冒充「集」；电影/短片/舞台按一整部分组，剧集才按集分组。
        chapters = [{"n": e["n"], "title": e["title"], "text": e["text"]}
                    for e in export_mod.script_episodes(sproj)]
    else:
        # 单文档文体（诗词/散文/论文/儿童文学/新闻稿/文案/其他创作）：
        # 计划里的 *Name 字段做标题，04-*定稿.md 优先、02-*稿.md 兜底。
        # 单文档文体一律读自己的计划（proj.plan() 是小说的 02-写作计划，这里可能
        # 返回 None 也可能返回空 dict，都不能作为标题来源）
        try:
            plan = json.load(open(_plan_files[0], encoding="utf-8"))
        except Exception:
            plan = {}
        title = re.sub(r"^\d{8}-\d{6}-", "", proj.name)   # 去掉目录名的时间戳前缀
        if isinstance(plan, dict):
            for _k, _v in plan.items():
                if _k.endswith("Name") and isinstance(_v, str) and _v.strip():
                    title = _v.strip()
                    break
        fpath = _finals[0] if _finals else (_drafts[0] if _drafts else None)
        doc_label = "定稿" if (_finals or not _drafts) else "初稿"
        ftext = ""
        if fpath:
            try:
                ftext = open(fpath, encoding="utf-8").read().strip()
            except Exception:
                ftext = ""
        chapters = [{"n": 1, "title": doc_label, "text": ftext}] if ftext else []
    if not chapters:
        raise _ExportError("还没有可导出的正文")
    # v5.0：投稿模式先过质量内核（事实源/主角/章卡/结构/终局证据）。
    # 老项目没有 v5 开关，保持原有口径；quick=显式只看内部稿。
    _v5_submit = False
    try:
        from bot import story_kernel as _v5
        _v5_on = bool(novel and _v5.enabled(proj))
        _mode = (mode or "").strip().lower()
        if _v5_on and not force and not (frm or to) and _mode != "quick":
            _v5_submit = True
            _v5_rep = _v5.check_book(proj, chapters)
            if not _v5_rep.get("ok"):
                _blocks = _v5_rep.get("blocks") or []
                raise _ExportError("v5 投稿闸门未通过：请先修质量内核阻断项", 409, "not_ready", {
                    "blocking": len(_blocks),
                    "findings": [{k: f.get(k) for k in ("code", "message", "chapter", "evidence")}
                                 for f in _blocks[:20]],
                })
    except _ExportError:
        raise
    except Exception as _e:
        try:
            proj.log(f"⚠️ v5 投稿闸门异常（按原口径继续）：{_e}")
        except Exception:
            pass
    # v4.33.7 统一交付闸门：所有导出格式共用同一份《交付就绪报告》。
    # 盖了交付规格章的整书导出 = enforcing（有禁止项即拒绝）；未盖章的历史作品、
    # 分章导出与显式 force=1 只出报告、不锁死取回。报告写到项目目录供复核。
    from bot import delivery_gate as _dg, delivery_spec as _ds
    _kind = "script" if is_script else ("novel" if novel else "mini")
    _declared = "novel_submission" if _v5_submit else (str(plan.get("deliveryProfile") or "").strip() or _ds.profile_for(_kind))
    if _kind == "script":
        # 电影/短片/舞台不是「短剧出片档」：用通用正文洁净档，避免 S04 集预算误杀。
        try:
            _form = str(plan.get("form") or "")
            if _form not in script_writer.SERIES_FORMS:
                _declared = "universal"
        except Exception:
            pass
    _stamped = bool(plan.get("deliverySpecVersion"))
    _enforce = "enforcing" if (_stamped and not (frm or to) and not force) else "advisory"
    _rep = _dg.check_delivery(chapters, title=title, kind=_kind, profile=_declared,
                         allowed_latin=writer.latin_allowlist(proj),
                         script_form=(str(plan.get("form") or "") if _kind == "script" else ""))
    _cl = _delivery_checklist(plan, chapters, _rep, kind=_kind,
                              forced=bool(force), ranged=bool(frm or to))
    _rep["checklist"] = _cl
    _all_ok = all(x.get("ok") for x in _cl)
    _rep["verdict"] = ("可投稿交付" if _all_ok and not force else
                       "内部稿（强制导出）" if force else
                       "初稿（存在未通过项）" if not _all_ok else "可交付")
    _rep["ready"] = bool(_all_ok and not force)
    # v4.36.0：报告开头先说标尺（形态 + 平台基准），再看禁止项。
    _taste_info = {}
    if _kind == "novel":
        try:
            from bot import taste as _taste
            _tcfg = plan.get("config") or {}
            _tform = _taste.form_of(_tcfg)
            _taste_info = {"form": _tform, "form_label": _taste.FORMS[_tform]["label"],
                           "benchmark": _taste.benchmark_note(
                               _tcfg.get("platform") or plan.get("platform") or "")}
            _rep.setdefault("notes", []).extend(_taste.report_notes(_tcfg))
            _rep.update(_taste_info)
        except Exception:
            _taste_info = {}
    try:
        with open(os.path.join(proj.path, "22-交付就绪报告.md"), "w", encoding="utf-8") as _f:
            _f.write(_dg.report_markdown(_rep))
            _f.write(_checklist_markdown(_cl, _rep["verdict"]))
    except OSError:
        pass
    _notice = []
    _hard_codes = ("N03",) if (novel and not force) else ()
    _ok, _msg = _dg.export_ready(_rep, enforcement=_enforce, block_codes=_hard_codes)
    if not _ok:
        # v4.35.0：禁止项明细随错误一起回给前端——用户要看到「哪几章、什么问题」。
        # v4.41.4：只列真正拦住导出的硬伤（N03）；其余同类问题只记录在报告里。
        _blocks = [f for f in (_rep.get("findings") or [])
                   if f.get("severity") == "block" and f.get("code") in _hard_codes]
        _others = [f for f in (_rep.get("findings") or [])
                   if f.get("severity") == "block" and f.get("code") not in _hard_codes]
        raise _ExportError(_msg, 409, "not_ready", {
            "blocking": len(_blocks),
            "findings": [{k: f.get(k) for k in ("code", "name", "location", "detail")}
                         for f in _blocks[:20]],
            "warnings": [{k: f.get(k) for k in ("code", "name", "location", "detail")}
                         for f in _others[:20]],
            "repaired": len(_clean.get("changed") or []),
            **_taste_info,
        })
    # v4.33.8 未达标不放行 → v4.41.4 改成「默认可导原稿、只提醒」：
    # 盖章作品评分低于达标线时不再拦住导出；只有作者勾选「强制高分」才要求重写到达标线。
    # force=1 任何时候都放行（带「未放行初稿」标注，避免冒充定稿）。
    _rel_block, _rel_msg = export_mod.release_export_block(plan)
    if _rel_block and _stamped and not (frm or to):
        _fq0 = (plan.get("meta") or {}).get("final_quality")
        _pl0 = ((plan.get("config") or {}).get("validation") or {}).get("pass_line") or 80
        try:
            _pl0 = int(_pl0)
        except (TypeError, ValueError):
            _pl0 = 80
        try:
            _below0 = len([x for x in writer.per_chapter_scores(proj)
                           if isinstance(x.get("score"), (int, float)) and x["score"] < _pl0])
        except Exception:
            _below0 = 0
        if strict_high and not force:
            raise _ExportError(
                f"已选择「强制高分」：本书最终质量 {_fq0 if _fq0 is not None else '?'} 分 < 达标线 {_pl0}，"
                f"需要先重写到 {_pl0} 分以上再导出；也可以取消勾选直接导出原稿。",
                409, "not_released", {
                    "final_quality": _fq0, "pass_line": _pl0, "below": _below0,
                    "chapters": len(chapters), "title": title, "strict_high": 1,
                    **_taste_info,
                })
        if force:
            title = f"{title}（未放行初稿{_fq0 if _fq0 is not None else ''}分）"
        else:
            _notice.append(
                f"本书最终质量 {_fq0 if _fq0 is not None else '?'} 分，低于达标线 {_pl0} 分"
                + (f"（{_below0} 章未达标）" if _below0 else "")
                + "；已按你的选择导出原稿。需要冲高分，可在导出时勾选「强制高分」再重写。")
    # v4.27.3：章节范围过滤（闭区间；0=不限）——docx/epub/print 都吃 chapters，
    # md 由过滤后的章手拼（markdown(proj) 只能整书）。
    _frm = int(frm or 0)
    _to = int(to or 0)
    if _frm < 0 or _to < 0 or (_frm and _to and _to < _frm):
        raise _ExportError("导出范围无效：章节号需为正整数，且起始章不超过结束章", 400)
    ranged = bool(_frm or _to)
    if ranged:
        lo, hi = sorted((max(1, _frm), _to or 10 ** 9))
        chapters = [c for c in chapters if lo <= int(c.get("n") or 0) <= hi]
        if not chapters:
            raise _ExportError(f"第 {lo}-{hi} 章范围内还没有可导出的正文")
        # 文件名按实际选中章显示，避免「第1-99999章」这类口径噪声
        _lo0 = min(int(c.get("n") or 0) for c in chapters)
        _hi0 = max(int(c.get("n") or 0) for c in chapters)
        title = f"{title}（第{_lo0}-{_hi0}章）"
    blocks = []
    if novel:
        for c in chapters:
            blocks.append((1, f"第{c['n']}章 {export_mod._strip_md(c['title'])}"))
            blocks.extend(export_mod._md_blocks(c["text"]))
    elif is_mini:
        for c in chapters:
            blocks.append((1, f"{export_mod._strip_md(c['title'])}"))
            blocks.extend(export_mod._md_blocks(c["text"]))
    # v4.15.3：署名回退链 —— 作品 meta.author → 向导笔名（plan.config.penname）→ 全局默认笔名
    author = ((plan.get("meta") or {}).get("author") or "").strip()
    if not author:
        author = str(((plan.get("config") or {}).get("penname")) or "").strip()
    if not author:
        author = str((_load_pennames().get("default")) or "").strip()

    if fmt in ("md", "markdown"):
        if ranged or not novel:
            # v4.31.0：非小说（剧本/单文档文体）也由章手拼——markdown(proj) 是小说专用
            _c0 = chapters[0] if len(chapters) == 1 else None
            _first0 = next((ln for ln in str((_c0 or {}).get("text", "")).splitlines() if ln.strip()), "") if _c0 else ""
            if _c0 and not ranged and _first0.startswith("# "):
                # 单文档正文自带 H1（定稿文件首行就是标题）→ 原文直出，不再叠加书名题头
                data = str(_c0.get("text", "")).encode("utf-8")
                media, ext = "text/markdown; charset=utf-8", "md"
                return data, media, ext, title, _notice
            md = [f"# {title}", ""]
            for c in chapters:
                head = f"第{c['n']}章 {c.get('title', '')}" if novel else str(c.get("title", "") or f"第{c['n']}节")
                _first = next((ln for ln in str(c.get("text", "")).splitlines() if ln.strip()), "")
                if novel or not _first.startswith("#"):
                    md.append(f"## {head}")
                    md.append("")
                md.append(c.get("text", ""))
                md.append("")
            data = "\n".join(md).encode("utf-8")
        else:
            # v4.35.0：force 导出会在书名后加「（未放行初稿x分）」，而 markdown(proj)
            # 自己取 plan.novelName 拼题头——两处不一致时以 title 为准，别让
            # 「未放行」标注只在 Word 里出现、Markdown 冒充定稿。
            _md = export_mod.markdown(proj)
            _origin = plan.get("novelName") or proj.name
            if title != _origin:
                _md = _md.replace(f"# {_origin}", f"# {title}", 1)
            data = _md.encode("utf-8")
        media, ext = "text/markdown; charset=utf-8", "md"
    elif fmt == "docx":
        if not blocks and chapters:
            # v4.12.16：剧本 docx 导出——此前 blocks 只在小说分支填充，剧本导出 Word 得到空文档
            for ch in chapters:
                blocks.extend([("h2", ch.get("title", "")), ("p", ch.get("text", ""))])
        data = export_mod.docx_bytes(title, (f"作者：{author}" if author else ""), blocks, author=author)
        media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ext = "docx"
    elif fmt == "epub":
        data, media, ext = export_mod.epub_bytes(title, author, chapters), "application/epub+zip", "epub"
    elif fmt in ("print", "html"):
        data = export_mod.print_html(title, author, chapters).encode("utf-8")
        media, ext = "text/html; charset=utf-8", "html"
    elif fmt == "fountain" and is_script:
        data, media, ext = export_mod.fountain(sproj).encode("utf-8"), "text/plain; charset=utf-8", "fountain"
    elif fmt == "fdx" and is_script:
        data, media, ext = export_mod.fdx_bytes(sproj), "application/xml", "fdx"
    else:
        raise _ExportError(f"不支持的格式：{fmt}")
    return data, media, ext, title, _notice


def _export_settle(key: str, frm: int, to: int):
    """v4.34.0 状态规则：整本导出即「出书」——出书后必须彻底停止创作流程
    （写线程下一检查点自停、看护线程退出、作业登记收口、账面归位），
    不再显示「正在创作中」，避免 token 浪费与并发增加。
    章节范围导出（frm/to 任一非 0）不算出书，不影响创作。"""
    if int(frm or 0) or int(to or 0):
        return
    try:
        writer.stop_creation(key, reason="已出书（整本导出），创作流程已停止")
    except Exception:
        pass


@app.get("/api/delivery-status")
def api_delivery_status(key: str):
    """交付状态清单（只读）：前端在导出前就能看到“能不能交、差在哪”。

    v5.1 新增：旧流程只有点导出被 409 后才知道阻断项；这里把同一份
    delivery_gate 报告 + 8 项商务清单前置，不触发写盘、不调 LLM。
    """
    proj = _get_project(key)
    if not proj:
        raise _ExportError("项目不存在或未加载，请刷新作品库", 404)
    plan = proj.plan() or {}
    is_script = bool(plan.get("scenes"))
    chapters = export_mod.novel_chapters(proj) if not is_script else []
    kind = "script" if is_script else "novel"
    from bot import delivery_gate as _dg
    rep = _dg.check_delivery(chapters, title=proj.name, kind=kind,
                                       profile="novel_submission" if not is_script else None,
                                       allowed_latin=writer.latin_allowlist(proj))
    cl = _delivery_checklist(plan, chapters, rep, kind=kind)
    scores = writer.per_chapter_scores(proj) if not is_script else []
    return {"ok": True, "verdict": ("可投稿交付" if all(x.get("ok") for x in cl)
                                    else "初稿（存在未通过项）"),
            "counts": rep.get("counts") or {}, "checklist": cl,
            "scores": scores, "findings": (rep.get("findings") or [])[:60]}


@app.get("/api/export")
def api_export(key: str, fmt: str = "docx", frm: int = 0, to: int = 0, force: int = 0,
               strict_high: int = 0, mode: str = ""):
    """专业导出：md / docx / epub / print；剧本另支持 fountain / fdx。
    v4.27.3：frm/to 章节范围——侧栏「导出」弹窗可选整书或某几章（闭区间，0=不限）。
    v4.32.0：构建逻辑下沉 _export_build（桌面原生保存对话框复用同一套）。
    v4.41.4：strict_high=1 表示作者勾选「强制高分」；默认只修硬伤、评分仅提醒。"""
    from urllib.parse import quote
    try:
        data, media, ext, title, notice = _export_build(key, fmt, frm, to, force, strict_high, mode)
    except _ExportError as e:
        return JSONResponse(e.body(), status_code=e.status)
    _export_settle(key, frm, to)
    fname = re.sub(r'[\\/:*?"<>|]+', "", title)[:60] or "export"
    disp = f"attachment; filename=\"export.{ext}\"; filename*=UTF-8''{quote(fname + '.' + ext)}"
    headers = {"Content-Disposition": disp}
    if notice:
        headers["X-Export-Notice"] = quote(" | ".join(notice)[:600])
    return Response(data, media_type=media, headers=headers)


_SAVE_KINDS = ("export", "diagnostics", "download", "script")


def _safe_export_name(title: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "", str(title or ""))[:60] or "export"


def _save_payload(kind: str, payload: dict):
    """按导出类型产出 (bytes, 默认文件名, 扩展名, 提醒列表)。

    v4.32.2：整个系统「向外导出」只有一个生成入口——作品导出、诊断包/系统日志、
    整本 Markdown、剧本定稿全文。所有调用方最后都经过 _save_bytes_to_dialog，
    保证桌面端必定弹出「存储」对话框，绝不会把文件内容回灌进 webview。
    v4.41.4：返回 notice（如「评分低于达标线，已按原稿导出」），前端导出后可提示。"""
    p = payload if isinstance(payload, dict) else {}
    key = str(p.get("key") or "")
    if kind == "export":
        fmt = str(p.get("fmt") or "docx").lower()
        frm = int(p.get("frm") or 0)
        to = int(p.get("to") or 0)
        data, _media, ext, title, notice = _export_build(
            key, fmt, frm, to, int(p.get("force") or 0), int(p.get("strict_high") or 0),
            str(p.get("mode") or ""))
        _export_settle(key, frm, to)   # v4.34.0：整本导出即出书 → 停止创作流程
        return data, f"{_safe_export_name(title)}.{ext}", ext, notice
    if kind == "diagnostics":
        text, scope = _build_diagnostics_text(p)
        return text.encode("utf-8"), f"yimu-lit-诊断包-{scope}.txt", "txt", []
    if kind == "download":
        data, name = _build_download(key)
        return data, f"{_safe_export_name(name)}.md", "md", []
    if kind == "script":
        txt = script_writer.export_text(key)
        if not txt:
            raise _ExportError("项目不存在或未加载，请刷新作品库", 404)
        return txt.encode("utf-8"), f"{_safe_export_name(key)}.txt", "txt", []
    raise _ExportError(f"不支持的导出类型：{kind}")


def _save_bytes_to_dialog(data: bytes, default_name: str, ext: str):
    """弹原生「存储」对话框并写盘。取消 → {cancelled}；成功 → {saved: 绝对路径}。"""
    path = desktop_bridge.save_dialog(default_name)
    if not path:
        return {"cancelled": True}
    path = str(path)
    root, extn = os.path.splitext(path)
    if not extn:
        path = f"{root}.{ext}"
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return {"saved": path}


@app.post("/api/save")
def api_save(payload: dict):
    """v4.32.2：全系统统一的导出保存入口。

    桌面 webview（WKWebView / WebView2）不支持 <a download>，blob 会变成导航到
    文件内容页——诊断包就是这样把用户困在一个没有返回键的窗口里。因此桌面端
    **一律**由服务端弹原生「存储」对话框写盘；网页端返回 desktop=False，
    前端走浏览器 blob 下载（浏览器自己的下载管理，不会导航）。"""
    kind = str((payload or {}).get("kind") or "")
    if kind not in _SAVE_KINDS:
        return JSONResponse({"error": f"不支持的导出类型：{kind or '（空）'}"}, status_code=400)
    if not desktop_bridge.is_desktop():
        return {"desktop": False}
    try:
        data, fname, ext, notice = _save_payload(kind, payload)
    except _ExportError as e:
        return JSONResponse(e.body(), status_code=e.status)
    out = _save_bytes_to_dialog(data, fname, ext)
    if notice:
        out["warnings"] = notice
    return out


@app.post("/api/export/save")
def api_export_save(payload: dict):
    """v4.32.0 作品导出端点（保留兼容旧客户端与既有测试）；v4.32.2 起内部委托
    给 _save_payload/_save_bytes_to_dialog，与 /api/save 是同一套写盘逻辑。"""
    if not desktop_bridge.is_desktop():
        return {"desktop": False}
    try:
        data, fname, ext, notice = _save_payload("export", payload)
    except _ExportError as e:
        return JSONResponse(e.body(), status_code=e.status)
    out = _save_bytes_to_dialog(data, fname, ext)
    if notice:
        out["warnings"] = notice
    return out

@app.get("/api/agents")
def api_agents():
    """v0.5 M4：多 Agent 宇宙 —— 各岗位当前模型绑定 + 可选模型树 + 全局并发上限。"""
    view = agents.view()
    # 分章齐写的默认并发（config.json defaults.chapter_workers），前端滑杆据此初始化。
    view["default_workers"] = max(1, min(8, int(writer._cfg_defaults().get("chapter_workers") or 5)))
    return view

@app.post("/api/agents/add")
def api_agents_add(payload: dict):
    """v2.6.0：添加自定义 Agent。
    payload: {name, label, desc, stage?, skills?}
    其中 name 可以是英文 key 或自然语言描述。
    如果只传 desc，用 LLM 自动生成 name/label/stage/skills。
    """
    from bot import agents as _ag
    try:
        desc = str(payload.get("desc") or "").strip()
        name = str(payload.get("name") or "").strip()
        label = str(payload.get("label") or "").strip()
        stage = str(payload.get("stage") or "writing").strip()
        skills = payload.get("skills")
        if not name and not desc:
            return JSONResponse({"error": "请提供 Agent 名称或描述"}, status_code=400)
        # 如果只传了自然语言描述，用 LLM 自动解析
        if not name and desc:
            try:
                from bot import llm as _llm
                prompt = f"""请根据以下描述创建一个创作 Agent，返回 JSON：
描述：{desc}
返回格式：{{"name": "english_key", "label": "中文名称", "stage": "planning|writing|review", "skills": []}}
注意：name 用英文下划线格式，label 用中文，stage 选最匹配的阶段。"""
                res = _llm.chat_json([{"role": "user", "content": prompt}], cfg=None)   # v4.17.4：此前引用未定义的 _cfg() → 自然语言建 Agent 必失败
                if isinstance(res, dict):
                    name = res.get("name", "")
                    label = res.get("label", desc[:8])
                    stage = res.get("stage", "writing")
                    skills = res.get("skills", [])
            except Exception:
                # LLM 不可用时，从描述生成简单 name
                import re as _re
                name = _re.sub(r"[^\w]", "_", desc[:20]).strip("_").lower() or "custom_agent"
                label = desc[:8]
                stage = "writing"
        result = _ag.add_agent(name, desc, stage=stage, skills=skills, label=label)
        syslog_mod.log_event("agent", "添加岗位",
                             {"name": name, "label": label or name, "stage": stage},
                             f"添加自定义岗位「{label or name}」")
        return {"ok": True, "agent": result, "name": name}
    except Exception as e:
        return JSONResponse({"error": f"添加 Agent 失败：{e}"}, status_code=500)


@app.post("/api/agents-set")
def api_agents_set(payload: dict):
    """v0.5 M4：给某子 Agent 单独配 provider/model（留空=回落 stage/默认）。"""
    am = agents.set_binding(payload.get("agent"), payload.get("provider_id"), payload.get("model"))
    _m = str(payload.get("model") or "").strip()
    _p = str(payload.get("provider_id") or "").strip()
    syslog_mod.log_event("agent", "岗位改模型",
                         {"agent": payload.get("agent"), "provider_id": _p, "model": _m},
                         f"岗位「{payload.get('agent')}」模型改为 {_m or _p or '阶段/默认'}")
    return {"ok": True, "agent_models": am}

@app.post("/api/agents-skills")
def api_agents_skills(payload: dict):
    """v2.1 P2：给某岗位绑定技能（skillkit 文件 name）；空列表=解绑。
    绑定后该岗位产出的注入会优先带上这些技能（skillkit.pick 的 boost 维度）。"""
    try:
        agents.set_skills(payload.get("agent"), payload.get("skills"))
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    _n = len(payload.get("skills") or [])
    syslog_mod.log_event("agent", "岗位绑技能",
                         {"agent": payload.get("agent"), "count": _n, "skills": list(payload.get("skills") or [])[:10]},
                         f"岗位「{payload.get('agent')}」绑定 {_n} 个技能")
    return {"ok": True, "agent": payload.get("agent"), "skills": agents.skills_for(payload.get("agent"))}

@app.post("/api/agents-maxglobal")
def api_agents_maxglobal(payload: dict):
    """v0.5 M4：设全局并发上限（多 Agent/多书同时创作时的在飞上限）。"""
    _n = int(payload.get("n", 4))
    _v = agents.set_max_global(_n)
    syslog_mod.log_event("agent", "改并发上限", {"max_global_agents": _v}, f"全局并发上限改为 {_v}")
    return {"ok": True, "max_global_agents": _v}

@app.post("/api/agents-toggle")
def api_agents_toggle(payload: dict):
    """v4.20：启用/停用创作岗位（停用 = 流水线跳过该岗位环节；作家 writer 不可停用）。"""
    agent = str(payload.get("agent") or "").strip()
    enabled = bool(payload.get("enabled"))
    try:
        _disabled = agents.set_agent_enabled(agent, enabled)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    syslog_mod.log_event("agent", "岗位启停",
                         {"agent": agent, "enabled": enabled},
                         f"{'启用' if enabled else '停用'}岗位「{agent}」")
    return {"ok": True, "agent": agent, "enabled": enabled, "agent_disabled": _disabled}

@app.post("/api/agents/remove")
def api_agents_remove(payload: dict):
    """v4.20：删除自定义岗位（内置岗位只能停用不能删；模型/技能绑定与停用状态一并清除）。"""
    name = str(payload.get("name") or "").strip()
    try:
        agents.remove_custom_agent(name)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    syslog_mod.log_event("agent", "删除岗位", {"name": name}, f"删除自定义岗位「{name}」")
    return {"ok": True, "name": name}

@app.get("/api/global-model")
def api_global_model_get():
    """v4.20：全局默认模型（= default_provider + 其 default_model）。"""
    return {"ok": True, **providers.global_model()}

@app.post("/api/global-model")
def api_global_model_set(payload: dict):
    """v4.20：设全局默认模型（provider_id + model；校验供应商 active 且模型在其列表里）。POST 返回最新全局默认。"""
    try:
        providers.set_global_model(payload.get("provider_id"), payload.get("model"))
    except providers.ProviderError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    _g = providers.global_model()
    syslog_mod.log_event("provider", "设全局默认模型",
                         {"provider_id": _g.get("provider_id"), "model": _g.get("model")},
                         f"全局默认模型设为 {_g.get('provider_id') or '—'} · {_g.get('model') or '—'}")
    return {"ok": True, **_g}
