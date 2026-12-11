# -*- coding: utf-8 -*-
# app_sections/08_wizard_ops.py —— 由 app.py（v5.9.4 拆分，修复审查报告 D-13）切出。
# 本文件不是独立模块：由 app.py 的装配器按序 exec 到 app 模块的全局命名空间，
# 因此分片之间互相引用符号无需 import，tests 的 monkeypatch.setattr(app, ...) 仍然生效。
# 职责：v0.2.1 开书向导/书名选/放行门禁、v0.3 P3 定时任务、v0.3 P4 模型规则、v0.4 暂停/继续、v4.33.1 即时反馈、v5.8.0 人机共创、v0.4.1 书级对话记录。

# ---------- v0.2.1：开书向导 / 书名选 / 放行门禁 ----------
# v0.3 P2：题材×风格技能目录（16 题材 × 风格维度：金手指/基调/视角/节奏/语言/卷）
_ONB = {
    "genres": ["都市", "玄幻", "重生", "系统流", "穿越", "历史/民国", "军旅", "悬疑/刑侦", "末日", "科幻", "游戏", "职场", "现言", "古言/宫斗", "快穿", "恐怖/灵异"],
    "tones": ["爽文", "虐", "轻松", "暗黑", "复仇", "燃"],
    "sells": ["打脸", "逆袭", "反转", "金手指", "系统", "复仇", "升级", "打怪", "甜宠", "燃"],
    "perspectives": ["男主", "女主", "不限", "第一人称"],
    "chapter_options": [3, 5, 10, 20, 50],
    # v0.3 P2 风格技能维度（每项可填"自定义"）
    "style": {
        "金手指": ["系统面板", "重生预知", "空间/储物", "马甲扮猪吃虎", "悟性/顿悟", "无(纯剧情)", "自定义"],
        "基调": ["爽", "虐心", "热血", "轻松沙雕", "暗黑复仇", "治愈"],
        "节奏": ["快节奏(3章1转折)", "中节奏", "慢热(前3章铺垫)", "自定义"],
        "语言": ["口语爽利", "文白夹杂", "硬核细节", "轻松幽默", "克制内敛", "自定义"],
        # "卷" 已移除——由第二步「规模」决定，避免两处设置冲突（v4.12.9）
        # 默认技能（题材 → 推荐风格组合，可覆盖）
        "preset": {
            "都市": {"金手指": "马甲扮猪吃虎", "基调": "爽", "节奏": "快节奏(3章1转折)", "语言": "口语爽利"},
            "重生": {"金手指": "重生预知", "基调": "爽", "节奏": "快节奏(3章1转折)", "语言": "口语爽利"},
            "系统流": {"金手指": "系统面板", "基调": "燃", "节奏": "中节奏", "语言": "轻松幽默"},
            "玄幻": {"金手指": "悟性/顿悟", "基调": "热血", "节奏": "中节奏", "语言": "硬核细节"},
            "穿越": {"金手指": "重生预知", "基调": "轻松沙雕", "节奏": "慢热(前3章铺垫)", "语言": "文白夹杂"},
            "悬疑/刑侦": {"金手指": "无(纯剧情)", "基调": "暗黑复仇", "节奏": "中节奏", "语言": "硬核细节"},
            "古言/宫斗": {"金手指": "马甲扮猪吃虎", "基调": "爽", "节奏": "中节奏", "语言": "文白夹杂"},
            "快穿": {"金手指": "系统面板", "基调": "爽", "节奏": "快节奏(3章1转折)", "语言": "轻松幽默"},
        },
    },
}

@app.get("/api/onboarding")
def api_onboarding():
    d = writer._cfg_defaults()
    _ONB["defaults"] = {"release_gate": d.get("release_gate", True),
                        "pass_line": (d.get("validation") or {}).get("pass_line", 90),
                        "max_release_rounds": d.get("max_release_rounds", 3),
                        "title_count": d.get("title_count", 8),
                        "p5_pipeline": d.get("p5_pipeline", True)}
    plat = platforms.payload()
    _ONB["platforms"] = plat["platforms"]
    _ONB["platforms_disclaimer"] = plat["disclaimer"]
    _ONB["by_medium"] = medium_mod.wizard_payload({
        "genres": _ONB["genres"], "tones": _ONB["tones"], "perspectives": _ONB["perspectives"],
        "sells": _ONB["sells"], "style_presets": list((_ONB["style"].get("preset") or {})),
        "platforms": [{"value": p["key"], "label": p["label"], "desc": p.get("note") or ""}
                      for p in plat["platforms"]],
        "script_forms": [{"value": k, "label": v["label"], "desc": f"目标 {v['target_pages']} {v['unit']}"}
                         for k, v in script_writer.FORMS.items() if k != "custom"],
        "script_entry_paths": list(script_writer.ENTRY_PATHS.items()),
        "poetry_forms": list(poetry_writer.FORMS.items()),
        "prose_genres": list(prose_writer.GENRES.items()),
        "prose_operations": list(prose_writer.OPERATIONS.items()),
    })
    # v4.15.1：注入笔名选项（所有文体向导的 penname 字段用）
    _pen = _load_pennames()
    _ONB["pennames"] = _pen   # v4.15.6：向导按文体默认选中笔名用（by_medium）
    _pen_opts = [{"value": c.get("name", ""), "label": c.get("name", "")}
                 for c in _pen.get("list", [])]
    for med_sections in _ONB["by_medium"].values():
        if med_sections.get("basic"):
            for f in med_sections["basic"]:
                if f.get("key") == "penname":
                    f["options"] = _pen_opts
    # v4.13.0：注入每个文体的专属 Agent 词表（标签从 agents.AGENTS 取）。
    # v4.15.2 修复：原按 basic[0] 下标注入，笔名字段插入后踩空 → 改按 key 查找。
    from bot import agents as _ag
    for med, agent_names in medium_mod.MEDIUM_AGENTS_LABELS.items():
        _opts = [{"value": n, "label": _ag.AGENTS.get(n, {}).get("label", n)}
                 for n in agent_names]
        for _f in _ONB["by_medium"][med]["basic"]:
            if _f.get("key") == "agents":
                _f["options"] = _opts
                break
    return _ONB

def _plan_genre(proj):
    """从 02-写作计划.json 安全取 genre（brief/meta/顶层 任一），不存在返回 ''。"""
    plan = proj.plan() or {}
    brief = plan.get("brief") or {}
    meta = plan.get("meta") or {}
    return brief.get("genre") or plan.get("genre") or meta.get("genre") or ""

@app.get("/api/style")
def api_style_get(key: str):
    """v0.3 P2：取某书的题材×风格技能（style.json）。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    p = os.path.join(proj.path, "style.json")
    if os.path.exists(p):
        try:
            return {"key": key, "style": json.load(open(p, encoding="utf-8"))}
        except Exception:
            pass
    return {"key": key, "style": {"genre": _plan_genre(proj), "style": {}}}

@app.put("/api/style")
def api_style_put(payload: dict):
    """v0.3 P2：改某书的题材×风格技能 → 写 style.json（后续 craft 注入用）。"""
    key = payload.get("key") or ""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    st = {"genre": _plan_genre(proj) or payload.get("genre") or "",
          "style": payload.get("style") or {}}
    atomic_write_json(os.path.join(proj.path, "style.json"), st)
    return {"ok": True, "style": st}

# ---------- v0.3 P3：定时任务 调度器 + /api/schedule（默认关；每 60s 巡检到期批次） ----------
@app.get("/api/schedule")
def api_sched_list():
    return {"schedules": writer.load_schedules()}

@app.post("/api/schedule")
def api_sched_set(payload: dict):
    key = payload.get("key") or ""
    if not _get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    d = writer.load_schedules(); now = time.time()
    cur = d.get(key, {})
    enabled = bool(payload.get("enabled", cur.get("enabled", False)))
    iv = int(payload.get("interval_days", cur.get("interval_days", 7)))
    per = int(payload.get("per_run", cur.get("per_run", 10)))
    d[key] = {"enabled": enabled, "interval_days": iv, "per_run": per,
              "next_run": (now + iv * 86400) if enabled else cur.get("next_run"),
              "last_run": cur.get("last_run"), "last_note": cur.get("last_note")}
    writer.save_schedules(d)
    return {"ok": True, "schedules": d}

def _scheduler_tick():
    d = writer.load_schedules(); now = time.time(); changed = False
    for key, s in list(d.items()):
        if not s.get("enabled"):
            continue
        if s.get("next_run") and now < float(s["next_run"]):
            continue
        proj = _get_project(key)
        if not proj:
            continue
        try:
            plan = proj.plan()
        except Exception:
            continue
        if not plan:
            # v4.7.1 修复：定时记录指向的书若「计划文件缺失或已损坏」（plan() 返回 None），
            # 原先直接 plan.get("status") 抛 AttributeError，被 _scheduler_loop 的
            # `except Exception: pass` 静默吞掉 —— 一条坏记录会拖死整轮调度，
            # 其它健康的定时书从此永不触发，且日志里看不到任何异常。
            s["last_note"] = "作品计划缺失或已损坏，跳过本次"; changed = True
            continue
        if plan.get("status") == "completed":
            s["enabled"] = False; s["last_note"] = "已成书，自动停用"; changed = True; continue
        if getattr(proj, "running", False):
            continue
        n = int(s.get("per_run", 10))
        if writer.start_writing_batch(proj, n):
            s["next_run"] = now + int(s.get("interval_days", 7)) * 86400
            s["last_run"] = now; s["last_note"] = f"⏱ 定时写 {n} 章"; changed = True
    if changed:
        writer.save_schedules(d)

def _scheduler_loop():
    while True:
        try:
            _scheduler_tick()
        except Exception as e:
            # v4.7.1：原先是 `except Exception: pass`，调度器一旦异常停摆，日志里
            # 看不到任何痕迹，用户只表现为「定时写作怎么不跑了」。现在留一行可排查的告警。
            _trace("scheduler-error", err=repr(e)[:200])
        time.sleep(60)

# ---------- v0.3 P4：模型规则引擎 /api/model_rules ----------
@app.get("/api/model_rules")
def api_model_rules():
    from bot import model_rules
    try:
        prov, model = providers.resolve()
    except Exception:
        prov, model = {}, ""
    prov = dict(prov or {}); prov.setdefault("model", model)
    rules = model_rules.effective_rules(prov, model_rules.load_overrides())
    return {"vendor": model_rules.detect_vendor(prov.get("base_url", "")), "rules": rules,
            "provider": {"id": prov.get("id"), "name": prov.get("name"), "model": prov.get("model")},
            "overrides": model_rules.load_overrides()}

@app.post("/api/model_rules")
def api_model_rules_set(payload: dict):
    """通用/自由配置：存 override（context/max_tokens/rpm/tpm/backoff_base/call_gap/extra_body）。"""
    from bot import model_rules
    ovr = model_rules.load_overrides()
    ovr.update({k: v for k, v in payload.items() if v not in (None, "")})
    model_rules.save_overrides(ovr)
    return {"ok": True, "overrides": ovr}

@app.get("/api/usage")
def api_usage(key: str = ""):
    """v0.3.x：token 账本。带 key=单本；不带=全局合计。"""
    gpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), "usage_global.json")
    g = {}
    if os.path.exists(gpath):
        try:
            g = json.load(open(gpath, encoding="utf-8"))
        except Exception:
            g = {}
    if key:
        proj = _get_project(key)
        if not proj:
            return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
        u = llm.read_usage(os.path.basename(proj.path))
        used, cap = int(u.get("total_tokens") or 0), llm.budget_tokens()
        return {"key": key, "usage": u, "global": g, "budget": cap,
                "remaining": (max(0, cap - used) if cap else None), "exceeded": bool(cap and used >= cap)}
    return {"key": "", "usage": {}, "global": g, "budget": llm.budget_tokens()}


@app.get("/api/llm-calls")
def api_llm_calls(limit: int = 50):
    """结构化 LLM 调用日志（不含 prompt/密钥），用于排查慢调用与花费。"""
    return {"items": llm.recent_calls(limit)}


@app.get("/api/settings")
def api_settings():
    d = llm._global_defaults()
    val = d.get("validation") or {}
    mode = "off" if val.get("enabled") is False else ("auto" if val.get("mode") == "autofix" else "report")
    return {"quality_mode": mode, "token_budget": llm.budget_tokens(),
            "lorebook": bool(d.get("lorebook", True)), "llm_trace": bool(d.get("llm_trace", True)),
            "call_gap": d.get("call_gap", 2), "max_global_agents": d.get("max_global_agents", 4),
            "chat_context_limit": chatsum.load_limit(),
            "chat_auto_compress": chatsum.compress_enabled(),
            "supervisor_autonomy": str(d.get("supervisor_autonomy") or "guarded"),
            "score_provider_id": d.get("score_provider_id", ""),
            "score_model": d.get("score_model", "")}


@app.post("/api/settings")
def api_settings_save(payload: dict):
    """收口关键开关：审稿强度、token 预算、Lorebook 检索、调用日志、对话压缩。"""
    cf = os.path.join(ROOT, "config.json")
    before = api_settings()   # v4.19.0：留存旧值，保存后对比差异写系统日志
    try:
        cfg = json.load(open(cf, encoding="utf-8")) if os.path.exists(cf) else {}
    except Exception:
        cfg = {}
    d = cfg.setdefault("defaults", {})
    if "quality_mode" in payload:
        qm = str(payload.get("quality_mode"))
        if qm not in ("off", "report", "auto"):
            return JSONResponse({"error": "quality_mode 只能是 off/report/auto"}, status_code=400)
        v = d.setdefault("validation", {})
        v["enabled"] = qm != "off"
        v["mode"] = "autofix" if qm == "auto" else "report"
    if "token_budget" in payload:
        try:
            d["token_budget"] = max(0, int(payload.get("token_budget") or 0))
        except (TypeError, ValueError):
            return JSONResponse({"error": "token_budget 必须是整数"}, status_code=400)
    if "lorebook" in payload:
        d["lorebook"] = bool(payload.get("lorebook"))
    if "llm_trace" in payload:
        d["llm_trace"] = bool(payload.get("llm_trace"))
    if "chat_context_limit" in payload:
        v = str(payload.get("chat_context_limit") or "").lower()
        if v not in chatsum.CONTEXT_LIMITS:
            return JSONResponse({"error": "chat_context_limit 只能是 200k/400k/500k/1m"}, status_code=400)
        d["chat_context_limit"] = v
    if "chat_auto_compress" in payload:
        d["chat_auto_compress"] = bool(payload.get("chat_auto_compress"))
    # v4.26.0：总编辑自动化程度（guarded=低自动：结构级重规划找用户确认；auto=全自动）
    if "supervisor_autonomy" in payload:
        v = str(payload.get("supervisor_autonomy") or "guarded").strip().lower()
        if v not in ("guarded", "auto"):
            return JSONResponse({"error": "supervisor_autonomy 只能是 guarded/auto"}, status_code=400)
        d["supervisor_autonomy"] = v
    # v4.18.0：评分专用模型（空 = 跟随创作模型）
    if "score_provider_id" in payload:
        d["score_provider_id"] = str(payload.get("score_provider_id") or "").strip()[:60]
    if "score_model" in payload:
        d["score_model"] = str(payload.get("score_model") or "").strip()[:80]
    atomic_write_json(cf, cfg)
    after = api_settings()
    changed = {k: {"旧值": before.get(k), "新值": after.get(k)}
               for k in payload if k in before and before.get(k) != after.get(k)}
    if changed:
        syslog_mod.log_event("settings", "修改设置", changed,
                             "修改设置：" + "、".join(changed.keys()))
    return api_settings()


# v4.15.1：作者笔名管理（全局默认 + 多笔名 + 按文体默认笔名）
_PENNAME_CFG_KEY = "pennames"


def _load_pennames() -> dict:
    cf = os.path.join(ROOT, "config.json")
    try:
        cfg = json.load(open(cf, encoding="utf-8")) if os.path.exists(cf) else {}
    except Exception:
        cfg = {}
    d = cfg.setdefault(_PENNAME_CFG_KEY, {})
    return {
        "list": d.get("list") or [],
        "default": d.get("default") or "",
        "by_medium": d.get("by_medium") or {},
    }


def _save_pennames(pennames: dict) -> dict:
    cf = os.path.join(ROOT, "config.json")
    try:
        cfg = json.load(open(cf, encoding="utf-8")) if os.path.exists(cf) else {}
    except Exception:
        cfg = {}
    cfg.setdefault(_PENNAME_CFG_KEY, {}).update(pennames or {})
    atomic_write_json(cf, cfg)
    syslog_mod.log_event("penname", "保存笔名",
                         {"count": len(pennames.get("list") or []), "default": pennames.get("default") or ""},
                         f"保存笔名配置（{len(pennames.get('list') or [])} 个笔名）")
    return _load_pennames()


@app.post("/api/pennames/save")
def api_pennames_save(payload: dict):
    """保存笔名配置：{list:[{name,desc,medium_default?}], default: name}"""
    list_raw = payload.get("list")
    if not isinstance(list_raw, list):
        return JSONResponse({"error": "list 必须是数组"}, status_code=400)
    cleaned = []
    for item in list_raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:40]
        if not name:
            continue
        cleaned.append({"name": name, "desc": str(item.get("desc") or "").strip()[:200],
                        "medium_default": str(item.get("medium_default") or "")})
    default = str(payload.get("default") or "").strip()[:40]
    # 默认笔名必须在列表内（或为空）
    if default and not any(c["name"] == default for c in cleaned):
        default = ""
    # v4.15.6：按文体默认笔名（{medium: name}，name 必须在列表内或为空）
    by_medium_raw = payload.get("by_medium")
    by_medium = {}
    if isinstance(by_medium_raw, dict):
        from bot import medium as _med_mod
        for med, name in by_medium_raw.items():
            med = str(med).strip()
            name = str(name or "").strip()[:40]
            if med in _med_mod.MEDIUMS and (not name or any(c["name"] == name for c in cleaned)):
                by_medium[med] = name
    saved = _save_pennames({"list": cleaned, "default": default, "by_medium": by_medium})
    return {"ok": True, **saved}


@app.get("/api/pennames")
def api_pennames():
    """获取笔名配置：{list:[{name,desc,medium_default?}], default: name}"""
    return _load_pennames()


@app.post("/api/pennames/delete")
def api_pennames_delete(payload: dict):
    name = str(payload.get("name") or "").strip()
    saved = _load_pennames()
    saved["list"] = [c for c in saved["list"] if c.get("name") != name]
    if saved.get("default") == name:
        saved["default"] = saved["list"][0]["name"] if saved["list"] else ""
    _save_pennames(saved)
    syslog_mod.log_event("penname", "删除笔名", {"name": name}, f"删除笔名「{name}」")
    return {"ok": True, **saved}

@app.get("/api/titles")
def api_titles(key: str):
    """只读返回书名候选；候选项由 /api/create 的后台规划生成，避免轮询时反复触发 LLM。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    plan = proj.plan() or {}
    meta = plan.get("meta") or {}
    return {"key": key, "candidates": meta.get("title_candidates") or [],
            "selected": meta.get("selected_title"),
            "planning_running": bool(meta.get("planning_running")),
            "status": plan.get("status"), "error": meta.get("error")}

@app.post("/api/pick-title")
def api_pick_title(payload: dict):
    key = payload.get("key"); title = (payload.get("title") or "").strip()
    proj = _get_project(key)
    if not proj or not title:
        return JSONResponse({"error": "项目或书名无效"}, status_code=400)
    newbase = writer.pick_title(key, title)
    PROJECT_INDEX.pop(key, None)
    # v5.5：换 key 必须换会话——所有绑着旧 key 的会话立即重绑到新 key，
    # 否则用户选完书名还在旧会话里说话（writer.pick_title 只改磁盘不动会话）。
    if newbase and newbase != key:
        for _sess in SESSIONS.values():
            if _sess.get("project") == key:
                _sess["project"] = newbase
    return {"ok": True, "key": newbase, "title": title}

_RELEASE_RUNNING = {}
_RELEASE_LOCK = threading.Lock()  # v4.7.1：放行门禁去重锁（见 api_release 的 TOCTOU 修复）

@app.post("/api/release")
def api_release(payload: dict):
    key = payload.get("key")
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    # v4.7.1 修复 TOCTOU：原先「检查是否已在跑」和「置位 running」之间隔着 jobs.run()
    # （它立刻起后台线程），实测 8 个并发点击会全部通过检查、真的执行 8 次放行门禁
    # ——重复烧 token，且多个线程并发改写同一批章节文件。
    # 现在检查与置位在同一个锁临界区内完成，且置位先于任务启动。
    with _RELEASE_LOCK:
        if (_RELEASE_RUNNING.get(key) or {}).get("running"):
            return {"ok": True, "running": True, "msg": "放行门禁进行中…"}
        _RELEASE_RUNNING[key] = {"running": True, "started_at": int(time.time()), "job_id": None}

    def _run_gate():
        prev_started = (_RELEASE_RUNNING.get(key) or {}).get("started_at")
        try:
            res = writer.run_release_gate(key)
        except Exception as e:
            # v4.7.1：门禁本身抛异常时也必须解除标记，否则该书永久卡在「进行中」，
            # 之后每次点击都会被上面的检查短路，用户只能重启服务。
            with _RELEASE_LOCK:
                _RELEASE_RUNNING[key] = {"running": False, "started_at": prev_started,
                                         "result": {"error": str(e)[:300]}}
            raise
        with _RELEASE_LOCK:
            _RELEASE_RUNNING[key] = {"running": False, "started_at": prev_started, "result": res}
        return res

    try:
        job = jobs.run("release_gate", _run_gate, key=key, title="放行门禁")
    except Exception as e:
        with _RELEASE_LOCK:
            _RELEASE_RUNNING.pop(key, None)
        return JSONResponse({"error": f"放行任务启动失败：{e}"}, status_code=500)
    with _RELEASE_LOCK:
        if _RELEASE_RUNNING.get(key):
            _RELEASE_RUNNING[key]["job_id"] = job["id"]
    return {"ok": True, "running": True, "msg": "🔓 放行门禁中（自动带要求重写到 ≥90，约几分钟）…"}

@app.get("/api/release-log")
def api_release_log(key: str):
    try:
        p = os.path.join(writer._project_dir(key), "14-质量报告.md")
    except ValueError:
        return JSONResponse({"error": "作品 key 非法"}, status_code=400)
    r = _RELEASE_RUNNING.get(key) or {}
    running = bool(r.get("running"))
    res = r.get("result")
    gate = ""
    if os.path.exists(p):
        t = open(p, encoding="utf-8").read()
        i = t.find("## 放行判定")
        gate = t[i:] if i >= 0 else ""
    return {"running": running, "result": res, "gate": gate}

# ---------- v0.4：暂停 / 继续 / 读者即时指令（像 Agent 聊天一样随时控）----------
def _nonnovel_set_paused(key, paused: bool) -> bool:
    """v4.20.0：非小说文体通用暂停位——直接写 plan.meta.paused，
    各引擎在步骤/章间检查该位后自停（剧本引擎原生支持，其余本次补齐）。
    v4.32.3：改为按 _nonnovel_module(key) 精确定位引擎。旧实现遍历 8 个引擎，
    而各引擎的 get_project() 大多只判断「目录存在」，第一个 script_writer 就会
    命中任意作品，并在小说目录里凭空写出一份只有 paused 的「剧本计划.json」。"""
    mod = _nonnovel_module(key)
    if mod is None:
        return False
    gp = getattr(mod, "get_project", None)
    if not callable(gp):
        return False
    try:
        proj = gp(key)
    except Exception:
        return False
    if proj is None:
        return False
    try:
        with proj.lock:
            pl = proj.plan() or {}
            if not pl:
                return False
            meta = pl.setdefault("meta", {})
            meta["paused"] = bool(paused)
            if paused:
                meta["pausedReason"] = "pause_requested"
                if pl.get("status") in ("in_progress", "writing", "planning"):
                    pl["status"] = "paused"
            else:
                if meta.get("pausedReason") == "pause_requested":
                    meta.pop("pausedReason", None)
                if pl.get("status") == "paused":
                    pl["status"] = "in_progress"
            proj.save_plan(pl)
            return True
    except Exception:
        return False


# 兼容旧调用点；v4.32.3 起一律走 _nonnovel_module()（按内容判文体，不只认前缀）。
_NONNOVEL_PREFIXES = ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_")


def _is_nonnovel(key) -> bool:
    return _nonnovel_module(key) is not None


def _is_adapted_key(key) -> bool:
    """是不是「由小说全书改编」的短剧（有 adaptedFrom）。

    这类作品只能走 drama_adapter 的集级引擎：按场批量写会把整集稿写成
    场次骨架（用户实测第 21 集 6410 字被打成 483 字）。
    """
    try:
        sp = script_writer.get_project(key)
        if sp is None:
            return False
        return script_writer.is_adapted_drama(sp.plan() or {})
    except Exception:
        return False


# ---------------------------------------------------------------- v4.33.1 即时反馈
# 用户实拍：点「继续」后界面一动不动，30 秒后才开写，中途像卡死。根因是「点击
# 到第一个字」之间没有任何可观测事实。这里给所有文体一套统一的作业登记：
# 接口在起线程前先登记并写一条项目日志，前端据此立刻显示「谁在工作、做了什么」。

_JOB_WORKER = {
    "novel": ("writer", "小说引擎"),
    "script": ("script_writer", "剧本引擎"),
    "poetry": ("poetry_writer", "诗词引擎"),
    "prose": ("prose_writer", "散文引擎"),
    "thesis": ("thesis_writer", "论文引擎"),
    "children": ("children_writer", "儿童文学引擎"),
    "news": ("news_writer", "新闻稿引擎"),
    "copy": ("copy_writer", "文案引擎"),
    "other": ("other_writer", "创作引擎"),
}


def _job_worker(key) -> tuple[str, str]:
    """(worker_id, 中文名)：让前端能具体说「剧本引擎正在写第 3/50 集」。"""
    try:
        med = writer.medium_of_key(key)
    except Exception:
        med = ""
    return _JOB_WORKER.get(med, ("engine", "创作引擎"))


def _job_project(key):
    """按文体取项目对象（小说 Project 或各文体 Project）；用于写启动日志。"""
    try:
        med = writer.medium_of_key(key)
    except Exception:
        med = ""
    if med in ("", "novel"):
        p = _get_project(key)
        if p is not None:
            return p
    mod = _nonnovel_module(key)
    gp = getattr(mod, "get_project", None) if mod is not None else None
    if callable(gp):
        try:
            return gp(key)
        except Exception:
            return None
    return None


def _job_log(key, msg: str) -> None:
    """把「已收到指令」写进项目运行日志——前端日志带因此立刻有变化，不是死界面。"""
    p = _job_project(key)
    log = getattr(p, "log", None) if p is not None else None
    if callable(log):
        try:
            log(msg)
        except Exception:
            pass


def _job_start(key, *, kind: str, detail: str, worker: str = "",
               worker_label: str = "", total: int = 0, done: int = 0) -> dict:
    """登记作业 + 立即写日志。必须在起线程**之前**调用，保证接口返回即有事实。"""
    wid, wlabel = _job_worker(key)
    row = livejob.begin(key, kind=kind, worker=worker or wid,
                        worker_label=worker_label or wlabel,
                        detail=detail, total=total, done=done)
    _job_log(key, f"▶ {detail}")
    return row


def _job_fail(key, detail: str) -> dict:
    """失败也要留一条带结论的登记——前端据此说「没有可继续的任务」而不是静默。"""
    wid, wlabel = _job_worker(key)
    livejob.begin(key, kind="resume", worker=wid, worker_label=wlabel, detail=detail)
    return livejob.finish(key, ok=False, detail=detail)


def _job_done(key, detail: str) -> dict:
    """「没有活要干」也是一种结论：显式告诉用户，而不是让按钮空转。"""
    wid, wlabel = _job_worker(key)
    livejob.begin(key, kind="resume", worker=wid, worker_label=wlabel, detail=detail)
    return livejob.finish(key, ok=True, detail=detail)


def _job_payload(key, payload, *, started=None):
    """给业务返回体补上统一字段：started / job（前端一套 UI 适配所有文体）。"""
    if isinstance(payload, dict):
        payload.setdefault("key", key)
        row = livejob.get(key)
        if row:
            payload.setdefault("job", row)
        if started is not None:
            payload.setdefault("started", bool(started))
    return payload


def _medium_running(key) -> bool:
    """该项目此刻是否真的在跑（作业自愈用：线程异常退出时收口登记）。"""
    try:
        if writer.pipeline_running(key):
            return True
        med = writer.medium_of_key(key)
        if med in ("", "novel"):
            p = _get_project(key)
            return bool(p and p.status().get("running"))
        mod = _nonnovel_module(key)
        gp = getattr(mod, "get_project", None) if mod is not None else None
        if not callable(gp):
            return False
        p = gp(key)
        if p is None:
            return False
        st = p.status() or {}
        return bool(st.get("running"))
    except Exception:
        return False


@app.post("/api/pause")
def api_pause(payload: dict):
    key = payload.get("key")
    if _is_nonnovel(key):
        if not _nonnovel_set_paused(key, True):
            return JSONResponse({"error": "项目不存在或该文体不支持暂停"}, status_code=404)
        livejob.update(key, phase="pausing", detail="暂停请求已发出，当前步骤做完即停…")
        return _job_payload(key, {"ok": True, "msg": "⏸ 暂停请求已发出：当前步骤做完即停",
                "running": True, "paused": True, "state": "in_progress"})
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    ok = writer.pause_book(key)
    st = proj.status()
    if ok:
        livejob.update(key, phase="pausing", detail="暂停请求已发出，当前章节写完即停…")
    return _job_payload(key, {"ok": ok,
            "msg": "⏸ 已暂停（下一检查点停，停在当前进度）" if ok else "无法暂停",
            "running": st.get("running"), "paused": st.get("paused"), "state": st.get("state")})

@app.post("/api/resume")
def api_resume(payload: dict):
    key = payload.get("key")
    if _is_nonnovel(key):
        # v4.32.3：改编生成的剧本 key 是「<小说key>-短剧」，没有 s_ 前缀。
        # 旧版只认前缀 → 落到 writer.resume_task() 找小说任务档案 →
        # 「无法继续，没有未完成的任务」。现在按计划文件认文体，走剧本引擎断点恢复。
        _nonnovel_set_paused(key, False)
        return api_continue({"key": key})
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    # v4.22.2：「继续」按任务档案恢复上次那件事（写作/重写/补评分），而不是一律当写作
    try:
        r = writer.resume_task(key)
    except Exception as e:
        r = {"ok": False, "text": f"恢复失败：{e}"}
    st = proj.status()
    ok = bool(r.get("ok"))
    if ok:
        # v4.33.1：接口返回前就登记「谁在工作」并写项目日志——点下去界面立刻有反馈
        detail = f"{r.get('text') or '正在恢复创作'}…"
        _job_start(key, kind=str(r.get("kind") or "resume"), detail=detail,
                   total=int(st.get("total") or 0), done=int(st.get("done") or 0))
    else:
        _job_fail(key, f"无法继续：{r.get('text') or '无可用断点'}")
    return _job_payload(key, {"ok": ok,
            "msg": f"▶ {r.get('text')}…" if ok else f"无法继续（{r.get('text') or '无可用断点'}）",
            "kind": r.get("kind") or "",
            "running": st.get("running"), "paused": st.get("paused"), "state": st.get("state")},
            started=ok)

# ---------- v5.8.0：人机共同创作模式（逐章确认）——设置页「高级 → 创作模式」数据源 ----------

@app.get("/api/collab-review")
def api_collab_review_get(key: str):
    """读本书逐章确认开关与待确认位（纯读、零 LLM）。"""
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    plan = proj.plan() or {}
    meta = plan.get("meta") or {}
    return {"ok": True, "key": key,
            "enabled": bool(meta.get("collab_review")),
            "paused": bool(meta.get("paused")),
            "awaiting": writer.collab_awaiting_key(key),
            "state": plan.get("status") or "",
            "done": len([c for c in (plan.get("chapters") or [])
                         if c.get("status") == "completed"]),
            "total": len(plan.get("chapters") or [])}


@app.post("/api/collab-review")
def api_collab_review_set(payload: dict):
    """切换本书逐章确认（collab_review）。只落 plan.meta，不动运行线程——
    与极速开关同款动态语义：写作循环每章检查点实时读盘，下一章即生效。"""
    key = str(payload.get("key") or "")
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    enabled = bool(payload.get("enabled"))
    plan = proj.plan() or {}
    if not plan:
        return JSONResponse({"error": "该书还没有写作计划（等规划完成后再设置创作模式）"},
                            status_code=400)
    plan.setdefault("meta", {})["collab_review"] = enabled
    proj.save_plan(plan)
    proj.log("🤝 协作模式已开启：每章写完暂停等作者确认（说「继续」采用并写下一章）"
             if enabled else "⚡ 协作模式已关闭：回到自动连续写作，不再逐章停下")
    _awaiting = writer.collab_awaiting_key(key)
    _resumed = False
    if not enabled and _awaiting:
        st = proj.status()
        # 与总编辑 collab_mode(enabled=false) 同款语义：关闭 = 不想再停，
        # 正停着的待确认章视为放行，直接续写余下章节。
        if not st.get("running") and writer.resume_book(key):
            _awaiting = 0
            _resumed = True
    return {"ok": True, "key": key, "enabled": enabled, "awaiting": _awaiting,
            "resumed": _resumed,
            "msg": ("已关闭逐章确认：正停着的待确认章视为已确认，继续写作" if _resumed else
                    "已开启逐章确认：每章写完会停下等你把关" if enabled else
                    "已关闭逐章确认：回到自动连续写作")}


@app.post("/api/queue")
def api_queue(payload: dict):
    key = payload.get("key")
    text = (payload.get("text") or "").strip()
    immediate = bool(payload.get("immediate"))
    if not _get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    ok = writer.queue_msg(key, text, immediate)
    return {"ok": ok, "items": writer.pending_queue(key)}

@app.get("/api/queue")
def api_queue_get(key: str):
    return {"items": writer.pending_queue(key)}


@app.post("/api/queue/action")
def api_queue_action(payload: dict):
    key = payload.get("key")
    try:
        index = int(payload.get("index", 0))
    except (ValueError, TypeError):
        index = 0
    action = payload.get("action", "")
    if not _get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    items = writer.queue_action(key, index, action)
    return {"ok": True, "items": items, "msg": "已移除" if action == "remove" else "已标记立即生效"}


# ===== v0.4.1：每本书独立的对话记录（会话隔离，点击书只显示它自己的聊天）=====
def _bkchat_path(key: str):
    try:
        return os.path.join(writer._project_dir(key), "chat.json")
    except ValueError:
        return None


@app.get("/api/bkchat")
def api_bkchat_get(key: str = ""):
    if not key:
        return {"messages": []}
    p = _bkchat_path(key)
    if not p:
        return JSONResponse({"error": "作品 key 非法"}, status_code=400)
    if not os.path.exists(p):
        return {"messages": []}
    try:
        return {"messages": json.loads(open(p, encoding="utf-8").read())}
    except Exception:
        return {"messages": []}


@app.post("/api/bkchat")
def api_bkchat_post(payload: dict):
    key = payload.get("key", ""); who = payload.get("who", "user")
    text = (payload.get("text") or "").strip()
    if not key or not text:
        return {"ok": False}
    if not _get_project(key):
        return JSONResponse({"ok": False, "error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    p = _bkchat_path(key)
    msgs = []
    if os.path.exists(p):
        try:
            msgs = json.loads(open(p, encoding="utf-8").read())
        except Exception:
            msgs = []
    # 采用前端传来的 ts（前端拿它标反馈按钮）；缺失/异常时才用服务器时间
    now_ms = int(time.time() * 1000)
    try:
        ts = int(payload.get("ts") or 0)
    except (ValueError, TypeError):
        ts = 0
    if ts <= 0 or ts > now_ms + 86400_000:
        ts = now_ms
    while any(m.get("ts") == ts for m in msgs):
        ts += 1
    msgs.append({"who": who, "text": text, "ts": ts})
    # 每本书只保留最近 400 条，防止无限膨胀
    os.makedirs(os.path.dirname(p), exist_ok=True)
    atomic_write_text(p, json.dumps(msgs[-400:], ensure_ascii=False))
    return {"ok": True, "count": len(msgs), "ts": ts}


@app.post("/api/bkchat/{key}/feedback")
def api_bkchat_feedback(key: str, payload: dict):
    """v1.3：对某条 AI 回复打分（DSH 式 👍/👎/有问题），写入 chat.json 对应消息 +
    汇入反馈账本（设置→学习报告展示，自我改进素材）。
    payload: {ts, rating: "up"|"down"|"issue", note?}"""
    p = _bkchat_path(key)
    if not p:
        return JSONResponse({"error": "作品 key 非法"}, status_code=400)
    if not os.path.exists(p):
        return JSONResponse({"error": "该作品还没有对话记录"}, status_code=404)
    ts = int(payload.get("ts") or 0)
    rating = payload.get("rating")
    if rating not in ("up", "down", "issue"):
        return JSONResponse({"error": "rating 必须是 up/down/issue"}, status_code=400)
    try:
        msgs = json.loads(open(p, encoding="utf-8").read())
    except Exception:
        return JSONResponse({"error": "对话记录损坏"}, status_code=500)
    hit = None
    for m in msgs:
        if m.get("ts") == ts and m.get("who") == "bot":
            m["feedback"] = {"rating": rating, "note": (payload.get("note") or "").strip()[:500],
                             "at": int(time.time() * 1000)}
            hit = m
            break
    if not hit:
        return JSONResponse({"error": "未找到该条回复"}, status_code=404)
    atomic_write_text(p, json.dumps(msgs[-400:], ensure_ascii=False))
    try:
        fb_path = os.path.join(writer.PROJECTS_DIR, "_feedback.json")
        fb = json.load(open(fb_path, encoding="utf-8")) if os.path.exists(fb_path) else {"total": 0, "up": 0, "down": 0, "issue": 0, "notes": []}
        fb["total"] = int(fb.get("total") or 0) + 1
        fb[rating] = int(fb.get(rating) or 0) + 1
        if payload.get("note"):
            fb.setdefault("notes", []).append({"key": key, "note": (payload.get("note") or "")[:200],
                                               "rating": rating, "at": int(time.time() * 1000)})
            fb["notes"] = fb["notes"][-50:]
        atomic_write_json(fb_path, fb, indent=1)
    except Exception:
        pass
    return {"ok": True, "rating": rating}


@app.post("/api/bkchat/{key}/branch")
def api_bkchat_branch(key: str, payload: dict):
    """v1.3：从某条消息分支（DSH 式）：以该消息为界另存分支文件，主对话保留并标记。
    payload: {ts}"""
    p = _bkchat_path(key)
    if not p:
        return JSONResponse({"error": "作品 key 非法"}, status_code=400)
    if not os.path.exists(p):
        return JSONResponse({"error": "该作品还没有对话记录"}, status_code=404)
    ts = int(payload.get("ts") or 0)
    try:
        msgs = json.loads(open(p, encoding="utf-8").read())
    except Exception:
        return JSONResponse({"error": "对话记录损坏"}, status_code=500)
    idx = next((i for i, m in enumerate(msgs) if m.get("ts") == ts), None)
    if idx is None:
        return JSONResponse({"error": "未找到该条消息"}, status_code=404)
    branch_id = f"b{int(time.time())}"
    bp = os.path.join(os.path.dirname(p), f"chat-{branch_id}.json")
    os.makedirs(os.path.dirname(bp), exist_ok=True)
    atomic_write_text(bp, json.dumps(msgs[:idx + 1], ensure_ascii=False))
    for m in msgs:
        if m.get("ts") == ts:
            m["branched"] = branch_id
            break
    atomic_write_text(p, json.dumps(msgs[-400:], ensure_ascii=False))
    return {"ok": True, "branch_id": branch_id, "messages": idx + 1}


@app.get("/api/feedback")
def api_feedback_list_compat(key: str = "", medium: str = "", stage: str = "", limit: int = 100):
    """v4.24.16 修复路由遮蔽：app.py 与 bot/v2api.py 各注册了一个 GET /api/feedback——
    FastAPI 先注册者赢，v2api 的列表版（items/summary/focus，evolution.js 的
    feedbackList 消费）永远不可达，前端只能拿到这里的 stats 形状靠容错降级。
    现在这里直接转发给 feedback 模块的完整实现；stats 形状保留在 v.notes 里向后兼容。"""
    from bot import feedback as _fb
    try:
        items = _fb.list_feedback(key, medium, stage, min(max(int(limit), 1), 500))
        summary = _fb.aggregate()
        return {"ok": True, "items": items, "summary": summary,
                "total": summary.get("total", 0), "up": summary.get("up", 0),
                "down": summary.get("down", 0), "issue": summary.get("issue", 0),
                "notes": items}
    except Exception:
        fb_path = os.path.join(writer.PROJECTS_DIR, "_feedback.json")
        if os.path.exists(fb_path):
            try:
                return json.load(open(fb_path, encoding="utf-8"))
            except Exception:
                pass
        return {"total": 0, "up": 0, "down": 0, "issue": 0, "notes": []}

@app.get("/api/status")
def api_status(key: str):
    _req_key = key
    # v5.5：改名别名跳转——选书名后旧 key 的请求解析到 canonical key，
    # 并随返回体带回 followed_from。注释里写了多年的「前端旧请求自动跳转」
    # 此前只做了一半（_get_project 兜底），前端从未接到跳转信号；
    # 现在这两个字段（key=canonical + followed_from=请求 key）就是跳转依据。
    try:
        _rk = writer.resolve_key(_req_key or "")
    except Exception:
        _rk = _req_key
    if _rk and _rk != _req_key:
        try:
            if os.path.isdir(writer._project_dir(_rk)):
                key = _rk
        except Exception:
            pass
    proj = _get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    # v3.1.0：validating/releasing 且线程已死 → 立即恢复，前端不再永远转圈
    try:
        writer.recover_stale_book(key, live_proj=proj)
    except Exception:
        pass
    st = proj.status()
    # v4.24.12：status 必须自带 key —— 前端 refreshWork 用它和作品库条目合并成 work。
    # 以前 key 只来自 library 条目，于是「刷新页面」时 /api/status 比 /api/library 先回
    # （单本快、聚合慢），work 就缺 key → 创作状态按钮（继续/暂停）整颗不渲染。
    st["key"] = key
    # v5.5：旧 key 请求命中别名时把跳转信息一并带回（canonical key 已在上面）。
    if key != _req_key:
        st["followed_from"] = _req_key
    if st.get("state") in ("missing", "", None):
        # 剧本/诗词/散文没有 02-写作计划.json，Project.status 会误报 missing；
        # 工作台 refreshWork 对当前作品调的就是本接口，必须回退到全文体元数据，
        # 否则打开非小说文体直接变死胡同。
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
            st["paused"] = bool(it.get("paused"))
    # v4.33.1：作业登记在跑 = 创作中。有些引擎（尤其改编）不是通过 Session 的
    # proj.running 启动的，只信 status 会让按钮在真正写作时仍显示「继续」，
    # 用户以为没反应就反复点，反而起多条线程。
    # v4.34.0：不再把账面 state 强改成 in_progress——running（此刻有活）与
    # state（账面进度）是两回事；completed 的书即便撞上泄漏的 livejob 行
    # （已被活性超时兜底）也不该被改写成「创作中」。
    if livejob.is_active(key):
        st["running"] = True
    st["events"] = proj.events[-15:]
    st["path"] = proj.path
    st["has_book"] = os.path.exists(os.path.join(proj.path, f"成书-{st.get('name', key)}.md"))
    # v5.9.0：本书当前创作模型（书级绑定优先，未绑定回落全局默认）——前端顶栏芯片、
    # 右栏与对话载荷的显示口径事实源。绑定失效（供应商被删/停用）时在此清除并带
    # model_fallback 标记，前端 toast 一次「已回落全局默认」。
    try:
        st.update(_book_model_display(proj))
    except Exception:
        pass
    # v4.38.0：把任务档案的「此刻在做什么」随 status 一起下发——切书回来第一帧
    # 就有真实的「正在写第 N 章 / 全书终审中 / 已暂停」，不用等 book-live 轮询。
    _, _, _status_plan = _book_plan_of(proj)
    _status_meta = (_status_plan or {}).get("meta") or {}
    _jv = _journal_view(proj.path)
    if _jv:
        st.update(_jv)
    _act = (_jv.get("activity") or {}) if _jv else {}
    _actual_running = bool(st.get("running"))
    # 暂停是请求位：当前章节收尾期间仍是真实在途，不能谎报「未运行」。
    if _status_meta.get("paused"):
        st["running"] = _actual_running
        st["paused"] = True
        if _actual_running:
            st["pausedReason"] = "pause_requested"
        elif _status_meta.get("pausedReason"):
            st["pausedReason"] = _status_meta["pausedReason"]
    elif _act.get("status") == "paused":
        st["running"] = _actual_running
        st["paused"] = True
        if _actual_running:
            st["pausedReason"] = "pause_requested"
    elif _act.get("status") == "running":
        st["running"] = True
        st["paused"] = False
    if _act.get("current"):
        try:
            st["current_chapter"] = int(_act["current"])
        except (TypeError, ValueError):
            pass
    return st
