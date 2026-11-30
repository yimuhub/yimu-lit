"""剧本创作流水线（v1.0.0 · 神笔文学创作台）

与小说流水线（bot/writer.py）并列的独立实现，但复用同一套基础设施：
llm 缓存/超时/重试、providers 并发闸、skillkit 最小上下文注入、distill 风格蒸馏。

阶段（S0..S7，与 bot/medium.py 的 script 阶段表一致）：
  S0 引擎      → 前提 / 主题 / 控制思想 / logline / 类型契约
  S1 人物网    → 人物小传 / 反派梯队 / 关系与未结清单
  S2 文档      → 创作圣经（场景总表 / 季弧 / 禁区）
  S3 结构      → 三幕 / 幕点 / 序列 / 单集结构
  S4 场次大纲  → 逐场大纲（目标 / 触发 / 阻碍 / beat / 结果）
  S5 写作      → 逐场正文（场景标题 / 动作行 / 对白）
  S6 修订      → 通读修订 + 删改记录
  S7 交付      → 定稿导出

目录规范（projects/s_<key>/）：
  00-创作圣经.md    01-人物小传.md   02-结构大纲.md
  03-场次清单.md    04-正文/         05-修订记录.md
  06-季弧与分集.md  07-质量报告.md   剧本计划.json
"""
from __future__ import annotations

import datetime
import json
import os
import re
import threading

from . import llm, medium, script_checker, skillkit, express, delivery_gate, lexicon_ledger, checkup
from . import writer as novel_writer
from bot.safeio import ProjectPath, RenameAwareProject, atomic_write_json, atomic_write_text, path_lock, safe_join

ROOT = novel_writer.ROOT
PROJECTS_DIR = novel_writer.PROJECTS_DIR

# 剧本项目文件约定
F_BIBLE = "00-创作圣经.md"
F_CHARS = "01-人物小传.md"
F_STRUCT = "02-结构大纲.md"
F_SCENES = "03-场次清单.md"
F_BODY = "04-正文"


def _missing_scene_nos(proj, plan) -> list:
    """v4.33.8 成书对账：返回场文件缺失/为空的场号列表。状态只认磁盘，不认账面。"""
    out = []
    bd = proj.body_dir()
    for sc in (plan.get("scenes") or []):
        fp = os.path.join(bd, sc.get("fileName") or f"第{sc.get('no') or 0:03d}场.md")
        txt = ""
        try:
            txt = open(fp, encoding="utf-8").read().strip() if os.path.exists(fp) else ""
        except OSError:
            txt = ""
        if not txt:
            out.append(sc.get("no"))
    return out
F_REVISIONS = "05-修订记录.md"
F_SEASON = "06-季弧与分集.md"
F_QUALITY = "07-质量报告.md"
F_STORYBOARD = "08-分镜表.md"        # v4.5.0：AI 短剧/漫剧分镜头
F_STORYBOARD_JSON = "08-分镜表.json"
F_PLAN = "剧本计划.json"

# 媒介形式
FORMS = {
    "film": {"label": "电影长片", "scenes": "场", "unit": "页", "target_pages": 100},
    "series": {"label": "电视剧集", "scenes": "场", "unit": "集", "target_pages": 45},
    "short": {"label": "短片", "scenes": "场", "unit": "分钟", "target_pages": 20},
    "stage": {"label": "舞台剧", "scenes": "场", "unit": "分钟", "target_pages": 90},
    "opera": {"label": "戏曲", "scenes": "场", "unit": "折", "target_pages": 60},
    # v4.5.0：AI 短剧 / AI 漫剧（竖屏微短剧管线：3-5 分钟一集、前 3 秒钩子、逐集反转）
    "short_drama": {"label": "AI短剧", "scenes": "场", "unit": "集", "target_pages": 30},
    "comic_drama": {"label": "AI漫剧", "scenes": "场", "unit": "集", "target_pages": 30},
    "custom": {"label": "自定义", "scenes": "场", "unit": "页", "target_pages": 60},
}

#: 真正按「集」组织的形态。电影/短片/舞台/戏曲只有一个交付单元，
#: 场就是场，不能被当成「第 N 集」，也不能默认 12 集。
SERIES_FORMS = frozenset(("series", "short_drama", "comic_drama"))


def episode_count(form: str, episodes=None) -> int:
    if str(form or "") not in SERIES_FORMS:
        return 1
    try:
        return max(1, int(episodes or 12))
    except (TypeError, ValueError):
        return 12

# 入口路径
ENTRY_PATHS = {
    "material": "有参考材料（原著/素材/真实事件）",
    "idea": "只有一个想法或题材",
    "adapt": "改编已有作品",
    "revise": "改已有初稿",
    "continue": "续写已有剧本",
}


def _pipeline_running_for(path: str) -> bool:
    """v3.1.0：流水线计数器（write 线程 mark/unmark），让任意实例读到的 running 都一致。"""
    try:
        from bot import writer as _wr
        return _wr.pipeline_running(os.path.basename(str(path or "")))
    except Exception:
        return False


def _guard_completed(new_plan: dict, disk_plan: dict, body_dir: str) -> int:
    """把 new_plan 里「被降级」的集数还原成 completed，返回还原条数。

    场景：两个写入者共用一份 剧本计划.json（改编线程逐集写、普通剧本引擎批量
    写、并行 worker 各写各的），谁都可能拿一份比磁盘旧的快照整份覆盖回去。
    实测用户 33/50 集被写成 19/50，字数同时少了 3 万字——正文文件还在，只是
    状态被抹了，用户看到的是「白写了」。

    规则：
    - 磁盘上 completed 且**正文文件确实存在** → 不允许降回 pending/failed；
    - 新计划里标了 rewriting（显式重写）→ 放行，不挡重写；
    - 正文文件已被删掉 → 放行，允许重写该集。
    """
    old = {s.get("no"): s for s in (disk_plan.get("scenes") or [])
           if isinstance(s, dict)}
    if not old:
        return 0
    fixed = 0
    for sc in (new_plan.get("scenes") or []):
        if not isinstance(sc, dict):
            continue
        prev = old.get(sc.get("no"))
        if not prev or prev.get("status") != "completed":
            continue
        if sc.get("status") == "completed" or sc.get("rewriting"):
            continue
        fp = os.path.join(body_dir, sc.get("fileName") or prev.get("fileName") or "")
        if not (sc.get("fileName") or prev.get("fileName")) or not os.path.exists(fp):
            continue
        try:
            if os.path.getsize(fp) < 200:      # 空壳/占位文件不算已完成
                continue
        except OSError:
            continue
        sc["status"] = "completed"
        if not sc.get("wordCount"):
            sc["wordCount"] = prev.get("wordCount") or 0
        sc.pop("error", None)
        fixed += 1
    return fixed


class ScriptProject(RenameAwareProject):
    """一个剧本项目。字段与小说 Project 对齐，便于前端统一处理。"""

    def __init__(self, path: str, name: str):
        self.path = path
        self.name = name
        self.events: list[str] = []
        self.running = False
        self.lock = path_lock(self.path)

    def log(self, msg: str) -> None:
        with self.lock:
            line = f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {msg}"
            self.events.append(line)
            if len(self.events) > 200:
                self.events.pop(0)
            try:
                lf = os.path.join(self.path, "运行日志.txt")
                with open(lf, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                lines = open(lf, encoding="utf-8").read().splitlines()
                if len(lines) > 300:
                    open(lf, "w", encoding="utf-8").write("\n".join(lines[-300:]) + "\n")
            except Exception:
                pass

    def plan(self) -> dict | None:
        p = os.path.join(self.path, F_PLAN)
        try:
            return json.load(open(p, encoding="utf-8"))
        except Exception:
            return None

    def save_plan(self, plan: dict) -> None:
        plan["updatedAt"] = datetime.datetime.now().isoformat()
        # v4.33.7：新建剧本/改编剧盖章交付规格；已有作品不追溯盖章。
        try:
            from . import delivery_spec as _ds
            _ds.stamp_plan(plan, "script", plan_exists=os.path.exists(
                os.path.join(self.path, F_PLAN)), existing=self.plan())
        except Exception:
            pass
        with self.lock:
            # v4.33.3：completed 只增不减。所有保存方都是「整份覆盖」，只要某个
            # 写入者手里的快照比磁盘旧（另一个 worker / 同一部的改编线程），就会
            # 把已经写完的集数整体打回 pending——用户实测 33/50 掉回 19/50。
            # 这里在锁内重读磁盘做一次单向合并，正文文件确实存在的集不允许降级。
            _guard_completed(plan, self.plan() or {},
                             os.path.join(self.path, F_BODY))
            atomic_write_json(os.path.join(self.path, F_PLAN), plan)

    def status(self) -> dict:
        plan = self.plan() or {}
        scenes = plan.get("scenes") or []
        done = sum(1 for s in scenes if s.get("status") == "completed")
        words = sum(s.get("wordCount") or 0 for s in scenes)
        meta = plan.get("meta") or {}
        return {
            "state": plan.get("status", "unknown"),
            "done": done, "total": len(scenes), "words": words,
            "running": self.running or _pipeline_running_for(self.path), "name": plan.get("scriptName", self.name),
            "medium": "script", "form": plan.get("formLabel") or plan.get("form", ""),
            "stage": meta.get("stage", ""), "paused": bool(meta.get("paused")),
            "setting": meta.get("setting") or {},
            "era_warnings": meta.get("era_warnings") or [],
        }

    def body_dir(self) -> str:
        d = os.path.join(self.path, F_BODY)
        os.makedirs(d, exist_ok=True)
        return d


# ---------------------------------------------------------------- 工具

def _safe(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "", name or "")[:40] or "未命名"


def _maybe_final_review(proj, plan) -> None:
    """全部场次完成 → 自动成书终审（字数 → 分件评分 → 全篇校验）。异常静默。"""
    try:
        if (plan or {}).get("status") == "completed":
            from . import final_review as _fr
            _fr.auto(os.path.basename(proj.path))
    except Exception:
        pass


_BODY_KEEP_CHARS = 800      # 旧稿达到这个字数就算「合格正文」，不许被短稿顶掉


def _body_chars(text: str) -> int:
    """正文的汉字数（标点/换行不算），用于判断新旧稿的体量。"""
    return len(re.findall(r"[\u4e00-\u9fff]", text or ""))


def _write_body_guarded(path: str, text: str, proj, no) -> bool:
    """写正文前拦一道：已合格的正文不许被明显更短的文本覆盖。返回是否真的写入。

    用户实测两次：改编引擎写好的整集（6410 字 / 2634 字）被「按场批量写」覆盖成
    483 字 / 504 字的场次骨架，而计划里字数还是旧值——用户看到的是稿子被吃了。
    v4.33.4 已在入口拒绝改编剧走按场写，这里是最后一道闸：任何路径想用短稿
    顶掉长稿，都拒绝并留痕。
    """
    old_n = _body_chars(_read(path))
    new_n = _body_chars(text)
    if old_n >= _BODY_KEEP_CHARS and new_n < old_n * 0.6:
        try:
            proj.log(f"🛑 第 {no} 场新稿只有 {new_n} 字，已有 {old_n} 字合格正文，"
                     "已拒绝覆盖（保住原稿）")
        except Exception:
            pass
        return False
    _write(path, text)
    return True


def _gen_scene_body_resilient(sc: dict, extra: str, cfg: dict, proj, no) -> str:
    """单场生成失败再试一次。只试一次就跳过，会留下「缺场却显示完成」的集。"""
    text = gen_scene_body(sc, extra, cfg)
    if text and text.strip():
        return text
    try:
        proj.log(f"↻ 第 {no} 场首稿为空，再试一次…")
    except Exception:
        pass
    retry = gen_scene_body(
        sc, extra + "\n\n【补充要求】上一次没有返回任何正文。请直接输出本场剧本正文，"
                    "以场次标题（如「场N：内/外 地点 时间」）开头，不要解释、不要空回复。", cfg)
    return retry if retry and retry.strip() else ""


def _write(path: str, text: str) -> None:
    atomic_write_text(path, text)


def _read(path: str) -> str:
    try:
        return open(path, encoding="utf-8").read()
    except Exception:
        return ""


def _cfg_defaults() -> dict:
    try:
        cfg = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))
    except Exception:
        cfg = {}
    return cfg.get("defaults") or {}


def _merge_cfg(cfg: dict | None) -> dict:
    """合并默认配置（沿用小说的 defaults 结构，只加 script_* 键）。"""
    base = {
        "llm_timeout": 300, "planning_timeout": 300, "call_gap": 2,
        "script_pages": 100, "script_scenes": 30, "script_episodes": 12,
        "script_revise_rounds": 2,
    }
    base.update({k: v for k, v in _cfg_defaults().items() if k.startswith("script_")
                 or k in ("llm_timeout", "planning_timeout", "call_gap")})
    if cfg:
        base.update({k: v for k, v in cfg.items() if v is not None})
    return base


def _ctx(stage: str, extra: list[str] | None = None, include_case: bool = False,
         cfg: dict | None = None) -> str:
    """剧本阶段的最小上下文注入；创作前上传的参考资料随 cfg 一并进入。"""
    text = skillkit.stage_inject(stage, "script", extra=extra, include_case=include_case)
    block = (cfg or {}).get("_reference_block")
    if block:
        text += "\n\n" + str(block)
    return text


# ---------------------------------------------------------------- 时代/世界观

_GENRE_ERA = {
    "古装": "ancient", "历史": "ancient", "武侠": "ancient",
    "都市": "modern", "现实": "modern",
    "科幻": "future",
    "仙侠": "fantasy", "玄幻": "fantasy", "架空": "fantasy",
}
_TITLE_ERA_WORDS = (
    ("ancient", ("古代", "古装", "王朝", "江湖", "宫廷")),
    ("republic", ("民国",)),
    ("modern", ("当代", "现代", "都市")),
    ("future", ("未来", "科幻")),
    ("fantasy", ("架空", "仙侠", "玄幻")),
)


def _era_of(cfg: dict) -> str:
    """时代判定：优先向导字段 setting_era；其次是题材/标题里的明确词；最后按词表投票。

    仍判不出返回 ""：此时不做词表拦截，避免把现代剧里的「公司」当成古代剧的错。
    """
    era = str((cfg or {}).get("setting_era") or "").strip()
    if era in script_checker.ERA_LABELS:
        return era
    # v4.33.9：项目级世界观红线可显式指定时代（config.world_rules.era）
    _wr_era = script_checker.project_world_rules(cfg)["era"]
    if _wr_era in script_checker.ERA_LABELS:
        return _wr_era
    genre = str((cfg or {}).get("genre") or "")
    for word, code in _GENRE_ERA.items():
        if word in genre:
            return code
    title = str((cfg or {}).get("title") or "")
    for code, words in _TITLE_ERA_WORDS:
        if any(w in title for w in words):
            return code
    text = " ".join(str((cfg or {}).get(k) or "") for k in ("title", "idea", "notes", "genre"))
    return script_checker.guess_era(text)


def _world_block(cfg: dict) -> str:
    """把时代与世界观压成一段硬约束，注入 S0/S1/S3/S4/S5 的每一次生成。"""
    era = _era_of(cfg)
    label = script_checker.ERA_LABELS.get(era, "")
    world = str((cfg or {}).get("setting_world") or "").strip() or "（未填写，按该时代的生活常识、称谓与器物考据）"
    if not era:
        return ("【世界设定·硬约束】\n"
                f"世界观：{world}\n"
                "时代未指定，但全剧必须沿用同一时代设定\n"
                "违反上述设定的描写一律视为无效，必须改写。")
    lines = ["【世界设定·硬约束】", f"时代：{label}", f"世界观：{world}"]
    terms = script_checker.forbidden_terms(era)[:20]
    if terms:
        lines.append("本作禁止出现：" + "、".join(terms))
    lines.append("违反上述设定的描写一律视为无效，必须改写。")
    return "\n".join(lines)


def _world_extra(cfg: dict) -> list[str]:
    """项目级世界观违禁物（config.world_rules.banned_terms）。"""
    return script_checker.project_world_rules(cfg)["banned_terms"]


def _scene_delivery_retry(sc: dict, no, text: str, extra: str, cfg: dict, log) -> str:
    """v4.33.9：场定稿前过统一交付门禁（S01/S02/S03/S11/N02 等禁止项），
    命中即带处置指令重生成一次；仍命中由体检/导出闸兜底。"""
    try:
        no_i = int(no) if str(no).isdigit() else 0
    except (TypeError, ValueError):
        no_i = 0
    blocks = delivery_gate.scene_block_findings(text, scene_no=no_i)
    if not blocks:
        return text
    log(f"⚠️ 第 {no} 场交付门禁命中 {', '.join(f['code'] for f in blocks[:3])}，带指令重生成一次…")
    retry = gen_scene_body(sc, extra + "\n\n【交付门禁处置指令（上一稿命中以下禁止项被打回，必须全部消除）】\n"
                           + "\n".join(f"- {d}" for d in delivery_gate.rewrite_directives(blocks)), cfg)
    if not retry.strip():
        log(f"⚠️ 第 {no} 场重生成失败，保留原稿交由体检/导出闸处理")
        return text
    left = delivery_gate.scene_block_findings(retry, scene_no=no_i)
    if not left:
        log(f"✅ 第 {no} 场重生成后通过交付门禁")
        return retry
    log(f"⚠️ 第 {no} 场重生成后仍命中 {', '.join(f['code'] for f in left[:3])}，保留原稿")
    return text


def _era_feedback(issues: list[dict]) -> str:
    """把违规词与片段整理成可回灌给 LLM 的修正指令。"""
    picks = [f"- 「{it['term']}」×{it['count']}：…{it['snippet']}…" for it in issues]
    return ("【校验未过·必须修正】\n"
            "以下用词与设定时代冲突，逐处改写（换器物/场所/称谓/交通），不得保留：\n"
            + "\n".join(picks))


# ---------------------------------------------------------------- 阶段生成

def _gen(stage: str, task: str, ctx: str, cfg: dict, stage_code: str = "planning",
         max_tokens: int | None = None, chapter: int = 0) -> str:
    """调 LLM 生成一段文本。失败返回空串（调用方降级）。"""
    sys_p = (f"你是一位资深剧本编剧（中文创作）。当前工作阶段：{stage}。\n"
             f"{task}\n\n"
             f"严格要求：\n"
             f"1. 只输出成果本身，不要解释你的思路，不要写「好的」「以下是」这类开场白。\n"
             f"2. 用中文，专业、具体、可执行；空话套话一律不要。\n"
             f"3. 不引用任何外部作品原文，不复刻他人文本。\n"
             f"4. 交付形态：Markdown，可直接作为工作稿使用。\n")
    msgs = [{"role": "system", "content": sys_p + ("\n\n" + ctx if ctx else "")},
            {"role": "user", "content": f"请产出：{task}"}]
    # v4.24.10：流式 + 活动流接线——该引擎全部生成调用自动获得过程可视化
    # v4.24.16：流缓冲按 chapter 隔离——此前所有场次都用 chapter=0，并行分场时
    # N 路增量交错进同一缓冲，先 done 的把混合串当「正文全文」永久落盘
    try:
        from . import steps as _steps
        _bk = llm.current_book()
        if _bk:
            out = llm.chat_stream(msgs, cfg=cfg, stage=stage_code, max_tokens=max_tokens,
                                  on_delta=lambda chunk: _steps.emit_delta(_bk, "writer", chapter, chunk, title=stage))
            _steps.emit_delta(_bk, "writer", chapter, "", done=True, title=stage)
            return out
    except Exception:
        pass
    try:
        return llm.chat(msgs, cfg=cfg, stage=stage_code, max_tokens=max_tokens)
    except Exception:
        return ""


def gen_premise(cfg: dict) -> str:
    """S0 引擎：前提 / 主题 / 控制思想 / logline / 类型契约。"""
    form = FORMS.get(cfg.get("form", "film"), FORMS["film"])
    # v4.5.0：AI 短剧/漫剧的体裁纪律（竖屏、强钩子、逐集反转）
    drama_extra = ""
    if cfg.get("form") in ("short_drama", "comic_drama"):
        drama_extra = (
            "\n8. **短剧体裁纪律**（必须逐条落实）：\n"
            "   - 竖屏微短剧：每集 3-5 分钟、约 1-2 场，集尾必须有强钩子（反转/危机/悬念）；\n"
            "   - 开场前 3 秒必须抓人（冲突画面/悬念台词/视觉奇观）；\n"
            "   - 节奏极快：每集至少 1 个反转，3 集内立住主角欲望线；\n"
            "   - 台词短促、信息密度高，删掉一切过场。\n"
            + ("   - AI 漫剧：场景与人物描写兼顾「可绘制性」（构图/表情/色调可提示词化）。\n"
               if cfg.get("form") == "comic_drama" else "")
        )
    task = (
        f"为一部【{form['label']}】写「创作引擎」部分，包含：\n"
        f"1. **logline**（一到两句，念出来不拗口）\n"
        f"2. **控制思想**（主题 + 因果 + 代价，写成「如果一个人愿意付出 X，那么他就能 Y，或者失去 Z」）\n"
        f"3. **戏核**（一句话，必须可演：两个人在一个空间里能演出来）\n"
        f"4. **主角五问**（主角是谁 / 想要什么 / 谁挡着 / 为什么现在必须行动 / 最怕失去什么）\n"
        f"5. **类型契约**（主类型 + 1-2 个混合类型；观众会看到什么 / 为什么还在看 / 会得到什么）\n"
        f"6. **主角 vs 对手** 三行对照（各自想要什么 / 各自的赌注 / 为什么不能两全）\n"
        f"7. **剧本一句话卖点**（给制片方看的，20 字内）\n\n"
        f"{_world_block(cfg)}\n\n"
        f"用户给的素材/想法：{cfg.get('idea') or '（用户未给，请基于给定前提自行设计）'}\n"
        f"补充说明：{cfg.get('notes') or '无'}"
        f"{drama_extra}"
    )
    return _gen("剧本 · 引擎", task, _ctx("S0", cfg=cfg), cfg, "planning")


def gen_characters(cfg: dict, premise: str = "") -> str:
    """S1 人物网：人物小传 / 反派梯队 / 关系与未结清单。"""
    task = (
        "写「人物小传」，包含：\n"
        "1. **主要人物**（每位一节）：姓名 / 年龄职业外形 / 生理维度（限制他行动的一件事）/"
        "社会维度（位置、管谁怕谁欠谁、违反的规则与代价）/ 心理维度（相信什么、恐惧什么、"
        "说给自己听的谎言）/ 外在目标 / 内在需求 / 矛盾渴望 / 与主角的镜面关系 / 弧光 / "
        "语言标记（句长、词汇层级、口头禅、从不说什么）\n"
        "2. **次要人物表**：姓名 / 结构性功能（推进者·阻碍者·镜子·催化剂·黏合剂·观众代言人）/ "
        "与主角关系 / 与谁有未结的事\n"
        "3. **反派梯队**（三级：执行层 / 阻碍层 / 根源层），每级写战术、战略、哲学三层\n"
        "4. **人物关系网**：每两人之间一件未结的事\n\n"
        f"{_world_block(cfg)}\n\n"
        f"【创作引擎与前期设定】\n{(premise or '（见引擎部分）')[:3000]}\n\n"
        f"已知素材：{cfg.get('idea') or '（见引擎部分）'}\n"
        f"补充说明：{cfg.get('notes') or '无'}\n\n"
        "人物的姓名、身份、职业、称谓必须落在上述时代；古代不得出现现代职业与器物。"
    )
    return _gen("剧本 · 人物", task, _ctx("S1", cfg=cfg), cfg, "planning")


def gen_structure(cfg: dict, premise: str = "", chars: str = "") -> str:
    """S3 结构：幕点 / 序列 / 单集结构。"""
    series = cfg.get("form") == "series"
    if series:
        task = (
            "写「剧集结构」：\n"
            "1. **主引擎**（一句话：一个能持续产出冲突的结构）与**副引擎**\n"
            "2. **本季核心问题**（这一季结束时，主角必须承认 ____）\n"
            f"3. **幕点表**：第 1-3 集建世界 / 第 4-8 集试探引擎 / 第 9-12 集首次危机 / "
            f"第 13-{cfg.get('episodes', 12)} 集复杂化 / 末集收束\n"
            "4. **季中点**（第几集，打破什么平衡，怎么打破）\n"
            "5. **季终结算**（结算什么 + 兑现什么 + 开什么新引擎）\n"
            "6. **A/B/C 故事线**各一段\n"
            "7. **集尾钩子分级表**（本季每集一个等级，轮换不重复）\n"
        )
    else:
        task = (
            f"写「故事结构」（目标约 {cfg.get('pages', 100)} 页）：\n"
            "1. **幕点表**：开场画面 / 主题陈述 / 铺垫 / 催化剂 / 第一危机 / 中点 / 第二危机 / "
            "All Is Lost / 最终抉择 / 收束（标出页码）\n"
            "2. **中点场景**（具体描述：谁在哪、想要什么、被什么挡住、怎么变）\n"
            "3. **All Is Lost 场景**（主角在这里失去的不只是外部目标，还有信念）\n"
            "4. **序列清单**（每个序列一句小高潮 + 场景数 + 页数）\n"
            "5. **第二幕「对手赢的戏」清单**（第三幕要原样奉还的场次）\n"
            "6. **结尾一句话**（最后一场戏的新平衡是什么）\n"
        )
    task += (
        f"\n{_world_block(cfg)}\n\n"
        f"【创作圣经（引擎/主题/控制思想）】\n{(premise or '（未提供）')[:2500]}\n\n"
        f"【人物小传】\n{(chars or '（未提供）')[:2000]}\n\n"
        "结构里的场所、事件、冲突手段必须能在该时代发生；不得靠现代科技制造阻碍或解法。"
    )
    return _gen("剧本 · 结构", task, _ctx("S3", cfg=cfg), cfg, "planning")


def gen_scenes(cfg: dict, total_scenes: int, bible: str = "", struct: str = "") -> str:
    """S4 场次大纲：逐场目标 / 触发 / 阻碍 / beat / 结果。"""
    task = (
        f"写「场次清单」，共 {total_scenes} 场，用 Markdown 表格，列为：\n"
        "| 场次 | 内/外 | 地点 | 时间 | 出场 | 道具 | 前提 | 触发 | 阻碍 | 结果 | 页数 |\n\n"
        "要求：\n"
        "1. 每场都有明确的目标、阻碍、结果；结果分四类（赢/输/转折赢/代价）\n"
        "2. 相邻场次的目的不重复（推进/揭示/悬念/喘息 轮换）\n"
        "3. 阻力必须可具象化，不写「他不愿意」要写「他做不到」\n"
        "4. 主要角色的戏占比 50-60%，留出 B 故事线与轻喜剧线的位置\n"
        "5. 场景数与总页数要能对上（中文剧本 1 页约 1 分钟）\n"
        "6. 地点 / 时间 / 道具 / 称谓必须落在设定时代内；古代不得写医院、公寓、手机、汽车、"
        "公司、警察等现代物事，人物职业与称呼同此\n\n"
        f"{_world_block(cfg)}\n\n"
        f"【创作圣经（引擎/主题）】\n{(bible or '（未提供）')[:4000]}\n\n"
        f"【结构大纲】\n{(struct or '（未提供）')[:2500]}\n\n"
        f"补充说明：{cfg.get('notes') or '无'}"
    )
    return _gen("剧本 · 场次", task, _ctx("S4", cfg=cfg), cfg, "planning")


def gen_scene_body(scene: dict, ctx_extra: str, cfg: dict) -> str:
    """S5 写一场戏的正文。"""
    task = (
        f"写第 {scene.get('no', '?')} 场的剧本正文。\n\n"
        f"场次信息：\n"
        f"- 场景：{scene.get('heading', '（按场次清单）')}\n"
        f"- 出场：{scene.get('cast', '（按场次清单）')}\n"
        f"- 道具：{scene.get('props', '无')}\n"
        f"- 前提（场前的状态）：{scene.get('setup', '')}\n"
        f"- 触发（开场的事件）：{scene.get('trigger', '')}\n"
        f"- 阻碍：{scene.get('obstacle', '')}\n"
        f"- 结果：{scene.get('outcome', '')}\n\n"
        f"格式要求（严格遵守）：\n"
        f"1. 第一行是场景标题：`内景  地点  时间` 或 `外景  地点  时间`，全部大写，末尾无句号\n"
        f"2. 之后是动作行：只写摄像机能拍到的，一段不超过三行\n"
        f"3. 对白格式：角色名顶格缩进单独一行（大写），下一行是台词，台词一行不超过 30 字\n"
        f"4. 表演提示用小写括号，单独一行，不超过 6 个字\n"
        f"5. 人物首次出场时，名字在动作行中大写介绍\n"
        f"6. 不要写镜头指令（推拉摇移、景别），那是分镜表的活\n"
        f"7. 场景内要有 3-8 个节拍（价值翻转），结尾停在问题刚解决或刚变严重的地方\n"
        f"8. 进场时人物已经在麻烦里；不要用台词解释观众已知的事\n"
        f"9. 体量要求：本场正文不少于 500 字（动作行+对白合计，按 {cfg.get('form') or 'film'} 的节奏写足，"
        f"交稿前自查；不足就补节拍，不要用空镜头凑）\n"
        f"10. 只输出这一场的正文，不要写场次编号、页码或任何说明\n\n"
        f"{_world_block(cfg)}\n\n"
        f"上下文材料：\n{ctx_extra}"
    )
    return _gen("剧本 · 写作", task, _ctx("S5", cfg=cfg), cfg, "writing", max_tokens=4000,
                chapter=int(scene.get("no") or 0))   # v4.24.16：按场号隔离流缓冲（并行分场不串流）


def gen_revision(full_text: str, cfg: dict) -> str:
    """S6 修订：通读修订建议。"""
    task = (
        "通读下面这份剧本初稿，给出**修订清单**。\n\n"
        "按下面的小标题分组，每条写清「位置 / 问题 / 后果 / 最小改法」：\n"
        "## 前提与主题\n## 结构\n## 人物与冲突\n## 对白与潜台词\n"
        "## 场景与节拍\n## 格式\n## 可行性（场景数、页数、预算）\n\n"
        "要求：\n"
        "1. 只提真正的问题，不为凑数写无关紧要的建议\n"
        "2. 每条必须指向具体位置，并说明「不改会怎样」\n"
        "3. 给出可执行的最小改法，不要说「加强人物塑造」这类空话\n"
        "4. 如果某方面没问题，写「无重大问题」即可\n\n"
        f"初稿：\n{full_text[:12000]}"
    )
    return _gen("剧本 · 修订", task, _ctx("S6", cfg=cfg), cfg, "review")


def score_script(text: str, cfg: dict) -> dict:
    """六维百分制评分（沿用 medium.script 的维度）。"""
    dims = medium.score_dims("script")
    prompt = (
        f"给下面这份剧本打分（满分 100），维度与权重：\n"
        + "\n".join(f"- {n}：{w} 分" for n, w in dims) + "\n\n"
        "输出严格 JSON：\n"
        '{"scores":{"前提":0,"结构":0,"人物":0,"对白":0,"格式":0,"可行性":0},'
        '"weak":["最弱的一到三个维度"],"verdict":"一句话总评","fixes":["最重要的三条修改建议"]}\n\n'
        "评分要严格：85 分以上意味着可以直接进组。\n\n"
        f"剧本：\n{text[:12000]}"
    )
    out = llm.chat_json([{"role": "system", "content": "你是严格的剧本审稿人。"},
                          {"role": "user", "content": prompt}], cfg=cfg, stage="review")
    if not isinstance(out, dict):
        return {"scores": {}, "weak": [], "verdict": "评分失败", "fixes": []}
    scores = out.get("scores") or {}
    total = 0.0
    for n, w in dims:
        v = scores.get(n)
        try:
            total += (float(v) / 10.0) * w
        except (TypeError, ValueError):
            pass
    out["total"] = round(total, 1)
    out["pass_line"] = medium.pass_line("script")
    out["passed"] = total >= medium.pass_line("script")
    return out


# ---------------------------------------------------------------- 解析场次

_SCENE_ROW = re.compile(r"^\|\s*(\d+)\s*\|(.+)$", re.M)
# v3.1.0：LLM 的场次表首列常写「第1场」「１」（全角）——旧正则一条都不匹配 → plan.scenes 空 → 预览「没有场次」
_SCENE_ROW_CN = re.compile(r"^\|\s*第\s*([0-9０-９]+)\s*场\s*\|(.+)$", re.M)
_SCENE_HEADING = re.compile(r"^#{1,4}\s*第\s*([0-9０-９]+)\s*场\s*[:：、\.\s]?\s*(.+)$", re.M)


def _scene_no(s: str) -> int:
    s = s.strip()
    if s.isdigit():
        return int(s)
    try:
        return int(s.translate(str.maketrans("０１２３４５６７８９", "0123456789")))
    except ValueError:
        return 0


def _cells_to_scene(no: int, cells_raw: str) -> dict:
    cells = [c.strip() for c in cells_raw.split("|")]
    while cells and not cells[0]:
        cells.pop(0)
    while cells and not cells[-1]:
        cells.pop()
    return {
        "no": no,
        "kind": cells[0] if len(cells) > 0 else "",
        "place": cells[1] if len(cells) > 1 else "",
        "time": cells[2] if len(cells) > 2 else "",
        "cast": cells[3] if len(cells) > 3 else "",
        "props": cells[4] if len(cells) > 4 else "",
        "setup": cells[5] if len(cells) > 5 else "",
        "trigger": cells[6] if len(cells) > 6 else "",
        "obstacle": cells[7] if len(cells) > 7 else "",
        "outcome": cells[8] if len(cells) > 8 else "",
        "pages": cells[9] if len(cells) > 9 else "",
    }


def parse_scenes(md: str) -> list[dict]:
    """从场次清单解析出场次。v3.1.0：兼容 数字/第N场/全角数字 三种表格首列 + 「## 第N场」标题式清单。"""
    scenes: list[dict] = []
    for m in _SCENE_ROW.finditer(md or ""):
        scenes.append(_cells_to_scene(int(m.group(1)), m.group(2)))
    if not scenes:
        for m in _SCENE_ROW_CN.finditer(md or ""):
            no = _scene_no(m.group(1))
            if no > 0:
                scenes.append(_cells_to_scene(no, m.group(2)))
    if not scenes:
        # 标题式清单：## 第N场 场景描述（信息量少，但至少让预览/场次列表有内容）
        for m in _SCENE_HEADING.finditer(md or ""):
            no = _scene_no(m.group(1))
            if no > 0:
                head = re.sub(r"[*`]", "", m.group(2)).strip()
                scenes.append({"no": no, "kind": "", "place": head, "time": "", "cast": "",
                               "props": "", "setup": "", "trigger": "", "obstacle": "",
                               "outcome": "", "pages": ""})
    scenes.sort(key=lambda x: x["no"])
    # v4.24.16 修复：重复场号此前被静默丢弃——LLM 场次表按幕分段重新编号（1,2,3,1,2,3）
    # 时，后半幕的场无声消失，总场数悄悄少于请求数且无任何告警。现在重编号保留全部场，
    # 并在日志里可见（由调用方 log 告警，这里返回 (场次表, 重复数) 之外的兼容形态不必要，
    # 直接重编号 + 追加标记字段）。
    seen, dedup, renumbered = set(), [], 0
    for sc in scenes:
        if sc["no"] in seen:
            renumbered += 1
            sc["no"] = max(seen) + 1 if seen else 1
            sc["renumbered"] = True
        seen.add(sc["no"])
        dedup.append(sc)
    return dedup


# ---------------------------------------------------------------- v4.5.0 分镜头

def gen_storyboard(key: str, only_scene: int | None = None) -> dict:
    """S4b：把场次拆成分镜头脚本（镜号/景别/画面/台词/音效/时长）。
    AI 短剧/漫剧写作完成后自动跑；其它形式可从工作台「分镜」页签手动触发。
    产物：08-分镜表.md + 08-分镜表.json（结构化，供逐镜编辑/导出提示词）。"""
    proj = get_project(key)
    if not proj:
        return {"ok": False, "error": "项目不存在"}
    plan = proj.plan() or {}
    scenes = plan.get("scenes") or []
    targets = [sc for sc in scenes
               if sc.get("status") == "completed" and (only_scene is None or sc.get("no") == only_scene)]
    if not targets:
        return {"ok": False, "error": "没有已写完的场次可拆分镜"}
    cfg = _merge_cfg(plan.get("config") or {})
    is_comic = cfg.get("form") == "comic_drama"
    md_parts = [f"# {plan.get('scriptName') or key} · 分镜表\n"]
    all_shots: list[dict] = []
    failed: list[str] = []
    total = len(targets)

    def _flush():
        """v4.33.5：逐场落盘——50 集的剧跑完要几十分钟，中途被打断/失败时，
        已经拆好的场次必须留在页签里，而不是整份丢掉（原来只在全部跑完后写一次）。"""
        try:
            _write(os.path.join(proj.path, F_STORYBOARD), "\n".join(md_parts) + "\n")
            atomic_write_json(os.path.join(proj.path, F_STORYBOARD_JSON),
                              {"form": cfg.get("form", "short_drama"), "shots": all_shots})
        except Exception as e:
            print(f"[script] 分镜落盘失败（第 {len(all_shots)} 镜）：{e}", flush=True)

    for idx, sc in enumerate(targets, 1):
        no = sc.get("no")
        body = read_scene(key, no)
        if not body.strip():
            continue
        task = (
            f"把下面这场{'漫剧' if is_comic else '短剧'}戏拆成分镜头脚本，输出 JSON：\n"
            '{"shots":[{"shot":1,"size":"景别(远/全/中/近/特)","picture":"画面描述(构图/人物动作/表情'
            + ('/色调/构图风格，可直接转绘画提示词' if is_comic else '')
            + '，40-80字)","lines":"该镜头台词或旁白(无则空串)","sfx":"音效/BGM","secs":秒数}]}\n'
            "要求：竖屏短剧节奏——每场 6-15 个镜头；开场第一个镜头必须是钩子；单镜头 2-10 秒。\n"
            f"【场次信息】第 {no} 场 · {scene_heading(sc)}\n"
            f"【场次正文】\n{body[:5000]}"
        )
        try:
            # v5.9.0 死规律：分镜生成同样走本书绑定模型（cfg 来自 plan.config，见 _merge_cfg）
            out = llm.chat_json([{"role": "user", "content": task}], cfg=cfg, stage="writing")
        except Exception as e:
            # 单场失败不再整单作废：记下来继续下一场，已拆好的照样可用
            failed.append(f"第{no}场")
            proj.log(f"⚠️ 第 {no} 场分镜失败（{e.__class__.__name__}），跳过继续")
            continue
        shots = out.get("shots") if isinstance(out, dict) else None
        if not isinstance(shots, list) or not shots:
            failed.append(f"第{no}场")
            continue
        md_parts.append(f"\n## 第 {no} 场 · {scene_heading(sc)}\n")
        md_parts.append("| 镜号 | 景别 | 画面 | 台词/旁白 | 音效/BGM | 时长(s) |")
        md_parts.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for sh in shots:
            sh["scene"] = no
            all_shots.append(sh)
            md_parts.append(
                f"| {no}-{sh.get('shot', '')} | {sh.get('size', '')} | {sh.get('picture', '')} | "
                f"{str(sh.get('lines', '')).replace(chr(10), ' ')} | {sh.get('sfx', '')} | {sh.get('secs', '')} |")
        _flush()
        if idx % 5 == 0 or idx == total:
            proj.log(f"🎬 分镜进度 {idx}/{total} 场，累计 {len(all_shots)} 个镜头")
    if not all_shots:
        return {"ok": False, "error": "分镜生成结果为空"}
    _flush()
    meta = plan.setdefault("meta", {})
    meta["storyboard_done"] = len(failed) == 0
    meta["storyboard_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    proj.save_plan(plan)
    proj.log(f"🎬 分镜表已生成：{len(all_shots)} 个镜头（{len(targets) - len(failed)}/{total} 场）"
             + (f"；失败 {len(failed)} 场：{'、'.join(failed[:6])}" if failed else "")
             + " → 08-分镜表.md")
    return {"ok": True, "shots": len(all_shots), "scenes": len(targets), "failed": failed}


def storyboard_data(key: str) -> dict:
    """读分镜表 JSON（工作台「分镜」页签数据源）。"""
    proj = get_project(key)
    if not proj:
        return {"shots": [], "form": ""}
    try:
        return json.load(open(os.path.join(proj.path, F_STORYBOARD_JSON), encoding="utf-8")) or {"shots": []}
    except Exception:
        return {"shots": [], "form": ""}


def scene_heading(sc: dict) -> str:
    """由场次清单合成标准场景标题。"""
    kind = (sc.get("kind") or "").strip()
    place = (sc.get("place") or "").strip()
    tm = (sc.get("time") or "").strip()
    if kind and place:
        head = f"{kind}  {place}"
        if tm:
            head += f"  {tm}"
        return head
    return (sc.get("heading") or f"场景 {sc.get('no', '?')}").strip()


# ---------------------------------------------------------------- 项目生命周期

def _run_planning(proj: "ScriptProject", plan: dict, cfg: dict) -> None:
    """S0→S4 规划阶段（create_project 与断点恢复共用）。产物全部落盘，幂等可重跑。"""
    name = plan.get("scriptName") or proj.name
    pdir = ProjectPath(proj)

    proj.log("🎬 阶段 S0：生成创作引擎…")
    premise = gen_premise(cfg)
    # v5.2：引擎会在前提里给出《片名（暂定）》。把它写回计划，
    # 作品库/导出不再显示整段 logline 作为片名。
    _m = re.search(r"片名[（(]暂定[）)]\s*[：:]\s*《([^》]{1,32})》", premise or "")
    if not _m:
        _m = re.search(r"《([^》]{1,32})》", premise or "")
    if not _m:
        # 实测模型常写成「# 创作引擎：雨夜证词」而不带书名号；不能因此把整句 idea
        # 一直当片名。这里只认创作引擎标题行。
        _m = re.search(r"(?m)^#\s*创作引擎[：:]\s*《?([^》\n]{1,32})》?", premise or "")
    if _m:
        _title = _m.group(1).strip()
        if _title:
            plan["scriptName"] = _title
            name = _title
            proj.name = _title
            proj.save_plan(plan)
    if not _m:
        # v5.2：模型没按格式给片名时，单独拟一个，不能把整段 idea 当剧名。
        try:
            _t = llm.chat([{"role": "user", "content":
                f"根据下面的剧本创作引擎，拟一个 2-6 个汉字的片名，只输出《片名》，不要解释：\n\n"
                f"{(premise or '')[:1800]}"}], cfg=cfg, stage="planning", max_tokens=80) or ""
            _tm = re.search(r"《([^》]{1,20})》", _t)
            if _tm:
                _title = _tm.group(1).strip()
                plan["scriptName"] = _title
                name = _title
                proj.name = _title
                proj.save_plan(plan)
        except Exception:
            pass
    bible_text = _bible_header(cfg, name) + "\n\n" + (premise or "（引擎生成失败，请重试）")
    _write(os.path.join(pdir, F_BIBLE), bible_text)
    plan["stages"]["S0"] = {"done": bool(premise), "at": datetime.datetime.now().isoformat()}
    proj.save_plan(plan)

    proj.log("🎭 阶段 S1：生成人物小传…")
    chars = gen_characters(cfg, premise=bible_text)
    _write(os.path.join(pdir, F_CHARS), f"# {name} 人物小传\n\n" + (chars or "（人物生成失败，请重试）"))
    plan["stages"]["S1"] = {"done": bool(chars), "at": datetime.datetime.now().isoformat()}
    proj.save_plan(plan)

    proj.log("🧭 阶段 S3：生成结构大纲…")
    struct = gen_structure(cfg, premise=bible_text, chars=chars)
    _write(os.path.join(pdir, F_STRUCT), f"# {name} 结构大纲\n\n" + (struct or "（结构生成失败，请重试）"))
    plan["stages"]["S3"] = {"done": bool(struct), "at": datetime.datetime.now().isoformat()}
    proj.save_plan(plan)

    proj.log("🎞️ 阶段 S4：生成场次清单…")
    era = _era_of(cfg)
    scenes_md = gen_scenes(cfg, plan["totalScenes"], bible=bible_text, struct=struct)
    guard = script_checker.check_text(scenes_md, era)
    if not guard["ok"]:
        terms = "、".join(it["term"] for it in guard["issues"][:8])
        proj.log(f"⚠️ 场次表时代校验未过（{terms}），带反馈重生成一次…")
        cfg_retry = dict(cfg)
        cfg_retry["notes"] = "\n".join(
            x for x in (cfg.get("notes") or "", _era_feedback(guard["issues"])) if x)
        retry_md = gen_scenes(cfg_retry, plan["totalScenes"], bible=bible_text, struct=struct)
        if retry_md.strip():
            scenes_md = retry_md
        guard = script_checker.check_text(scenes_md, era)
    _write(os.path.join(pdir, F_SCENES), f"# {name} 场次清单\n\n" + (scenes_md or "（场次生成失败，请重试）"))
    scenes = parse_scenes(scenes_md)
    if any(sc.get("renumbered") for sc in scenes):
        proj.log(f"⚠️ 场次清单里发现重复场号（LLM 按幕分段编号），已自动重编号为连续 {len(scenes)} 场")
    for i, sc in enumerate(scenes, 1):
        sc["no"] = sc.get("no") or i
        sc["status"] = "pending"
        sc["fileName"] = f"第{sc['no']:03d}场.md"
        sc["wordCount"] = None
    plan["scenes"] = scenes
    for _sc in plan["scenes"]:
        if not str(_sc.get("heading") or "").strip():
            _sc["heading"] = scene_heading(_sc)
    plan["stages"]["S4"] = {"done": bool(scenes), "at": datetime.datetime.now().isoformat()}
    if not guard["ok"]:
        # 场次表持续与时代冲突：暂停自动写作，把冲突留给用户确认，绝不静默开写。
        plan.setdefault("meta", {})["paused"] = True
        plan["meta"]["era_warnings"] = guard["issues"]
        proj.save_plan(plan)
        terms = "、".join(it["term"] for it in guard["issues"][:8])
        proj.log(f"⛔ 场次表与时代设定冲突（{terms}），已暂停自动写作，请先修正时代/世界观或场次表")
        return
    proj.save_plan(plan)


def create_project(cfg: dict, base_key: str = "") -> ScriptProject:
    """建剧本项目 + 逐阶段生成。"""
    cfg = _merge_cfg(cfg)
    form = cfg.get("form", "film")
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    name = _safe(cfg.get("title") or cfg.get("idea") or "未命名剧本")
    pdir = safe_join(PROJECTS_DIR, base_key or f"s_{ts}-{name}", label="项目 key")
    os.makedirs(pdir, exist_ok=True)
    proj = ScriptProject(pdir, name)
    llm.book(os.path.basename(pdir), "planning")

    era = _era_of(cfg)
    plan = {
        "version": 1, "scriptName": name, "projectPath": pdir, "medium": "script",
        "form": form, "formLabel": FORMS.get(form, FORMS["film"])["label"],
        "entryPath": cfg.get("entryPath", "idea"),
        "totalScenes": int(cfg.get("scenes") or 30),
        "targetPages": int(cfg.get("pages") or FORMS.get(form, FORMS["film"])["target_pages"]),
        "episodes": episode_count(form, cfg.get("episodes")),
        "createdAt": datetime.datetime.now().isoformat(),
        "status": "planning", "stages": {}, "scenes": [],
        "meta": {"setting": {
            "era": era,
            "era_label": script_checker.ERA_LABELS.get(era, ""),
            "world": str(cfg.get("setting_world") or "").strip(),
        }},
        "config": {k: v for k, v in cfg.items() if k != "api_key"},
    }
    proj.save_plan(plan)
    pdir = ProjectPath(proj)

    _run_planning(proj, plan, cfg)
    plan = proj.plan() or plan
    if (plan.get("meta") or {}).get("paused"):
        return proj

    if cfg.get("form") == "series":
        proj.log("📺 生成季弧与分集…")
        _write(os.path.join(pdir, F_SEASON), f"# {name} 季弧与分集\n\n"
               + _read(os.path.join(pdir, F_STRUCT)))

    proj.log(f"✅ 规划就绪：《{plan.get('scriptName') or name}》{len(plan.get('scenes') or [])} 场")
    # v1.2.2：规划完成后自动开写全部场次（后台线程），状态 planning → writing
    import threading as _th
    def _auto():
        try:
            write_scenes(proj)
        except Exception as e:
            print(f"[bg] 剧本自动写作失败: {e}", flush=True)
    _th.Thread(target=_auto, daemon=True).start()
    return proj


def resume_project(key: str, batch_size=None) -> ScriptProject | None:
    """断点恢复：服务重启/写作线程中断后，从盘上产物继续（缺哪段规划补哪段）。
    场次清单已就绪 → 直接续写剩余场次；规划未完 → 重跑缺失阶段再开写。

    v4.33.6：改编剧（有 adaptedFrom）在这里统一转给改编引擎按集续跑。
    此前只有 /api/continue 判了改编，supervisor 的自动恢复和「极速续写」都直接
    走到本函数 → 落进 write_scenes 的守卫 → 每次只打一行「已拒绝」，一本书
    连续四次点「继续」一分字都没写，界面却始终显示「创作中」。
    """
    import threading as _th
    key = novel_writer.resolve_key(key)
    try:
        pdir = safe_join(PROJECTS_DIR, key, label="作品 key")
    except ValueError:
        return None
    if not os.path.isdir(pdir):
        return None
    plan = {}
    try:
        plan = json.load(open(os.path.join(pdir, F_PLAN), encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(plan, dict) or not (plan.get("config") or plan.get("scriptName")):
        return None
    cfg = _merge_cfg(plan.get("config") or {})
    proj = ScriptProject(pdir, plan.get("scriptName") or key)
    plan.setdefault("stages", {})
    if is_adapted_drama(plan):
        # 注册器由 app 装配（避免引擎反向 import app）。返回 True 表示已接手。
        if _ADAPT_RESUMER is not None:
            try:
                if _ADAPT_RESUMER(key):
                    return proj
            except Exception as e:
                proj.log(f"⚠️ 改编续跑派发失败：{type(e).__name__}: {e}")
        proj.log("🛑 改编剧只能按集续跑：请在工作台点「继续」，由改编引擎补齐缺集")
        return proj
    if not plan.get("scenes"):
        proj.log("▶ 断点恢复：规划未完成，补齐缺失阶段…")
        _run_planning(proj, plan, cfg)
        plan = proj.plan() or plan
    if (plan.get("meta") or {}).get("paused"):
        proj.log("⏸ 该剧本处于暂停状态（时代设定冲突），处理后再继续")
        return proj
    # v4.34.1：恢复是明确指令，清掉上一轮的「系统停」标记
    plan.setdefault("meta", {})
    for _flag in ("batch_stopped", "plan_blocked", "budget_stopped"):
        plan["meta"].pop(_flag, None)
    # v4.15.0：batch_size 从 cfg 取（未传参时）
    if batch_size is None:
        batch_size = cfg.get("batch_size", "1")
    proj.log(f"▶ 断点恢复：继续写作《{proj.name}》剩余场次…")
    from bot import writer as _wr
    ready = _th.Event()
    def _auto():
        # 先接下外层 claim 的运行位，再让外层收尾；避免两条恢复线之间的空窗。
        _wr.mark_pipeline(key, True)
        ready.set()
        try:
            write_scenes(proj, batch_size=batch_size)
        except Exception as e:
            print(f"[bg] 剧本断点恢复写作失败: {e}", flush=True)
        finally:
            _wr.mark_pipeline(key, False)
    _th.Thread(target=_auto, daemon=True).start()
    if not ready.wait(2):
        raise RuntimeError("剧本恢复线程未能及时接管运行位")
    return proj


def _bible_header(cfg: dict, name: str) -> str:
    form = FORMS.get(cfg.get("form", "film"), FORMS["film"])
    entry = ENTRY_PATHS.get(cfg.get("entryPath", "idea"), "")
    era = _era_of(cfg)
    era_label = script_checker.ERA_LABELS.get(era, "未指定")
    world = str(cfg.get("setting_world") or "").strip() or "（未填写）"
    _target = cfg.get("pages") or form["target_pages"]
    _scenes = cfg.get("scenes") or 30
    return (
        f"# {name} · 创作圣经\n\n"
        f"> 媒介形式：{form['label']} ｜ 入口路径：{entry}\n"
        f"> 目标规模：{_target} {form['unit']} / {_scenes} 场\n"
        f"> 时代：{era_label} ｜ 世界观：{world}\n"
        f"> 生成时间：{datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
    )


# ---------------------------------------------------------------- 写正文

def _act_hint(struct_md: str, no: int, total: int) -> str:
    """从结构大纲里取本场所在幕/序列，取不到返回 ""（绝不报错）。"""
    if not struct_md:
        return ""
    lines = struct_md.splitlines()
    nodes: list[tuple[int, str]] = []
    for i, line in enumerate(lines):
        s = line.strip()
        if not s:
            continue
        if s.startswith("#") or (s.startswith("**") and s.endswith("**")):
            title = s.lstrip("#").strip().strip("*").strip()
            if re.search(r"幕|序列|集|Act", title):
                nodes.append((i, title))
    if not nodes:
        return ""
    hit = None
    for i, title in nodes:
        m = re.search(r"第\s*(\d+)\s*(?:[-–~至]\s*(\d+))?\s*场", title)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
            if lo <= no <= hi:
                hit = (i, title)
                break
    if hit is None and total > 0:
        idx = min(len(nodes) - 1, max(0, (no - 1) * len(nodes) // total))
        hit = nodes[idx]
    if hit is None:
        return ""
    i, title = hit
    body: list[str] = []
    for line in lines[i + 1:]:
        if line.strip().startswith("#"):
            break
        body.append(line)
        if sum(len(x) for x in body) > 500:
            break
    text = "\n".join(body).strip()
    return f"【本场所属幕/序列】{title}" + (f"\n{text[:500]}" if text else "")


def is_adapted_drama(plan: dict | None) -> bool:
    """这份剧本是不是「由小说全书改编」出来的（走 drama_adapter 的集级引擎）。"""
    if not isinstance(plan, dict):
        return False
    src = plan.get("adaptedFrom")
    return bool(isinstance(src, dict) and str(src.get("key") or "").strip())


# v4.33.6：改编剧续跑的注册器。
# app 启动时把「按集补齐」的实现注册进来，引擎侧（resume_project）在打日志、
# 起按场写作线程之前就转派出去。这样 supervisor 自动恢复、极速续写、/api/continue
# 三条入口都汇到同一个正确出口，新增入口也不会再漏判。
_ADAPT_RESUMER = None


def set_adapt_resumer(fn) -> None:
    """装配改编续跑器：fn(key) -> bool（True = 已接手，不再走按场写）。"""
    global _ADAPT_RESUMER
    _ADAPT_RESUMER = fn



def write_scenes(proj: ScriptProject, only: list[int] | None = None, batch_size=None) -> dict:
    """S5：按场次清单逐场写正文。

    v4.23.2：只做前置校验 + 状态标志，实际写作在 `_write_scenes_inner`。
    此前这里重复做了一遍「读配置→读圣经/人物/结构→算时代」共 8 个变量，全部未被使用
    （真正的实现在 _write_scenes_inner 里又原样做了一遍），等于每次开写都白读三份大文件。
    """
    plan_now = proj.plan() or {}
    if not plan_now.get("scenes"):
        return {"ok": False, "error": "没有场次清单，请先生成规划"}
    # v4.33.4：改编剧不许走这条「按场批量写」的老路。
    # 用户实测：改编引擎刚写完的第 21 集（6410 字）被这里重写成 483 字的场次骨架，
    # 第 37 集同样被打成 504 字——计划里字数还是旧的，用户看到的是稿子被吃了。
    # 两个引擎写同一批文件的根因就在这条入口，一律挡死，改造走改编引擎按集补齐。
    if is_adapted_drama(plan_now):
        proj.log("🛑 这是小说改编剧，已拒绝「按场批量写」——改编按集推进，"
                 "请用「继续」走改编引擎补齐缺集，避免整集稿被场次骨架覆盖")
        return {"ok": False, "adapted": True,
                "error": "已拒绝：小说改编剧不支持按场批量写，请点「继续」由改编引擎按集续跑"}
    from bot import writer as _wr
    _key = os.path.basename(proj.path)
    _wr.mark_pipeline(_key, True)   # v3.1.0：右栏「继续创作/创作中」状态需要（跨实例可见）
    proj.running = True
    try:
        return _write_scenes_inner(proj, only, batch_size=batch_size)
    finally:
        _wr.mark_pipeline(_key, False)
        proj.running = False


def _parallel_role_label(proj, wid):
    """本书绑定的创作岗位轮流署名。v4.16.7。"""
    try:
        cfg = (proj.plan() or {}).get("config") or {}
        named = [a for a in (cfg.get("agents") or []) if isinstance(a, str) and a]
        if not named:
            return ""
        from . import agents as _ag
        key = named[(wid - 1) % len(named)]
        return f"（{_ag.AGENTS.get(key, {}).get('label', key)}）"
    except Exception:
        return ""


def _write_loop_parallel_scenes(proj: "ScriptProject", n_workers: int = 5, rounds: int | None = None):
    """v4.16.7：剧本多岗位并行分场齐写——N 个岗位领不同场次同时写（工作窃取）。
    每场：gen_scene_body → 时代校验（带反馈重试一次）→ 写盘 → 状态更新（锁保护）。
    rounds=每岗位写几轮（总量=岗位数×轮数，写满即停）；启动时清残留暂停位。"""
    _p0 = proj.plan() or {}
    _p0.setdefault("meta", {})["paused"] = False
    # v4.34.1：继续是明确指令，清掉上一轮的「系统停」标记
    for _flag in ("batch_stopped", "plan_blocked", "budget_stopped"):
        _p0.get("meta", {}).pop(_flag, None)
    if _p0.get("status") == "paused":
        _p0["status"] = "in_progress"
    proj.save_plan(_p0)
    n_workers = max(1, int(n_workers or 5))
    proj.log(f"⚡ 剧本并行：{n_workers} 个创作岗位分场齐写（场次清单已就绪）")

    cfg = _merge_cfg(_p0.get("config") or {})
    cfg.setdefault("title", proj.name)
    setting = (_p0.get("meta") or {}).get("setting") or {}
    if setting.get("era"):
        cfg["setting_era"] = setting["era"]
    if setting.get("world"):
        cfg["setting_world"] = setting["world"]
    bible = _read(os.path.join(proj.path, F_BIBLE))
    chars = _read(os.path.join(proj.path, F_CHARS))
    struct_md = _read(os.path.join(proj.path, F_STRUCT))
    era = _era_of(cfg)
    world = _world_block(cfg)
    total = len(_p0.get("scenes") or [])

    from bot import writer as _wr
    _key = os.path.basename(proj.path)
    _wr.mark_pipeline(_key, True)
    proj.running = True
    total_limit = (n_workers * int(rounds)) if rounds else None
    plan_lock = threading.Lock()
    queue = [sc.get("no") for sc in (_p0.get("scenes") or []) if sc.get("status") != "completed"]
    qidx = {"i": 0}
    stop = {"flag": False}

    def _worker(wid: int):
        llm.book(_key, "writing")
        done_by_me = 0
        while True:
            if stop["flag"]:
                return
            # v4.24.16 修复：并行分场此前没有任何暂停检查点（stop 开关无人置位，形同虚设），
            # 用户点「暂停」后 N 个岗位会把剩余场次全部写完——领场前先查暂停位
            try:
                if (proj.plan() or {}).get("meta", {}).get("paused"):
                    stop["flag"] = True
                    return
            except Exception:
                pass
            # v4.24.16 修复：轮数检查必须在领取之前——原来先领场（队列游标+1）再查上限，
            # 达到上限的 worker 把领走的场吞掉且无人补写，书写卡在 in_progress
            if total_limit and done_by_me >= rounds:
                return
            with plan_lock:
                if qidx["i"] >= len(queue):
                    return
                no = queue[qidx["i"]]; qidx["i"] += 1
            plan = proj.plan() or {}
            sc = next((x for x in (plan.get("scenes") or []) if x.get("no") == no), None)
            if not sc or sc.get("status") == "completed":
                continue
            proj.log(f"🧵 Agent#{wid}{_parallel_role_label(proj, wid)} 领第 {no} 场（并行）")
            extra = (f"【创作圣经·全文（节选）】\n{bible[:6000]}\n\n"
                     f"【人物小传】\n{chars[:2500]}\n\n【结构大纲】\n{struct_md[:2500]}\n\n{world}")
            hint = _act_hint(struct_md, no if isinstance(no, int) else 0, total)
            if hint:
                extra += "\n\n" + hint
            text = _gen_scene_body_resilient(sc, extra, cfg, proj, no)
            if not text.strip():
                proj.log(f"⚠️ 第 {no} 场生成失败（已重试一次），标为待补")
                # v4.24.16 修复：失败路径必须锁内重读计划再改——原样保存 LLM 调用前的过期快照，
                # 会把期间其他 worker 写入的 completed 状态整体回滚成 pending（完成状态丢失）
                with plan_lock:
                    plan3 = proj.plan() or {}
                    sc3 = next((x for x in (plan3.get("scenes") or []) if x.get("no") == no), None)
                    if sc3 is not None:
                        sc3["status"] = "failed"
                        sc3["error"] = "本场生成为空（已重试一次）"
                        proj.save_plan(plan3)
                continue
            check = script_checker.check_text(text, era, _world_extra(cfg))
            if not check["ok"]:
                retry = gen_scene_body(sc, extra + "\n\n" + _era_feedback(check["issues"]), cfg)
                if retry.strip():
                    text = retry
            # v4.33.9：统一交付门禁（S01/S02/S03/S11/N02），命中带指令重生成一次
            text = _scene_delivery_retry(sc, no, text, extra, cfg, proj.log)
            if not _write_body_guarded(os.path.join(proj.body_dir(), sc.get("fileName") or f"第{no:03d}场.md"),
                                       text.strip() + "\n", proj, no):
                continue        # 保住更长的原稿，且不把它降级成短稿完成态
            with plan_lock:
                plan2 = proj.plan() or plan
                sc2 = next((x for x in (plan2.get("scenes") or []) if x.get("no") == no), sc)
                sc2["status"] = "completed"
                sc2["wordCount"] = len(re.findall(r"[\u4e00-\u9fff]", text))
                proj.save_plan(plan2)
            done_by_me += 1
            try:
                lexicon_ledger.record(proj.path, no, text)   # v4.33.9：口癖账本记账
            except Exception:
                pass
            proj.log(f"✅ 第 {no}/{total} 场完成（{sc2['wordCount']} 字）")

    threads = [threading.Thread(target=_worker, args=(w + 1,), daemon=True) for w in range(n_workers)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        plan = proj.plan() or {}
        done = sum(1 for sc in (plan.get("scenes") or []) if sc.get("status") == "completed")
        if (plan.get("meta") or {}).get("paused"):
            # v4.24.16：并行 worker 检测到暂停退出 → 状态置 paused（点「继续」可断点恢复）
            plan["status"] = "paused"
            proj.log("⏸ 并行创作已暂停，点「继续」可从当前进度恢复")
        elif done >= total and total:
            # v4.33.8：成书对账——场文件不齐/为空不标 completed（48/50 也算未完成）。
            # 状态只认磁盘上的正文，不认账面 status；缺场置 in_progress，点「继续」补齐。
            _missing_eps = _missing_scene_nos(proj, plan)
            if _missing_eps:
                plan["status"] = "in_progress"
                _shown = sorted((x for x in _missing_eps if x is not None),
                                key=lambda v: int(v) if str(v).isdigit() else 9999)
                proj.log(f"🛑 成书对账拦截：{len(_missing_eps)} 场文件缺失/为空"
                         f"（{_shown[:8]}），不标 completed；点「继续」补齐")
            else:
                plan["status"] = "completed"
                plan.setdefault("meta", {})["stage"] = "S7"
                # v4.33.9：改编剧全集完成 → 保真清单验收（缺项留档 25-改编保真清单.md）
                if plan.get("adaptedFrom"):
                    try:
                        from . import drama_adapter as _da
                        _fr = _da.verify_fidelity(proj.path, plan, log=proj.log)
                        if _fr:
                            plan.setdefault("adaptation", {})["fidelityCheck"] = _fr
                    except Exception as _e:
                        proj.log(f"⚠️ 保真清单验收失败（不影响交付）：{_e}")
        else:
            plan["status"] = "in_progress"
        proj.save_plan(plan)
        proj.log(f"⚡ 并行分场齐写结束：{done}/{total} 场完成")
        _maybe_final_review(proj, plan)   # v4.38.0：全部完成后自动成书终审
        # AI 短剧/漫剧自动分镜
        try:
            if cfg.get("form") in ("short_drama", "comic_drama") and not (plan.get("meta") or {}).get("storyboard_done"):
                def _sb():
                    try:
                        gen_storyboard(_key)
                    except Exception as e:
                        print(f"[bg] 分镜生成失败: {e}", flush=True)
                threading.Thread(target=_sb, daemon=True).start()
                proj.log("🎬 已自动启动分镜头拆解（08-分镜表）…")
        except Exception:
            pass
    finally:
        _wr.mark_pipeline(_key, False)
        proj.running = False


def _write_scenes_inner(proj: "ScriptProject", only: list[int] | None = None, batch_size=None) -> dict:
    """（write_scenes 的原实现体；v3.1.0 拆出以便维护 running 标志）
    v4.15.0：batch_size 控制每批写多少场（"all"=全部写完；int=写N场后停在当前进度）。"""
    plan = proj.plan() or {}
    scenes = plan.get("scenes") or []
    if not scenes:
        return {"ok": False, "error": "没有场次清单，请先生成规划"}
    cfg = _merge_cfg(plan.get("config") or {})
    cfg.setdefault("title", plan.get("scriptName") or "")
    setting = (plan.get("meta") or {}).get("setting") or {}
    # 旧项目没有 setting 字段，但计划里一旦补上，就以它为准覆盖 config 里的缺省。
    if setting.get("era"):
        cfg["setting_era"] = setting["era"]
    if setting.get("world"):
        cfg["setting_world"] = setting["world"]
    bible = _read(os.path.join(proj.path, F_BIBLE))
    chars = _read(os.path.join(proj.path, F_CHARS))
    struct_md = _read(os.path.join(proj.path, F_STRUCT))
    era = _era_of(cfg)
    world = _world_block(cfg)
    total = len(scenes)

    # v4.34.0：全部场次早已完成时不再进入 writing——此前起手无条件置 "writing"，
    # 空跑一轮（所有场次早已 completed）后 done==0 分支继承它，账面永久卡在运行态，
    # 界面永远显示「创作中」（已实测命中：多个 100% 完成的剧本项目 status=writing）。
    if scenes and all(sc.get("status") == "completed" for sc in scenes):
        plan["status"] = "completed"
        plan.setdefault("meta", {})["stage"] = "S7"
        proj.save_plan(plan)
        proj.log("✅ 全部场次早已完成，本轮无需再写（不进入创作状态）")
        return {"ok": True, "written": 0, "total": len(scenes), "already_done": True}
    plan["status"] = "writing"
    meta = plan.setdefault("meta", {})
    meta["stage"] = "S5"
    if era and not setting.get("era"):
        # 旧项目首次按设定重写时把判定结果落盘：之后体检、界面与重写用同一个时代。
        meta["setting"] = {"era": era, "era_label": script_checker.ERA_LABELS.get(era, ""),
                           "world": setting.get("world", "")}
    proj.save_plan(plan)

    # v4.15.0：batch_size 解析（"all"=全部写完；int=写N场后停在当前进度）
    # v4.24.0：极速模式忽略 batch_size——「一口气写完」是它的定义，不能被旧配置卡在半路
    _limit = None
    if batch_size is not None and not express.on(cfg):
        if str(batch_size).lower() in ("all", "0"):
            _limit = None
        else:
            try:
                _limit = int(batch_size)
            except (ValueError, TypeError):
                _limit = None

    done = 0
    for sc in scenes:
        if _limit is not None and done >= _limit:
            proj.log(f"📦 本批已写 {done} 场（batch={_limit}），停在当前进度。说「再写N场」或「写完全部」继续。")
            # v4.34.1：批量停是「写完一批的正常停」，不是用户暂停——不置 meta.paused
            # （总编辑不再误报「你点的暂停」），账面留运行态（running=False → 显示待继续）。
            plan = proj.plan()
            _m = plan.setdefault("meta", {})
            _m.pop("paused", None)
            _m["batch_stopped"] = True
            plan["status"] = "in_progress"
            proj.save_plan(plan)
            return {"ok": True, "written": done, "total": len(scenes), "batch_stopped": True}
        # v4.24.7：暂停检查点——每场开写前检查暂停位（此前缺失：极速/批量模式下
        # 点「暂停」后仍一口气写完所有场次，「暂停」形同虚设）
        if (proj.plan() or {}).get("meta", {}).get("paused"):
            plan["status"] = "paused"
            proj.save_plan(plan)
            proj.log(f"⏸ 已暂停（写完 {done} 场），点「继续」可恢复")
            return {"ok": True, "written": done, "total": len(scenes), "paused_by_user": True}
        no = sc.get("no")
        if only and no not in only:
            continue
        if sc.get("status") == "completed":
            continue
        proj.log(f"✍️ 写第 {no} 场…")
        # v4.24.10：场次级埋点（chapter=场号，本章过程可见）
        try:
            from . import steps as _steps
            _steps.emit(os.path.basename(proj.path), "writer", "start",
                        title=f"写第 {no} 场「{sc.get('slug') or sc.get('title') or ''}」", chapter=int(no) if isinstance(no, int) else 0,
                        thinking="按场次表与时代纪律写本场，对白驱动、结尾留钩")
        except Exception:
            pass
        extra = (f"【创作圣经·全文（节选）】\n{bible[:6000]}\n\n"
                 f"【人物小传】\n{chars[:2500]}\n\n"
                 f"【结构大纲】\n{struct_md[:2500]}\n\n"
                 f"{world}")
        hint = _act_hint(struct_md, no if isinstance(no, int) else 0, total)
        if hint:
            extra += "\n\n" + hint
        text = _gen_scene_body_resilient(sc, extra, cfg, proj, no)
        if not text.strip():
            proj.log(f"⚠️ 第 {no} 场生成失败（已重试一次），标为待补——点「继续」会补写这一场")
            # v4.33.4：原来失败只改内存里的 sc 就 continue，跳过了本次落盘；
            # 进程一断这个「缺场」就没人知道了。这里补一次锁内保存。
            with proj.lock:
                latest = proj.plan() or plan
                cur = next((x for x in (latest.get("scenes") or [])
                            if x.get("no") == no), None)
                if isinstance(cur, dict):
                    cur["status"] = "failed"
                    cur["error"] = "本场生成为空（已重试一次）"
                    cur["wordCount"] = 0
                proj.save_plan(latest)
            continue
        check = script_checker.check_text(text, era, _world_extra(cfg))
        if not check["ok"]:
            terms = "、".join(it["term"] for it in check["issues"][:8])
            proj.log(f"⚠️ 第 {no} 场时代校验未过（{terms}），带反馈重生成一次…")
            retry = gen_scene_body(sc, extra + "\n\n" + _era_feedback(check["issues"]), cfg)
            if retry.strip():
                text = retry
                check = script_checker.check_text(text, era, _world_extra(cfg))
        # v4.33.9：统一交付门禁（S01/S02/S03/S11/N02），命中带指令重生成一次
        text = _scene_delivery_retry(sc, no, text, extra, cfg, proj.log)
        if not check["ok"]:
            sc["warn"] = check["issues"]
            terms = "、".join(it["term"] for it in check["issues"][:8])
            proj.log(f"⚠️ 第 {no} 场仍有时代偏差：{terms}（已保留，待人工修正）")
        else:
            sc.pop("warn", None)
        if not _write_body_guarded(os.path.join(proj.body_dir(), sc.get("fileName") or f"第{no:03d}场.md"),
                                   text.strip() + "\n", proj, no):
            continue        # 保住更长的原稿，且不把它降级成短稿完成态
        sc["status"] = "completed"
        sc["wordCount"] = len(re.findall(r"[\u4e00-\u9fff]", text))
        done += 1
        proj.save_plan(plan)
        # v4.33.9：口癖账本记账 + 每 10 场阶段体检（确定性、零 LLM）
        try:
            lexicon_ledger.record(proj.path, no, text)
        except Exception:
            pass
        if str(no).isdigit() and int(no) % 10 == 0:
            try:
                _bd = proj.body_dir()
                _rows = []
                for _sc in sorted((proj.plan().get("scenes") or []), key=lambda x: x.get("no") or 0):
                    _fp2 = os.path.join(_bd, _sc.get("fileName") or "")
                    if _fp2 and os.path.exists(_fp2):
                        _rows.append({"n": _sc.get("no"), "title": _sc.get("slug") or _sc.get("title") or "",
                                      "text": open(_fp2, encoding="utf-8").read()})
                    if len(_rows) >= 10:
                        break
                if _rows:
                    checkup.stage_checkup(proj, _rows, kind="script")
            except Exception as _e:
                proj.log(f"⚠️ 阶段体检失败（不影响创作）：{_e}")

    # v1.2.2：全部场次完成 → 状态 completed（否则一直 in_progress，用户以为没写完）
    # v4.34.0：done==0 不再继承本轮起手硬设的 "writing"——按实际进度归位：
    # 全部场次已完成 → completed；仍有未写场次 → in_progress；其余保持既有状态。
    if done and done >= len(scenes):
        plan["status"] = "completed"
        plan.setdefault("meta", {})["stage"] = "S7"
    elif done:
        plan["status"] = "in_progress"
    elif scenes and all(sc.get("status") == "completed" for sc in scenes):
        plan["status"] = "completed"
        plan.setdefault("meta", {})["stage"] = "S7"
    elif plan.get("status") == "writing":
        plan["status"] = "in_progress"
    proj.save_plan(plan)
    proj.log(f"✅ 本轮写完 {done} 场")
    _maybe_final_review(proj, plan)   # v4.38.0：全部完成后自动成书终审
    # v4.5.0：AI 短剧/漫剧 → 写完自动拆分镜头（后台线程，不阻塞收尾）
    try:
        if cfg.get("form") in ("short_drama", "comic_drama") and not (plan.get("meta") or {}).get("storyboard_done"):
            import threading as _th
            _key = os.path.basename(proj.path)
            def _sb():
                try:
                    gen_storyboard(_key)
                except Exception as e:
                    print(f"[bg] 分镜生成失败: {e}", flush=True)
            _th.Thread(target=_sb, daemon=True).start()
            proj.log("🎬 已自动启动分镜头拆解（08-分镜表）…")
    except Exception:
        pass
    return {"ok": True, "written": done, "total": len(scenes)}


def full_text(proj: ScriptProject) -> str:
    """把正文按场次顺序拼成全文。"""
    plan = proj.plan() or {}
    parts = []
    for sc in plan.get("scenes") or []:
        p = os.path.join(proj.path, F_BODY, sc.get("fileName") or "")
        t = _read(p)
        if t.strip():
            parts.append(t.strip())
    return "\n\n".join(parts)


def run_revision(proj: ScriptProject) -> dict:
    """S6：通读修订 + 质量评分。"""
    plan = proj.plan() or {}
    text = full_text(proj)
    if not text:
        return {"ok": False, "error": "还没有正文"}
    cfg = _merge_cfg(plan.get("config") or {})
    proj.log("🔍 阶段 S6：通读修订…")
    rev = gen_revision(text, cfg)
    _write(os.path.join(proj.path, F_REVISIONS),
           f"# {proj.name} 修订记录\n\n"
           f"> 生成时间：{datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}\n\n" + (rev or "（修订建议生成失败）"))
    proj.log("📊 评分…")
    sc = score_script(text, cfg)
    _write(os.path.join(proj.path, F_QUALITY),
           f"# {proj.name} 质量报告\n\n"
           f"- 总分：**{sc.get('total', 0)} / 100**（及格线 {sc.get('pass_line', 85)}）\n"
           f"- 结论：{'达标' if sc.get('passed') else '未达标'}\n"
           f"- 总评：{sc.get('verdict', '')}\n\n"
           f"## 分项\n"
           + "\n".join(f"- {k}：{v}/10" for k, v in (sc.get("scores") or {}).items())
           + "\n\n## 最弱维度\n"
           + "\n".join(f"- {w}" for w in (sc.get("weak") or []))
           + "\n\n## 优先修改\n"
           + "\n".join(f"- {f}" for f in (sc.get("fixes") or []))
           + "\n")
    plan["stages"]["S6"] = {"done": True, "score": sc.get("total"),
                             "at": datetime.datetime.now().isoformat()}
    proj.save_plan(plan)
    return {"ok": True, "revision": rev, "score": sc}


# ---------------------------------------------------------------- 查询

def project_dir(key: str) -> str:
    try:
        return safe_join(PROJECTS_DIR, novel_writer.resolve_key(key), label="作品 key")
    except ValueError:
        return ""


def get_project(key: str) -> ScriptProject | None:
    pdir = project_dir(key)
    if not os.path.isdir(pdir):
        return None
    return ScriptProject(pdir, key)


def discover_projects() -> list[dict]:
    """列出所有剧本项目。"""
    out = []
    if not os.path.isdir(PROJECTS_DIR):
        return out
    for d in sorted(os.listdir(PROJECTS_DIR), reverse=True):
        if not d.startswith("s_"):
            continue
        pdir = os.path.join(PROJECTS_DIR, d)
        if not os.path.isdir(pdir):
            continue
        plan = {}
        try:
            plan = json.load(open(os.path.join(pdir, F_PLAN), encoding="utf-8"))
        except Exception:
            pass
        scenes = plan.get("scenes") or []
        done = sum(1 for s in scenes if s.get("status") == "completed")
        out.append({
            "key": d, "name": plan.get("scriptName", d),
            "medium": "script", "form": plan.get("formLabel", ""),
            "total": len(scenes), "done": done,
            "status": plan.get("status", "unknown"),
            "updatedAt": plan.get("updatedAt", ""),
        })
    return out


def read_scene(key: str, no: int) -> str:
    """读单场正文；场次缺/坏 fileName 时按冻结命名约定 第NNN场.md 兜底（见 write_scenes）。"""
    proj = get_project(key)
    if not proj:
        return ""
    plan = proj.plan() or {}
    for sc in plan.get("scenes") or []:
        if int(sc.get("no") or 0) == int(no):
            fn = sc.get("fileName")
            if not isinstance(fn, str) or not fn.strip():
                fn = f"第{int(no):03d}场.md"
            # fileName 来自计划文件（可被用户手改），与 export.py 一致只取末段，杜绝 ../../ 逃逸
            fn = os.path.basename(fn.strip()) or f"第{int(no):03d}场.md"
            return _read(os.path.join(proj.path, F_BODY, fn))
    return ""


def read_file_part(key: str, part: str) -> str:
    """按 part 读项目文件：bible / chars / struct / scenes / revisions / season / quality"""
    proj = get_project(key)
    if not proj:
        return ""
    mapping = {
        "bible": F_BIBLE, "chars": F_CHARS, "struct": F_STRUCT,
        "scenes": F_SCENES, "revisions": F_REVISIONS, "season": F_SEASON,
        "quality": F_QUALITY, "storyboard": F_STORYBOARD,
    }
    fn = mapping.get(part, part)
    return _read(os.path.join(proj.path, fn))


def export_text(key: str) -> str:
    """S7 交付：导出定稿全文（带页眉）。"""
    proj = get_project(key)
    if not proj:
        return ""
    plan = proj.plan() or {}
    name = plan.get("scriptName", key)
    head = (f"{name}\n\n"
            f"修订日期：{datetime.datetime.now().strftime('%m/%d/%y')}\n"
            f"第 1 页\n\n")
    return head + full_text(proj)
