# -*- coding: utf-8 -*-
# app_sections/01_sessions.py —— 由 app.py（v5.9.4 拆分，修复审查报告 D-13）切出。
# 本文件不是独立模块：由 app.py 的装配器按序 exec 到 app 模块的全局命名空间，
# 因此分片之间互相引用符号无需 import，tests 的 monkeypatch.setattr(app, ...) 仍然生效。
# 职责：会话状态机（idle→options→planning→title→writing→done）与 v5.5.2 直接开聊建书。

# ---------- 会话状态机 ----------
# state: idle → options → planning(忙) → title → writing(后台) → done
SESSIONS = {}
PROJECT_INDEX = {}  # key -> writer.Project（后台写作项目）

# v4.7.1 修复：会话表此前只增不减 —— 前端每次刷新/换标签都可能带来新的 session_id，
# 实测灌 500 个一次性会话全部常驻（无上限、无 TTL），而每个对象挂着 cfg/titles/digest
# 等大块数据，服务长期运行会稳定吃内存。下面给会话记录「最后活动时间」，超过上限时
# 回收最久未活动、且当前没有后台任务在跑的会话。被回收的会话由前端按 state=idle
# 重新绑定，与「服务重启后 SESSIONS 清空」的既有行为一致，不会丢已落盘的作品。
_SESSION_CAP = 256

def _sess_touch(s):
    try:
        s["_ts"] = time.time()
    except Exception:
        pass
    return s

def _sess_prune():
    try:
        if len(SESSIONS) <= _SESSION_CAP:
            return
        evictable = sorted((v.get("_ts") or 0, k) for k, v in SESSIONS.items()
                           if not v.get("busy") and v.get("state") not in ("planning", "writing"))
        for _, k in evictable[:len(SESSIONS) - _SESSION_CAP]:
            SESSIONS.pop(k, None)
    except Exception:
        pass

def _get_project(key):
    if not isinstance(key, str) or not key:
        return None   # 缺 key / 非 str → 交调用方 404，不再 500（os.path.join(dir, None) 会 TypeError）
    # v4.15.13：改书名后目录随之改名——旧 key 按别名映射跳新 key（否则旧标签页全部「项目不存在」）
    # v5.5：别名改为「先解析、且不再以旧目录存在为前提」。旧实现只有旧目录消失才跳新 key，
    # 而在途规划线程写盘会把旧目录原样复活——复活出来的幻影被当成事实源，会话绑着它
    # 读到 0 章空书，总编辑回答《未命名》（实测开书断层根因）。现在只要 rename_map
    # 有新家且新家在磁盘上，旧 key 一律落到新家；PROJECT_INDEX 也按 canonical key 建。
    if key not in PROJECT_INDEX:
        try:
            _rk = writer.resolve_key(key)
        except Exception:
            _rk = key
        if _rk and _rk != key:
            try:
                _rk_exists = os.path.isdir(writer._project_dir(_rk))
            except Exception:
                _rk_exists = False
            if _rk_exists:
                key = _rk
    if key not in PROJECT_INDEX:
        try:
            pdir = writer._project_dir(key)
        except ValueError:
            return None
        if os.path.isdir(pdir):
            PROJECT_INDEX[key] = writer.Project(pdir, key)
    return PROJECT_INDEX.get(key)

def _chapter_path(proj, ch):
    """章节文件名只允许纯文件名，挡住计划文件被篡改后的 ../ 越界。"""
    name = os.path.basename((ch or {}).get("filePath") or "")
    if not name:
        return None
    return os.path.join(proj.path, name)

def _pick_title(plan, picked):
    """按用户选择回写 novelName"""
    titles = plan.get("titles", [])
    if picked.isdigit() and 1 <= int(picked) <= len(titles):
        plan["novelName"] = re.sub(r'[\\/:*?"<>|\s]+', "", titles[int(picked) - 1]["title"])
    elif picked:
        plan["novelName"] = re.sub(r'[\\/:*?"?<>"|\s]+', "", picked)

def _start_bg(key):
    proj = _get_project(key)
    writer.start_writing(proj)

import sys
def _trace(tag, **kw):
    print(f"[TRACE] {tag} {kw}", file=sys.stderr, flush=True)

def chat(session_id, message, key=None, digest=None):
    s = SESSIONS.get(session_id) or {"id": session_id, "state": "idle", "cfg": None,
                                     "project": None, "titles": None, "busy": False}
    SESSIONS[session_id] = _sess_touch(s)
    _sess_prune()
    if digest:
        s["digest"] = digest   # v2.9.0：对话上下文压缩摘要，@Agent 群聊注入用
    msg = message.strip()
    _trace("chat-in", sid=session_id, state=s["state"], msg=msg[:40], busy=s.get("busy"))
    reply = []

    # ---- v2.3.0 修复「对话误起新书」：入口处绑定当前打开的作品。----
    # 服务重启后 SESSIONS 清空、state=idle，此前任何消息（「继续」「进度」）都会被
    # 当成新主题走 extract_config → 起一本全新小说。v2 每条消息带 key：
    # idle + key 有效 → 直接绑定本书（attached），绝不进新主题分支；
    # options/planning/title 等新建流程中途 → 保持原流程不动。
    # v5.5：绑定即规范化——旧 key 命中 rename 别名时直接绑 canonical key
    # （磁盘目录名），否则整个会话的 journal/事件/写作注册表都查旧 key。
    if key and s.get("state") == "idle" and _get_project(str(key)):
        _bproj = _get_project(str(key))
        _bkey = os.path.basename(_bproj.path) if _bproj is not None else str(key)
        s["project"] = _bkey or str(key)
        s["state"] = "attached"

    # ---- v2.4.0：文体自动分流 + NLU 意图理解（统一入口）----
    # 旧逻辑：idle 时检测到诗词/散文/剧本只返回提示，不进入创作
    # 新逻辑：用 NLU 识别用户意图，如果是创作类意图（start_writing/start_writing_all/resume_writing），
    #         则自动选择对应文体的创作流水线，不再只返回提示文字
    if s["state"] == "idle":
        try:
            med = medium_mod.detect(msg)
        except Exception:
            med = "novel"
        # 如果检测到非小说文体，先尝试 NLU 识别是否有明确创作意图
        if med in ("poetry", "prose", "script") and len(msg) >= 6:
            from bot.nlu import parse_intent as _nlu_pi
            _idle_nlu = _nlu_pi(msg, project_status={"state": "idle"},
                                cfg=s.get("prov") or s.get("cfg") or {})
            _idle_intent = _idle_nlu["intent"]
            # 如果是创作类意图，自动进入对应文体的创作流程（而非只返回提示）
            if _idle_intent in ("start_writing", "start_writing_all", "resume_writing"):
                # 设置 routed 状态和媒介类型，让后续流程走对应文体
                s["state"] = "routed"
                s["routed_medium"] = med
                # 继续往下走新作品触发逻辑（用对应文体创建）
                # 不 return，让下面的新作品提取逻辑接管
            else:
                # 非创作意图（如查询、修改），仍走提示引导
                hint = {
                    "poetry": "🎵 识别为诗词创作。请告诉我具体需求，例如「诗词 七绝 写秋夜」，我直接用诗词流水线处理。",
                    "prose": "✒️ 识别为散文创作。请告诉我具体需求，例如「散文 写一段关于母亲的回忆」，我直接用散文流水线处理。",
                    "script": "🎬 识别为剧本创作。请告诉我具体需求，例如「剧本 电影 写一个短片前提」，我直接用剧本流水线处理。",
                }[med]
                return hint + "\n\n（自动分流：此请求将使用对应文体流水线处理。直接说「开始创作」即可启动。）"
    # ---- 重复投递保护：同一会话的 LLM 重操作进行中，短消息/重复消息直接给状态提示 ----
    if s.get("busy"):
        if len(msg) <= 4 or s.get("state") in ("planning", "writing"):
            return "⏳ 正在处理中（规划/创作需 1-3 分钟），请稍候，或说「进度」查看状态。"
    # ---- 写作进行中 ----
    if s["state"] in ("writing", "done") and s.get("project"):
        proj = _get_project(s["project"])
        if proj:
            st = proj.status()
            # v4.34.0：只有此刻真的有引擎在跑才算「正在创作中」——账面 in_progress
            # 是历史状态（中断/待继续），completed 是成书，都不能再对用户说正在创作。
            if st.get("running") and st["state"] not in ("completed", "paused"):
                if re.search(r"进度|怎么样|状态|status", msg):
                    return f"📖 《{st['name']}》正在创作中：第 {st['done']}/{st['total']} 章，已写 {st['words']} 字。" \
                           f"完成前你可以随时问我「进度」。"
                # v4.37.0：创作中也能像跟总编辑说话一样下指令、聊稿、改要求，
                # 不再用「正在疯狂创作中」把作者挡在门外。
                return _chat_attached(s, proj, msg)
        # 已完成 → 允许新主题
    # ---- v2.3.0：会话已绑定本书（attached）：一切消息按「这本书」路由，绝不误起新书 ----
    if s["state"] == "attached" and s.get("project"):
        proj = _get_project(s["project"])
        if proj:
            _r = _chat_attached(s, proj, msg)
            # v5.5.2：直接开聊会话（请求无 key）的对话 v2api 不落盘（当时还没有 key）——
            # 这里补记进当前书，保住总编辑接「继续」「改设定」的对话上下文。
            # 带 key 的会话由 v2api 正常落盘，不重复记。
            if key is None and _r:
                _persist_unbound_turn(proj, msg, _r)
            return _r
        s["state"] = "idle"   # 目录已被删除 → 解绑，回落旧行为
        s["project"] = None
    # ---- 新作品触发（仅 idle；options 状态下重复丢主题 → 重显菜单，不重复提取）----
    # v2.3.0 保护：idle 但已有 project 的会话不得进新主题提取（attached 已在上面截获）。
    if s["state"] == "idle" and not s.get("project") and _GREETING_RE.fullmatch(msg):
        return _GREETING_REPLY
    # ---- v5.5.2：直接开聊建书（无绑定会话） ----
    # 作者在「直接开聊」入口说「我想写一本XX」——总编辑先真正理解：想写什么 → 抽 idea/偏好
    # → create_book 真的建书、会话绑定新书、后台规划自动定名开写。
    # 总编辑不可用/没接住（返回 None）→ 原样回落旧的主题提取流程，不改变既有行为。
    if s["state"] == "idle" and not s.get("project"):
        _direct = _chat_unbound(s, msg)
        if _direct is not None:
            return _direct
    if (s["state"] == "idle" and not s.get("project")) or re.search(r"^(写|帮我写|新|再|来)(一|个)?(部|本)?|新作品|新的小说|重新", msg):
        if s["state"] == "options" and not re.search(r"^(写|帮我写|新|再|来)|新作品|新的小说|重新", msg):
            pass
        elif s["state"] == "options":
            # 重复的主题消息（投递重试）：状态未变，直接重显配置菜单
            return workflow.config_summary(s["cfg"]) + ("\n\n再选：【1】确认 【2】快车道 【3】再调整 【4】跳过直接写")
        elif s["state"] == "idle" or re.search(r"^(写|帮我写|新|再|来)|新作品|新的小说|重新", msg):
            # 阶段1：主题提取（快车道）——带上本次选择的供应商/模型（session 里 s['prov']）
            prov = s.get("prov") or {}
            try:
                cfg = workflow.extract_config(msg, cfg=prov)
            except providers.ProviderError:
                # 与 /api/chat/stream 的兜底同口径：没配模型不是「描述得不够具体」
                return _NO_MODEL_REPLY
            except Exception as e:
                return f"⚠️ 理解主题失败（{e}），请再描述具体一点。"
            s["cfg"] = dict(cfg)
            s["cfg"].update(prov)  # 让所选供应商/模型随 cfg 贯穿整条创作流水线
            s["state"] = "options"
            reply.append(workflow.config_summary(cfg))
            reply.append("\n接下来选一个：\n"
                        "【1】确认配置，开始规划\n"
                        "【2】快车道：其余设定随机智能生成，直接规划\n"
                        "【3】调整（直接告诉我要改什么，如：改成20章/主角换女性/基调轻松点）\n"
                        "【4】跳过问答直接写（全随机 + 立即开写，最少确认）")
            return "\n".join(reply)
    # ---- options 阶段 ----
    if s["state"] == "options" and s.get("cfg"):
        _trace("options-branch", msg=msg[:40], starts134=msg.startswith(("1", "2", "3", "4")))
        # v4.24.16 修复死分支：「2」（快车道）此前被挡在外层准入元组之外——
        # 内层 if msg.startswith("2") 永不可达，用户回复「2」只会得到「请回复 1/2/3/4」
        if msg.startswith(("1", "2", "3", "4")) or msg in ("确认", "快车道", "直接写", "随机"):
            cfg = s["cfg"]
            if msg.startswith("3") and len(msg) > 2:
                # 合并调整意见（带忙锁，防重复投递双跑 LLM）
                s["busy"] = True
                try:
                    merged = llm.chat_json([{"role": "system", "content":
                        "把用户的调整意见合并进小说配置 JSON，保持其他字段不变，只输出 JSON。"},
                        {"role": "user", "content": f"当前：{json.dumps(cfg, ensure_ascii=False)}\n调整：{msg}"}],
                        cfg=s.get("cfg"))
                    cfg.update(merged)
                    s["cfg"] = cfg
                    return workflow.config_summary(cfg) + "\n\n再选：【1】确认 【2】快车道 【3】再调整"
                except providers.ProviderError:
                    return _NO_MODEL_REPLY
                finally:
                    s["busy"] = False
            if msg.startswith("4"):
                cfg = workflow.fill_defaults(cfg)
                s["state"] = "planning"
                s["busy"] = True
                try:
                    return _do_planning(s)
                finally:
                    s["busy"] = False
            if msg.startswith("2"):
                cfg = workflow.fill_defaults(cfg)
                s["state"] = "planning"
                s["busy"] = True
                try:
                    return _do_planning(s)
                finally:
                    s["busy"] = False
            # msg=1：已有信息直接规划（缺省字段用默认）
            s["state"] = "planning"
            s["busy"] = True
            try:
                return _do_planning(s)
            finally:
                s["busy"] = False
        if s.get("cfg") and len(msg) > 2:
            # 当作调整意见（忙锁防重复投递）
            s["busy"] = True
            try:
                return chat(session_id, "3 " + msg, key)
            finally:
                s["busy"] = False
        return "请回复 1 / 2 / 3 / 4，或直接用文字告诉我要调整什么。"
    # ---- title 阶段 ----
    if s["state"] == "title" and s.get("project"):
        proj = _get_project(s["project"])
        plan = proj.plan() if proj else None
        if plan:
            _pick_title(plan, msg.strip())
            # v4.30.0：改走 _apply_title 统一路径——旧 _rename_project 不写 rename 别名、
            # 不刷新索引，改名后旧 key 写入会重建旧目录 → 一个作品两个对话
            res = _apply_title(s["project"], plan["novelName"])
            if not res.get("ok"):
                return f"⚠️ 书名应用失败：{res.get('error')}"
            s["project"] = res["key"]
            s["state"] = "writing"
            # v4.34.1：规划在途时 _apply_title 已置 title_picked（后台线程规划完自动
            # 开写），这里不得再抢跑 start_writing——否则双线程在同一本书上打架。
            if not res.get("started"):
                _start_bg(s["project"])
            return (f"✅ 书名《{res['name']}》确定，阶段3 疯狂创作已启动（{plan['totalChapters']}章）。\n"
                    f"技能规定创作全程无需确认，我边写边报进度。完成后可在右侧「作品」里下载成书。")
    # ---- 兜底（按当前状态给上下文提示，不再一律退回首页文案）----
    if s.get("state") == "planning":
        return "⏳ 规划已启动（人物档案/大纲/文风/书名生成中，约 1-2 分钟），稍后会自动给出书名选择。"
    if s.get("state") in ("title", "writing", "done") and s.get("project"):
        proj = _get_project(s["project"])
        st = proj.status() if proj else {}
        return f"当前《{st.get('name', s['project'])}》：{st.get('done', 0)}/{st.get('total', 0)} 章（{st.get('state', '?')}）。\n" \
               f"说「进度」查看，或发新主题开新作品。"
    if s.get("state") == "idle":
        return "直接告诉我要写什么主题的小说，例如：\n「写一部悬疑小说，退休刑警被诬陷杀人」\n" \
               "「帮我写穿越文，女主，宫廷，20章」"
    return "请回复对应编号，或发新主题开始新作品。"

def _do_planning(s):
    """阶段2：生成四个规划文件（耗时 1-2 分钟）"""
    cfg = s["cfg"]
    try:
        titles = workflow.gen_titles(cfg)
        proj = writer.create_project(cfg, titles)
        s["project"] = os.path.basename(proj.path)
        s["titles"] = titles
        s["state"] = "title"
        t = [f"【{i+1}】《{x['title']}》—— {x.get('technique','')}，{x.get('why','')}"
             for i, x in enumerate(titles[:5])]
        return ("📐 规划完成（人物档案/大纲/文风基准/写作计划 已生成）。\n"
                "请选书名（回复编号，或直接输入你想要的书名）：\n" + "\n".join(t))
    except providers.ProviderError:
        s["state"] = "options"
        return _NO_MODEL_REPLY + "\n配置完成后回复「重试」即可继续生成规划。"
    except Exception as e:
        s["state"] = "options"
        return f"⚠️ 规划生成失败：{e}\n回复「重试」再试一次，或调整配置。"


# ---------- v5.5.2：直接开聊建书（无绑定会话 → create_book → 绑定新书 → 规划开写） ----------

def _persist_unbound_turn(proj, user_msg, reply):
    """直接开聊会话（请求无 key）的对话轮次落进当前绑定书的 chat_log。

    v2api 只在请求带 key 时落盘；直聊建书后服务端会话已绑定新书，但前端仍以无 key
    直聊继续——不补记的话，总编辑读 chat_log 会漏掉建书后的这几轮（上下文断层）。
    带 key 的会话由 v2api 正常落盘，调用方（chat）已用 key is None 区分，不重复记。"""
    if proj is None:
        return
    try:
        from bot.v2api import _save_chat_msg as _scm
        if user_msg:
            _scm(proj, "user", str(user_msg))
        if reply:
            _scm(proj, "assistant", str(reply))
    except Exception:
        pass


def _chat_unbound(s, msg):
    """直接开聊（无绑定会话）：总编辑先理解，作者想写什么书就真的建书。

    返回回复文本（已处理）或 None（总编辑不可用/没接住 → 调用方回落旧的主题提取流程）。
    动作纪律：无绑定会话里只有 create_book 有标的——
    · 决策含 create_book → 执行建书并把会话绑到新书；
    · 没有任何动作（纯 discuss / 引导）→ 返回总编辑的回答；
    · 只有其他动作（write/rewrite… 在空会话没有标的，且不是纯讨论）→ 返回 None 走旧链路，
      不让幻觉动作吞掉消息。"""
    if s.get("project"):
        return None          # 已绑定：attached 分支处理，绝不在这里换绑新书（防误触发）
    try:
        _ctx = chief_mod.build_unbound_context(digest=s.get("digest") or "")
        decision = chief_mod.deliberate(msg, _ctx)
    except Exception:
        return None
    if not decision:
        return None
    acts = [a for a in (decision.get("actions") or []) if isinstance(a, dict)]
    _cb = next((a for a in acts if a.get("action") == "create_book"), None)
    reply = str(decision.get("reply") or "").strip()
    if _cb is None:
        if not acts and reply:
            return reply     # 纯讨论/引导（含 new_project 指引类决策）
        return None
    # 防重复投递：建书期间挡住同会话的连击短消息（与 options 阶段同一纪律）
    s["busy"] = True
    try:
        _res, _new_key = _create_book_from_chat(s, _cb.get("params") or {}, user_msg=msg)
    except Exception as e:
        _res, _new_key = f"⚠️ 建书启动失败（{e}）。请稍后再说一次，或用左侧『新建作品』向导。", None
    finally:
        s["busy"] = False
    if not _new_key:
        return _res
    return ((reply + "\n\n") if reply else "") + _res


def _create_book_from_chat(s, params, user_msg=""):
    """「直接开聊」建书执行器：一段话 → 真的建一本书 → 会话绑定 → 后台规划自动定名开写。

    建书与规划链**完全复用 /api/create**（骨架占位 + 后台 fill_defaults/gen_titles/
    create_project），并按「极速模式」约定收口：规划完成自动采用首个书名候选定名
    （writer.pick_title：改名 + record_rename 别名 + handoff 交接行），按 config.batch_size
    自动开写；书名候选列表照常落盘（meta.title_candidates / gen_titles 产物），
    「改名XX」随时可改。不在这里复制任何建书逻辑。

    params: {idea, title?, genre?/tone?/platform?/chapters?（或打包在 preferences 对象里）,
             batch_size?, medium?}
    返回 (回复文本, 新书 key 或 None)。key=None 表示没建成（含参数缺失/接口拒绝）。"""
    params = params if isinstance(params, dict) else {}
    prefs = params.get("preferences") if isinstance(params.get("preferences"), dict) else {}

    def _p(*keys):
        for k in keys:                      # 平铺参数优先，preferences 兜底
            v = params.get(k)
            if v not in (None, ""):
                return v
        for k in keys:
            v = prefs.get(k)
            if v not in (None, ""):
                return v
        return None

    idea = str(_p("idea") or "").strip()
    if not idea:
        return ("想写哪一类？给我一句话——主题、主角或一个画面就行"
                "（例如「写一本都市文，主角是会读心的心理咨询师」），我直接建书开写。"), None
    medium = str(_p("medium") or "novel").strip().lower() or "novel"
    if medium not in getattr(medium_mod, "MEDIUMS",
                             ("novel", "script", "poetry", "prose", "thesis",
                              "children", "news", "copy", "other")):
        medium = "novel"
    payload = {"idea": idea,
               # 直接开聊 = 极速约定：不拦 awaiting_title，规划完成自动采用首个候选定名并开写
               "express": "express",
               "medium": medium}
    _t = str(_p("title") or "").strip()
    if _t:
        payload["title"] = _t
    # 只透传字符串安全的参数：style 是向导专属的结构化对象（题材/金手指/…），
    # 总编辑给不了这个形状，透传字符串会让 /api/create 的 learn.record_book 崩。
    for _k in ("genre", "tone", "platform", "batch_size", "form", "perspective"):
        _v = _p(_k)
        if _v not in (None, ""):
            payload[_k] = str(_v)
    _chs = _p("chapters", "total_chapters")
    if _chs not in (None, ""):
        _m = re.search(r"\d+", str(_chs))
        if _m:
            payload["total_chapters"] = max(1, min(5000, int(_m.group())))
    # 会话里记录的供应商/模型选择（REST /api/chat 存过）随建书贯穿流水线
    prov = s.get("prov") or {}
    if prov.get("_provider_id"):
        payload["provider_id"] = prov["_provider_id"]
    if prov.get("_model"):
        payload["model"] = prov["_model"]
    try:
        res = api_create(payload)
    except Exception as e:
        return f"⚠️ 建书启动失败（{e}）。请稍后再说一次，或用左侧『新建作品』向导。", None
    if not isinstance(res, dict):
        # JSONResponse（书名非法等）→ 建书被拒，如实回报，不静默
        _err = "参数不合法"
        try:
            _err = (json.loads(res.body) or {}).get("error") or _err
        except Exception:
            pass
        return f"⚠️ 建书失败：{_err}", None
    new_key = str(res.get("key") or res.get("project") or "")
    if not new_key:
        return "⚠️ 建书失败：服务端没有返回新书的 key。", None
    # 会话重绑：占位 key 立即生效；规划完成 pick_title 改名后，旧 key 走 rename 别名
    # 自动落新家（_get_project 解析 + _chat_attached 的 canonical key 规范化）。
    s["project"] = new_key
    s["state"] = "attached"
    s.pop("titles", None)
    s.pop("cfg", None)
    _trace("direct-create", sid=s.get("id") or "", key=new_key, medium=medium,
           idea=str(idea)[:40])
    # 回复口径：骨架计划里的真实规划章数（此刻章卡未生成，规划完成后即 N 章 pending）
    # v5.9.3：骨架计划可能仍在后台规划线程里落盘，先透传 total_chapters，再读计划兜底。
    total = int(payload.get("total_chapters") or 0)
    genre_label = str(payload.get("genre") or "")
    try:
        _proj0 = _get_project(new_key)
        _plan0 = (_proj0.plan() or {}) if _proj0 else {}
        if total <= 0:
            total = int(_plan0.get("totalChapters") or 0)
        if not genre_label:
            genre_label = str((_plan0.get("config") or {}).get("genre") or "")
    except Exception:
        pass
    _name = payload.get("title") or _short_title(idea)
    _med_label = {"novel": "小说", "script": "剧本", "poetry": "诗词", "prose": "散文",
                  "thesis": "论文", "children": "童书", "news": "新闻",
                  "copy": "文案", "other": "图文"}.get(medium, medium)
    _g = f"（{_med_label}{'·' + genre_label if genre_label else ''}）"
    _c = f"，规划 {total} 章" if total else ""
    reply = (f"📖 已建书《{_name}》{_g}{_c}：规划师正在生成人物档案/大纲/文风基准"
             f"（约 1-2 分钟），完成后自动采用首个书名候选定名并开写，进度在本对话全程汇报。\n"
             f"· 说「继续」推进写作；书名不满意随时说「改名XX」（书名候选已保留备选）。\n"
             f"· 这本书已绑定本对话，之后的每句话我都按它处理；也可以在左侧「作品」里随时打开。")
    # 这轮「无绑定对话」落进新书的 chat_log：作者的原话 + 本次回复。直聊请求到达时还没有
    # key，v2api 不会落盘；总编辑接「继续/改设定」、前端打开作品回放历史全靠这段留档。
    try:
        from bot.v2api import _save_chat_msg as _scm
        _p2 = _get_project(new_key)
        if _p2 is not None:
            if user_msg:
                _scm(_p2, "user", str(user_msg))
            _scm(_p2, "assistant", reply, {"type": "note", "direct_create": True, "key": new_key})
    except Exception:
        pass
    return reply, new_key


def _rename_project(proj, new_name):
    """按最终书名调整目录后缀（保留时间戳前缀）"""
    base = os.path.basename(proj.path)
    _p = base.split("-", 2)
    prefix = "-".join(_p[:2]) + "-" if len(_p) >= 2 else base + "-"
    try:
        target = safe_join(writer.PROJECTS_DIR, prefix + new_name, label="目录名")
    except ValueError:
        return
    if target != proj.path and not os.path.exists(target):
        with proj.lock:
            if os.path.exists(target):
                return
            os.rename(proj.path, target)
            proj.path = target
            proj.name = new_name
            plan = proj.plan() or {}
            plan["novelName"] = new_name
            proj.save_plan(plan)
