# -*- coding: utf-8 -*-
# app_sections/02_chat_attach.py —— 由 app.py（v5.9.4 拆分，修复审查报告 D-13）切出。
# 本文件不是独立模块：由 app.py 的装配器按序 exec 到 app 模块的全局命名空间，
# 因此分片之间互相引用符号无需 import，tests 的 monkeypatch.setattr(app, ...) 仍然生效。
# 职责：v2.3.0 attached 会话（对话绑定本书）、标题体系与章节/聊天核心逻辑。

# ---------- v2.3.0：attached 会话（对话绑定本书）与标题体系 ----------

# attached 会话里判断「想开新书」：必须带宾语（部/本/作品/小说），裸「写」「重新」不算——
# 「第12章重新写一下」「写得更紧凑」是改本书，不是开新书。
_NEW_BOOK_PAT = (r"新作品|新的小说|新开一|开.{0,2}新书|起.{0,2}新书|再写一[部本]|来一[部本]|"
                 r"写一[部本]新|写[部本]新|重新写一[部本]|重新开一|换一[部本]新|另起一[部本]")
_CN_DIG = {"〇": 0, "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
           "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

def _cn_to_int(s):
    """支持 一~九十九 / 数字字符串，够对话解析章号用。"""
    if s.isdigit():
        return int(s)
    if "十" in s:
        a, b = s.split("十", 1)
        t = _CN_DIG.get(a, 1) if a else 1
        u = _CN_DIG.get(b, 0) if b else 0
        if a and a not in _CN_DIG or (b and b not in _CN_DIG):
            return None
        return t * 10 + u
    v = 0
    for ch in s:
        if ch not in _CN_DIG:
            return None
        v = v * 10 + _CN_DIG[ch]
    return v or None

def _parse_chapter_no(text):
    """从消息里解析「第N章」章号；没有返回 None。"""
    m = re.search(r"第\s*(\d{1,4})\s*章", text)
    if m:
        return int(m.group(1))
    m = re.search(r"第\s*([〇零一二两三四五六七八九十]{1,4})\s*章", text)
    if m:
        return _cn_to_int(m.group(1))
    return None

def _next_pending_chapter(plan):
    """plan 里下一个未完成章的章号（queue 回复文案用），取不到返回 None。"""
    for c in plan.get("chapters") or []:
        if str(c.get("status")) != "completed":
            no = c.get("chapterNumber")
            if isinstance(no, int) and no > 0:
                return no
    return None

def _clean_book_title(title):
    """书名清洗：与 _pick_title / create_project 同一套字符规则。"""
    return re.sub(r'[\\/:*?"<>|\s]+', "", str(title or ""))

def _apply_title(key, title):
    """改名核心：清洗书名 → 目录改名（保留时间戳前缀）→ 02/02c 写回 → 索引与会话引用换新 key。

    返回 {ok, key, name}；目录不存在/重名/非法名一律 {ok: False, error} 不崩。"""
    title = _clean_book_title(title)
    if not title:
        return {"ok": False, "error": "书名不能为空"}
    proj = _get_project(key)
    if not proj:
        return {"ok": False, "error": "项目不存在或未加载，请刷新作品库"}
    if not os.path.isdir(proj.path):
        return {"ok": False, "error": "作品目录不存在"}
    base = os.path.basename(proj.path)
    _p = base.split("-", 2)
    prefix = "-".join(_p[:2]) + "-" if len(_p) >= 2 else base + "-"
    try:
        target = safe_join(writer.PROJECTS_DIR, prefix + title, label="目录名")
    except ValueError:
        return {"ok": False, "error": "书名不合法"}
    with proj.lock:
        if target != proj.path and os.path.exists(target):
            return {"ok": False, "error": "已有同名作品，请先处理冲突"}
        if target != proj.path:
            os.rename(proj.path, target)
        new_key = os.path.basename(target)
        # v4.24.16 修复：目录改名后必须持久化别名——此前只更新内存 PROJECT_INDEX/SESSIONS，
        # 服务重启后所有持旧 key 的标签页/书签全部 404「项目不存在」
        # （writer.pick_title 的改名路径早就调 record_rename，这里补齐同款）。
        try:
            writer.record_rename(key, new_key)
        except Exception:
            pass
        proj.path = target
        proj.name = title
        # 计划文件改名：v3.3.0 修复——此前硬编码写 02-写作计划.json 的 novelName，
        # 剧本/诗词/散文改名完全无效。改走 writer._plan_of 按文体写各自的 *Name 字段。
        _med, _plan_fp, _plan_data = writer._plan_of(target)
        if _med and _plan_fp and isinstance(_plan_data, dict):
            _name_key = dict(getattr(writer, "_NAME_KEY", {})).get(_med, "novelName")
            _plan_data[_name_key] = title
            _plan_data["projectPath"] = target
            atomic_write_json(_plan_fp, _plan_data)
        else:
            plan = proj.plan() or {}
            plan["novelName"] = title
            plan["projectPath"] = target
            proj.save_plan(plan)
        # 02c-总规划.json：仅当已有 novelName/name 字段时同步
        cplan = os.path.join(target, "02c-总规划.json")
        if os.path.exists(cplan):
            try:
                d = json.load(open(cplan, encoding="utf-8"))
                if isinstance(d, dict):
                    if "novelName" in d:
                        d["novelName"] = title
                    if "name" in d:
                        d["name"] = title
                    atomic_write_json(cplan, d)
            except Exception:
                pass
    # 内存索引 + 所有引用旧 key 的会话
    PROJECT_INDEX.pop(key, None)
    PROJECT_INDEX[new_key] = proj
    for sess in SESSIONS.values():
        if sess.get("project") == key:
            sess["project"] = new_key
    # v4.26.0 修复「选完书名就停」：采用书名走的是改名接口（右栏「采用」→ /api/title/set），
    # 此前只改目录名不启动创作（真正开写的 /api/pick-title 前端这条链路从不调用）——
    # 引导创建的书选完书名永远停在 awaiting_title。现在检测到待选书名状态：
    # 清标记 → 启动创作 → 对话流写入确认回复（总编辑随即接手汇报分工）。
    # v4.34.1 幻影双书根治：规划仍在途（/api/create 后台线程 planning_running=True）
    # 时绝不在这里抢跑开写——否则新写作线程与后台规划线程在同一本书上双规划打架，
    # 后台线程规划完还会把 awaiting_title 状态盖回来。改置 meta.title_picked，
    # 由后台线程规划完自动开写（app.py _bg 收尾已配合同款分支）。
    started = False
    _was_awaiting = False
    try:
        _med2, _fp2, _plan2 = writer._plan_of(target)
        if _plan2 and (_plan2.get("meta") or {}).get("awaiting_title"):
            _was_awaiting = True
            _meta2 = _plan2.setdefault("meta", {})
            _meta2["awaiting_title"] = False
            # v4.34.1：在途判据用 livejob（/api/create _bg 规划线程 begin/finish 登记）
            # ——骨架 meta.planning_running 会被 create_project 的整体写盘抹掉，不可靠。
            if livejob.is_active(key) or livejob.is_active(new_key):
                _meta2["title_picked"] = True
                atomic_write_json(_fp2, _plan2)
                started = True
            else:
                _plan2["status"] = "in_progress"
                atomic_write_json(_fp2, _plan2)
                started = writer.start_writing(proj, batch_size=((_plan2.get("config") or {}).get("batch_size")))
                try:
                    from bot.v2api import _save_chat_msg
                    _save_chat_msg(proj, "assistant",
                                   f"✅ 已收到，将以《{title}》进行创作，现在马上安排创作——总编辑已接手，"
                                   f"规划师/作家/审稿人各就各位，进度会在本对话全程汇报。",
                                   {"type": "note"})
                except Exception:
                    pass
    except Exception:
        pass
    # v5.5：交接语——换 key 之后新会话（或被跟随过来的旧会话）的第一份落盘上下文
    # 必须带全：书名 / 真实进度 / 下一步动作。总编辑读 chat_log 接「继续」全靠它，
    # 没有它就会出现《未命名》空书回答（实测开书断层）。规划仍在途（title_picked）
    # 与立即开写两条路径都要落这条交接。
    if _was_awaiting:
        try:
            from bot.v2api import _save_chat_msg
            _hp = writer._plan_of(target)[2] or {}
            _hc = _hp.get("chapters") or []
            _hd = writer.done_chapters(_hp, target) if _hc else 0
            _ht = len(_hc) or int(_hp.get("totalChapters") or 0)
            _hn = next((int(c.get("chapterNumber") or 0) for c in _hc
                        if str(c.get("status")) != "completed"), 0)
            _hnext = f"接下来从第 {_hn} 章接着写" if _hn else "规划就绪后立即开写第 1 章"
            _save_chat_msg(proj, "assistant",
                           f"📌 书名已确定为《{title}》，创作已在新会话继续。"
                           f"当前进度 {_hd}/{_ht} 章；{_hnext}。"
                           f"说「继续」我就按这个进度推进。",
                           {"type": "note", "handoff": True, "key": new_key})
        except Exception:
            pass
    return {"ok": True, "key": new_key, "name": title, "started": bool(started)}


def _retry_planning_bg(key: str) -> bool:
    """v5.5：规划中断自愈——同一目录重跑规划线程（不另起书、不换 key）。

    向导开书是「先落 0 章骨架、后台线程再补规划」；规划线程被 LLM 524/超时打断后，
    书会停在 failed / 空章卡。作者此时说「继续」绝不能再被当成空书处理：
    这里重启规划（gen_titles + create_project 写回同一 pdir），完成后按书名状态收口
    ——已选名/极速 → 直接开写；未选名 → awaiting_title 等选名。
    返回 True=已启动重跑线程。"""
    proj = _get_project(key)
    if not proj:
        return False
    plan = proj.plan() or {}
    if plan.get("chapters"):
        return False   # 已有章卡：不是规划中断，走正常写作路由
    cfg = dict(plan.get("config") or {})
    if not cfg:
        return False
    meta = plan.get("meta") or {}
    if meta.get("planning_running"):
        try:
            if livejob.is_active(os.path.basename(proj.path)):
                return False   # 真有规划在跑：不并发重建（与 _ensure_writable_plan 同一纪律）
        except Exception:
            return False
    bkey = os.path.basename(proj.path)
    name = _clean_book_title(plan.get("novelName") or proj.name) or "未命名"
    meta = plan.setdefault("meta", {})
    meta["planning_running"] = True
    meta.pop("error", None)
    plan["status"] = "planning"
    proj.save_plan(plan)
    proj.log("🔁 规划中断自愈：重新启动规划（同一本书，不换目录）")

    def _bg():
        livejob.begin(bkey, kind="planning", worker_label="规划师",
                      detail="重跑被中断的规划…")
        try:
            cfg2 = workflow.fill_defaults(cfg)
            titles = plan.get("titles") or [{"title": name, "technique": "恢复", "why": ""}]
            try:
                cands = workflow.gen_titles(cfg2, n=8)
                if cands:
                    titles = cands
            except Exception:
                pass
            writer.create_project(cfg2, titles, pdir=proj.path, name=name)
            p2 = proj.plan() or {}
            m2 = p2.setdefault("meta", {})
            m2["planning_running"] = False
            picked = m2.get("title_picked") or m2.get("selected_title")
            if picked:
                m2["awaiting_title"] = False
                p2["status"] = "in_progress"
                proj.save_plan(p2)
                proj.log("✅ 规划重跑完成（书名已定），自动开始创作")
                writer.start_writing(proj, batch_size=(p2.get("config") or {}).get("batch_size"))
            else:
                m2["awaiting_title"] = True
                m2["title_candidates"] = titles
                p2["status"] = "awaiting_title"
                proj.save_plan(p2)
                proj.log("✅ 规划重跑完成，等待作者选书名")
        except Exception as e:
            print(f"[retry-planning] 重跑失败: {e}", flush=True)
            try:
                p2 = proj.plan() or {}
                p2["status"] = "failed"
                m2 = p2.setdefault("meta", {})
                m2["planning_running"] = False
                m2["error"] = str(e)[:200]
                proj.save_plan(p2)
            except Exception:
                pass
        finally:
            try:
                livejob.finish(bkey, ok=True, detail="重规划线程结束")
            except Exception:
                pass

    threading.Thread(target=_bg, daemon=True).start()
    return True


def _planning_interrupted(proj) -> bool:
    """v5.5：判断一本书是否停在「规划被打断」状态（需要自愈而不是照常路由）。

    三种形态：
    · 账面 failed / meta.error（LLM 失败，/api/create _bg 的 except 落盘）；
    · status=planning/awaiting_title 但既没有 livejob 也没有 planning_running
      （规划线程没跑起来就死了）；
    · planning_running=True 但 livejob 已不在且计划文件 90 秒没动过
      （服务重启把规划线程杀掉，标志残留）。"""
    try:
        plan = proj.plan() or {}
        if plan.get("chapters"):
            return False
        meta = plan.get("meta") or {}
        status = str(plan.get("status") or "")
        if status == "failed" or meta.get("error"):
            return True
        live = False
        try:
            live = bool(livejob.is_active(os.path.basename(proj.path)))
        except Exception:
            live = False
        if status in ("planning", "awaiting_title"):
            if not meta.get("planning_running") and not live:
                return True
            if meta.get("planning_running") and not live:
                try:
                    fp = os.path.join(proj.path, "02-写作计划.json")
                    mt = os.path.getmtime(fp) if os.path.exists(fp) else 0
                    if time.time() - mt > 90:
                        return True
                except Exception:
                    pass
        return False
    except Exception:
        return False


def _title_progress_line(key) -> str:
    """v5.5：书名确认回复的进度交接尾巴（书已有章卡时给出真实进度与下一步）。"""
    try:
        p = _get_project(key) if key else None
        if p is None:
            return ""
        pl = p.plan() or {}
        chs = pl.get("chapters") or []
        if not chs:
            return "\n（规划就绪后自动开写第 1 章，说「继续」可随时推进。）"
        d = writer.done_chapters(pl, p.path)
        n = next((int(c.get("chapterNumber") or 0) for c in chs
                  if str(c.get("status")) != "completed"), 0)
        return f"\n（当前进度 {d}/{len(chs)} 章；说「继续」就从第 {n} 章接着写。）" if n \
            else f"\n（当前进度 {d}/{len(chs)} 章。）"
    except Exception:
        return ""


def _read_title_items(key):
    """读 05-标题候选.json 的 items（无文件返回 []）。"""
    try:
        pdir = writer._project_dir(key)
    except ValueError:
        return []
    fp = os.path.join(pdir, "05-标题候选.json")
    if not os.path.exists(fp):
        return []
    try:
        return (json.load(open(fp, encoding="utf-8")) or {}).get("items") or []
    except Exception:
        return []

def _generate_title_candidates(key, n=5):
    """基于本书生成候选标题并落盘 05-标题候选.json（与已有条目去重、封顶 20）。

    素材：plan 的 config/meta（题材/基调等）+ 大纲尾部 + plan_digest 进度摘要；
    出词复用 workflow.gen_titles(cfg, n=n)。失败返回 []。"""
    proj = _get_project(key)
    if not proj:
        return []
    # v3.3.0：拟题泛化到四文体——按 _plan_of 读各自计划，素材按文体取
    _med, _plan_fp, _plan = writer._plan_of(proj.path)
    if _med and _plan:
        plan = _plan
    else:
        plan = proj.plan() or {}
        _med = "novel"
    cfg = dict(plan.get("config") or {})
    cfg["medium"] = _med
    meta = plan.get("meta") or {}
    for k in ("genre", "tone", "theme", "idea", "conflict", "protagonist"):
        if not cfg.get(k) and meta.get(k):
            cfg[k] = meta[k]
    if not cfg.get("idea"):
        # 创意种子：小说取大纲尾部；剧本取创作圣经；诗词取题记/意象表；散文取 brief
        _seeds = {"novel": ("02-大纲.md", "01-大纲.md"),
                  "script": ("00-创作圣经.md",),
                  "poetry": ("00-题记.md", "01-意象表.md"),
                  "prose": ("00-brief.md", "01-素材.md")}.get(_med, ("02-大纲.md", "01-大纲.md"))
        for fn in _seeds:
            p = os.path.join(proj.path, fn)
            if os.path.exists(p):
                try:
                    tail = open(p, encoding="utf-8").read()[-900:].strip()
                except Exception:
                    tail = ""
                if tail:
                    cfg["idea"] = tail[-160:]
                break
    try:
        from bot import longform as _lf
        d = _lf.plan_digest(proj) or {}
        if d.get("summary"):
            cfg.setdefault("special", str(d["summary"]))
    except Exception:
        pass
    try:
        titles = workflow.gen_titles(cfg, n=n)
    except Exception:
        return []
    items = [t for t in (titles or []) if isinstance(t, dict) and t.get("title")]
    if not items:
        return []
    at = time.strftime("%Y-%m-%dT%H:%M:%S")
    for x in items:
        x.setdefault("at", at)
    fp = os.path.join(proj.path, "05-标题候选.json")
    old = []
    if os.path.exists(fp):
        try:
            old = (json.load(open(fp, encoding="utf-8")) or {}).get("items") or []
        except Exception:
            old = []
    merged, seen = [], set()
    for x in items + [o for o in old if isinstance(o, dict) and o.get("title")]:
        t = str(x.get("title"))
        if t in seen:
            continue
        seen.add(t)
        merged.append({"title": t, "technique": x.get("technique", ""),
                       "why": x.get("why", ""), "at": x.get("at") or at})
    merged = merged[:20]
    atomic_write_json(fp, {"updated_at": at, "items": merged})
    return items

def _chat_apply_title(s, key, title):
    res = _apply_title(key, title)
    if not res.get("ok"):
        return f"⚠️ 改名失败：{res.get('error') or '未知错误'}"
    s["project"] = res["key"]
    s["title_candidates"] = None
    return f"✅ 《{res['name']}》已改好。"

def _chat_title_cmd(s, key, msg):
    """chat 内标题命令：生成候选 / 采用N / 改名为Y（与 /api/title/* 同一套底层函数）。"""
    if (re.search(r"几个|候选|再想想|重新起|想想|起几个|来几个", msg)
            or re.fullmatch(r"(标题|书名|改标题|改书名|换标题|换书名|重命名|改名|换名)", msg)):
        items = _generate_title_candidates(key, n=5)
        if not items:
            return "⚠️ 标题候选生成失败（模型不可用或写作计划缺失），稍后再试。"
        s["title_candidates"] = items
        lines = [f"【{i + 1}】《{x.get('title', '')}》—— {x.get('technique', '')}，{x.get('why', '')}"
                 for i, x in enumerate(items[:5])]
        return ("📚 为本书拟了几组标题候选：\n" + "\n".join(lines)
                + "\n\n回复数字采用，或直接说「改名为Y」。")
    m = re.search(r"采用\s*(\d+)", msg)
    if m:
        i = int(m.group(1)) - 1
        items = s.get("title_candidates") or _read_title_items(key)
        if 0 <= i < len(items) and items[i].get("title"):
            return _chat_apply_title(s, key, items[i]["title"])
        return "⚠️ 没有这个编号的候选，先说「给我几个书名」生成一批。"
    m = re.search(r"(?:改名为|改名成|改名叫|改叫|换名为|换名成|换名叫|重命名为|重命名成|书名叫|小说名叫)\s*"
                  r"[《「\"']?([^》」\"'\s，。]+)", msg)
    if m and m.group(1):
        return _chat_apply_title(s, key, m.group(1))
    return "关于标题：说「给我几个书名」生成候选；「采用N」用第 N 个；或直接说「改名为Y」。"

def _chat_group(s, proj, msg, plan, st, name):
    """v2.6.1：@Agent 群聊模式。
    解析被 @ 的 Agent 列表，注入完整作品上下文（计划摘要、已写进度、人物设定），
    让每个被 @ 的 Agent 都能看到全部交流内容并有序回复。"""
    # 解析 @Agent名 列表（支持中文 Agent 名称）
    at_names = re.findall(r"@([^\s@]+)", msg)
    if not at_names:
        return "请在 @ 后输入要邀请的 Agent 名称。"
    # 去掉 @Agent 前缀，提取实际问题
    question = re.sub(r"@[^\s@]+\s*", "", msg).strip()
    if not question:
        question = "请汇报当前进度和遇到的问题。"

    # 构建作品上下文摘要
    # v3.2.0：剧本/诗词/散文的 @Agent 也用各自文体的上下文（此前全是小说口径空壳）
    _kb = os.path.basename(proj.path)
    _med = {"s_": "script", "p_": "poetry", "e_": "prose", "t_": "thesis",
            "c_": "children", "n_": "news", "k_": "copy", "o_": "other"}.get(_kb[:2])
    if _med:
        try:
            from bot import assist as _assist
            ctx_block = _assist._medium_context(proj, _kb, _med, plan if isinstance(plan, dict) else {})
            if question:
                ctx_block += f"\n\n【用户问题】\n{question}\n"
            context = ctx_block
            # 跳到统一的 LLM 调用段（下方小说上下文构建逻辑不适用）
            return _chat_group_llm(s, context, question, at_names, name,
                                   cfg=(plan if isinstance(plan, dict) else {}).get("config") or {})
        except Exception:
            pass
    chs = plan.get("chapters") or []
    done = writer.done_chapters(plan, proj.path)
    total = len(chs)
    chars = plan.get("characters") or plan.get("cast") or []
    char_summary = ""
    if chars:
        char_summary = "\n".join(
            f"  - {c.get('name','')}：{c.get('role','') or c.get('desc','')}"[:120]
            for c in chars[:10]
        )
    outline_tail = ""
    for fn in ("02-大纲.md", "01-大纲.md"):
        p = os.path.join(proj.path, fn)
        if os.path.exists(p):
            try:
                outline_tail = open(p, encoding="utf-8").read()[-600:].strip()
            except Exception:
                pass
            break

    context = (
        f"【作品上下文】\n"
        f"书名：{name}\n"
        f"进度：{done}/{total} 章已完成，已写 {st.get('words', 0)} 字\n"
        f"状态：{'创作中' if st.get('running') else '已暂停' if st.get('paused') else '在库'}\n"
    )
    if char_summary:
        context += f"主要角色：\n{char_summary}\n"
    if outline_tail:
        context += f"大纲尾部摘要：\n{outline_tail}\n"
    context += f"\n【用户问题】\n{question}\n"

    if s.get("digest"):
        context += f"\n对话进度摘要（自动压缩）：\n{s['digest'][:1500]}\n"
    return _chat_group_llm(s, context, question, at_names, name,
                           cfg=(plan if isinstance(plan, dict) else {}).get("config") or {})


def _chat_group_llm(s, context, question, at_names, name, cfg=None):
    """@Agent 群聊的统一 LLM 调用段（v3.2.0：小说/剧本/诗词/散文共用）。"""
    # 构建 Agent 角色映射
    try:
        av = agents.bindings_view() or {}
        all_agents = av.get("agents") or []
    except Exception:
        all_agents = []
    agent_map = {}
    for a in all_agents:
        label = a.get("label") or ""
        agent_key = a.get("key") or a.get("agent") or ""
        stage = a.get("stage") or ""
        desc = a.get("desc") or ""
        if label:
            agent_map[label] = a
        if agent_key:
            agent_map[agent_key] = a

    # 为每个被 @ 的 Agent 构建回复
    replies = []
    for aname in at_names:
        a = agent_map.get(aname)
        if not a:
            # 模糊匹配
            for k, v in agent_map.items():
                if aname in k or k in aname:
                    a = v
                    aname = a.get("label") or k
                    break
        if not a:
            replies.append(f"【{aname}】未找到此 Agent，请检查名称。")
            continue

        label = a.get("label") or aname
        stage = a.get("stage") or ""
        desc = a.get("desc") or ""
        system_prompt = (
            f"你是《{name}》创作团队中的「{label}」岗位（{stage}）。"
            f"职责：{desc}。\n"
            f"你正在参与群聊讨论。其他 Agent 也在场，你们各自从自己的专业角度回复。"
            f"不要重复其他人的发言，直接给出你的专业意见和行动建议。\n"
            f"{context}"
        )
        try:
            resp = llm.chat([
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": question}
            ], cfg=cfg or {})
            text = resp.strip() if isinstance(resp, str) else str(resp).strip()
            if text:
                replies.append(f"【{label}】{text}")
        except Exception as e:
            replies.append(f"【{label}】（暂时无法响应：{e}）")

    header = f"👥 群聊讨论（{len(at_names)} 位 Agent 参与）\n问题：{question}\n"
    return header + "\n\n".join(replies)


# ══════════ v4.37.0：总编辑工作单 / 结构提案执行器 ══════════
_MED_OF_PREFIX = {"s_": "script", "p_": "poetry", "e_": "prose", "t_": "thesis",
                  "c_": "children", "n_": "news", "k_": "copy", "o_": "other"}


def _med_of_key(key):
    return _MED_OF_PREFIX.get(str(key or "")[:2], "novel")


def _persist_brief(proj, brief_data, source_text, kind="directive"):
    """把总编辑翻译好的工作单落盘。失败返回 {}，不影响主链路。"""
    try:
        pdir = getattr(proj, "path", "") or ""
        return brief_mod.add(pdir, brief_data or {}, source_text=source_text, kind=kind) if pdir else {}
    except Exception:
        return {}


def _brief_for_rewrite(brief_data, chapters):
    """一次性改写要求不能悄悄变成全书长期政策：没给范围就锁到本次重写的章号上。"""
    b = dict(brief_data or {})
    _chs = sorted({int(x) for x in (chapters or []) if str(x).strip().isdigit()})
    if not b.get("scope"):
        b["scope"] = "chapters"
        b["chapters"] = _chs
    elif b.get("scope") == "chapters" and not b.get("chapters"):
        b["chapters"] = _chs
    return b


def _exec_directive(proj, key, msg, brief_data):
    b = dict(brief_data or {})
    b.setdefault("scope", "book")
    if not b.get("goal"):
        b["goal"] = msg[:400]
    if _med_of_key(key) != "novel":
        # 非小说没有章节队列，保存工作单后立刻走改稿通道
        _persist_brief(proj, b, msg)
        from bot import assist as _assist_mod
        try:
            res = _assist_mod.assist(key, _med_of_key(key), msg)
        except Exception as e:
            return f"⚠️ 改稿请求失败：{e}"
        if res and res.get("ok"):
            return res.get("text") or "已处理。"
        return (res or {}).get("text") or "这条要求我没能落到稿子上，请再说具体一点。"
    item = _persist_brief(proj, b, msg)
    if not item:
        if writer.queue_msg(key, msg):
            return "这条我记下了，会并入接下来的创作。"
        return "⚠️ 这条要求没能存下来（写作计划缺失？），请检查这本书是否完整。"
    scope, chs = item.get("scope"), item.get("chapters") or []
    if scope == "next":
        lines = brief_mod.render_lines(item)
        if writer.queue_msg(key, "；".join(lines) or msg, immediate=True):
            brief_mod.set_status(getattr(proj, "path", ""), item["id"], "done")
            return "记下了。下一章会按这个写，不用你再提醒。"
        return "记下了，但当前没法排进下一章（写作计划缺失），后续章节会按它执行。"
    if scope == "chapters":
        return (f"我记到第{'、'.join(map(str, chs))}章的工作单上了。"
                f"要我现在就按这个改这一{'章' if len(chs) == 1 else '几章'}吗？")
    return "记下了。从接下来这一章起，写作、改写、审稿都会按这个要求执行。"


def _exec_show_briefs(proj, key):
    try:
        items = brief_mod.open_items(getattr(proj, "path", "") or "")
    except Exception:
        items = []
    if not items:
        return "现在没有挂着的工作单。你直接把要求说出来，我会先理解，再翻译成团队能执行的指令。"
    lines = [f"📋 当前生效 {len(items)} 张工作单（新→旧）："]
    for i, x in enumerate(items[:12], 1):
        lines.append(f"{i}. {brief_mod.render_one(x)}")
    if len(items) > 12:
        lines.append(f"…另有 {len(items) - 12} 张较早的工作单。")
    return "\n".join(lines)


def _exec_revoke_briefs(proj, params):
    pdir = getattr(proj, "path", "") or ""
    try:
        items = brief_mod.open_items(pdir)
    except Exception:
        items = []
    if not items:
        return "现在没有生效中的工作单，不用撤。"
    target = None
    idx = params.get("index")
    if idx not in (None, ""):
        try:
            i = int(idx) - 1
            if 0 <= i < len(items):
                target = items[i]
        except (TypeError, ValueError):
            pass
    if target is None and params.get("chapter") not in (None, ""):
        try:
            ch = int(params["chapter"])
        except (TypeError, ValueError):
            ch = None
        if ch:
            target = next((x for x in items if x.get("scope") == "chapters"
                           and ch in (x.get("chapters") or [])), None)
            if target is None:
                return f"第{ch}章没有挂着章级工作单（全书要求不会被单章撤销）。"
    if target is None:
        target = items[0]
    if brief_mod.revoke(pdir, brief_ids=[target.get("id")]):
        return f"撤掉了这条工作单：{brief_mod.render_one(target)}。之后写作、改写、评分都不再按它执行。"
    return "⚠️ 撤销没成功（工作单文件可能被占用），请稍后再试。"


def _exec_plan_change(proj, key, msg, params, brief_data):
    if _med_of_key(key) != "novel":
        return "结构调整目前只支持小说；这类文体可以直接说「第几段改成什么」，我让改稿师处理。"
    if brief_data:
        _persist_brief(proj, brief_data, msg, kind="plan")
    scope = str(params.get("scope") or "window").strip().lower()
    if scope not in ("book", "volume", "arc", "window", "chapter"):
        scope = "window"
    instruction = str(params.get("instruction") or msg).strip()[:4000]
    try:
        from bot import longform as _lf
        prop = _lf.replan(proj, scope=scope, instruction=instruction, reason="author")
    except Exception as e:
        return f"⚠️ 结构重规划没跑起来：{e}"
    if not prop:
        return "⚠️ 这次没能生成结构提案，请稍后再试。"
    _what = prop.get("summary") or "结构调整"
    _aff = prop.get("affected_chapters") or []
    _range = f"第{min(_aff)}–{max(_aff)}章" if _aff else "后续章节"
    if prop.get("requires_past_rewrite"):
        return (f"我按你的意思拟了一版结构调整：{_what}（涉及{_range}，含已写章节）。"
                f"改动会动到成稿，先放在提案里——你说「按这个改」我再应用，并告诉你哪几章需要重写。")
    try:
        from bot import supervisor as _sup
        auto = _sup.autonomy_mode() == "auto"
    except Exception:
        auto = False
    if auto:
        try:
            res = _lf.apply_replan(proj, prop.get("id"), allow_past=False)
        except Exception as e:
            res = {"ok": False, "error": str(e)}
        if res.get("ok"):
            return f"结构调整已落实：{_what}（{_range}）。后面的章节会按新结构推进。"
        return f"结构提案已生成：{_what}（{_range}），但自动应用没成功：{res.get('error')}。"
    return (f"我按你的意思拟了一版结构调整：{_what}（{_range}）。"
            f"提案已生成——你说「就按这个改」我就应用；不急着动就再放放。")


def _exec_apply_proposal(proj, params):
    try:
        from bot import longform as _lf
        props = _lf.list_proposals(proj, status="pending")
        if not props:
            return "现在没有待确认的结构提案。先说清你想怎么改，我来拟一版。"
        prop = props[0]
        res = _lf.apply_replan(proj, prop.get("id"), allow_past=bool(params.get("allow_past")))
        if res.get("ok") is False:
            err = str(res.get("error") or "")
            if "allow_past" in err:
                return ("这版提案会动到已经写完的章节。你确认要连成稿一起改的话，我就按它应用并安排重写；"
                        "只想改后面的章节就说「只改没写的」。")
            return f"⚠️ 提案没能应用：{err}"
        _aff = res.get("applied_cards") or []
        return ("✅ 已按提案调整结构"
                + (f"（涉及第{'、'.join(map(str, _aff[:12]))}章）" if _aff else "")
                + "。后面的写作会按新结构走。")
    except Exception as e:
        return f"⚠️ 应用提案失败：{e}"


def _exec_cancel_task(key, params):
    kind = str(params.get("kind") or "all").strip().lower()
    stopped = []
    if kind in ("rewrite", "all"):
        try:
            writer.cancel_rewrite(key)
            stopped.append("改写")
        except Exception:
            pass
    if not stopped:
        return "评分任务没有单独的停止开关；它跑完当前章就结束，不会改动正文。"
    return (f"已经让{'、'.join(stopped)}任务在下一个检查点停下——当前章可能还会写完，"
            f"之后的章节不会再开新轮。")


def _chat_health_check(proj, key, name):
    if str(key)[:2] in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
        return "体检目前针对小说章节；其他文体可以直接说「检查全文」走对应审校。"
    try:
        report = writer.book_health.preflight(proj, "作者手动体检")
    except Exception as e:
        return f"⚠️ 体检失败：{e}"
    audit = report.get("audit") or {}
    repair = report.get("repair") or {}
    fixed = len(repair.get("repaired") or [])
    left = {"字数不足": len(audit.get("short") or []),
            "结尾截断": len(audit.get("truncated") or []),
            "说明文字": len(audit.get("meta") or []),
            "缺文件": len(audit.get("missing") or [])}
    left = {k: v for k, v in left.items() if v}
    extra = []
    try:
        from bot import canon
        data = report.get("canon") or {}
        if data:
            extra.append(canon.brief(data))
    except Exception:
        pass
    try:
        from bot import engine_check
        data = engine_check.scan(proj)
        if data.get("counts", {}).get("high") or data.get("counts", {}).get("warn"):
            extra.append(engine_check.brief(data))
    except Exception:
        pass
    tail = ("\n" + "\n".join("· " + x for x in extra)) if extra else ""
    if not fixed and not left:
        return (f"✅ 《{name}》体检通过：{audit.get('total', 0)} 章正文完整，"
                "没有字数不足、截断或说明文字。" + tail)
    message = f"🩺 《{name}》体检完成："
    if fixed:
        message += f"已从版本库还原 {fixed} 章；"
    if left:
        message += "仍需处理 " + "、".join(f"{k} {v} 章" for k, v in left.items()) + "。"
        message += "说「把字数不足和结尾截断的章节补好」我就按原情节逐章补足/收尾。"
    else:
        message += "其余章节完整。"
    return message + tail


def _chat_retrofit(proj, key, name, intent):
    if str(key)[:2] in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
        return "⚠️ 旧书整改目前只支持小说。"
    try:
        from bot import retrofit
        report = retrofit.run(proj, quiet=True)
    except Exception as e:
        return f"⚠️ 旧书整改扫描失败：{e}"
    top = report.get("surgical") or []
    lines = [f"🧾 《{name}》旧书整改方案（已写 {report.get('chapters', 0)} 章 / 约 {report.get('words', 0)} 字）",
             f"· 书名：{(report.get('title_coverage') or 0):.0%} 的章提到书名关键词 → {report.get('title_decision')}。{report.get('title_fix')}",
             f"· 建议先改 {len(top)} 章（按顺序）："]
    for i, item in enumerate(top[:10], 1):
        tier = {1: "①字数", 2: "②低分", 3: "③引擎", 4: "④文书", 5: "⑤章卡"}.get(item["tier"], "")
        lines.append(f"  {i}. 第{item['n']}章 {tier}：{'；'.join((item.get('reasons') or [])[:2])[:70]}")
    lines.append(f"完整清单见 {retrofit.REPORT_MD}。")
    if intent == "retrofit_rewrite":
        execute = [x["n"] for x in top if x["tier"] != 5][:20]
        if not execute:
            return "\n".join(lines) + "\n（没有可重写的章；⑤类请先补章卡规划。）"
        writer.supersede_rewrites(key)
        writer.clear_pause(key)
        writer.start_task(
            key, "rewrite", f"旧书整改《{name}》（先改 {len(execute)} 章）",
            execute,
            batch=lambda todo: writer.run_parallel_rewrite(
                key, chapters=todo, workers=3, max_rounds=2, target=75),
            params={"workers": 3, "max_rounds": 2, "target": 75, "mode": "retrofit"})
        lines.append(f"⚡ 已启动这 {len(execute)} 章的外科手术式重写：每章改稿分必须高于原稿，"
                     "否则自动回滚；全书不动。")
    else:
        lines.append("要执行，点「旧书整改并改写」或说「按这份清单改」。")
    return "\n".join(lines)


def _chat_attached(s, proj, msg):
    """attached 分支路由：待选书名/数字采纳 → @Agent → 总编辑理解并派活；
    总编辑不可用时回退标题规则/规划器/NLU/即时队列。"""
    key = s["project"]
    # v5.5：key 规范化——proj 可能已按 rename 别名落到新家（选书名 os.rename /
    # 极速自动定名）。磁盘目录名才是 canonical key；旧 key 仅作别名存续。
    # 不规范化的话，任务档案/创作事件/livejob/写作注册表全都查旧 key，
    # 总编辑把新书看成《未命名》空书（实测开书断层）。
    # v5.5.2：规范化放在 plan()/status() 读取之后——缓存住的 Project 实例要靠
    # 读盘触发 Project._follow_rename 懒跟随到新家；先读再规范化，改名后的
    # 第一轮消息就能拿到 canonical key（直聊建书的新书第一次自动定名即此场景）。
    plan = proj.plan() or {}
    st = proj.status()
    try:
        _ckey = os.path.basename(proj.path or "") if proj is not None else ""
    except Exception:
        _ckey = ""
    if _ckey and _ckey != key:
        key = _ckey
        s["project"] = _ckey
    _, _, plan = _book_plan_of(proj)
    plan = plan or {}
    if st.get("state") in ("missing", "", None):
        # 剧本/诗词/散文没有 02-写作计划.json：用全文体元数据补齐，
        # 否则「进度」会按小说口径回「第 0/0 章」这种死胡同回复。
        it = writer.library_item(key)
        if it:
            st["state"] = it.get("state") or st.get("state")
            st["name"] = it.get("name") or st.get("name")
            st["done"] = it.get("done", 0)
            st["total"] = it.get("total", 0)
            st["words"] = it.get("total_words", 0)
            st["running"] = bool(it.get("running"))
            st["paused"] = bool(it.get("paused"))
    name = st.get("name") or plan.get("novelName") or os.path.basename(proj.path)
    # 只信线程级 running（Project.running）。plan 的 state=in_progress 会跨重启残留，
    # 拿它当「活着」会让「继续」误报正在创作而不真正续写。
    running = bool(st.get("running"))
    # 候选给出后的数字回复 = 采用（认「2」「采用2」「选2」「#2」）
    m = re.fullmatch(r"(?:采用|选|用|#)?\s*(\d{1,2})\s*[#号]?", msg) if s.get("title_candidates") else None
    if m:
        return _chat_title_cmd(s, key, "采用" + m.group(1))
    # ── v2.6.1：@Agent 群聊模式 ──
    # 消息以 @ 开头时，解析被 @ 的 Agent 列表，注入完整作品上下文后调用 LLM 群聊
    if msg.startswith("@"):
        return _chat_group(s, proj, msg, plan, st, name)

    # v4.30.0：待选书名状态下，回复数字 / 「采用N」 / 「改名X」直接采纳——
    # 此前这些回复会被折进创作队列（书名永远采纳不了），或经旧目录重建出第二个对话
    if (plan.get("meta") or {}).get("awaiting_title"):
        m_pick = re.fullmatch(r"(?:采用|选|用|#)?\s*([1-9]\d?)\s*[#号]?", msg.strip())
        m_rename = re.match(r"^(?:改名|书名)(?:叫|为|改成|换成)?\s*[《『\"]?(.{1,60}?)[》』\"]?$", msg.strip())
        if m_rename and m_rename.group(1).strip():
            res = _apply_title(key, m_rename.group(1).strip())
            if res.get("ok"):
                return (f"✅ 已收到，将以《{res.get('name')}》进行创作，现在马上安排创作——"
                        f"总编辑已接手，进度在本对话全程汇报。{_title_progress_line(res.get('key'))}")
            return f"⚠️ 书名应用失败：{res.get('error')}"
        if m_pick:
            titles = plan.get("titles") or []
            idx = int(m_pick.group(1)) - 1
            if 0 <= idx < len(titles):
                t = str((titles[idx] or {}).get("title") or "").strip()
                if t:
                    res = _apply_title(key, t)
                    if res.get("ok"):
                        return (f"✅ 已收到，将以《{t}》进行创作，现在马上安排创作——"
                                f"总编辑已接手，规划师/作家/审稿人各就各位，进度在本对话全程汇报。"
                                f"{_title_progress_line(res.get('key'))}")
                    return f"⚠️ 书名应用失败：{res.get('error')}"
            return f"该书名序号不存在，请回复 1-{len(titles) or 5}，或直接说「改名为你想用的书名」。"

    # v4.22.0：意图分发抽成嵌套函数 _run —— 供「LLM 规划器」逐步调用（多步任务/任意表述）
    def _run(intent, params, brief_data=None):
        nonlocal key, proj, plan, st, name, running
        # v5.5：每步动作执行前重取当前绑定——书名确认（set_title/_apply_title）
        # 与「继续写作」常在同一次总编辑决策里（actions=[set_title, write]），
        # 改名换 key 后后续步骤必须落到新书：状态查询/继续/写作一律不得再看到
        # 旧 key 的空书或《未命名》。
        _cur_key = str(s.get("project") or "") or key
        if _cur_key and _cur_key != key:
            _p2 = _get_project(_cur_key)
            if _p2 is not None:
                key = os.path.basename(_p2.path) or _cur_key
                s["project"] = key
                proj = _p2
                _, _, _book_plan = _book_plan_of(proj)
                plan = _book_plan or plan
                st = proj.status()
                name = st.get("name") or plan.get("novelName") or key
                running = bool(st.get("running"))
        params = params or {}
        # v5.5.1：动作执行链停摆自检——批量写作线程已死但注册表残留（_RUNNING_BOOKS /
        # Project.running / mark_pipeline / livejob）时，running 口径永远是 True，
        # 「继续」被防重入拦死、界面永远「创作中」却没动静（实测《实习生掉马那天》）。
        # 总编辑 write / resume_task / 批量写等一切动作执行前先收口残留，再刷新状态口径。
        if str(key)[:2] not in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
            try:
                if writer.registry_selfcheck(key, proj):
                    st = proj.status()
                    running = bool(st.get("running"))
            except Exception:
                pass
        # v4.37.0：总编辑动作名与旧 planner/NLU 的 intent 名并存，先做等价映射
        if intent == "discuss":
            return None
        if intent == "read_chat":
            # v4.38.1：跨作品读取聊天记录——作者问「读一下某本书最后交流了什么」时，
            # 总编辑直接读真实 chat_log，不凭记忆编造。
            return chief_mod.read_last_chat(
                str(params.get("project") or ""), limit=params.get("limit") or 6,
                current_key=key, current_pdir=proj.path)
        # v5.5.2：防呆——create_book 只属于无绑定的「直接开聊」会话。已绑定书时一律拒绝
        # 并给指引，防止在书里说「我想写本XX」误触发，把当前会话悄悄换绑到一本新书。
        if intent == "create_book":
            return (f"当前对话绑定的是《{name}》，建书要在没有绑定作品的「直接开聊」里说"
                    f"（首页的『直接开聊』入口，或说一句「我想写一本XX」）。\n"
                    f"要继续《{name}》直接说「继续」或提要求；要另开新书也可以点左侧『新建作品』走向导。")
        if intent == "health_check":
            return _chat_health_check(proj, key, name)

        if intent in ("retrofit_scan", "retrofit_rewrite"):
            return _chat_retrofit(proj, key, name, intent)

        if intent in ("report_status", "show_outline", "audit", "export", "new_project", "pause"):
            intent = {"report_status": "query_status", "show_outline": "query_outline",
                      "audit": "consistency_audit", "export": "export_book",
                      "new_project": "new_project", "pause": "pause_writing"}[intent]

        # 总编辑的「写」：count/mode 决定是接着写、批量写还是一次写完
        if intent == "write":
            _count = params.get("count")
            _mode = str(params.get("mode") or "").strip().lower()
            if _mode == "start":
                return _run("start_writing", {})
            if _mode == "resume_task":
                return _run("resume_task", {"batch_size": _count})
            # v5.8.0：协作模式（逐章确认）——「继续/采用」= 采用当前待确认章并写下一章
            if _mode == "collab_next":
                return _run("collab_next", {})
            _cs = str(_count if _count is not None else "").strip().lower()
            if _cs in ("", "none", "continue", "next"):
                return _run("resume_writing", {})
            if _cs in ("all", "全部", "所有", "0"):
                return _run("start_writing_all", {})
            _m = re.search(r"\d+", _cs)
            return _run("batch_writing", {"batch_size": _m.group() if _m else _cs})

        # v5.8.0：collab_mode —— 人机共同创作（逐章确认）开关
        if intent == "collab_mode":
            if str(key)[:2] in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
                return "⚠️ 逐章确认（协作模式）目前只支持小说；其他文体可逐章在对话里提修改意见。"
            _enabled = bool(params.get("enabled", True))
            plan = proj.plan() or {}
            if not plan.get("chapters"):
                return (f"⚠️ 《{name}》还没有写作计划，先等规划完成再设置创作模式"
                        f"（说「进度」可查看）。")
            plan.setdefault("meta", {})["collab_review"] = _enabled
            proj.save_plan(plan)
            proj.log("🤝 协作模式已开启：每章写完暂停等作者确认（说「继续」采用并写下一章）"
                     if _enabled else "⚡ 协作模式已关闭：回到自动连续写作，不再逐章停下")
            if _enabled:
                return (f"🤝 已开启《{name}》的逐章确认：以后每章写完都会停下来等你把关——"
                        f"说「继续」采用当前章并写下一章，「重写本章」重新生成，"
                        f"也可以去工作台改稿后说「采用继续」。设置页的「高级 → 创作模式」也能切换。")
            # 关闭时若正停在待确认章：视为作者放行，直接续写（「自动写」就是不想再停）
            _ac = writer.collab_awaiting_key(key)
            if _ac and not running and writer.resume_book(key):
                return (f"⚡ 已关闭《{name}》的逐章确认：回到自动连续写作。"
                        f"正停着的第 {_ac} 章视为已确认，直接继续往下写。")
            return f"⚡ 已关闭《{name}》的逐章确认：回到自动连续写作，不再逐章停下。"

        # v5.8.0：collab_next —— 协作模式「采用当前待确认章并继续写下一章」
        if intent == "collab_next":
            if str(key)[:2] in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
                return "⚠️ 逐章确认（协作模式）目前只支持小说。"
            if running:
                st2 = proj.status()
                return (f"📖 《{name}》正在创作中（第 {st2['done']}/{st2['total']} 章），"
                        f"无需确认；写完当前章后若仍开启逐章确认会自动停下等你把关。")
            _ac = writer.collab_awaiting_key(key)
            if not _ac:
                return (f"ℹ️ 《{name}》当前没有停在待确认的章节"
                        f"（协作模式未开启，或没有待把关的章）。"
                        f"说「开启逐章确认」可打开协作模式。")
            if not writer.resume_book(key):
                st2 = proj.status()
                if st2.get("state") == "completed":
                    return (f"✅ 第 {_ac} 章已按你确认采用——全书正文已齐"
                            f"（{st2['done']}/{st2['total']} 章），创作完成。")
                return f"⚠️ 无法继续《{name}》：写作计划缺失或已完本。"
            return (f"🤝 第 {_ac} 章已按你确认采用，继续第 {_ac + 1} 章…"
                    f"（协作模式仍开启：每章写完还会停下等你把关）")

        if intent == "rewrite_chapters":
            if _med_of_key(key) != "novel":
                return "逐章重写目前只支持小说；这类文体可以直接说「把第几段改成什么」，我让改稿师处理。"
            _raw_chs = params.get("chapters")
            if not isinstance(_raw_chs, list):
                _raw_chs = [_raw_chs] if _raw_chs not in (None, "") else []
            _chs = sorted({int(x) for x in _raw_chs if str(x).strip().isdigit()})
            if not _chs:
                _one = _parse_chapter_no(msg)
                _chs = [_one] if _one else []
            if not _chs:
                return "要改哪一章？告诉我章号，或者说说哪段不对劲，我来定位。"
            # v5.8.0：协作模式待确认章的重写（会话里说「重写本章/重写第 n 章」）——
            # 不用 clear_pause 抹掉待确认位，改由 begin/end_collab_rewrite 记住并恢复
            # （重写完成后仍停在本章待确认，不自动继续写下一章）。
            if not writer.begin_collab_rewrite(key):
                writer.clear_pause(key)
            _item = _persist_brief(proj, _brief_for_rewrite(brief_data, _chs), msg,
                                   kind="rewrite") if brief_data else {}
            _dims = brief_mod.render_lines(_item) if _item else [msg]
            if _start_rewrite(key, chapters=_chs, dimensions=_dims):
                if len(_chs) == 1:
                    return (f"已安排第{_chs[0]}章局部重写"
                            + ("，会按你刚说的验收标准逐条核对。" if _item else "，完成后状态 pane 可见。"))
                return (f"已安排第{'、'.join(map(str, _chs))}章重写"
                        + ("，会按你刚说的验收标准逐条核对。" if _item else "。"))
            return "⚠️ 重写任务启动失败，请稍后再试。"

        if intent == "rewrite_below":
            _below = params.get("below")
            try:
                _below = int(float(str(_below).replace("分", ""))) if _below not in (None, "") else None
            except (TypeError, ValueError):
                _below = None
            if _below:
                return _run("rewrite_low_score",
                            {"below": _below, "target": params.get("target")}, brief_data)
            return _run("rewrite_all_below", {}, brief_data)

        if intent == "rewrite_short":
            # v4.38.2：按「正文字数」重写短章——与按评分筛选彻底分开。
            # 最新指令优先：先让旧批量改写失效，再按当前磁盘字数重算清单并立即开跑。
            if str(key)[:2] in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
                return "⚠️ 按字数重写目前只支持小说；其他文体请直接说「把第几段写到多少字」。"
            _bw = params.get("below_words")
            try:
                _bw = int(float(str(_bw).replace("字", ""))) if _bw not in (None, "") else None
            except (TypeError, ValueError):
                _bw = None
            if not _bw:
                _m = (re.search(r"(?:低于|少于|不到|不足|小于)\s*(\d+)\s*字", msg)
                      or re.search(r"(\d+)\s*字(?:以下|以内|之下)", msg))
                _bw = int(_m.group(1)) if _m else 3000
            _bw = max(100, min(50000, int(_bw)))
            writer.supersede_rewrites(key)
            writer.clear_pause(key)
            _pf = {}
            try:
                _pf = writer.book_health.preflight(proj, "按字数重写", _bw)
            except Exception:
                pass
            _shorts = writer.short_chapters(proj, _bw)
            _cuts = list(((_pf.get("audit") or {}).get("truncated") or []))
            if not _shorts and not _cuts:
                _n_rep = len(((_pf.get("repair") or {}).get("repaired") or []))
                _extra = (f"另外已从版本库还原 {_n_rep} 章被写成说明文字/半句截断的原稿。"
                          if _n_rep else "")
                return f"✅ 按正文实测，没有少于 {_bw} 字或结尾截断的章节，无需重写。{_extra}"
            _chs = sorted({x["ch"] for x in _shorts} | {x["ch"] for x in _cuts})
            if brief_data:
                _persist_brief(proj, _brief_for_rewrite(brief_data, _chs), msg, kind="rewrite")
            jid = _rw_claim(key)
            writer.start_task(
                key, "rewrite", f"重写《{name}》字数不足/截断的章节", _chs,
                batch=lambda todo: _rw_short_batch(key, todo, _bw, jid),
                params={"mode": "expand_short", "below_words": int(_bw), "workers": 2})
            _head = "、".join(str(x) for x in _chs[:8])
            _desc = f"正文少于 {_bw} 字的有 {len(_shorts)} 章"
            if _cuts:
                _desc += f"，另有 {len(_cuts)} 章字数够但结尾截断"
            return (f"⚡ 已停掉之前的批量改写，只按你最新的要求执行：{_desc}（第 {_head}"
                    f"{'…' if len(_chs) > 8 else ''} 章）。"
                    f"现在按原情节逐章补足/收尾，写完评分复核、明显降分就还原原稿。"
                    f"这一批会自动跑完，不需要你说「继续」。")

        if intent == "score_chapters":
            _chs = params.get("chapters") or []
            if not isinstance(_chs, list):
                _chs = [_chs]
            _chs = sorted({int(x) for x in _chs if str(x).strip().isdigit()})
            if not _chs:
                return _run("score_all_unscored", {})
            if str(key)[:2] in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
                return "⚠️ 逐章评分暂支持小说；其他文体请在评分详情里处理。"
            writer.start_task(
                key, "score", f"给《{name}》第{'、'.join(map(str, _chs[:8]))}章评分", _chs,
                per_chapter=lambda n, i: writer.score_chapter(proj, n))
            return (f"📚 已开始给第{'、'.join(map(str, _chs[:8]))}章评分"
                    f"{'…' if len(_chs) > 8 else ''}，完成后章节卡会显示质量分。")

        if intent == "directive":
            return _exec_directive(proj, key, msg, brief_data)

        if intent == "revoke_briefs":
            return _exec_revoke_briefs(proj, params)

        if intent == "plan_change":
            return _exec_plan_change(proj, key, msg, params, brief_data)

        if intent == "apply_plan_proposal":
            return _exec_apply_proposal(proj, params)

        if intent == "cancel_task":
            return _exec_cancel_task(key, params)

        if intent == "show_briefs":
            return _exec_show_briefs(proj, key)

        # query_status → 进度回复
        if intent == "query_status":
            mark = ("正在创作中" if st.get("running") else
                    "已暂停" if st.get("paused") else
                    "已完结" if st.get("state") == "completed" else "在库待写")
            # 单位随文体：剧本=场、诗词=轮、散文=阶段、小说=章
            _unit = {"s_": "场", "p_": "轮", "e_": "阶段", "c_": "篇", "n_": "阶段", "k_": "阶段", "o_": "阶段"}.get(str(key)[:2], "章")   # v4.24.16：单文档引擎按阶段计
            return (f"📖 《{name}》{mark}：{st['done']}/{st['total']} {_unit}，已写 {st['words']} 字。"
                    f"可随时问「进度」，或直接下修改指令。")

        # set_title → 标题命令
        if intent == "set_title":
            _t = params.get("title")
            if not _t and (plan.get("meta") or {}).get("awaiting_title"):
                # v5.5：「作者没挑书名直接说继续」的兜底——总编辑拍板定名时若没给出
                # 具体书名（params.title 为空），用首个候选顶上，绝不让流程卡在
                # awaiting_title 空转（set_title 空参旧实现只会回一句标题引导话术）。
                _cands = plan.get("titles") or (plan.get("meta") or {}).get("title_candidates") or []
                for _c in _cands:
                    _ct = str((_c or {}).get("title") or "").strip()
                    if _ct:
                        _t = _ct
                        break
            return _chat_title_cmd(s, key, msg if not _t else f"改名叫{_t}")

        # rewrite_chapter → 局部重写通道
        if intent == "rewrite_chapter":
            no = params.get("chapter_number") or _parse_chapter_no(msg)
            if no:
                return _run("rewrite_chapters", {"chapters": [no]}, brief_data)

        # pause_writing → 暂停
        if intent == "pause_writing":
            _rw_on = bool(_REWRITING.get(key, {}).get("running")) \
                or bool(_PARA_RW_RUNNING.get(key, {}).get("running"))
            if writer.pause_book(key):
                _tail = "；正在跑的改写/补字会在本章结束后停下，剩余章节已存档（说「继续」接着做）" if _rw_on else ""
                return f"⏸ 已暂停《{name}》的创作{_tail}。"
            return f"⚠️ 无法暂停《{name}》。"

        # query_outline → 大纲
        if intent == "query_outline":
            chs = plan.get("chapters") or []
            if not chs:
                return f"📖 《{name}》暂无大纲。"
            lines = [f"📖 《{name}》目录（共 {len(chs)} 章）："]
            for c in chs[:30]:
                mark = "✅" if c.get("status") == "completed" else "⏳" if c.get("status") == "in_progress" else "⬜"
                lines.append(f"  {mark} 第{c.get('chapterNumber', '?')}章 {c.get('title', '')}")
            if len(chs) > 30:
                lines.append(f"  …（还有 {len(chs) - 30} 章）")
            return "\n".join(lines)

        # export_book → 导出
        if intent == "export_book":
            return f"📥 请在「作品」面板点击《{name}》的「导出」按钮，可导出 Markdown / EPUB / PDF。"

        # new_project → 引导
        if intent == "new_project":
            return (f"当前对话已绑定《{name}》。要改这本书直接说（例如「第12章节奏再紧一点」"
                    f"「给女主加一场反击」）；要开新书请用左侧『新建作品』。")

        # v4.22.2：resume_task ——「继续」的真正含义：接着上次没做完那件事，而不是重新开始
        if intent == "resume_task":
            if str(key)[:2] in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
                intent = "resume_writing"       # 非小说文体走各自引擎的断点恢复
            else:
                if running:
                    return (f"📖 《{name}》正在创作中：{st['done']}/{st['total']} 章，"
                            f"不用再点继续，说「进度」可随时查。")
                try:
                    r = writer.resume_task(key, batch_size=params.get("batch_size"))
                except Exception as e:
                    r = {"ok": False, "text": f"恢复失败：{e}"}
                if not r.get("ok"):
                    return (f"⚠️ 没能接着上次的任务继续（{r.get('text') or '无可用断点'}）。"
                            f"可以说「写下一章」另起一个写作任务。")
                return f"▶ {r.get('text')}。已恢复运行，工作台可见进度。"

        # start_writing_all / start_writing / resume_writing → 启动或继续写作
        # v4.17.3：rewrite_low_score——自然语言按分数阈值改写低分章（「低于65分的全部重写，目标80分」）
        if intent == "rewrite_low_score":
            if str(key)[:2] in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
                return f"⚠️ 按分数改写暂支持小说；其他文体请用评分详情里的「多岗位并行改写」。"
            _below = params.get("below") or 65
            _tgt = params.get("target") or max(int(_below) + 15, 80)
            _lows = [p["ch"] for p in writer.per_chapter_scores(proj)
                     if isinstance(p.get("score"), (int, float)) and p["score"] < int(_below)]
            if not _lows:
                return f"✅ 没有低于 {_below} 分的章节（逐章分最低见「评分详情」），无需改写。"
            if brief_data:
                _persist_brief(proj, _brief_for_rewrite(brief_data, _lows), msg, kind="rewrite")
            # v4.38.2：最新指令优先——不再因为旧 job 在跑就拒绝作者
            writer.supersede_rewrites(key)
            writer.clear_pause(key)
            jid = _rw_claim(key)
            # v4.23.0：登记任务档案（以前这里漏登记 → 「继续」认不出这个任务，
            # 会掉去 resume_book 开写新章，把正在改写的书打断）
            writer.start_task(
                key, "rewrite", f"重写《{name}》低于 {_below} 分的章节", _lows,
                batch=lambda todo: _rw_batch(key, todo, _PARA_RW_RUNNING, target=int(_tgt), job=jid),
                params={"below": int(_below), "target": int(_tgt)})
            return (f"⚡ 已启动按分改写：{_lows.__len__()} 章低于 {_below} 分"
                    f"（第 {_lows[:8]}{'…' if len(_lows) > 8 else ''} 章），{3} 个岗位并行改写，"
                    f"目标 {int(_tgt)} 分——每章最多 2 轮，改写分必须高于原分否则回滚。完成后逐章汇报。")

        # v4.40.0：ordered_review——「按顺序审：先字数、再 60 分以下、最后其他」一次跑完
        if intent == "ordered_review":
            if str(key)[:2] in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
                return "⚠️ 顺序审校目前只支持小说；其他文体请说「检查全文」走对应审校。"
            _below = params.get("below_words")
            try:
                _below = int(float(str(_below).replace("字", ""))) if _below not in (None, "") else None
            except (TypeError, ValueError):
                _below = None
            if not _below:
                _m = (re.search(r"(?:低于|少于|不到|不足|小于)\s*(\d+)\s*字", msg)
                      or re.search(r"(\d+)\s*字(?:以下|以内|之下)", msg))
                _below = int(_m.group(1)) if _m else int(
                    (proj.plan() or {}).get("minWordsPerChapter") or 3000)
            try:
                _low = int(params.get("low_below") or 60)
            except (TypeError, ValueError):
                _low = 60
            _prev_short = []
            try:
                _prev_short = sorted({x["ch"] for x in writer.short_chapters(proj, _below)})
            except Exception:
                pass
            _prev_low = [p["ch"] for p in writer.per_chapter_scores(proj)
                         if isinstance(p.get("score"), (int, float)) and p["score"] < _low]
            _prev_eng = []
            try:
                from bot import engine_check as _eng
                _ed = _eng.scan(proj)
                _prev_eng = sorted({int(f["chapter"]) for f in (_ed.get("findings") or [])
                                    if f.get("level") in ("high", "warn") and f.get("chapter")})
            except Exception:
                pass
            _todo = sorted(set(_prev_short) | set(_prev_low) | set(_prev_eng))
            if not _todo:
                return (f"✅ 顺序审校没有发现要改的章：没有少于 {_below} 字的章、"
                        f"没有低于 {_low} 分的章、故事引擎也没有高风险项。")
            writer.supersede_rewrites(key)
            writer.clear_pause(key)
            writer.start_task(
                key, "rewrite", f"按顺序审校《{name}》",
                _todo,
                batch=lambda todo: writer.run_ordered_review(
                    key, short_below=_below, low_below=_low,
                    target=max(_low + 15, 75)),
                params={"mode": "ordered", "below_words": int(_below),
                        "low_below": int(_low), "workers": 3,
                        "target": max(_low + 15, 75)})
            return (f"🧭 已按你定的顺序启动，且会一次跑完（不用再说「继续」）：\n"
                    f"① 字数不足/截断：{len(_prev_short)} 章（低于 {_below} 字）\n"
                    f"② 评分 <{_low}：{len(_prev_low)} 章\n"
                    f"③ 故事引擎/工艺：{len(_prev_eng)} 章（已排除前两步处理过的章）\n"
                    f"合计 {len(_todo)} 章，3 个岗位并行；每章改完必须比原稿分高，否则自动回滚原稿。")

        # v4.21.9：rewrite_all_below——「重写所有未达标的章节」（无章号/分数也准确理解）
        if intent == "rewrite_all_below":
            if str(key)[:2] in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
                return "⚠️ 批量重写暂支持小说；其他文体请在评分详情里逐章处理。"
            # v4.40.0：最新指令优先——不再让旧任务把作者挡在门外
            writer.supersede_rewrites(key)
            writer.clear_pause(key)
            _pass = writer._pass_line()
            _lows = [p["ch"] for p in writer.per_chapter_scores(proj)
                     if isinstance(p.get("score"), (int, float)) and p["score"] < _pass]
            if not _lows:
                return f"✅ 所有章节都达到 {_pass} 分达标线，没有需要重写的章节。"
            if brief_data:
                _persist_brief(proj, _brief_for_rewrite(brief_data, _lows), msg, kind="rewrite")
            writer.supersede_rewrites(key)
            writer.clear_pause(key)
            jid = _rw_claim(key)
            # v4.23.0：统一入口——登记 + 跑 + 逐章记进度 + 收尾，全部交给 start_task
            writer.start_task(
                key, "rewrite", f"重写《{name}》未达标章节", _lows,
                batch=lambda todo: _rw_batch(key, todo, _PARA_RW_RUNNING,
                                             workers=3, max_rounds=2, job=jid),
                params={"workers": 3, "max_rounds": 2, "pass_line": _pass})
            return (f"⚡ 已启动重写全部未达标章节：共 {len(_lows)} 章"
                    f"（第 {_lows[:8]}{'…' if len(_lows) > 8 else ''} 章，均低于达标线 {_pass} 分），"
                    f"3 个岗位并行定向重写——每章最多 2 轮，改写分必须高于原分否则回滚原稿。完成后逐章汇报。")

            # v4.24.4：consistency_audit——「检查一致性」「盘点一下坑」（巡检异步，报告写活动流与右栏）
        if intent == "consistency_audit":
            if str(key)[:2] in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
                return "⚠️ 一致性巡检暂支持小说。"
            def _audit_job():
                try:
                    audit_mod.run_audit(key, "manual")
                except Exception as e:
                    proj.log(f"⚠️ 巡检异常：{e}")
            threading.Thread(target=_audit_job, daemon=True).start()
            return "🔍 已启动一致性巡检：扫描全书矛盾 + 盘点超期未收的伏笔坑，审稿人仲裁后给出修复计划——完成后活动流会汇报，报告可在右栏查看。"

        # v4.21.9：score_all_unscored——「给所有未评分的章节进行评分」
        if intent == "score_all_unscored":
            _meta_sc = (proj.plan().get("meta") or {}).get("chapter_scores") or {}
            _unsc = [c["chapterNumber"] for c in (proj.plan().get("chapters") or [])
                     if c.get("status") == "completed" and not _meta_sc.get(str(c.get("chapterNumber")))]
            if not _unsc:
                return "✅ 所有章节都已有评分，无需补评。"
            # v4.23.0：统一入口——补评分跑到一半被打断，「继续」会接着评剩下的
            writer.start_task(
                key, "score", f"给《{name}》补评分", sorted(_unsc),
                per_chapter=lambda n, i: writer.score_chapter(proj, n))
            _head = _unsc[:8]
            return (f"📚 已开始为 {len(_unsc)} 个未评分章节评分"
                    f"（第 {_head}{'…' if len(_unsc) > 8 else ''} 章），完成后章节卡会自动显示质量分。")

        # v4.15.0：batch_writing 意图识别「再写N章 / 写完全部」——统一并入写作分支
        if intent == "batch_writing":
            _batch_param = params.get("batch_size") or "1"
            # 非小说：走各自引擎的断点恢复（带 batch_size）
            if str(key)[:2] in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
                # v4.33.4：改编剧不能走「按场批量写」——那条路径会把整集稿写成场次骨架
                if _is_adapted_key(key):
                    return (f"🎬 《{name}》是小说改编剧，按集推进：请点顶部的「继续」，"
                            "改编引擎会自动补齐没写或不合格的集（按场批量写已禁用）。")
                if writer.pipeline_running(key):
                    return f"📖 《{name}》正在创作中：说「继续」可随时查看进度。"
                import threading as _th
                from bot import (script_writer, poetry_writer, prose_writer, thesis_writer,
                                 children_writer, news_writer, copy_writer, other_writer)
                _mod = {"s_": script_writer, "p_": poetry_writer, "e_": prose_writer,
                        "t_": thesis_writer, "c_": children_writer,
                        "n_": news_writer, "k_": copy_writer, "o_": other_writer}[str(key)[:2]]
                _bs = str(_batch_param)
                _bs_label = "全部写完" if _bs.lower() in ("all", "0") else f"{_bs} 章"
                try:
                    if hasattr(_mod, "resume_project"):
                        _th.Thread(target=lambda: _mod.resume_project(key, batch_size=_bs), daemon=True).start()
                    else:
                        _th.Thread(target=lambda: _mod.resume_project(key), daemon=True).start()
                    return f"▶ 批量写《{name}》：本轮写 {_bs_label}，写完停在当前进度。"
                except Exception as e:
                    return f"⚠️ 无法批量写《{name}》：{e}"
            # 小说
            if not running and not writer.resume_book(key, batch_size=_batch_param):
                return f"⚠️ 无法批量写《{name}》：写作计划缺失或已完本。"
            if not writer.pipeline_running(key):
                writer.resume_book(key, batch_size=_batch_param)
            _bs = str(_batch_param)
            _bs_label = "全部写完" if _bs.lower() in ("all", "0") else f"{_bs} 章"
            return f"▶ 批量写《{name}》：本轮写 {_bs_label}，写完停在当前进度。"

        if intent in ("start_writing_all", "start_writing", "resume_writing"):
            if str(key)[:2] in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
                # v4.33.4：改编剧只能按集续跑，别落到按场批量写
                if _is_adapted_key(key):
                    return (f"🎬 《{name}》是小说改编剧，按集推进：请点顶部的「继续」，"
                            "改编引擎会自动补齐没写或不合格的集。")
                # 非小说文体：走各自引擎的断点恢复（resume_book 只认小说计划）
                if writer.pipeline_running(key):
                    return f"📖 《{name}》正在创作中，进度见工作台运行日志。"
                import threading as _th
                from bot import (script_writer, poetry_writer, prose_writer, thesis_writer,
                                 children_writer, news_writer, copy_writer, other_writer)
                _mod = {"s_": script_writer, "p_": poetry_writer, "e_": prose_writer,
                        "t_": thesis_writer, "c_": children_writer,
                        "n_": news_writer, "k_": copy_writer, "o_": other_writer}[str(key)[:2]]
                # v4.15.7：start_writing_all（用户明确说全部写完）→ 全写，不落 config 默认逐章
                _bs = "all" if intent == "start_writing_all" else None
                _th.Thread(target=lambda: _mod.resume_project(key, batch_size=_bs), daemon=True).start()
                return f"▶ 恢复《{name}》的创作，工作台可见进度…"
            if running:
                st2 = proj.status()
                return (f"📖 《{name}》正在创作中：第 {st2['done']}/{st2['total']} 章，"
                        f"说「进度」随时可查。")
            # v4.34.2：start_writing_all（「写完全部」「一直写下去」「不要停」）必须把 all
            # 真正传给写作循环。此前这里只换文案不换参数——resume_book 拿不到 batch_size
            # 就回落到 plan.config.batch_size（开书时常见值是 1），于是界面写着「全章批量
            # 模式」，实际写完一章就按批停。文案与行为正好相反，用户以为指令没生效。
            _bs_all = "all" if intent == "start_writing_all" else None
            # v5.5.1：in_progress + 0 章完成 + plan_blocked 残留的书，「继续」要给出明确
            # 动作（自动修补章卡后直接开写），而不是空转或含糊其辞。
            _was_blocked = False
            try:
                _was_blocked = bool(((proj.plan() or {}).get("meta") or {}).get("plan_blocked"))
            except Exception:
                _was_blocked = False
            if writer.resume_book(key, batch_size=_bs_all):
                st2 = proj.status()
                if intent != "start_writing_all":
                    _bs = str((proj.plan().get("config") or {}).get("batch_size") or "1")
                    if _bs.lower() not in ("all", "0"):
                        _extra = f"（本批写 {_bs} 章后暂停；说「写完全部」或「一直写下去」可连续创作）"
                    else:
                        _extra = "（连续模式）"
                else:
                    _extra = "（全章批量模式，中途不停）"
                if _was_blocked:
                    _extra += ("\n上一轮因章卡缺目标/冲突停摆：本次继续会自动修补章卡"
                               "（确定性补全 + 规划师按拒收原因定向重生成，最多 2 轮），"
                               "两轮仍不合格会降级放行，不会再整批卡死。")
                return f"▶ 继续创作《{name}》（第 {st2['done']}/{st2['total']} 章）{_extra}…"
            return f"⚠️ 无法继续《{name}》：写作计划缺失或已完本。"

        return None   # 未命中任何分支

    # ══════════ v4.37.0：总编辑中枢 —— 先真正理解，再决定说还是做 ══════════
    # 作者只跟「一个人」说话：一句话里可能同时有聊天、评价、设定、改稿和进度询问。
    # 规则/规划器只作为模型不可用时的兜底，能读懂时不再靠关键词映射。
    def _exec_decision(decision):
        acts = [a for a in (decision.get("actions") or []) if a.get("action") != "discuss"]
        understanding = decision.get("understanding") or ""
        try:
            steps_mod.emit(key, "chief", "start" if acts else "done",
                           title="理解并安排" if acts else "理解你的话",
                           thinking=understanding,
                           output="→".join(a.get("action") for a in acts) if acts else "")
        except Exception:
            pass
        outs = []
        for a in acts:
            act, prm = a.get("action"), a.get("params") or {}
            brf = a.get("brief") if isinstance(a.get("brief"), dict) else prm.get("brief")
            try:
                r = _run(act, prm, brf)
            except Exception as e:
                r = f"⚠️ 这一步没做成（{act}）：{e}"
            if r:
                outs.append(r)
        try:
            steps_mod.emit(key, "chief", "done", title="已安排" if acts else "已回复",
                           thinking=understanding,
                           output="；".join(x[:80] for x in outs)[:400])
        except Exception:
            pass
        reply = str(decision.get("reply") or "").strip()
        if not outs:
            return reply
        return (reply + "\n\n" if reply else "") + "\n\n".join(outs)

    # ══════════ v5.5：规划中断自愈（awaiting_title / failed 状态机收口）══════════
    # 向导开书后规划线程被 LLM 524/超时打断 → 书停在 failed/空章卡。作者说「继续」
    # 必须重跑规划，而不是被总编辑当成《未命名》空书回答「没有可恢复的任务」。
    # 只拦短消息里的继续/重试类表达；书已有章卡时不拦（走正常写作路由）。
    if not (plan.get("chapters") or []) and _planning_interrupted(proj) \
            and len(msg.strip()) <= 24 and re.search(r"继续|接着|重试|retry", msg or "", re.I):
        if _retry_planning_bg(key):
            return ("⏳ 上一次规划被中断了（模型超时或失败），我已经重新启动规划师在同一本书上重跑规划，"
                    "书名与设定都不会丢。\n规划完成后会自动给出书名候选或直接开写；"
                    "稍等片刻再说「进度」即可查看。")

    # ══════════ v4.41.4：「继续」不再自动把低分章全部重写 ══════════
    # 作者实拍：全书已 100/100，点「继续」后系统自作主张按「<80 分」重写 81 章。
    # 「继续」的语义是「接着没做完的那件事」，不是「重新审一遍并提高分数」。
    # 已完成的书：如实说完成；有暂停的改写任务：接着那个任务；其余一律不动。
    _bare = re.sub(r"[\s。！？!?，,、~～…]+", "", msg or "")
    if _bare in ("继续", "接着来", "接着写", "继续写", "往下写", "接上", "继续吧", "接着来吧"):
        _total0 = int(st.get("total") or 0)
        _done0 = int(st.get("done") or 0)
        if _PARA_RW_RUNNING.get(key, {}).get("running") or _REWRITING.get(key, {}).get("running"):
            _p0 = writer._PARA_RW_PROGRESS.get(key) or {}
            return (f"⏳ 已有改写任务在跑（{_p0.get('done', 0)}/{_p0.get('total', 0)} 章），"
                    f"不用重复点继续；跑完会自动收尾。")
        try:
            from bot import journal as _jn
            _task0 = _jn.current_task(proj.path)
        except Exception:
            _task0 = None
        if isinstance(_task0, dict) and str(_task0.get("status") or "") in ("paused", "partial", "running"):
            _r0 = writer.resume_task(key)
            if _r0.get("ok"):
                return f"▶ 接着上次没做完的任务：{_r0.get('text')}"
        if _total0 and _done0 >= _total0:
            return (f"✅ 《{name}》全书已完成（{_done0}/{_total0} 章），没有待写的章节，"
                    f"所以不会自动重写任何一章。\n\n"
                    f"要交付：直接点「导出」即可——只需修硬伤（半句截断）后就能导原稿；\n"
                    f"要冲高分：在导出弹窗勾选「强制高分」，系统才会把低于达标线的章重写到达标。")
        # 书没写完：不在这里拦，交给正常写作路由（保留 plan.config 的每批章数等既有行为）

    _decision = None
    try:
        _hist = chief_mod.recent_history(proj.path)
        # v2api 在调用 chat() 前已把本条用户消息落盘；喂给总编辑时去掉重复的当前句
        if _hist and _hist[-1].get("role") == "user" \
                and str(_hist[-1].get("content") or "").strip() == msg:
            _hist = _hist[:-1]
        _cctx = chief_mod.build_context(proj, st, key,
                                        digest=s.get("digest") or "", history=_hist)
        _cctx["running_rewrite"] = bool(_REWRITING.get(key, {}).get("running")) \
            or bool(_PARA_RW_RUNNING.get(key, {}).get("running"))
        _decision = chief_mod.deliberate(msg, _cctx)
    except Exception:
        _decision = None
    if _decision:
        try:
            _trace("chief", sid=s.get("session", ""),
                   understanding=(_decision.get("understanding") or "")[:100],
                   actions=[a.get("action") for a in (_decision.get("actions") or [])],
                   conf=_decision.get("confidence"))
        except Exception:
            pass
        return _exec_decision(_decision)

    # ── 兜底（总编辑不可用）：旧的规则标题命令 ──
    if re.search(r"标题|书名|改名|换名|重命名", msg):
        return _chat_title_cmd(s, key, msg)

    # ══════════ v4.22.0：Agent 规划器 —— 先理解自然语言，再自主执行 ══════════
    # 不再依赖写死的句式规则：把「用户原话 + 真实项目状态」交给 LLM 规划器，
    # 它先理解意图，再输出可执行的多步计划（action + params），这里逐步执行。
    # 规划器不可用（无模型/断网/解析失败）时才回退到传统单意图理解（规则 + LLM 分类）。
    from bot.planner import plan_actions, build_context, ACTIONS as _PLAN_ACTIONS
    try:
        _pctx = build_context(proj, st, key)
    except Exception:
        _pctx = {"state": st.get("state") or "", "done": st.get("done") or 0,
                 "total": st.get("total") or 0, "pass_line": writer._pass_line()}
    _planobj = None
    try:
        _planobj = plan_actions(msg, _pctx, cfg=(plan or {}).get("config") or {})
    except providers.ProviderError:
        raise
    except Exception:
        _planobj = None
    _steps = (_planobj or {}).get("steps") or []
    _valid_steps = [stp for stp in _steps
                    if isinstance(stp, dict) and stp.get("action") in _PLAN_ACTIONS]
    if _valid_steps:
        try:
            _trace("plan", sid=s.get("session", ""), steps=[x.get("action") for x in _valid_steps],
                   understand=(_planobj or {}).get("understanding", "")[:80])
        except Exception:
            pass
        _outs = []
        try:
            from bot import steps as _steps_mod
            if len(_valid_steps) > 1:
                _steps_mod.emit(key, "planner", "start", title="理解并规划任务",
                                thinking=(_planobj or {}).get("understanding", ""),
                                output=f"{len(_valid_steps)} 步：" + " → ".join(x.get("title") or x["action"] for x in _valid_steps))
        except Exception:
            pass
        for _i, _stp in enumerate(_valid_steps, 1):
            _act = _stp.get("action")
            _prm = _stp.get("params") if isinstance(_stp.get("params"), dict) else {}
            try:
                _r = _run(_act, _prm)
            except Exception as _e:
                _r = f"⚠️ 第{_i}步（{_act}）执行异常：{_e}"
            if _r:
                if len(_valid_steps) > 1:
                    _outs.append(f"【第 {_i} 步 · {_stp.get('title') or _act}】{_r}")
                else:
                    _outs.append(_r)
        if _outs:
            _head = ""
            if len(_valid_steps) > 1 and (_planobj or {}).get("understanding"):
                _head = f"🧠 我的理解：{_planobj.get('understanding')}\n\n"
            return _head + "\n\n".join(_outs)
        # 全部步骤都返回 None（如纯创作建议）→ 落到 creative_hint 合并通道
    else:
        # ── 回退：传统单意图理解（规则 + LLM 分类）──
        from bot.nlu import parse_intent
        _, _, _nlu_plan = _book_plan_of(proj)
        _nlu_cfg = (_nlu_plan or plan or {}).get("config") or {}
        _nlu = parse_intent(msg, project_status={"state": st.get("state", "unknown")},
                            cfg=_nlu_cfg)
        _intent = _nlu["intent"]
        try:
            _trace("nlu", sid=s.get("session", ""), intent=_intent,
                   conf=_nlu["confidence"], src=_nlu["source"])
        except Exception:
            pass
        _r = _run(_intent, _nlu.get("params") or {})
        if _r is not None:
            return _r

    # set_style / add_constraint / creative_hint → 并入创作
    # 读者即时指令：存入队列，由写作线程在后续章节消费
    # v4.15.7：非小说文体没有 02-写作计划.json，queue_msg 必然失败——改走 assist 改稿/讨论通道
    if str(key)[:2] in ("s_", "p_", "e_", "t_", "c_", "n_", "k_", "o_"):
        from bot import assist as _assist_mod
        _med = {"s_": "script", "p_": "poetry", "e_": "prose", "t_": "thesis",
                "c_": "children", "n_": "news", "k_": "copy", "o_": "other"}.get(str(key)[:2], "script")
        try:
            _res = _assist_mod.assist(key, _med, msg)
        except Exception as e:
            return f"⚠️ 改稿请求失败：{e}"
        if _res and _res.get("ok"):
            return _res.get("text") or "已处理。"
        return _res.get("text") or f"⚠️ 这条要求没能处理（《{name}》{_med}）。"
    if not writer.queue_msg(key, msg):
        return f"⚠️ 这条要求没能并入《{name}》的创作（写作计划缺失？），可在『作品』里检查该书。"
    nxt = _next_pending_chapter(plan)
    _hint = ""
    _intent = locals().get("_intent", "")
    if _intent == "set_style":
        _hint = "（风格调整）"
    elif _intent == "add_constraint":
        _hint = "（追加设定）"
    return (f"已把这条要求并入创作{_hint}：第{nxt}章起生效。" if nxt
            else f"已把这条要求并入创作{_hint}。")
