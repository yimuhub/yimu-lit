# -*- coding: utf-8 -*-
# app_sections/05_library.py —— 由 app.py（v5.9.4 拆分，修复审查报告 D-13）切出。
# 本文件不是独立模块：由 app.py 的装配器按序 exec 到 app 模块的全局命名空间，
# 因此分片之间互相引用符号无需 import，tests 的 monkeypatch.setattr(app, ...) 仍然生效。
# 职责：新手指引示例书、v0.2 作品库管理、v0.3.4 风格蒸馏与自我进化（学习报告）。

# ---------- 新手指引：加载内置示例书 ----------
@app.post("/api/sample")
def api_sample():
    """把内置示例书复制成一本可编辑的作品，让新用户不配置模型也能先看到成品。"""
    src = os.path.realpath(SAMPLE_DIR)
    if not os.path.isdir(src):
        return JSONResponse({"error": "内置示例书缺失，请重新安装完整发行包"}, status_code=404)
    ts = time.strftime("%Y%m%d-%H%M%S")
    base = f"{ts}-示例-雨夜出租车"
    dest = ""
    for i in range(20):
        key = base if i == 0 else f"{base}-{i + 1}"
        cand = os.path.join(writer.PROJECTS_DIR, key)
        if not os.path.exists(cand):
            dest, final_key = cand, key
            break
    if not dest:
        final_key = f"{base}-{uuid.uuid4().hex[:6]}"
        dest = os.path.join(writer.PROJECTS_DIR, final_key)
    try:
        shutil.copytree(src, dest)
        pj = os.path.join(dest, "02-写作计划.json")
        plan = json.load(open(pj, encoding="utf-8"))
        plan["projectPath"] = dest
        plan["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        meta = plan.setdefault("meta", {})
        meta["sample"] = True
        meta["sample_loaded_at"] = plan["updatedAt"]
        atomic_write_json(pj, plan)
    except Exception as e:
        shutil.rmtree(dest, ignore_errors=True)
        return JSONResponse({"error": f"加载示例书失败：{e}"}, status_code=500)
    return {"ok": True, "key": final_key, "name": plan.get("novelName", "雨夜出租车"),
            "chapters": len(plan.get("chapters") or [])}

# ---------- v0.2：作品库管理 + 审查后重写 ----------
_ZOMBIE_SWEPT = False   # v4.34.1：幻影目录清扫每进程一次（/api/library 触发）
_REWRITING = {}  # key -> {"running":bool,"job":id,"result":dict}
_REWRITE_JOBS = {}  # key -> 当前定向改写 job id（旧 job 收尾不得覆盖新 job 状态）

def _start_rewrite(key, chapters=None, dimensions=None, max_rounds=6, supersede=True):
    """v2.3.0：局部重写统一入口（/api/rewrite 端点与 attached 对话共用，不重复造轮子）。
    已在跑则返回 False；supersede=True 时让旧 job 失效、立刻按新指令开跑。
    v4.24.16：检查+置位加注册表互斥（与 /api/parallel-write 同款 TOCTOU 修复）。"""
    with _RUNNING_REG_LOCK:
        if _REWRITING.get(key, {}).get("running"):
            if not supersede:
                return False
            writer.supersede_rewrites(key)
        jid = uuid.uuid4().hex
        _REWRITE_JOBS[key] = jid
        _REWRITING[key] = {"running": True, "job": jid, "result": None}

    # v5.8.0：协作模式（逐章确认）——重写若发生在「第 n 章待作者确认」位上，
    # 先解除暂停位让重写能跑（run_guided_rewrite 的 is_paused 检查点会拦），
    # 重写收尾 end_collab_rewrite 恢复「仍停在本章待确认」：重写完不自动继续，
    # 新稿仍要作者拍板。不在待确认位时 begin 返回 0、end 直接短路，零副作用。
    writer.begin_collab_rewrite(key)

    def _job():
        _res = None
        try:
            _res = writer.run_guided_rewrite(key, chapters=chapters,
                                             dimensions=dimensions, max_rounds=max_rounds)
            if _REWRITE_JOBS.get(key) == jid:
                _REWRITING[key] = {"running": False, "job": jid, "result": _res}
        except Exception as e:
            if _REWRITE_JOBS.get(key) == jid:
                _REWRITING[key] = {"running": False, "job": jid, "result": {"error": str(e)}}
        finally:
            writer.end_collab_rewrite(key, _res)
    threading.Thread(target=_job, daemon=True).start()
    return True

# ---------- v0.3.4：风格蒸馏引擎（粘贴文本 / 网址抓取 → 风格库）----------
@app.get("/api/styles")
def api_styles():
    return {"items": distill.list_styles()}

@app.get("/api/styles/{name}")
def api_style(name: str):
    c = distill.get_style(name)
    return c if c else JSONResponse({"error": "风格不存在"}, status_code=404)

@app.delete("/api/styles/{name}")
def api_style_delete(name: str):
    return distill.delete_style(name)

@app.post("/api/distill")
def api_distill(payload: dict):
    """{name, text?, urls?[], genre?, medium?}。粘贴 text 或抓 urls → 蒸馏成命名风格 → 存 styles/。

    medium 决定用哪套风格维度（小说/剧本/诗词/散文），空串按小说算。
    """
    name = re.sub(r'[\\/:*?"<>|\s]+', "", (payload.get("name") or "").strip())[:40]
    if not name:
        return JSONResponse({"error": "请给这个风格起个名字"}, status_code=400)
    corpus = (payload.get("text") or "").strip()
    urls = payload.get("urls") or []
    source = "粘贴文本"
    if not corpus and urls:
        parts = [t for t in (distill.fetch_url_text(u) for u in urls[:5]) if t]
        corpus = "\n".join(parts)
        source = "网址抓取: " + " ".join(str(u) for u in urls[:5])
        if len(corpus) < 300:
            return {"ok": False, "note": "网址抓到的正文太少（可能是 JS 渲染站或被反爬挡了）。请改用「粘贴文本」：把这部小说的几段内容复制进来再蒸馏。"}
    return distill.distill(corpus, name, (payload.get("genre") or "").strip(), source,
                            cfg=payload.get("cfg"), medium=payload.get("medium") or "")

# ---------- v0.3.4：自我进化（学习报告）----------
@app.get("/api/learn")
def api_learn():
    """自我进化引擎报告：写过的题材分布、各题材偏好（金手指/节奏/语言）、平均成书质量。"""
    return learn.profile()
@app.get("/api/library")
def api_library(sort: str = "updated", order: str = "desc", genre: str = "",
                status: str = "", q: str = "", medium: str = "", view: str = "active"):
    """view=active|archived|trash 三视图；旧前端用 status=archived 的写法继续兼容。"""
    if status == "archived" and view == "active":
        view = "archived"
    if view not in ("active", "archived", "trash"):
        view = "active"

    # v4.34.1：清扫「改名后复活」的幻影目录（一个任务两本书的历史损伤）。
    # 每进程只扫一次；rename_map 里别名源目录与目标并存的残留按安全条件清理。
    global _ZOMBIE_SWEPT
    if not _ZOMBIE_SWEPT:
        _ZOMBIE_SWEPT = True
        try:
            writer.sweep_rename_zombies()
        except Exception:
            pass

    everything = writer.library_all(include_archived=True)
    if view == "archived":
        base = [i for i in everything if i.get("archived") and not i.get("trashed")]
    elif view == "trash":
        base = [i for i in everything if i.get("trashed")]
    else:
        base = [i for i in everything if not i.get("archived") and not i.get("trashed")]

    items = list(base)
    if genre:
        items = [i for i in items if i["genre"] == genre]
    if status and status != "archived":
        if status == "passing":
            items = [i for i in items if i.get("passing") is True]
        elif status == "unrated":
            items = [i for i in items if i.get("quality") is None]
        elif status != view:
            items = [i for i in items if i["state"] == status or i["status_label"] == status]
    if q:
        ql = q.lower()
        items = [i for i in items if ql in (i["name"] or "").lower() or ql in (i["genre"] or "").lower()]
    if medium:
        items = [i for i in items if (i.get("medium") or "novel") == medium]

    # v5.9.3：统计随当前筛选（含搜索词）刷新；counts 仍是三视图的全量计数
    stats = writer.library_stats(items)
    counts = {
        "active": sum(1 for i in everything if not i.get("archived") and not i.get("trashed")),
        "archived": sum(1 for i in everything if i.get("archived") and not i.get("trashed")),
        "trash": sum(1 for i in everything if i.get("trashed")),
    }

    def _val(i):
        s = sort
        if s in ("created", "created_at"):
            return i.get("created_at") or ""
        if s in ("updated", "updated_at"):
            return i.get("updated_at") or i.get("created_at") or ""
        if s == "genre":
            return i.get("genre") or ""
        if s in ("progress", "completion"):
            return i.get("progress") or 0
        if s == "quality":
            return (i.get("quality") if i.get("quality") is not None else -1)
        if s in ("words", "total_words"):
            return i.get("total_words") or 0
        if s in ("chapters", "total"):
            return i.get("total") or 0
        if s == "status":
            return str(i.get("state"))
        return i.get("updated_at") or i.get("created_at") or ""
    items = sorted(items, key=_val, reverse=(order != "asc"))
    # v4.27.2：置顶项永远排最前（侧栏与作品库共用本接口）
    items.sort(key=lambda i: (not i.get("pinned"), i.get("pinned_at") or ""), reverse=False)
    items.sort(key=lambda i: not i.get("pinned"))   # 稳定排序：pinned 在前、其余保持原序
    facets = {"genres": sorted({i["genre"] for i in everything}),
              "mediums": sorted({i.get("medium") or "novel" for i in everything})}
    return {"items": items, "stats": stats, "counts": counts, "facets": facets,
            "sort": sort, "order": order,
            "filters": {"genre": genre, "status": status, "q": q, "medium": medium, "view": view}}

@app.get("/api/library/{key}")
def api_lib_item(key: str):
    """单作品元数据：前端冷启动只有 key，用它解析文体与进度。"""
    it = writer.library_item(key)
    if not it:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return it

@app.post("/api/library/{key}/pin")
def api_lib_pin(key: str, payload: dict = None):
    """v4.27.2：置顶/取消置顶。"""
    return writer.pin_book(key, bool((payload or {}).get("on", True)))

@app.post("/api/library/{key}/favorite")
def api_lib_favorite(key: str, payload: dict):
    return writer.set_meta(key, favorite=bool(payload.get("on", True)))

@app.post("/api/library/{key}/tags")
def api_lib_tags(key: str, payload: dict):
    return writer.set_meta(key, tags=payload.get("tags") or [])

@app.post("/api/library/{key}/archive")
def api_lib_archive(key: str, payload: dict):
    """归档 = 收进作品库「归档」页；与回收站互斥。"""
    return writer.archive_book(key, bool(payload.get("on", True)))

@app.post("/api/library/{key}/trash")
def api_lib_trash(key: str):
    """移入回收站：默认列表与侧栏都隐藏，可恢复。"""
    return writer.trash_book(key)

@app.post("/api/library/{key}/restore")
def api_lib_restore(key: str):
    return writer.restore_book(key)

def _after_book_gone(key: str):
    """v4.24.16：作品彻底删除后的运行期注册表清理——否则 PROJECT_INDEX 仍持有指向
    已删路径的 Project（缓存命中直接返回），queue_action 等写入路径会把已删目录
    连同空壳计划「复活」；活动流与并行/改写状态也要一并清。"""
    PROJECT_INDEX.pop(key, None)
    for reg in (_PARALLEL_RUNNING, _REWRITING, _RELEASE_RUNNING, _ONESHOT_RUNNING,
                _PARA_RW_RUNNING):
        try:
            reg.pop(key, None)
        except Exception:
            pass


@app.delete("/api/library/{key}/purge")
def api_lib_purge(key: str, confirm: str = ""):
    """彻底删除（不可逆）：confirm 必须与作品显示名完全一致。"""
    res = writer.purge_book(key, confirm)
    if not res.get("ok"):
        return JSONResponse(res, status_code=400)
    _after_book_gone(key)
    return res

@app.post("/api/library/{key}/rename")
def api_lib_rename(key: str, payload: dict):
    return writer.rename_book(key, (payload or {}).get("name", ""))

@app.delete("/api/library/{key}")
def api_lib_delete(key: str, hard: bool = False, confirm: str = ""):
    """默认软删=移入回收站；?hard=true 需同时给 confirm=作品名，才会彻底删除。"""
    if not hard:
        return writer.trash_book(key)
    res = writer.purge_book(key, confirm)
    if not res.get("ok"):
        return JSONResponse(res, status_code=400)
    _after_book_gone(key)
    return res

@app.post("/api/library/batch")
def api_lib_batch(payload: dict):
    keys = payload.get("keys") or []
    act = payload.get("action")
    allowed = {"archive", "unarchive", "trash", "delete", "restore", "favorite", "pin", "unpin", "purge"}
    if act not in allowed:
        return JSONResponse({"ok": False, "error": f"缺少或未知的批量操作：{act or '（空）'}",
                             "allowed": sorted(allowed)}, status_code=400)
    if not isinstance(keys, list) or not [k for k in keys if str(k or '').strip()]:
        return JSONResponse({"ok": False, "error": "批量操作需要至少一个作品 key"}, status_code=400)
    out = []
    for k in keys:
        if act == "archive":
            r = writer.archive_book(k, True)
        elif act == "unarchive":
            r = writer.archive_book(k, False)
        elif act in ("trash", "delete"):
            r = writer.trash_book(k)
        elif act == "restore":
            r = writer.restore_book(k)
        elif act == "favorite":
            writer.set_meta(k, favorite=True)
            r = {"ok": True}
        elif act == "pin":
            import datetime as _dt
            writer.set_meta(k, pinned=True, pinned_at=_dt.datetime.now().isoformat())
            r = {"ok": True}
        elif act == "unpin":
            writer.set_meta(k, pinned=False)
            r = {"ok": True}
        elif act == "purge":
            r = {"ok": False, "note": "彻底删除需逐条确认作品名"}
        else:
            r = {"ok": False, "note": f"未知操作 {act}"}
        out.append({"key": k, **r})
    return {"ok": True, "action": act, "results": out}

@app.get("/api/compare")
def api_compare(keys: str):
    ks = [k for k in keys.split(",") if k][:4]
    return {"items": [writer.library_item(k) for k in ks]}

@app.post("/api/rewrite")
def api_rewrite(payload: dict):
    key = payload.get("key")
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
    if _REWRITING.get(key, {}).get("running"):
        return {"ok": True, "running": True, "msg": "重写进行中，请稍候…"}
    _probe = _model_probe_error(proj)
    if _probe:
        return JSONResponse({"error": _probe, "code": "provider_down"}, status_code=400)
    # v4.41.4：单章重写默认最多 2 轮（旧默认 6 轮，模型连接一坏就白烧 6 次）
    _rounds = max(1, min(int(payload.get("max_rounds") or 2), 3))
    _start_rewrite(key, chapters=payload.get("chapters"), dimensions=payload.get("dimensions"),
                   max_rounds=_rounds)
    return {"ok": True, "running": True, "msg": "🔁 审查后定向重写中…（最多 2 轮，模型异常会立即停手）"}
