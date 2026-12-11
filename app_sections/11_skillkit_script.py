# -*- coding: utf-8 -*-
# app_sections/11_skillkit_script.py —— 由 app.py（v5.9.4 拆分，修复审查报告 D-13）切出。
# 本文件不是独立模块：由 app.py 的装配器按序 exec 到 app 模块的全局命名空间，
# 因此分片之间互相引用符号无需 import，tests 的 monkeypatch.setattr(app, ...) 仍然生效。
# 职责：v1.0.0 文体路由 + 技能库、v1.0.0 剧本流水线、v2.2.1 通用副驾与旧路径兼容。

# ---------- v1.0.0：文体路由 + 技能库（一幕·YIMU 神笔文学创作台） ----------

@app.get("/api/mediums")
async def api_mediums():
    """9 种文体的注册表：阶段表 / 评估维度 / 目录规范，前端据此渲染选择器。"""
    return {"mediums": medium_mod.registry()}


@app.get("/api/skillkit/stats")
async def api_skillkit_stats():
    """技能库统计：文件数 / 体量 / 分布。"""
    return skillkit.stats()


@app.get("/api/skillkit/list")
async def api_skillkit_list(medium: str = "", stage: str = ""):
    """技能清单（可按文体 / 阶段过滤）。"""
    return {"skills": skillkit.list_skills(medium, stage)}


@app.post("/api/skillkit/add")
async def api_skillkit_add(payload: dict):
    """自定义添加技能文件（写到 skillkit/custom/ 并热重载索引）。
    payload: {name, title?, medium: [..], stages: [..], kind?, weight?, content}
    content 为 markdown 正文（可含自己的 frontmatter；缺省字段自动补）。"""
    name = re.sub(r"[^\w\-]+", "-", (payload.get("name") or "").strip()).strip("-")
    if not name:
        return JSONResponse({"error": "技能名不能为空"}, status_code=400)
    content = (payload.get("content") or "").strip()
    if len(content) < 20:
        return JSONResponse({"error": "正文太短（至少 20 字）"}, status_code=400)
    media = payload.get("medium") or ["all"]
    if not isinstance(media, list):
        media = [str(media)]
    media = [m for m in media if medium_mod.is_medium(m) or m == "all"] or ["all"]
    stages = [str(s).upper() for s in (payload.get("stages") or []) if s]
    kind = payload.get("kind") if payload.get("kind") in ("method", "template", "data") else "method"
    weight = max(1, min(9, int(payload.get("weight") or 3)))
    title = (payload.get("title") or name).strip()[:60]
    fm = ["---", f"name: custom-{name}", f"title: {title}",
          f"medium: [{', '.join(media)}]",
          f"stages: [{', '.join(stages)}]" if stages else "stages: []",
          f"kind: {kind}", f"weight: {weight}",
          "license: 用户自定义", "source: 用户在本机添加", "---", ""]
    cdir = skillkit.custom_dir()
    os.makedirs(cdir, exist_ok=True)
    fpath = os.path.join(cdir, f"{name}.md")
    with open(fpath, "w", encoding="utf-8") as f:
        f.write("\n".join(fm) + "\n" + content + "\n")
    skillkit.reload()
    syslog_mod.log_event("skill", "添加技能",
                         {"name": f"custom-{name}", "file": os.path.relpath(fpath, ROOT), "medium": media, "stages": stages},
                         f"添加自定义技能「{title}」")
    return {"ok": True, "path": os.path.relpath(fpath, ROOT), "name": f"custom-{name}"}


@app.delete("/api/skillkit/custom/{name}")
async def api_skillkit_del(name: str):
    """删除自定义技能（仅限 skillkit/custom/ 目录）。"""
    safe = re.sub(r"[^\w\-]+", "", name)
    fpath = os.path.join(skillkit.custom_dir(), f"{safe}.md")
    if not os.path.isfile(fpath):
        return JSONResponse({"error": "自定义技能不存在"}, status_code=404)
    os.remove(fpath)
    skillkit.reload()
    syslog_mod.log_event("skill", "删除技能", {"name": f"custom-{safe}"}, f"删除自定义技能「{safe}」")
    return {"ok": True}


@app.get("/api/skillkit/preview")
async def api_skillkit_preview(stage: str, medium: str = "novel", genre: str = "",
                               include_case: bool = False, max_bytes: int = 26000):
    """预览某阶段的最小上下文注入内容（调试用：不调 LLM）。"""
    if not medium_mod.is_medium(medium):
        return JSONResponse({"error": f"未知文体：{medium}"}, status_code=400)
    ctx = skillkit.stage_inject(stage, medium, include_case=include_case,
                                max_bytes=max_bytes, genre=genre)
    return {"stage": stage, "medium": medium, "genre": genre,
            "bytes": len(ctx), "context": ctx}


# ---------- v1.0.0：剧本流水线 ----------

@app.get("/api/script/projects")
async def api_script_projects():
    """剧本项目列表。"""
    return {"items": script_writer.discover_projects()}


@app.post("/api/script/create")
async def api_script_create(payload: dict):
    """建剧本项目（与 /api/create + medium=script 同一条路径）。"""
    return api_create({**payload, "medium": "script"})


@app.get("/api/script/status")
async def api_script_status(key: str):
    proj = script_writer.get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return proj.status()


@app.get("/api/script/bible")
async def api_script_bible(key: str):
    """创作圣经（S0 引擎 + 圣经头）。"""
    if not script_writer.get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return {"key": key, "text": script_writer.read_file_part(key, "bible")}


@app.post("/api/script/audit")
def api_script_audit(payload: dict):
    """v3.3.0：剧本一致性体检（人物在场/跳场/重复/时代串代）→ 22-剧本体检.json。"""
    key = str(payload.get("key") or "")
    proj = script_writer.get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    from bot import script_state
    report = script_state.audit_script(proj.path)
    script_state.save_audit(proj.path, report)
    return {"ok": True, "key": key, **report}


@app.get("/api/script/audit")
def api_script_audit_get(key: str):
    """读取上次剧本体检结果（22-剧本体检.json）。"""
    proj = script_writer.get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    from bot import script_state
    report = script_state.load_audit(proj.path)
    return {"ok": True, "key": key, **report}


def _script_doc_generated(proj, tab: str) -> str:
    """v4.33.5：文档不存在时，按正文实体现场生成一份（零模型调用）。

    以前人物/结构/修订/质量/分镜五个页签在改编剧上永远是空的——因为这些
    markdown 只由「通读修订/评分/分镜」之类的模型任务顺手写出，改编剧不走那条链。
    但正文里其实已有 `场1：外 部落广场 白天` 和 `林野：台词`，抽出来就是可用的底稿。
    """
    from bot import script_entities as se
    plan = (proj.plan() if proj else None) or {}
    ext = se.extract(proj.path, plan)
    if tab == "chars":
        return se.chars_md(ext, plan)
    if tab == "struct":
        return se.struct_md(ext, plan)
    if tab == "quality":
        return se.quality_md(proj.path, ext, plan)
    if tab == "revisions":
        return se.revisions_md(proj.path, ext, plan)
    if tab == "storyboard":
        return se.storyboard_md(proj.path, ext, plan)
    return ""


def _script_doc(key: str, part: str) -> dict:
    """读文档；文件为空就退回生成版，并在返回体里标注 generated。"""
    proj = script_writer.get_project(key)
    text = script_writer.read_file_part(key, part) or ""
    if text.strip():
        return {"text": text, "generated": False}
    try:
        gen = _script_doc_generated(proj, part)
    except Exception as e:
        print(f"[script] 生成 {part} 视图失败: {e.__class__.__name__}: {e}", flush=True)
        gen = ""
    return {"text": gen, "generated": bool(gen)}


@app.get("/api/script/chars")
async def api_script_chars(key: str):
    if not script_writer.get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return {"key": key, **_script_doc(key, "chars")}


@app.get("/api/script/struct")
async def api_script_struct(key: str):
    if not script_writer.get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return {"key": key, **_script_doc(key, "struct")}


def _script_scenes_or_reparse(proj, key=""):
    """v3.1.0：plan.scenes 为空但 03-场次清单.md 有内容时，现场解析并回填计划。
    旧剧本常因场次表格式解析不出而永远「没有场次」。返回 scenes 列表。"""
    plan = proj.plan() or {}
    scenes = plan.get("scenes") or []
    if scenes:
        return scenes
    try:
        md = script_writer.read_file_part(key or os.path.basename(proj.path), "scenes") or ""
    except Exception:
        md = ""
    parsed = script_writer.parse_scenes(md) if md else []
    if parsed:
        for i, sc in enumerate(parsed, 1):
            sc.setdefault("no", i)
            sc.setdefault("status", "pending")
            sc.setdefault("fileName", f"第{sc['no']:03d}场.md")
            sc.setdefault("wordCount", None)
        plan["scenes"] = parsed
        # v4.23.2：这里原先是 `try: save_plan(...); log(...) except Exception: pass`。
        # 两个问题：① 写盘失败完全无声，用户下次打开又要重解析一遍，日志里却什么都没留；
        # ② log 也在 try 里，写盘没成功也会记一条「已回填」——日志说做了，磁盘上没做。
        # 现在写盘失败打一条带异常类型的 stderr（接口仍返回解析结果，用户至少能看场次），
        # 只有真的落盘成功才记「已回填」。CI 上 test_script_scenes_reparse_fallback
        # 偶发「接口对、磁盘没有」，就是被这个 pass 盖住的。
        try:
            proj.save_plan(plan)
        except Exception as e:
            print(f"[script] 场次回填写盘失败（{key}）：{e.__class__.__name__}: {e}", flush=True)
        else:
            proj.log(f"🧭 场次清单重新解析成功：{len(parsed)} 场（原计划里缺失，已回填）")
        return parsed
    return []


@app.get("/api/script/scenes")
async def api_script_scenes(key: str):
    """场次清单（表格 + 解析后的结构化场次）。

    v4.33.5：改编剧的计划里一集就是一场，`place` 是占位「第 N 集」。
    这里返回**副本**并补上正文抽到的真实地点/出场人物，让场次卡片能显示
    「部落广场、木屋」而不是「第 1 集」；计划文件本身不动。
    """
    proj = script_writer.get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    scenes = _script_scenes_or_reparse(proj, key)
    try:
        from bot import script_entities as se
        ext = se.extract(proj.path, proj.plan() or {})
        if ext.get("summary", {}).get("scenes"):
            enriched = []
            for sc in scenes:
                row = dict(sc)
                ep = sc.get("no")
                ps = se.places_of(ext, ep)
                cast = se.cast_of(ext, ep)
                if ps:
                    row["places"] = ps
                    if not str(row.get("place") or "").strip() or \
                            re.match(r"^第\s*\d+\s*集", str(row.get("place") or "").strip()):
                        row["place"] = "、".join(ps[:3]) + (f" 等 {len(ps)} 处" if len(ps) > 3 else "")
                if cast:
                    row["cast"] = "、".join(cast[:6]) + ("…" if len(cast) > 6 else "")
                    row["sceneCount"] = len(((ext.get("episodes") or {}).get(str(ep)) or {}).get("scenes") or [])
                enriched.append(row)
            scenes = enriched
    except Exception:
        pass
    return {"key": key, "text": script_writer.read_file_part(key, "scenes"),
            "scenes": scenes}


@app.get("/api/script/scene")
async def api_script_scene(key: str, no: int):
    """单场正文。"""
    if not script_writer.get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return {"key": key, "no": no, "text": script_writer.read_scene(key, no)}


@app.get("/api/script/preview")
async def api_script_preview(key: str):
    """整剧预览：按场次顺序一次返回全部场次的标题/状态/字数/正文（省掉逐场 30 次往返）。

    场次标题由引擎的 scene_heading() 合成，未写的场次也占位返回 text=""，
    前端据此直接排版占位。written 为实际有正文的场次数，total 为计划总场数。
    """
    proj = script_writer.get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    plan = proj.plan() or {}
    scenes = []
    for sc in _script_scenes_or_reparse(proj, key):
        no = sc.get("no")
        text = script_writer.read_scene(key, no) if no is not None else ""
        scenes.append({
            "no": no,
            "heading": script_writer.scene_heading(sc),
            "status": sc.get("status", ""),
            "words": sc.get("wordCount") or 0,
            "text": text,
        })
    return {"key": key, "name": plan.get("scriptName", proj.name),
            "scenes": scenes,
            "written": sum(1 for s in scenes if s["text"].strip()),
            "total": len(scenes)}


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/api/script/check")
async def api_script_check(payload: dict):
    """世界观一致性体检：按计划里的时代设定扫圣经/场次表/正文，列出违规词与位置。"""
    key = payload.get("key")
    if not script_writer.get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    from bot import script_checker
    if not hasattr(script_checker, "check_project"):
        return JSONResponse({"error": "当前版本不支持剧本体检"}, status_code=501)
    try:
        return script_checker.check_project(key)
    except Exception as e:
        return JSONResponse({"error": f"体检失败：{e}"}, status_code=500)


@app.post("/api/script/rewrite-scenes")
async def api_script_rewrite_scenes(payload: dict):
    """按设定重写指定场次：先快照旧正文，再把场次状态重置为 pending 后交给写作引擎。"""
    import threading as _th
    from datetime import datetime as _dt
    key = payload.get("key")
    proj = script_writer.get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    try:
        nos = sorted({int(n) for n in (payload.get("sceneNos") or [])})
    except (TypeError, ValueError):
        return JSONResponse({"error": "sceneNos 必须是场次号数组"}, status_code=400)
    if not nos:
        return JSONResponse({"error": "请选择要重写的场次"}, status_code=400)

    def _bg():
        try:
            plan = proj.plan() or {}
            ts = _dt.now().strftime("%Y%m%d-%H%M%S")
            ver_dir = os.path.join(proj.body_dir(), ".versions")
            os.makedirs(ver_dir, exist_ok=True)
            targets = []
            for sc in plan.get("scenes") or []:
                no = int(sc.get("no") or 0)
                if no not in nos:
                    continue
                old = script_writer.read_scene(key, no)
                if old.strip():
                    atomic_write_text(os.path.join(ver_dir, f"第{no:03d}场-{ts}.md"), old)
                sc["status"] = "pending"
                sc.pop("warn", None)
                targets.append(no)
            if targets:
                proj.save_plan(plan)
                script_writer.write_scenes(proj, only=targets)
        except Exception as e:
            print(f"[bg] 剧本按设定重写失败: {e}", flush=True)

    _th.Thread(target=_bg, daemon=True).start()
    return {"ok": True, "async": True, "key": key, "scenes": nos}


# ---------- v2.2.1：通用副驾（剧本 / 诗词 / 散文 同一套引擎与留档） ----------

def _assist_medium(payload: dict) -> str:
    med = str(payload.get("medium") or "script").strip()
    return med if med in ("script", "poetry", "prose", "novel", "thesis", "children", "news", "copy", "other") else "script"


def _assist_project(medium: str, key: str):
    if medium == "poetry":
        return poetry_writer.get_project(key)
    if medium == "prose":
        return prose_writer.get_project(key)
    if medium == "novel":
        return _get_project(key)
    if medium in ("children", "news", "copy", "other"):
        return _get_project(key)   # v4.12.1：8 文体对话改稿
    return script_writer.get_project(key)


@app.post("/api/assist/stream")
async def api_assist_stream(request: Request):
    """副驾对话：讨论 / 定位改写。改写只返回 diff（patch），落盘走 apply。"""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "请求体必须是 JSON"}, status_code=400)
    return await _assist_stream_response(payload)


async def _assist_stream_response(payload: dict):
    import asyncio
    from bot import assist as assist_mod

    payload = payload or {}
    key = str(payload.get("key") or "")
    message = str(payload.get("message") or "").strip()
    medium = _assist_medium(payload)
    if not key or not message:
        return JSONResponse({"error": "缺少作品或消息"}, status_code=400)
    if not _assist_project(medium, key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    sid = str(payload.get("session_id") or uuid.uuid4().hex)
    focus = payload.get("focus") or {}
    history = payload.get("history") or []

    async def gen():
        t0 = time.time()
        yield _sse("start", {"session_id": sid, "ts": int(t0)})
        yield _sse("status", {"stage": "thinking", "text": "正在定位要改的段落…"})
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        box: list = []

        def _work():
            try:
                if message.startswith("@"):
                    # v3.2.0：对话改稿里也能 @Agent（任意文体，带岗位技能与文体上下文）
                    box.append((True, {"ok": True, "reply": assist_mod.agent_reply(
                        key, medium, message, history), "intent": {"kind": "discussion"}}))
                else:
                    box.append((True, assist_mod.assist(
                        key, medium, message, focus=focus, history_msgs=history)))
            except BaseException as e:
                box.append((False, e))
            finally:
                try:
                    loop.call_soon_threadsafe(ready.set)
                except RuntimeError:
                    pass

        threading.Thread(target=_work, daemon=True).start()
        while not ready.is_set():
            try:
                await asyncio.wait_for(ready.wait(), timeout=2.0)
            except TimeoutError:  # v4.7.1 Python<3.11 捕不到会让改稿流报错
                yield _sse("status", {"stage": "thinking", "text": "仍在推敲改法…"})

        ok, value = box[0] if box else (False, RuntimeError("改稿未返回结果"))
        if not ok:
            err = f"改稿失败：{value}"
            yield _sse("error", {"error": err})
            yield _sse("done", {"ok": False, "error": err, "elapsed": round(time.time() - t0, 2)})
            return
        res = value if isinstance(value, dict) else {"ok": False, "reply": str(value or "")}
        text = str(res.get("reply") or "")
        for i in range(0, len(text), 28):
            yield _sse("delta", {"text": text[i:i + 28]})
            await asyncio.sleep(0.01)
        intent = res.get("intent") or {"kind": "discussion"}
        patch = res.get("patch")
        if patch and medium == "script":
            patch = {**patch, "scene": patch.get("doc")}
        # 对话留档：用户这句与 Agent 这句都进作品目录，随作品走
        assist_mod.log_chat(key, medium, "user", message, kind=intent.get("kind"),
                            doc=intent.get("doc"), block=intent.get("block"))
        if text.strip():
            assist_mod.log_chat(key, medium, "assistant", text.strip(),
                                kind=intent.get("kind"), doc=intent.get("doc"),
                                block=intent.get("block"))
        # v3.2.0：同步进主对话留档（chat_log.jsonl，type=assist）——主对话上下文与
        # 压缩摘要都能看到改稿讨论，会话页回读时完整可见
        from bot.v2api import _save_chat_msg as _save_msg
        _sync_proj = _get_project(key)
        if _sync_proj:
            _save_msg(_sync_proj, "user", message, {"type": "assist", "medium": medium})
            if text.strip():
                _save_msg(_sync_proj, "assistant", text.strip(),
                          {"type": "assist", "medium": medium,
                           "kind": intent.get("kind"), "doc": intent.get("doc"),
                           "block": intent.get("block")})
        yield _sse("done", {
            "ok": bool(res.get("ok", True)),
            "text": text,
            "intent": intent,
            "patch": patch,
            "session_id": sid,
            "elapsed": round(time.time() - t0, 2),
        })

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/assist/apply")
async def api_assist_apply(payload: dict):
    """把 patch 落盘：只改目标段，其余内容逐字不动。"""
    from bot import assist as assist_mod

    medium = _assist_medium(payload)
    key = str(payload.get("key") or "")
    if not _assist_project(medium, key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    try:
        block = int(payload.get("block"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "缺少段号"}, status_code=400)
    res = assist_mod.apply_edit(key, medium, payload.get("doc"), block,
                                str(payload.get("base_hash") or ""),
                                str(payload.get("new_text") or ""))
    if not res.get("ok"):
        return JSONResponse(res, status_code=409 if res.get("code") == "stale" else 400)
    return res


@app.get("/api/assist/versions")
async def api_assist_versions(key: str, medium: str = "script", doc: str = ""):
    from bot import assist as assist_mod

    med = medium if medium in ("script", "poetry", "prose") else "script"
    if not _assist_project(med, key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return assist_mod.list_versions(key, med, doc)


@app.post("/api/assist/restore")
async def api_assist_restore(payload: dict):
    from bot import assist as assist_mod

    medium = _assist_medium(payload)
    key = str(payload.get("key") or "")
    if not _assist_project(medium, key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    res = assist_mod.restore_version(key, medium, payload.get("doc"),
                                      str(payload.get("version") or ""))
    if not res.get("ok"):
        return JSONResponse(res, status_code=400)
    return res


@app.get("/api/assist/history")
async def api_assist_history(key: str, medium: str = "script"):
    """对话历史 + 改稿记录：随作品留档，换浏览器也还在。"""
    from bot import assist as assist_mod

    med = medium if medium in ("script", "poetry", "prose") else "script"
    if not _assist_project(med, key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return assist_mod.history(key, med)


# ---------- 旧路径兼容：/api/script/assist/* 走同一套通用副驾 ----------

@app.post("/api/script/assist/stream")
async def api_script_assist_stream(request: Request):
    """剧本副驾（兼容入口，与 /api/assist/stream 同源）。"""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "请求体必须是 JSON"}, status_code=400)
    payload = dict(payload or {})
    payload["medium"] = "script"
    focus = payload.get("focus") or {}
    if isinstance(focus, dict) and focus.get("scene") is not None and focus.get("doc") is None:
        focus = {**focus, "doc": str(focus.get("scene"))}
    payload["focus"] = focus
    return await _assist_stream_response(payload)


@app.post("/api/script/assist/apply")
async def api_script_assist_apply(payload: dict):
    payload = dict(payload or {})
    payload["medium"] = "script"
    if payload.get("doc") is None and payload.get("scene") is not None:
        payload["doc"] = str(payload.get("scene"))
    return await api_assist_apply(payload)


@app.get("/api/script/assist/versions")
async def api_script_assist_versions(key: str, scene: int):
    from bot import assist as assist_mod

    if not script_writer.get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    res = assist_mod.list_versions(key, "script", str(scene))
    if not res.get("ok"):
        return res
    return {"ok": True, "items": res.get("items") or []}


@app.post("/api/script/assist/restore")
async def api_script_assist_restore(payload: dict):
    payload = dict(payload or {})
    payload["medium"] = "script"
    if payload.get("doc") is None and payload.get("scene") is not None:
        payload["doc"] = str(payload.get("scene"))
    return await api_assist_restore(payload)


@app.post("/api/script/write")
async def api_script_write(payload: dict):
    """按场次清单写正文。payload: {key, only?: [场次号]}
    v1.2.2：改后台线程（写 30 场是分钟级 LLM 任务，async 内同步跑会阻塞事件循环）。"""
    import threading as _th
    key = payload.get("key")
    proj = script_writer.get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    only = payload.get("only")
    if not only and payload.get("sceneNo"):
        only = [int(payload["sceneNo"])]
    def _bg():
        try:
            script_writer.write_scenes(proj, only=only)
        except Exception as e:
            print(f"[bg] 剧本写作失败: {e}", flush=True)
    _th.Thread(target=_bg, daemon=True).start()
    return {"ok": True, "async": True, "key": key, "msg": "写作已后台启动，工作台轮询可见进度"}


@app.get("/api/script/revisions")
async def api_script_revisions(key: str):
    if not script_writer.get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return {"key": key, **_script_doc(key, "revisions")}


@app.get("/api/script/quality")
async def api_script_quality(key: str):
    if not script_writer.get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return {"key": key, **_script_doc(key, "quality")}


@app.post("/api/script/revise")
async def api_script_revise(payload: dict):
    """S6 通读修订 + 评分。v1.2.2：后台线程。"""
    import threading as _th
    key = payload.get("key")
    proj = script_writer.get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    def _bg():
        try:
            script_writer.run_revision(proj)
        except Exception as e:
            print(f"[bg] 剧本修订失败: {e}", flush=True)
    _th.Thread(target=_bg, daemon=True).start()
    return {"ok": True, "async": True, "key": key, "msg": "修订已后台启动"}


@app.get("/api/script/export")
async def api_script_export(key: str):
    """S7 导出定稿全文（text/plain）。"""
    txt = script_writer.export_text(key)
    if not txt:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    from urllib.parse import quote as _q
    return Response(txt, media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition":
                             f"attachment; filename=\"script.txt\"; filename*=UTF-8''{_q(key)}.txt"})


@app.post("/api/script/storyboard")
def api_script_storyboard(payload: dict):
    """v4.5.0：把已写场次拆成分镜头脚本（后台线程）。payload: {key, sceneNo?}"""
    import threading as _th
    key = str(payload.get("key") or "")
    scene_no = payload.get("sceneNo")
    if not script_writer.get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    def _bg():
        try:
            script_writer.gen_storyboard(key, only_scene=int(scene_no) if scene_no else None)
        except Exception as e:
            print(f"[bg] 分镜生成失败: {e}", flush=True)
    _th.Thread(target=_bg, daemon=True).start()
    return {"ok": True, "async": True, "msg": "分镜拆解已后台启动"}


@app.get("/api/script/storyboard")
async def api_script_storyboard_get(key: str):
    """v4.5.0：分镜表数据（结构化 JSON）。v4.33.5：未生成时给一份「差什么、怎么触发」的说明。"""
    if not script_writer.get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return {"key": key, **_script_doc(key, "storyboard"),
            **script_writer.storyboard_data(key)}


@app.post("/api/novel-to-drama")
def api_novel_to_drama(payload: dict):
    """v4.33.0：小说一键转 AI 短剧/漫剧剧本——**全书**分集改编 + 自动分镜。

    payload:
      key                     原小说 key
      form                    short_drama | comic_drama
      chapters                [章号]，省略 = 全书所有已完成章节（不再截断成 12 章）
      chapters_per_episode    每集覆盖几章，1-6，默认 2
      target_episodes         目标集数（优先于 chapters_per_episode）
      rebuild                 已有新版蓝图时是否重新改编（覆盖旧稿，旧稿会归档）

    v4.32.3 及以前是 ``chs[:12]``，一本 100 章 / 25 万字的小说只改编前 12 章，
    产出 12「场」不到 1 万字，还有 42 字的残片被记成已完成。现在按全书章节
    先生成分集蓝图，集数由用户选的密度决定，原书不动。
    """
    import threading as _th
    from bot import drama_adapter as da

    src_key = str(payload.get("key") or "")
    form = str(payload.get("form") or "short_drama")
    if form not in ("short_drama", "comic_drama"):
        return JSONResponse({"error": "form 只能是 short_drama/comic_drama"}, status_code=400)
    proj = _get_project(src_key)
    if not proj:
        return JSONResponse({"error": "小说不存在"}, status_code=404)
    plan = proj.plan() or {}
    chs = [c for c in (plan.get("chapters") or [])
           if c.get("status") == "completed" and _chapter_path(proj, c)]
    want = payload.get("chapters")
    if isinstance(want, list) and want:
        want_set = {int(x) for x in want if str(x).isdigit()}
        chs = [c for c in chs if c.get("chapterNumber") in want_set] or chs[:1]
    if not chs:
        return JSONResponse({"error": "没有已完成可改编的章节"}, status_code=400)
    settings = {
        "chapters_per_episode": da.clamp_int(payload.get("chapters_per_episode"), 1, 6,
                                          da.DEFAULT_CHAPTERS_PER_EPISODE),
        "target_episodes": da.clamp_int(payload.get("target_episodes"), 1, da.MAX_EPISODES,
                                     len(chs)) if payload.get("target_episodes") else None,
        "min_chars": da.clamp_int(payload.get("min_chars"), 200, 5000, da.MIN_EPISODE_CHARS),
    }
    outline = da.group_chapters(chs, settings["chapters_per_episode"],
                                settings["target_episodes"])
    new_key_base = f"{src_key}-{'漫剧' if form == 'comic_drama' else '短剧'}"
    hint = {
        "key_hint": new_key_base,
        "name_hint": f"{plan.get('novelName') or src_key}·{'漫剧' if form == 'comic_drama' else '短剧'}",
        "chapter_count": len(chs), "episode_count": len(outline),
        "chapters_per_episode": settings["chapters_per_episode"],
    }
    # 已有新版蓝图的成品不静默覆盖；旧版 12 集剧本（无 adaptation.version）则自动升级
    existing = script_writer.get_project(new_key_base)
    old_plan = (existing.plan() if existing else None) or {}
    if old_plan and not payload.get("rebuild"):
        if (old_plan.get("adaptation") or {}).get("version") == da.ADAPTER_VERSION:
            return {"ok": True, "async": False, "already_exists": True,
                    "msg": f"《{old_plan.get('scriptName') or new_key_base}》已存在"
                           f"（{len(old_plan.get('scenes') or [])} 集）。可在作品库打开，"
                           "或勾选「重新改编全书」覆盖旧稿（旧稿会归档，不删除）。",
                    **hint}
    # v4.32.3：防重入——连点两次「转短剧」不能起两条线程写同一份计划/正文
    if _adapt_busy(new_key_base) or writer.pipeline_running(new_key_base) or not _adapt_claim(new_key_base):
        return {"ok": True, "async": True, "already_running": True,
                "msg": "这部短剧的改编任务已在后台运行，进度见工作台实时日志。", **hint}

    def _run():
        try:
            _novel_to_drama_impl(src_key, form, chs, new_key_base, plan, proj,
                                 resume=False, outline=outline, settings=settings)
        except Exception as e:
            livejob.finish(new_key_base, ok=False, detail=f"改编启动失败：{type(e).__name__}",
                           error=str(e)[:300])
            print(f"[bg] 小说转短剧失败: {e}", flush=True)
        finally:
            _adapt_release(new_key_base)
    # v4.33.1：先登记 + 写日志，再起线程；「查看剧本」弹窗和左侧会话立刻有状态
    _job_start(new_key_base, kind="adapt",
               detail=f"正在按全书 {len(chs)} 章生成 {len(outline)} 集分集蓝图…",
               total=len(outline), done=0)
    try:
        _th.Thread(target=_run, daemon=True).start()
    except Exception as e:
        _adapt_release(new_key_base)
        livejob.finish(new_key_base, ok=False, detail=f"改编启动失败：{e}", error=str(e)[:300])
        raise
    return _job_payload(new_key_base, {"ok": True, "async": True,
            "msg": f"改编已后台启动：全书 {len(chs)} 章 → {len(outline)} 集"
                   f"（每集约 {settings['chapters_per_episode']} 章），进度实时可见",
            **hint}, started=True)
