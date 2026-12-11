# -*- coding: utf-8 -*-
# app_sections/04_create.py —— 由 app.py（v5.9.4 拆分，修复审查报告 D-13）切出。
# 本文件不是独立模块：由 app.py 的装配器按序 exec 到 app 模块的全局命名空间，
# 因此分片之间互相引用符号无需 import，tests 的 monkeypatch.setattr(app, ...) 仍然生效。
# 职责：v2.1 B 按文体建项目：/api/create 分发与 /api/<medium>/create 共用的 cfg 组装。

# ---------- v2.1 B：按文体建项目（/api/create 分发与 /api/<medium>/create 共用同一套 cfg 组装） ----------

def _provider_into(cfg: dict, payload: dict) -> dict:
    """创建时的供应商/模型选择写进创作 cfg。
    v5.9.0 死规律修正：此前只写 cfg.defaults.provider_id/model——providers.resolve()
    从不消费这对键（它读 config._provider_id/_model），向导里选的模型从未真正生效，
    创作总是回落全局默认。现在补写 resolve 的活键 _provider_id/_model，
    与 /api/book-model 的书级绑定同一约定；defaults 旧键保留作兼容。"""
    if payload.get("provider_id"):
        cfg.setdefault("defaults", {})["provider_id"] = payload["provider_id"]
        cfg["_provider_id"] = str(payload["provider_id"])
        cfg["_model_bound"] = True
    if payload.get("model"):
        cfg.setdefault("defaults", {})["model"] = payload["model"]
        cfg["_model"] = str(payload["model"])
    return cfg


def _express_into(cfg: dict, payload: dict) -> dict:
    """v4.24.0：把「极速模式」折成 cfg.express。

    两条界面入口等价：小说的「创作模式」卡片传 mode=express，其余文体传 express=express。
    只在为真时写键——老项目没有这个字段，统一写 False 只会让 02-写作计划.json 变脏。
    """
    if express.on({"express": payload.get("express"), "mode": payload.get("mode")}):
        cfg["express"] = True
    return cfg


def _short_title(idea: str, limit: int = 14) -> str:
    """极速模式隐藏书名时，用一个短、可命名的占位标题，不把整段简介当作品名。

    只做确定性切分：优先第一句/第一逗号；首段太短再借下一段前 10 字；仍过长则截断。
    引擎随后产出的正式标题会覆盖它（剧本/儿童/新闻等）。
    """
    text = re.sub(r"\s+", "", str(idea or "").strip())
    text = text.strip("「」“”‘’《》<>【】")
    if not text:
        return "未命名"
    parts = [p for p in re.split(r"[，,。；;：:！？!?\\n]", text) if p]
    cand = parts[0] if parts else text
    if len(cand) < 6 and len(parts) > 1:
        cand += parts[1][:10]
    cand = re.sub(r"[\\/:*?\"<>|]+", "", cand).strip("。！？!?，,、；;：:")
    return (cand[:limit] or "未命名")


def _style_prompt_of(style_id) -> str:
    """蒸馏风格卡的技法文本。剧本/诗词/散文没有 style_ref.json 注入点，折进素材说明里交给提示词。"""
    card = distill.get_style((style_id or "").strip())
    return (card or {}).get("style_prompt", "") or ""


def _refs_into(cfg: dict, payload: dict, query_keys: tuple) -> list:
    ref_ids = [str(x) for x in (payload.get("reference_ids") or []) if str(x).strip()][:40]
    if ref_ids:
        cfg["reference_ids"] = ref_ids
        cfg["_reference_block"] = _reference_block(
            ref_ids, " ".join(str(payload.get(k) or "") for k in query_keys))
    return ref_ids


def _spawn_project(medium: str, prefix: str, create_fn, safe_fn, default_name: str,
                   cfg: dict, ref_ids: list) -> dict:
    """占位 key 立即返回，规划放后台线程（引擎里是多次 LLM 调用，同步跑会卡死事件循环）。

    v4.23.2：先在**当前线程**把项目目录建出来，再启动后台规划。
    此前目录要等后台线程真正开始跑才 makedirs，而各引擎的 get_project 都是
    「目录不存在 → 返回 None」，于是前端拿到 key 立刻轮询 /api/*/status 会吃 404
    （提示「项目不存在或未加载，请刷新作品库」），网速快一点就必现。
    引擎 create_project 内部都是 os.makedirs(exist_ok=True)，预建目录不影响它。
    """
    import threading as _th
    from datetime import datetime as _dt
    # v5.2：极速模式隐藏标题时，不要把整段 idea 当作品名/目录名。
    # 用一个短占位标题；引擎生成正式标题后会回写计划。
    if medium != "novel" and not str(cfg.get("title") or "").strip():
        cfg["title"] = _short_title(cfg.get("idea") or "")
    display = (cfg.get("title") or cfg.get("idea") or default_name or "").strip()
    display = (display.splitlines()[0] if display else default_name)[:40] or default_name
    _name = safe_fn(cfg.get("title") or cfg.get("idea") or default_name)
    base = f"{prefix}{_dt.now().strftime('%Y%m%d-%H%M%S')}-{_name}"
    try:
        os.makedirs(os.path.join(writer.PROJECTS_DIR, base), exist_ok=True)
    except Exception as e:
        print(f"[spawn] 预建目录失败（{base}）：{e}", flush=True)

    def _bg():
        writer.mark_pipeline(base, True)   # v3.1.0：规划+写作全程「创作中」可见
        try:
            create_fn(cfg, base_key=base)
            _link_references(base, ref_ids)
        except Exception as e:
            # v4.23.2：只打 str(e) 时排查不到落点（曾见「No such file or directory: .tmp-xxx.part」
            # 完全看不出是哪一步），补完整堆栈。
            _tb = traceback.format_exc()
            print(f"[bg] {medium}创作失败: {e}\n{_tb}", flush=True)
            # 引擎在建项目时抛错（限流/空稿/JSON 失败）不能只留 status=planning 让前端永远转圈。
            try:
                _med, _fp, _pl = writer._plan_of(os.path.join(writer.PROJECTS_DIR, base))
                if _fp and isinstance(_pl, dict):
                    _pl["status"] = "failed"
                    _pm = _pl.setdefault("meta", {})
                    _pm["error"] = str(e)[:200]
                    _pm["stage"] = _pm.get("stage") or "create"
                    atomic_write_json(_fp, _pl)
            except Exception:
                pass
        finally:
            writer.mark_pipeline(base, False)

    _th.Thread(target=_bg, daemon=True).start()
    return {"key": base, "pid": base, "project": base, "medium": medium,
            "name": display, "status": "planning", "async": True}


def _create_script_project(payload: dict) -> dict:
    """剧本引擎读 form/entryPath/idea/notes/scenes/pages/episodes/title 与时代设定；
    向导里的题材、格式要求与蒸馏文风都折进 notes（script_writer.gen_premise 会读它）。"""
    cfg = dict(payload.get("cfg_overrides") or {})
    for k in ("title", "idea", "form", "entryPath", "scenes", "pages", "episodes",
              "setting_era", "setting_world",
              "batch_size", "penname"):   # v4.15.7：批量写作与笔名此前在剧本创建路径被丢弃
        if payload.get(k) is not None:
            cfg[k] = payload[k]
    if payload.get("agents"):
        cfg["agents"] = payload["agents"] if isinstance(payload["agents"], list) else [payload["agents"]]
    cfg.setdefault("form", "film")
    _express_into(cfg, payload)
    # 「跟随素材」不写具体时代，交给引擎从题材/标题/素材里推断，避免默认值压过用户意图。
    if str(cfg.get("setting_era") or "") in ("", "auto"):
        cfg.pop("setting_era", None)
    notes = [(payload.get("notes") or "").strip()]
    if payload.get("genre"):
        cfg["genre"] = payload["genre"]
        notes.append(f"题材类型：{payload['genre']}。")
    spec = payload.get("format_spec") or []
    if spec:
        notes.append("剧本格式要求：" + "、".join(str(x) for x in spec) + "。")
    sp = _style_prompt_of(payload.get("style_id"))
    if sp:
        notes.append("目标文风：" + sp)
    cfg["notes"] = "\n".join(x for x in notes if x)
    _provider_into(cfg, payload)
    ref_ids = _refs_into(cfg, payload, ("title", "idea", "form"))
    return _spawn_project("script", "s_", script_writer.create_project,
                          script_writer._safe, "未命名剧本", cfg, ref_ids)


def _create_poetry_project(payload: dict) -> dict:
    """诗词引擎读 form/title/idea/maxRounds；词牌与情感核心折进 idea（I 释读与 C 起草都从它起），
    格律开关与附产项由 poetry_writer 直接消费。"""
    cfg = dict(payload.get("cfg_overrides") or {})
    for k in ("title", "form", "cipai", "emotion", "metrical_check", "with_notes", "with_translation"):
        if payload.get(k) is not None:
            cfg[k] = payload[k]
    cfg.setdefault("form", "modern")
    _express_into(cfg, payload)
    try:
        rounds = int(payload.get("maxRounds") or payload.get("rounds") or 3)
    except (TypeError, ValueError):
        rounds = 3
    cfg["maxRounds"] = min(5, max(1, rounds))
    idea = [(payload.get("idea") or "").strip()]
    if cfg.get("cipai") and str(cfg.get("form")) in ("ci", "qu"):
        idea.append(f"词牌／曲牌：{cfg['cipai']}（句读与每句字数按该牌谱，不得自拟）。")
    if cfg.get("emotion"):
        idea.append(f"情感核心：{cfg['emotion']}。")
    sp = _style_prompt_of(payload.get("style_id"))
    if sp:
        idea.append("目标文风：" + sp)
    cfg["idea"] = "\n".join(x for x in idea if x)
    _provider_into(cfg, payload)
    ref_ids = _refs_into(cfg, payload, ("title", "idea", "form"))
    return _spawn_project("poetry", "p_", poetry_writer.create_project,
                          poetry_writer._safe, "无题", cfg, ref_ids)


def _create_prose_project(payload: dict) -> dict:
    """散文引擎按操作跑 B/S/D/A/P/F；受众、目的、语气、目标字数与去味深度、事实核验开关都写进 cfg，
    prose_writer 的 brief／素材／去味阶段直接消费。"""
    cfg = dict(payload.get("cfg_overrides") or {})
    for k in ("title", "idea", "genre", "operation", "sourceText", "audience", "purpose",
              "tone", "target_words", "slop_depth", "fact_check"):
        if payload.get(k) is not None:
            cfg[k] = payload[k]
    cfg.setdefault("operation", "write")
    _express_into(cfg, payload)
    sp = _style_prompt_of(payload.get("style_id"))
    if sp:
        cfg["idea"] = "\n".join(x for x in ((cfg.get("idea") or "").strip(), "目标文风：" + sp) if x)
    _provider_into(cfg, payload)
    ref_ids = _refs_into(cfg, payload, ("title", "idea", "genre"))
    return _spawn_project("prose", "e_", prose_writer.create_project,
                          prose_writer._safe, "未命名散文", cfg, ref_ids)


def _spawn_simple_writer(medium: str, mod, payload: dict) -> dict:
    """v4.10-4.12：children/news/copy 共用入口。
    v4.12.1 重大修复：此前在请求线程里同步跑 create_project（多次 LLM 调用）→ 请求超时。
    现在先落骨架目录 + 注册 PROJECT_INDEX + 立即返回 key，流水线放后台线程（与小说/剧本一致）。"""
    import threading as _th
    from datetime import datetime as _dt
    cfg = dict(payload.get("cfg_overrides") or {})
    for k, v in payload.items():
        if k not in ("medium", "cfg_overrides", "reference_ids", "provider_id", "model"):
            cfg[k] = v
    _provider_into(cfg, payload)

    prefix = {"children": "c_", "news": "n_", "copy": "k_", "other": "o_"}[medium]
    # v5.2：极速模式隐藏标题时用短占位标题，不再把整段 idea 当目录名。
    if not str(cfg.get("title") or "").strip():
        cfg["title"] = _short_title(cfg.get("idea") or "")
    display = (cfg.get("title") or cfg.get("idea") or "未命名").strip()[:40] or "未命名"
    _name = re.sub(r'[\/:*?"<>|\s]+', "", display)[:24] or "未命名"
    base = f"{prefix}{_dt.now().strftime('%Y%m%d-%H%M%S')}-{_name}"
    pdir = safe_join(mod.PROJECTS_DIR, base, label="作品 key")
    os.makedirs(pdir, exist_ok=True)

    def _bg():
        writer.mark_pipeline(base, True)
        try:
            mod.create_project({**cfg, "_base_key": base})
        except Exception as e:
            print(f"[bg] {medium} 创建失败: {e}", flush=True)
        finally:
            writer.mark_pipeline(base, False)

    _th.Thread(target=_bg, daemon=True).start()
    return {"key": base, "pid": base, "project": base, "medium": medium,
            "name": display, "status": "planning", "async": True}


def _create_thesis_project(payload: dict) -> dict:
    """v4.6.0：论文（degree/field/title/idea/target_words/cite_style/humanize）。"""
    cfg = dict(payload.get("cfg_overrides") or {})
    for k in ("title", "idea", "degree", "field", "target_words", "cite_style", "humanize"):
        if payload.get(k) is not None:
            cfg[k] = payload[k]
    _provider_into(cfg, payload)
    _express_into(cfg, payload)
    return _spawn_project("thesis", "t_", thesis_writer.create_project,
                          thesis_writer._safe, "未命名论文", cfg, [])


_MEDIUM_CREATORS = {
    "script": _create_script_project,
    "poetry": _create_poetry_project,
    "prose": _create_prose_project,
    "thesis": _create_thesis_project,
    "children": lambda payload: _spawn_simple_writer("children", children_writer, payload),
    "news": lambda payload: _spawn_simple_writer("news", news_writer, payload),
    "copy": lambda payload: _spawn_simple_writer("copy", copy_writer, payload),
    "other": lambda payload: _spawn_simple_writer("other", other_writer, payload),
}


def _validate_creation_model(payload: dict) -> None:
    provider_id = str(payload.get("provider_id") or "").strip()
    model = str(payload.get("model") or "").strip()
    if not provider_id and not model:
        return
    if not provider_id:
        raise providers.ProviderError("已选择模型但未指定文本供应商，请重新选择")
    if not model:
        raise providers.ProviderError("已选择供应商但未指定模型，请重新选择")
    _provider_and_model_checked(provider_id, model)


@app.post("/api/create")
def api_create(payload: dict):
    try:
        if not str((payload or {}).get("idea") or "").strip() and not str((payload or {}).get("title") or "").strip():
            return JSONResponse({"ok": False, "error": "开书需要一句话起点或标题：请补充 idea 或 title"},
                                status_code=400)
        _validate_creation_model(payload)
        return _api_create(payload)
    except providers.ProviderError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


def _api_create(payload: dict):
    """REST 直接开书；payload.medium 决定进哪条流水线（novel/script/poetry/prose）。

    小说：{title?, genre?, tone?, sells?, perspective?, idea?, total_chapters?, provider_id?, model?, cfg_overrides?}。
    带 title → 直接开写；不带 → 停在"选书名"（awaiting_title，不自动开写，返回 8 候选）。
    其余文体见 _MEDIUM_CREATORS。"""
    _med = (payload.get("medium") or "novel")
    _creator = _MEDIUM_CREATORS.get(_med)
    if _creator:
        return _creator(payload)

    title = (payload.get("title") or "").strip()
    overrides = payload.get("cfg_overrides") or {}
    cfg = _deep_merge(_load_base_cfg(), overrides)
    if payload.get("genre"):
        cfg["genre"] = payload["genre"]
    if payload.get("genre_key"):       # v2.1 B：前端带来的 skillkit craft key，题材名归一失败时用它兜底
        cfg["genre_key"] = payload["genre_key"]
    if payload.get("min_words_per_chapter"):   # v2.1 B：单章目标字数（写进 plan.minWordsPerChapter）
        try:
            _w = int(payload["min_words_per_chapter"])
            if 500 <= _w <= 20000:
                cfg["min_words_per_chapter"] = _w
        except (TypeError, ValueError):
            pass
    if payload.get("tone"):
        cfg["tone"] = payload["tone"]
    if payload.get("platform"):           # v2.1 P1：发布平台（bot/platforms.py 的 key），决定节奏/开局策略
        plat = platforms.find(payload["platform"])
        if plat:
            cfg["platform"] = plat["label"]
            cfg["platform_note"] = f"{plat['pace']}；{plat['hook']}"
    if payload.get("style"):           # v0.3 P2：题材×风格技能 {金手指,基调,节奏,语言,卷}
        cfg["style"] = payload["style"]
    if payload.get("sells"):
        cfg["sells"] = payload["sells"]
    if payload.get("perspective"):
        cfg["perspective"] = payload["perspective"]
    # v4.15.7：向导新字段白名单补齐——batch_size/penname/agents 此前在小说创建路径全部被丢弃
    if payload.get("batch_size"):
        cfg["batch_size"] = str(payload["batch_size"])
    if payload.get("penname"):
        cfg["penname"] = str(payload["penname"]).strip()[:40]
    if payload.get("agents"):
        cfg["agents"] = payload["agents"] if isinstance(payload["agents"], list) else [payload["agents"]]
    # v4.36.0：作品形态（serial 连载 / book 出版）。它决定章数、章长、节奏纪律、
    # 伏笔回收率与结局是否必须闭合；不写进 cfg 的话，后面所有形态相关判定都会回落到连载。
    if payload.get("form"):
        try:
            from bot import taste as _taste
            _fm = _taste.normalize(payload["form"])
            cfg["form"] = _fm
            _sp = _taste.spec(_fm, cfg)
            if not payload.get("min_words_per_chapter"):
                cfg["min_words_per_chapter"] = int(_sp["default_chapter_words"])
            # 出版型没显式选章数时，用形态默认章数（45），别把连载的 300 章套上去
            if not payload.get("total_chapters") and _fm == _taste.FORM_BOOK:
                payload = dict(payload)
                payload["total_chapters"] = int(_sp["default_chapters"])
                payload.pop("scale", None)
        except Exception:
            pass
    idea = (payload.get("idea") or "").strip()
    # v4.15.7 重大修复：原逻辑 title 覆盖 theme——书名「拟人E2E-百万字」这类标签
    # 会把用户的一句话简介挤掉，大纲阶段 LLM 拿着书名自由发挥（实测整个世界观跑偏成
    # 「拟人化E2E AI 系统」赛博文）。正确语义：theme=创意（idea），title 只做书名。
    if idea:
        cfg["theme"] = idea
    elif title:
        cfg["theme"] = title
    _provider_into(cfg, payload)
    total = int(payload.get("total_chapters") or cfg.get("chapters") or (cfg.get("defaults") or {}).get("total_chapters") or 10)
    cfg["chapters"] = total
    # v2：长篇规模 / 写作模式 / 参考资料。字符串规模（1m/3m/5m）折算为章数目标。
    for k in ("scale", "writing_mode", "mode", "medium"):
        if payload.get(k):
            cfg[k if k != "writing_mode" else "mode"] = payload[k]
    # v4.24.0：极速模式。界面上有两条入口——小说的「创作模式」卡片（mode=express）
    # 与其余文体的「创作节奏」开关（express=express）。两者等价，统一折成 cfg.express。
    _express_into(cfg, payload)
    if isinstance(cfg.get("scale"), str):
        try:
            from bot import longform as _lf
            _sc = _lf.resolve_scale({"scale": cfg["scale"], "chapters": total})
            cfg["scale"] = {"target_words": _sc["target_words"], "chapters": _sc["chapters"],
                            "volumes": _sc["volumes"], "label": payload["scale"]}
            if not payload.get("total_chapters"):
                total = _sc["chapters"]
                cfg["chapters"] = total
        except Exception:
            pass
    ref_ids = [str(x) for x in (payload.get("reference_ids") or []) if str(x).strip()][:40]
    if ref_ids:
        cfg["reference_ids"] = ref_ids
        cfg["_reference_block"] = _reference_block(
            ref_ids, " ".join(str(payload.get(k) or "") for k in ("title", "idea", "genre", "tone")))
    style_id = (payload.get("style_id") or "").strip()   # v0.3.4：蒸馏风格 id → 注入该书 craft
    # v1.2.2：/api/create 全程后台化——writer.create_project 内部有 5-8 次 LLM 调用（1-3 分钟），
    # 同步返回会把 async 事件循环卡死。这里只做轻量占位（写 02-写作计划.json 骨架 + 注册 PROJECT_INDEX），
    # 规划/书名候选全部后台线程跑；前端轮询 /api/status、/api/titles。
    import threading as _th
    from datetime import datetime as _dt
    _ts = _dt.now().strftime('%Y%m%d-%H%M%S')
    _express_mode = bool(cfg.get("express"))
    _provisional = _short_title(payload.get('idea') or title or '未命名')
    _safe_name = re.sub(r'[/:*?"<>|\s]+', '', title or _provisional)[:24]
    base = f"{_ts}-{_safe_name}" or f"bk_{_ts}"
    # 去掉路径分隔符/空白，书名不参与目录命名以外的用途
    try:
        pdir = safe_join(writer.PROJECTS_DIR, base, label="作品 key")
    except ValueError:
        return JSONResponse({"error": "书名包含非法字符"}, status_code=400)
    os.makedirs(pdir, exist_ok=True)
    skeleton_plan = {"version": 1, "novelName": title or _provisional,
                     "projectPath": pdir, "status": "planning",
                     "chapters": [], "totalChapters": total, "totalWords": 0,
                     "minWordsPerChapter": int(cfg.get("min_words_per_chapter") or 3000),
                     "config": {k: v for k, v in cfg.items() if k != "api_key"},
                     "meta": {"awaiting_title": bool(not title and not _express_mode),
                              "title_candidates": [],
                              "planning_running": True},
                     "createdAt": _dt.now().isoformat()}
    atomic_write_json(os.path.join(pdir, "02-写作计划.json"), skeleton_plan)
    _st = cfg.get("style") or {}
    learn.record_book(_st.get("题材", ""), _st.get("金手指", ""), _st.get("节奏", ""), _st.get("语言", ""))
    def _bg():
        plan_path = os.path.join(pdir, "02-写作计划.json")
        livejob.begin(base, kind="planning", worker_label="规划师",
                      detail="正在生成人物档案/大纲/文风…")   # v4.34.1：规划在途的可靠信号
        try:
            cfg2 = workflow.fill_defaults(cfg)   # 内部含 LLM 调用，必须留在后台线程
            n = int((cfg2.get("defaults") or {}).get("title_count", 8))
            if title:
                titles = [{"title": title, "technique": "指定书名", "why": "用户指定"}]
                cands = []
            else:
                cands = workflow.gen_titles(cfg2, n=n) or [{"title": _provisional, "technique": "", "why": "候选生成失败，沿用短标题"}]
                if _express_mode:
                    # v5.2：极速模式 = 一键直接开写。书名由引擎候选自动定第一个，
                    # 不再把用户拦在 awaiting_title 里等选名，也不把整段 idea 当书名。
                    titles = [{"title": (cands[0].get("title") or _provisional),
                               "technique": "极速自动选名", "why": "极速模式自动采用首个候选"}]
                else:
                    titles = [{"title": _provisional, "technique": "占位", "why": ""}]
            # 关键：把 create_project 写到同一个骨架目录，避免“接口返回 key A、实际建了目录 B”
            proj = writer.create_project(cfg2, titles, pdir=pdir)
            _attach_style_ref(proj, style_id)
            _link_references(os.path.basename(proj.path), ref_ids)
            plan = proj.plan() or {}
            meta = plan.get("meta") or {}
            if _express_mode and not title:
                # 极速路径：把占位目录改名为正式书名（旧 key 记别名，前端旧请求自动跳转），
                # 并立即开写。pick_title 会写入 novelName / selected_title。
                # v5.5.2：规划期间作者可能已抢先定名（直聊/极速模式下聊天里说「改名X」
                # → _apply_title 换 key）。create_project 的全新计划会把 novelName 与
                # meta 一并冲掉，唯一可靠的信号是当前目录名（create_project 的 _sync_home
                # 会跟随改名落盘）——目录已离开骨架占位名 = 作者已定名，沿用作者的选择，
                # 不再被首个候选覆盖（「书名随时可改」在规划在途时也成立）。
                _home = os.path.basename(proj.path or "")
                _user_name = _clean_book_title(_home.split("-", 2)[-1]) if _home else ""
                if _home != base and _user_name \
                        and _user_name != _clean_book_title(_provisional):
                    best = _user_name
                else:
                    best = str(titles[0].get("title") or _provisional)
                newkey = writer.pick_title(base, best, autostart=False) or base
                proj = writer.Project(writer._project_dir(newkey), newkey)
                plan = proj.plan() or {}
                meta = plan.get("meta") or {}
                meta["title_candidates"] = cands
                meta["title_picked"] = True
                meta["awaiting_title"] = False
                meta["planning_running"] = False
                plan["meta"] = meta
                proj.save_plan(plan)
                writer.start_writing(proj, batch_size=(plan.get("config") or {}).get("batch_size"))
                proj.log(f"✅ 极速模式：自动定名《{best}》并开始创作")
            elif title:
                plan["meta"] = meta
                proj.save_plan(plan)
                # v4.20.0：开书第一批也要遵守「一次写几张」设置（此前漏传 → 第一批直接全写完）
                writer.start_writing(proj, batch_size=(plan.get("config") or {}).get("batch_size"))
            else:
                # v4.34.1 幻影双书根治：规划期间用户可能已在对话里选完书名（目录已被
                # _apply_title rename 走）。跟随改名（Project._follow_rename）后这里
                # proj 已指向新目录；重读磁盘计划判断现状：
                #   · 书已开写（明确指令已生效）→ 绝不用 awaiting_title 覆盖真实状态；
                #   · 用户已选书名（meta.title_picked）→ 规划完直接开写，不再停留等待。
                plan = proj.plan() or plan
                meta = plan.get("meta") or {}
                if str(plan.get("status")) in ("in_progress", "writing", "validating", "completed") or \
                        (writer.done_chapters(plan, proj.path) if plan.get("chapters") else 0) > 0:
                    meta["planning_running"] = False
                    meta["awaiting_title"] = False
                    plan["meta"] = meta
                    proj.save_plan(plan)   # 只关掉规划标志，状态/章卡一概不碰
                elif meta.get("title_picked"):
                    meta["title_candidates"] = cands
                    meta["awaiting_title"] = False
                    meta["planning_running"] = False
                    plan["meta"] = meta
                    plan["status"] = "in_progress"
                    proj.save_plan(plan)
                    proj.log("✅ 规划就绪（书名已选定），自动开始创作")
                    writer.start_writing(proj, batch_size=(plan.get("config") or {}).get("batch_size"))
                else:
                    meta["title_candidates"] = cands
                    meta["awaiting_title"] = True
                    meta["planning_running"] = False
                    plan["meta"] = meta
                    plan["status"] = "awaiting_title"
                    proj.save_plan(plan)
        except Exception as e:
            print(f"[bg] 小说创建失败: {e}", flush=True)
            try:
                # v5.5：失败落盘也要跟随改名——规划中途用户选完书名 os.rename 走了，
                # 原样写 pdir 会把旧目录复活成幻影（v4.34.1 一直在治的病根）。
                try:
                    plan_path = os.path.join(writer._project_dir(base), "02-写作计划.json")
                except Exception:
                    pass
                os.makedirs(os.path.dirname(plan_path), exist_ok=True)
                pl = json.load(open(plan_path, encoding="utf-8"))
                pl["status"] = "failed"; pl.setdefault("meta", {})["planning_running"] = False
                pl["meta"]["error"] = str(e)[:200]
                atomic_write_json(plan_path, pl)
            except Exception:
                pass
        finally:
            livejob.finish(base, ok=True, detail="规划线程结束")   # v4.34.1：收口登记
    _th.Thread(target=_bg, daemon=True).start()
    return {"project": base, "pid": base, "key": base,
            "awaiting_title": bool(not title and not _express_mode), "express": _express_mode,
            "async": True,
            "candidates": [] if (title or _express_mode) else [{"title": "候选生成中…", "technique": "", "why": ""}]}
