"""写作引擎：阶段3 疯狂创作 + 阶段4 自动校验（后台线程，事件推送）；v0.6 增并行章节创作（总架构+工作池）"""
from typing import Optional
import hashlib, json, os, re, datetime, threading, queue, time, inspect, sys
from . import (workflow, skill, continuity, llm, versions, steps, purity, journal,
               express, delivery_gate, lexicon_ledger, checkup, final_review, book_health,
               chapter_identity, prompts_store)
from .safeio import atomic_write_json, atomic_write_text, path_lock, safe_join, tail_lines

from .paths import DATA_ROOT as ROOT, DATA_ROOT as DATA_ROOT_N
PROJECTS_DIR = os.path.join(ROOT, "projects")

#: v4.38.0 写作期立即重写线：只有「硬不合格」在章后立刻改；60–80 留到全书终审
_EARLY_REWRITE_LINE = 60

def _skeleton_refresh(key):
    """v0.9.0：刷新该书『17-写作骨架.md』（纯文件聚合，不花 LLM）。失败不影响主流程。"""
    try:
        from bot import skeleton
        skeleton.build(key)
    except Exception:
        pass

_RUNNING_BOOKS: set = set()
_RUNNING_LOCK = threading.Lock()
_START_LOCK = threading.Lock()   # v5.1：start_writing 的 check+set 必须原子，双击/双入口只允许一条线程
# v5.5.1：作品 key → 正在跑的写作线程。批量线程异常死亡（进程内异常逃过 finally、
# 事件循环被杀）时 _RUNNING_BOOKS / livejob / mark_pipeline 可能残留，把「继续」永远
# 拦在防重入上——自检靠线程存活与否判断，先清再启。
_RUNNING_THREADS: dict = {}


def _book_running(key):
    return key in _RUNNING_BOOKS


def _set_book_running(key, on=True):
    with _RUNNING_LOCK:
        if on:
            _RUNNING_BOOKS.add(key)
        else:
            _RUNNING_BOOKS.discard(key)


def register_inflight(key: str, thread: threading.Thread) -> None:
    with _RUNNING_LOCK:
        _RUNNING_BOOKS.add(str(key))
        _RUNNING_THREADS[str(key)] = thread


def release_inflight(key: str, thread: threading.Thread) -> None:
    """只释放仍属于自己的运行位，避免旧任务收尾误清新任务。"""
    with _RUNNING_LOCK:
        k = str(key)
        if _RUNNING_THREADS.get(k) is thread:
            _RUNNING_THREADS.pop(k, None)
            _RUNNING_BOOKS.discard(k)


def inflight_books() -> list[str]:
    """v5.9.1：当前确有创作/改写任务在跑的作品 key（重启、自更新前的拦截依据）。

    登记「在跑」但登记线程已死的视为残留，不算在途（判据同 registry_selfcheck）；
    没登记线程对象的保守算在途——宁可多拦一次（调用方留 force 口子）。"""
    with _RUNNING_LOCK:
        ks = set(_RUNNING_BOOKS)
    for k in list(ks):
        th = _RUNNING_THREADS.get(k)
        if th is not None and getattr(th, "ident", None) is not None and not th.is_alive():
            ks.discard(k)
    for reg in (_RW_PROGRESS, _PARA_RW_PROGRESS):
        for k, p in (reg or {}).items():
            if isinstance(p, dict) and p.get("running"):
                ks.add(k)
    with _PIPELINE_LOCK:
        ks.update(k for k, n in _PIPELINE_COUNT.items() if n)
    return sorted(k for k in ks if k)


def registry_selfcheck(key, proj=None) -> bool:
    """v5.5.1 停摆自检：写作线程已死但运行注册表残留 → 全部收口，返回是否做了清理。

    覆盖四处登记：_RUNNING_BOOKS/_RUNNING_THREADS、Project.running、mark_pipeline
    （流水线计数 + livejob + 监制上下车）、任务档案 running→paused（journal.reconcile）。
    判据：注册表说「在跑」，但登记的线程对象不存在或已死亡 → 判定残留。
    在 start_writing / resume_book / app._run 的 write 动作链入口调用，
    保证「批量线程死了但书还显示创作中」的书说「继续」能直接重启，而不是空转。"""
    try:
        bk = os.path.basename(str(key or ""))
        if not bk:
            return False
        alive = False
        t = _RUNNING_THREADS.get(bk)
        if t is not None and isinstance(t, threading.Thread) and t.is_alive():
            alive = True
        if _book_running(bk) and alive:
            return False                      # 真的在写：不动
        if not _book_running(bk):
            return False                      # 注册表本来就干净
        # 注册表残留：逐项收口
        _set_book_running(bk, False)
        with _RUNNING_LOCK:
            _RUNNING_THREADS.pop(bk, None)
        try:
            if proj is not None:
                proj.running = False
        except Exception:
            pass
        try:
            mark_pipeline(bk, False)
        except Exception:
            pass
        try:
            from . import livejob as _lj
            if _lj.is_active(bk):
                _lj.finish(bk, ok=False, detail="检测到写作线程已死亡，残留登记已自动清理")
        except Exception:
            pass
        try:
            pdir = _project_dir(bk)
            if pdir and os.path.isdir(pdir):
                journal.reconcile(pdir, note="写作线程已死亡，残留任务已自动转为可续跑")
        except Exception:
            pass
        return True
    except Exception:
        return False


# ---------- v4.21.0：创作事件埋点（bot/steps.py 事件总线）----------
def _evt(key, agent, phase="done", title="", thinking="", output="", chapter=0, level="info", ms=0):
    """steps.emit 安全壳：任何异常静默吞掉——埋点失败绝不影响写作主流程。"""
    try:
        steps.emit(key, agent, phase=phase, title=title, thinking=thinking, output=output,
                   chapter=chapter, level=level, ms=ms)
    except Exception:
        pass


def _bkey(proj):
    """作品 key（= 项目目录名），创作事件埋点用。"""
    try:
        return os.path.basename(proj.path)
    except Exception:
        return ""


def chapter_file_exists(pdir, ch) -> bool:
    """章节正文是否真的落盘且非空；磁盘是完成度的最终事实源。"""
    fp = ch.get("filePath")
    if not fp or not pdir:
        return False
    try:
        path = os.path.join(pdir, os.path.basename(str(fp)))
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def done_chapters(plan, pdir=None) -> int:
    """已完成章数：status == "completed"，或章节正文文件存在且非空。

    v4.32.2：进度条以前只数 status，而 status 被「质量/字数验收」反复改写——
    总编辑看护把正文偏短的章打回 pending（supervisor._reset_pending_chapter）、
    校验轮把未达标章标 failed，两处都只改状态、不删文件；成书、预览、字数
    统计却全按磁盘文件拼。于是「100 章正文齐备、成书已生成，进度只有 74」。
    这里把磁盘作为兜底事实源，让 /api/status、/api/library、侧栏、目标条、
    右栏与对话上下文的读数一次对齐。pdir 为空时退化为纯状态计数（兼容
    只拿到了 plan、没有项目路径的调用点）。
    """
    chs = (plan or {}).get("chapters") or []
    if not chs:
        return 0
    if not pdir:
        return sum(1 for c in chs if c.get("status") == "completed")
    return sum(1 for c in chs
               if c.get("status") == "completed" or chapter_file_exists(pdir, c))


def reconcile_completed_chapters(plan, pdir):
    """成书编译时回填：正文文件齐备的章一律算完成，并补齐被清空的字数。

    只改 status / wordCount / completedAt，绝不删文件、不动评分与门禁账本。
    返回修复的章数。这是「状态与磁盘分叉」的单点收口：以后新书完稿时不会再
    出现「文件 100 / 状态 74」。"""
    fixed = 0
    now = datetime.datetime.now().isoformat()
    for ch in (plan.get("chapters") or []):
        if not chapter_file_exists(pdir, ch):
            continue
        fp = os.path.join(pdir, os.path.basename(str(ch.get("filePath"))))
        try:
            with open(fp, encoding="utf-8", errors="replace") as f:
                raw = f.read()
            real_words = purity._cn_len(purity.chapter_body(raw))
        except OSError:
            continue
        if ch.get("status") != "completed":
            ch["status"] = "completed"
            ch.setdefault("completedAt", now)
            fixed += 1
        # 统一正文口径：计划字数只代表读者可见正文。旧数据即使 wordCount 非空，
        # 也可能把“本章概要/章节备注”算进去；每次对账都按磁盘正文重算。
        if ch.get("wordCount") != real_words:
            ch["wordCount"] = real_words
    # 总字数也按同一口径回填：旧实现只改章级 wordCount，计划头仍是规划期估值，
    # 于是“章加起来 45,414、计划写 45,505”，用户与导出看到两套总数。
    try:
        total = sum(int(c.get("wordCount") or 0) for c in (plan.get("chapters") or []))
        if total and plan.get("totalWords") != total:
            plan["totalWords"] = total
    except Exception:
        pass
    return fixed


class Project:
    def __init__(self, path, name):
        # v5.5：构造即落新家——传入路径已消失且 rename_map 有新家时直接绑定新目录，
        # 首次 plan()/log() 不必再等 _follow_rename 兜底（选完书名换 key 的瞬间，
        # 任何拿旧 key 新建 Project 的调用方都要立刻读到新家的真实规划与聊天上下文）。
        try:
            if path and not os.path.isdir(path):
                _bk = os.path.basename(path)
                _nk = resolve_key(_bk)
                if _nk and _nk != _bk:
                    _np = os.path.join(PROJECTS_DIR, _nk)
                    if os.path.isdir(_np):
                        path = _np
        except Exception:
            pass
        self.path = path
        self.name = name
        self.events = []
        self.running = False
        self.lock = path_lock(self.path)

    def _follow_rename(self):
        """v4.34.1：跟随目录改名（幻影双书根治的核心一环）。

        /api/create 的后台规划线程握着旧路径的独立 Project 实例跑 1-3 分钟；
        期间用户选完书名，_apply_title/pick_title 把目录 os.rename 走了——
        线程下一次写盘（plan/save_plan/log）会把旧目录原样复活，规划跑完后
        留下一本 awaiting_title 的 0 字幻影，用户看到「一个任务变成两本书」。
        这里在每个写盘入口前检测：旧路径已消失且旧 key 在 rename_map 里有
        新家 → 本实例整体重定向，后续读写全部落到新目录。"""
        try:
            p = self.path
            if p and os.path.isdir(p):
                return
            old_key = os.path.basename(p or "")
            if not old_key:
                return
            new_key = resolve_key(old_key)
            if new_key == old_key:
                return
            new_path = safe_join(PROJECTS_DIR, new_key, label="作品 key")
            if os.path.isdir(new_path):
                self.path = new_path
                self.name = new_key.split("-", 2)[-1] if "-" in new_key else new_key
                self.lock = path_lock(new_path)
        except Exception:
            pass   # 重定向失败按旧路径继续（与既有行为一致）

    def log(self, msg):
        with self.lock:
            self._follow_rename()
            line = f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {msg}"
            self.events.append(line)
            if len(self.events) > 200:
                self.events.pop(0)
            # v0.7 R4：持久化逐条过程日志；v4.12.16 改为追加后每 50 条才截断一次（避免每条日志全量读回）
            try:
                lf = os.path.join(self.path, "运行日志.txt")
                with open(lf, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                self._log_count = getattr(self, "_log_count", 0) + 1
                if self._log_count % 50 == 0:
                    lines = open(lf, encoding="utf-8").read().splitlines()
                    if len(lines) > 300:
                        open(lf, "w", encoding="utf-8").write("\n".join(lines[-300:]) + "\n")
            except Exception:
                pass

    def plan(self):
        """读 02-写作计划.json；文件缺失或内容损坏都返回 None（调用方需按 None 兜底）。

        v4.7.1 修复：原先是 `json.load(open(p))`，既无异常保护也不关句柄。任何一本书的
        计划文件被手工改坏 / 写入中断（JSONDecodeError），就会让 /api/library、
        /api/studio-overview 等聚合端点整片 500 —— 用户看到的是「所有作品凭空消失」，
        而且不知道原因。现在单本损坏只降级该本（state=missing），不再拖垮作品库。
        """
        p = os.path.join(self.path, "02-写作计划.json")
        if not os.path.exists(p):
            self._follow_rename()   # v4.34.1：改名后旧路径读不到 → 跟随到新家
            p = os.path.join(self.path, "02-写作计划.json")
            if not os.path.exists(p):
                return None
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def save_plan(self, plan):
        plan["updatedAt"] = datetime.datetime.now().isoformat()
        with self.lock:   # v0.6 B：并行写作串行化 02-写作计划.json 写盘（RLock，可被读改写临界区复用）
            self._follow_rename()
            # v4.33.7：新建作品盖章交付规格；已有作品只在首次写盘时盖章，不追溯。
            try:
                from . import delivery_spec as _ds
                _ds.stamp_plan(plan, "novel", plan_exists=os.path.exists(
                    os.path.join(self.path, "02-写作计划.json")), existing=self.plan())
            except Exception:
                pass
            atomic_write_json(os.path.join(self.path, "02-写作计划.json"), plan)

    def status(self):
        plan = self.plan()
        # v4.24.12：key 一律取项目目录名（= 作品 key）。
        # 不能用 self.name —— 分支创建（app.py 的 /api/branch）传进来的是 novelName，
        # 两者不是一回事，混用会让前端把 work 对到错误的作品上。
        bkey = os.path.basename(self.path)
        if not plan:
            return {"state": "missing", "done": 0, "total": 0, "words": 0,
                    "running": False, "paused": False, "pausedReason": "", "key": bkey}
        chs = plan.get("chapters") or []
        # v4.32.2：status 会被质量看护打回，磁盘正文才是完成度的事实源。
        done = done_chapters(plan, self.path)
        words = sum(c.get("wordCount") or 0 for c in chs)
        meta = plan.get("meta") or {}
        return {"state": plan.get("status", "unknown"), "done": done, "total": len(chs),
                "words": words,
                # v4.21.0：running 同时查共享注册表——resume_book 每次 new Project 实例，
                # 线程存活标志挂在新实例上，只读 self.running 会让 /api/status 永远 False，
                # 前端三态按钮因此恢复后永远显示「继续」。
                "running": bool(self.running or _book_running(bkey)),
                "paused": bool(meta.get("paused")),
                # v5.8.0：协作模式（人机共同创作·逐章确认）——pausedReason=await_collab:<n>
                # 表示「第 n 章已写完，等待作者把关」；前端章节卡据此渲染协作条，
                # /api/status → state.work 是它的唯一数据源。collab_review 是本书开关。
                "pausedReason": str(meta.get("pausedReason") or ""),
                "collab_review": bool(meta.get("collab_review")),
                "queued": len([q for q in meta.get("queued_msgs", []) if not q.get("consumed")]),
                "name": plan.get("novelName", self.name),
                # v4.24.12：带上 key —— 前端把本返回体并进 work 后靠 key 定位作品。
                # 以前 key 只来自作品库条目，而「刷新页面」时 /api/status 比
                # /api/library 先回（单本快、全量聚合慢），此刻条目还没到，
                # work 就缺 key → 创作状态按钮（继续/暂停）整颗不渲染，且此后不再恢复。
                "key": bkey,
                "quality": quality_score(self.path)}

def rebuild_book(proj) -> str:
    """按当前章节文件重建「成书-*.md」（编辑/回滚后调用；无成书文件则不动）。"""
    plan = proj.plan() or {}
    name = plan.get("novelName") or proj.name
    book_path = os.path.join(proj.path, f"成书-{name}.md")
    if not os.path.exists(book_path):
        return ""
    parts, total = [], 0
    for ch in plan.get("chapters") or []:
        fp = _chapter_file_path(proj, ch)
        if os.path.exists(fp):
            parts.append(_clean_chapter_text(open(fp, encoding="utf-8").read()))
            total += int(ch.get("wordCount") or 0)
    atomic_write_text(book_path,
                      f"# {name}\n\n> 共 {len(plan.get('chapters') or [])} 章 · 约 {total} 字\n\n"
                      + "\n\n---\n\n".join(parts))
    return book_path


# ---------- 阶段2 落盘 ----------

def _parse_outline_titles(outline_md, total):
    """从大纲表格解析每章标题，失败则兜底。

    v3.1.0：LLM 的大纲表格首列常写「01」「1」甚至全角数字，旧正则只认「第N章」
    导致 21/28 本书 100% 落入默认标题。现在兼容三种写法。"""
    def _cn_int(s):
        s = s.strip()
        if s.isdigit():
            return int(s)
        try:
            return int(s.translate(str.maketrans("０１２３４５６７８９", "0123456789")))
        except ValueError:
            return None

    titles = []
    # 形式一：| 第N章 | 标题 |
    for m in re.finditer(r"^\|\s*第(\d+)章\s*\|\s*([^|]+)\|", outline_md, re.M):
        n, t = int(m.group(1)), re.sub(r"[*`]", "", m.group(2)).strip()
        titles.append((n, t or f"第{n}章"))
    # 形式二：| 01 | 标题 |（首列纯数字/全角数字的表格行）
    for m in re.finditer(r"^\|\s*([0-9０-９]{1,4})\s*\|\s*([^|\n]+)\|", outline_md, re.M):
        n = _cn_int(m.group(1))
        if not n or n > max(total * 2, 200):
            continue
        t = re.sub(r"[*`]", "", m.group(2)).strip()
        if t and not any(x[0] == n for x in titles):
            titles.append((n, t))
    # 形式三：### 第N章 标题
    for m in re.finditer(r"^#{1,4}\s*第(\d+)章\s*[:：、\.]?\s*(\S[^\n]{0,40})", outline_md, re.M):
        n, t = int(m.group(1)), re.sub(r"[*`]", "", m.group(2)).strip()
        if t and not any(x[0] == n for x in titles):
            titles.append((n, t))
    titles.sort(key=lambda x: x[0])
    if len(titles) < total:
        for n in range(1, total + 1):
            if not any(t[0] == n for t in titles):
                titles.append((n, f"第{n}章"))
    out = [t for n, t in sorted(titles)[:total]]
    return out or [f"第{n}章" for n in range(1, total + 1)]

def _strip_md_style(text: str) -> str:
    """v4.4.0：正文排版净化——去加粗/斜体/行首 #/列表符/反引号/分隔线，
    只留正常中文标点（防模型不守排版纪律）。章节题行与结构小节标记由调用方处理。
    v4.22.1：实现迁到 bot/purity.py（正文纯净域单一出口），此处保留别名不破坏调用方。"""
    return purity.strip_md_style(text)


_ACK_PREFIX_RE = purity._ACK_PREFIX_RE
_THINK_RE = purity._THINK_RE
_THINK_OPEN_RE = purity._THINK_OPEN_RE
_FENCE_RE = purity._FENCE_RE
_CH_TITLE_LINE_RE = purity._CH_TITLE_LINE_RE


def _strip_chatter(body: str) -> str:
    """v4.8.0：剥 LLM 输出杂音——思考标签、客套开场白、代码围栏、正文中间的重复章题行。
    写盘前、chapter_meta、章摘要、_clean_chapter_text 四处统一调用。
    v4.22.1：实现迁到 bot/purity.strip_model_noise（单一出口）。"""
    return purity.strip_model_noise(body)


def _trigrams(text: str) -> set:
    s = re.sub(r"\s", "", text)
    return {s[i:i + 3] for i in range(0, max(0, len(s) - 2))} if len(s) >= 3 else {s}


def _jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


_LATIN_CODE_WORDS = {
    "DEF", "CLASS", "IMPORT", "FROM", "FUNCTION", "CONST", "LET", "VAR", "RETURN",
    "CONSOLE", "PRINT", "TODO", "FIXME", "TRACEBACK", "NULL", "NONE", "TRUE", "FALSE",
    "SELECT", "INSERT", "UPDATE", "DELETE", "DROP", "TABLE", "HTTP", "HTTPS", "LOCALHOST",
}


def latin_allowlist(proj) -> set[str]:
    """作品级 N01 白名单：计划 meta 显式配置 + 00-事实源/人物档案中出现的专名。

    为什么需要：N01 原本是抓“代码残留”，但中文小说里合法的网络 ID（Linjx2014）、
    公司英文名（SHEN MEDICAL）、剧情内缩写（IPO/FINAL HOURS）会被误杀，导致整本
    书永远过不了投稿闸门。这里把“作品自己声明过的拉丁词”视作设定，而不是污染。
    """
    allow: set[str] = set()
    try:
        plan = proj.plan() or {}
        meta = plan.get("meta") or {}
        for key in ("latin_allow", "latinAllow"):
            vals = meta.get(key) or []
            if isinstance(vals, str):
                vals = re.split(r"[,，、\s]+", vals)
            if isinstance(vals, list):
                allow |= {str(x).strip().upper() for x in vals if str(x).strip()}
        cfg = plan.get("config") or {}
        vals = cfg.get("latin_allow") or []
        if isinstance(vals, list):
            allow |= {str(x).strip().upper() for x in vals if str(x).strip()}
    except Exception:
        pass
    def _collect(txt: str):
        for tok in re.findall(r"[A-Za-z][A-Za-z0-9_\-]{2,}", txt or ""):
            if tok.upper() in _LATIN_CODE_WORDS:
                continue
            allow.add(tok.upper())
            # N01 的 token 只抓连续字母（Linjx2014 会被拆成 Linjx + 数字）；
            # 专名带数字后缀时，同时放行字母前缀，否则永远误报。
            _m = re.match(r"[A-Za-z]{3,}", tok)
            if _m:
                allow.add(_m.group(0).upper())

    # 从事实源/人物档案动态收集：JSON 只扫 value，不扫 schema 键（避免把 ALIASES 这类键名放行）
    for fn in ("00-作品事实源.json", "00-人物档案.md", "01-故事契约.json"):
        fp = os.path.join(getattr(proj, "path", ""), fn)
        try:
            if not os.path.exists(fp):
                continue
            if fn.endswith(".json"):
                data = json.load(open(fp, encoding="utf-8", errors="replace"))
                def _walk(v):
                    if isinstance(v, dict):
                        for x in v.values():
                            _walk(x)
                    elif isinstance(v, list):
                        for x in v:
                            _walk(x)
                    elif isinstance(v, str):
                        _collect(v)
                _walk(data)
            else:
                _collect(open(fp, encoding="utf-8", errors="replace").read())
        except Exception:
            continue
    return allow


def _clean_chapter_text(text, fallback_title=""):
    """成书/复制/导出的唯一取文口径：章题 + 章首引子 + 正文。

    v3.1.0：补「仅有概要、无引子」分支——旧实现此时会把概要原样带进成书。
    v4.4.0：输出前统一过 _strip_md_style 排版净化。
    v4.22.1：改用白名单（bot/purity）——只认 章首引子/正文 两段，其余小节一律丢弃，
    重写说明/评分表/审稿意见等不再随「未知小节」漏进成书与剪贴板。
    v4.22.2：支持 fallback_title——历史稿件有一批没有 `# 第N章` 题头，用计划章名补上。
    """
    return purity.chapter_text(text, fallback_title=fallback_title)


# v4.39.0：模型说明文字识别、完整句判定、版本还原统一收口到 bot/book_health.py。
# writer 保留同名函数作为稳定入口，业务代码和测试不用改调用点。
def looks_like_model_note(text):
    return book_health.looks_like_model_note(text)


def rewrite_reject_reason(orig, cand):
    """候选稿能不能覆盖原章：'' 表示可以；否则返回拒绝原因。"""
    return book_health.reject_reason(orig, cand)


def _ends_clean(text):
    return book_health.ends_clean(text)


def restore_best_version(proj, ch_no, min_words=3000):
    return book_health.restore_best(proj, ch_no, min_words)


def restore_longer_version(proj, ch_no, cur_words, target_words):
    """短章优先找回版本库里更完整的稿子（不改情节、不烧 token）。"""
    return book_health.restore_longer(proj, ch_no, cur_words, target_words)


def repair_corrupted_chapters(proj, min_words=3000):
    """把坏稿/截断稿从版本库还原（v4.39.0 起由 book_health.repair 统一执行）。"""
    rep = book_health.repair(proj, min_words)
    return {"repaired": rep["repaired"],
            "skipped": [{"ch": n} for n in rep.get("needs_finish") or []]}


def _cfg_defaults():
    try:
        return json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8")).get("defaults", {}) or {}
    except Exception:
        return {}

def _write_cfg_text(pdir, fname, body):
    with open(os.path.join(pdir, fname), "w", encoding="utf-8") as f:
        f.write(body)

def _plan_references(proj=None, cfg=None, limit=8):
    """给总规划/卷弧规划用的参考资料摘要；只读 meta，不触发 LLM。"""
    cfg = cfg if isinstance(cfg, dict) else {}
    try:
        from . import references as _refs
        ids = [str(x) for x in (cfg.get("reference_ids") or []) if str(x).strip()]
        key = os.path.basename(proj.path) if proj is not None else ""
        if key:
            for rid in _refs.project_ref_ids(key):
                if rid not in ids:
                    ids.append(rid)
        out = []
        for rid in ids[:limit]:
            meta = _refs.get_ref(rid) or {}
            if not meta or meta.get("usage_mode") == "disabled":
                continue
            a = meta.get("analysis") if isinstance(meta.get("analysis"), dict) else {}
            bits = [str(a.get("summary") or meta.get("summary") or "").strip()]
            if a.get("structure"):
                bits.append("结构：" + str(a["structure"]))
            if a.get("style_traits"):
                bits.append("风格：" + "；".join(str(x) for x in a["style_traits"][:6]))
            if a.get("key_facts"):
                bits.append("事实：" + "；".join(str(x) for x in a["key_facts"][:8]))
            if a.get("caution"):
                bits.append("注意：" + "；".join(str(x) for x in a["caution"][:4]))
            out.append({"id": rid, "title": meta.get("title") or rid,
                        "excerpt": " ".join(b for b in bits if b)[:900]})
        return out
    except Exception:
        return []

def create_project(cfg, titles, pdir=None, name=None):
    """生成项目目录 + 00人物/01大纲/03文风 + 02-写作计划.json（按选定标题命名）
    一幕·神笔：另生成 09故事圣经/10线索账本/11章节摘要/12时间线（可配 v3_pipeline 关）。

    pdir 由调用方传入时（例如 /api/create 的骨架目录），规划结果写回同一个目录，
    避免“接口返回 key A、后台却创建目录 B”的双项目问题。
    """
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    cfg = dict(cfg or {})
    # v5.0：新项目默认启用长篇质量内核；老项目没有这个开关，行为不变。
    cfg.setdefault("v5_kernel", True)
    # v4.36.0：形态（连载 / 出版）决定结构参数。用户在开书向导里没选就按连载走——
    # 平台历史项目全是连载形态，不能让升级改变老用户的行为。
    try:
        from . import taste as _taste
        if not str(cfg.get("form") or "").strip():
            cfg["form"] = _taste.DEFAULT_FORM
        if not cfg.get("chapters"):
            cfg["chapters"] = _taste.chapter_count_of(cfg)
        if not cfg.get("min_words_per_chapter"):
            cfg["min_words_per_chapter"] = _taste.chapter_words_of(cfg)
    except Exception:
        pass
    name = re.sub(r'[\\/:*?"<>|\s]+', "", name or titles[0]["title"]) or "未命名"
    if not pdir:
        pdir = os.path.join(PROJECTS_DIR, f"{ts}-{name}")
    os.makedirs(pdir, exist_ok=True)
    proj = Project(pdir, name)

    def _sync_home():
        """v5.5：规划途中被改名（选书名 os.rename / 极速自动定名）→ 跟随到新家落盘。

        Project._follow_rename 只重定向 proj 自身；本函数里大量直写 pdir 的文件
        （00/01/03/09/10/12/13/15…）也必须换到新路径，否则旧目录被在途写盘原样
        复活，同一本书出现两份目录——聊天与规划劈成两半（实测开书断层根因之一）。
        每次调用返回当前事件 key，调用方顺手把 _ek 一并刷新。"""
        nonlocal pdir, _ek
        if proj.path != pdir and os.path.isdir(proj.path):
            pdir = proj.path
            _ek = os.path.basename(pdir)
        return _ek

    _ek = os.path.basename(pdir)                     # v4.21.0：创作事件埋点用书 key
    llm.book(os.path.basename(pdir), "planning")     # v0.3.x：规划阶段 token 归集到该书
    _t0 = time.perf_counter()
    _evt(_ek, "planner", phase="start", title="生成人物档案",
         thinking="从配置提炼主角/反派/配角：性格核心、致命缺陷、说话风格、背景故事，细到可直接指导写作")
    proj.log("📐 阶段2：生成人物档案…")
    characters = workflow.gen_characters(cfg)
    _sync_home()
    open(os.path.join(pdir, "00-人物档案.md"), "w", encoding="utf-8").write(
        f"# {name} 人物档案\n\n" + characters)
    _evt(_ek, "planner", phase="done", title="生成人物档案",
         output=f"人物档案 {len(characters or '')} 字", ms=int((time.perf_counter() - _t0) * 1000))

    _t0 = time.perf_counter()
    _evt(_ek, "planner", phase="start", title="生成全书大纲",
         thinking="先定三幕结构与主线索引，再铺全章节奏曲线，保证每 10 章一个钩子")
    proj.log("📐 阶段2：生成大纲…")
    try:
        total = int(str(cfg.get("chapters") or 10))
    except (ValueError, TypeError):
        total = 10
    cfg2 = dict(cfg)
    cfg2["chapters"] = total
    # 百万字规模下不让一次 LLM 输出上千章细纲：先生成前 40 章的“开卷细纲”，
    # 其余结构交给 longform 的卷/弧/章卡分层规划按窗口滚动补齐。
    cfg_outline = dict(cfg2)
    if total > 60:
        cfg_outline["chapters"] = 40
    outline = None
    try:
        _params = inspect.signature(workflow.gen_outline).parameters
    except (TypeError, ValueError):
        _params = {}
    if "characters" in _params:
        outline = workflow.gen_outline(cfg_outline, characters=characters)
    else:   # 兼容旧签名/测试桩
        outline = workflow.gen_outline(cfg_outline)
    _sync_home()
    open(os.path.join(pdir, "01-大纲.md"), "w", encoding="utf-8").write(
        f"# {name} 大纲\n\n" + outline)
    _evt(_ek, "planner", phase="done", title="生成全书大纲",
         output=f"规划 {total} 章 · 大纲 {len(outline or '')} 字",
         ms=int((time.perf_counter() - _t0) * 1000))

    _t0 = time.perf_counter()
    _evt(_ek, "planner", phase="start", title="生成文风基准",
         thinking="定文风指纹与基准段落，列 AI 腔负面清单，供全书按同一语感书写")
    proj.log("📐 阶段2：生成文风基准…")
    style = workflow.gen_style(cfg)
    _sync_home()
    open(os.path.join(pdir, "03-文风基准.md"), "w", encoding="utf-8").write(style)
    _evt(_ek, "planner", phase="done", title="生成文风基准",
         output=f"文风基准 {len(style or '')} 字", ms=int((time.perf_counter() - _t0) * 1000))

    # v0.3 P2：题材×风格技能（金手指/基调/视角/节奏/语言/卷）→ style.json，供 craft 注入
    _sk = {"genre": cfg.get("genre", ""), "tone": cfg.get("tone", ""),
           "perspective": cfg.get("perspective", ""), "style": cfg.get("style") or {},
           "platform": cfg.get("platform", ""), "platform_note": cfg.get("platform_note", ""),
           "sells": cfg.get("sells") or []}
    _sync_home()
    atomic_write_json(os.path.join(pdir, "style.json"), _sk)

    # ---------- 连续性结构（加法，单个失败不阻断规划） ----------
    if _cfg_defaults().get("v3_pipeline", True):
        proj.log("📐 阶段2：生成 连续性结构（故事圣经/线索账本/时间线）…")
        _t0 = time.perf_counter()
        _evt(_ek, "planner", phase="start", title="生成故事圣经",
             thinking="建立全书唯一事实来源：故事引擎/世界规则/主线结局/设定词典")
        try:
            _sb = workflow.gen_story_bible(cfg)
            _sync_home()
            _write_cfg_text(pdir, "09-故事圣经.md", "# 故事圣经\n\n" + _sb)
            try:
                from bot import canon as _canon
                _canon.seed_state(proj)
            except Exception:
                pass
            _evt(_ek, "planner", phase="done", title="生成故事圣经",
                 output=f"故事圣经 {len(_sb or '')} 字", ms=int((time.perf_counter() - _t0) * 1000))
        except Exception as e:
            proj.log(f"⚠️ 故事圣经生成失败（跳过）：{e}")
        _t0 = time.perf_counter()
        _evt(_ek, "planner", phase="start", title="生成线索账本",
             thinking="从大纲提取服务主线的悬念/伏笔，登记为带真实答案与兑现计划的线索表")
        try:
            _cltxt = workflow.gen_clue_ledger(cfg, outline)
            _sync_home()
            _write_cfg_text(pdir, "10-线索账本.md", "# 线索账本\n\n" + _cltxt)
            _evt(_ek, "planner", phase="done", title="生成线索账本",
                 output=f"线索账本 {len(_cltxt or '')} 字", ms=int((time.perf_counter() - _t0) * 1000))
        except Exception as e:
            proj.log(f"⚠️ 线索账本生成失败（跳过）：{e}")
        _t0 = time.perf_counter()
        _evt(_ek, "planner", phase="start", title="生成时间线与连续性",
             thinking="建全书事件时间线与连续性核对清单，每章写前核对前后一致")
        try:
            _tltxt = workflow.gen_timeline(cfg, outline)
            _sync_home()
            _write_cfg_text(pdir, "12-时间线与连续性.md", "# 时间线与连续性\n\n" + _tltxt)
            _evt(_ek, "planner", phase="done", title="生成时间线与连续性",
                 output=f"时间线 {len(_tltxt or '')} 字", ms=int((time.perf_counter() - _t0) * 1000))
        except Exception as e:
            proj.log(f"⚠️ 时间线生成失败（跳过）：{e}")
        # v4.15.1：一致性纲领（所有写作 Agent 必须遵守的硬规则）
        covenant = ("# 一致性纲领（所有写作 Agent 必须遵守）\n\n"
                    "## 一、人物一致性\n"
                    "1. 每个角色的姓名、身份、性格、动机、关系必须在全书保持一致；不得随意更改。\n"
                    "2. 角色的成长弧线必须连贯：不能前一章胆小、后一章突然勇敢且无铺垫。\n"
                    "3. 角色死亡后不得复活（除非明确设定为复活机制）。\n"
                    "4. 新角色必须在首次出场前于大纲或章节摘要中有铺垫。\n\n"
                    "## 二、事件一致性\n"
                    "1. 已发生的重大事件不可被忽略或改写（除非明确设定为幻觉/梦境/时间线重构）。\n"
                    "2. 伏笔必须呼应：埋下的线索必须在后续章节中回收，或明确标注为开放式结局。\n"
                    "3. 时间线必须连贯：不能出现「第10章是冬天、第15章还是冬天但中间无过渡」。\n"
                    "4. 因果关系必须成立：每个关键转折必须有动机与代价。\n\n"
                    "## 三、世界观一致性\n"
                    "1. 已确立的世界观规则不可违反（如「这个世界没有魔法」就不能突然冒出法术）。\n"
                    "2. 科技/魔法/社会制度等设定必须前后一致，新设定需要铺垫。\n\n"
                    "## 四、风格一致性\n"
                    "1. 叙述视角必须在全书保持一致（第一人称不能突然跳到第三人称）。\n"
                    "2. 文风基调必须稳定：不能前一章冷硬、后一章抒情。\n"
                    "3. 术语/称谓必须统一：同一角色不能有时叫「老张」有时叫「张先生」。\n\n"
                    "## 五、跨 Agent 续写要求\n"
                    "1. 任何写作 Agent 在开写前必须先读：02b-总架构.json + 13-一致性纲领.md + 12-时间线与连续性.md + 最近3章正文。\n"
                    "2. 写完一章后必须更新 11-章节摘要.jsonl 和 12-时间线与连续性.md。\n"
                    "3. 如果发现与已写内容冲突，必须停下来对齐，而不是硬写下去。")
        _sync_home()
        _write_cfg_text(pdir, "13-一致性纲领.md", covenant)
        _write_cfg_text(pdir, "11-章节摘要.md",
                        "# 章节摘要\n\n> 每章写后更新：发生了什么 / 选择与代价 / 线索状态 / 时间线 / 未解决连贯性问题。\n")
    # P5：构建故事图谱（15-故事图谱.json），可配 p5_pipeline 关
    if _cfg_defaults().get("p5_pipeline", True):
        try:
            from . import graph as _graph
            _sync_home()
            _graph.build_graph(pdir, total_chapters=total)
            proj.log("🕸️ 已构建故事图谱（15）")
        except Exception as e:
            proj.log(f"⚠️ 故事图谱构建失败（跳过）：{e}")

    # 章节名以大纲表格为准
    chapter_titles = _parse_outline_titles(outline, total)
    plan = {
        "version": 1, "novelName": name, "projectPath": pdir,
        "totalChapters": total, "minWordsPerChapter": int(cfg.get("min_words_per_chapter") or 3000),
        "totalWords": 0,
        "createdAt": datetime.datetime.now().isoformat(),
        "status": "planning", "writingMode": "serial", "config": cfg,
        "titles": titles,
        "chapters": [{"chapterNumber": i + 1, "title": t,
                      "filePath": "第%02d章-" % (i + 1) + re.sub(r'[\\/:*?\"<>]', '', t) + ".md",
                      "status": "pending", "wordCount": None,
                      "wordCountPass": None, "retryCount": 0}
                     for i, t in enumerate(chapter_titles)]}
    proj.save_plan(plan)
    proj.log(f"📐 阶段2 完成：《{name}》{total}章规划就绪")
    # v2 长篇分层规划：卷 → 弧 → 章卡（支持百万字规模与后续滚动重规划）
    _lf = (cfg.get("longform") if isinstance(cfg.get("longform"), dict)
           else (_cfg_defaults().get("longform") or {}))
    if _lf.get("enabled", True):
        _t0 = time.perf_counter()
        _evt(_ek, "planner", phase="start", title="生成分层规划（卷/弧/章卡）",
             thinking="按百万字规模分层：先定卷与弧，再铺章卡，滚动窗口补齐后续细纲")
        try:
            from . import longform as _longform
            proj.log("📚 阶段2：生成分层规划（卷 / 弧 / 章卡）…")
            _longform.ensure_plan(proj, cfg)
            _longform.plan_book(proj, cfg, references=_plan_references(proj, cfg))
            d = _longform.plan_digest(proj)
            proj.log(f"📚 分层规划就绪：{d.get('chapters_planned')} 章 / "
                     f"{d.get('volumes')} 卷；目标 {d.get('scale', {}).get('target_words', 0)} 字")
            _evt(_ek, "planner", phase="done", title="生成分层规划（卷/弧/章卡）",
                 output=f"{d.get('chapters_planned')} 章 / {d.get('volumes')} 卷",
                 ms=int((time.perf_counter() - _t0) * 1000))
        except Exception as e:
            proj.log(f"⚠️ 分层规划失败（可稍后重建，不影响开写）：{e}")
    # v5.0：生成唯一事实源 + 故事契约（只写新项目；已有文件绝不覆盖）
    try:
        from . import story_kernel as _v5
        _v5.ensure_project(proj, cfg, name=name, characters_text=characters, outline_text=outline)
        proj.log("🧬 v5 质量内核：事实源 + 故事契约已就绪")
    except Exception as e:
        proj.log(f"⚠️ v5 质量内核建档失败（可稍后补建）：{e}")
    return proj

# ---------- 阶段3/4 ----------

def append_chapters(proj: Project, extra):
    """续写：给已（或未完成）作品追加 extra 章，标为 continuation，状态回 in_progress。"""
    plan = proj.plan()
    if not plan:
        return
    total = plan.get("totalChapters") or len(plan.get("chapters", []))
    base = max(total, len(plan.get("chapters", [])))
    for k in range(1, int(extra) + 1):
        no = base + k
        plan["chapters"].append({
            "chapterNumber": no, "title": "续写",
            "filePath": f"第{no:02d}章-续写.md",
            "status": "pending", "wordCount": None, "wordCountPass": None,
            "retryCount": 0, "continuation": True})
    plan["totalChapters"] = base + int(extra)
    plan["status"] = "in_progress"
    proj.save_plan(plan)
    proj.log(f"➕ 续写：追加 {int(extra)} 章（第{base+1}–{base+int(extra)}章）")

def budget_blocked(proj) -> str:
    """返回预算耗尽提示（空串=未超）。单本预算来自全局 config.defaults.token_budget。"""
    cap = llm.budget_tokens()
    if not cap:
        return ""
    used = llm.book_tokens(os.path.basename(proj.path))
    if used < cap:
        return ""
    return f"已达 token 预算上限（已用 {used}/{cap}），写作暂停；调高预算或关闭上限后可继续"


def _pause_for_budget(proj, msg: str) -> None:
    # v4.34.1：预算耗尽是系统停，不是用户暂停——不置 meta.paused（总编辑不再
    # 误报「你点的暂停」），用 meta.budget_stopped 携带原因，界面显示「待继续」。
    plan = proj.plan() or {}
    meta = plan.setdefault("meta", {})
    meta.pop("paused", None)
    meta["budget_stopped"] = msg
    plan["status"] = "in_progress"
    proj.save_plan(plan)
    proj.log("💰 " + msg)


def _ensure_writable_plan(proj) -> dict | None:
    """写作前守卫：计划缺失或 0 章（规划线程被服务重启/异常杀掉）时先重建规划再写。
    没有它，「继续」会把 0 章的空书直接审校、成书、标记完结（v2.7 E2E 实测踩坑）。"""
    plan = proj.plan()
    if plan and (plan.get("chapters") or []):
        return plan
    # v5.0 修复：/api/create 先写 0 章骨架再后台规划；此时用户点「开始/继续」
    # 不能另起一套 create_project。两套规划并发会互相覆盖人物档案、事实源和章卡
    # （本次走查实证：20:46–20:49 同一本书被重建了三次）。
    meta = (plan or {}).get("meta") or {}
    # 只用「真的有规划线程在跑」作判据；单看 status=planning 会把服务重启后残留的
    # 空计划永久当成在途（走查实测：空计划恢复测试因此 180 秒后返回 None）。
    try:
        from . import livejob as _lj
        _row = _lj.get(proj.path) or {}
        _planning_active = (bool(_row) and not _row.get("finished")
                            and str(_row.get("kind") or "") == "planning")
    except Exception:
        _planning_active = False
    if _planning_active or meta.get("planning_running"):
        proj.log("⏳ 规划仍在进行，等待现有规划完成（不另起一套）…")
        for _ in range(90):
            time.sleep(2)
            plan = proj.plan() or {}
            if plan.get("chapters"):
                return plan
        proj.log("⚠️ 等待规划超时；不并发重建，交由用户「继续」或重试")
        return None
    proj.log("📐 写作计划缺失或没有章卡（规划中断）：先重建规划…")
    try:
        cfg = dict((plan or {}).get("config") or {})
        name = (plan or {}).get("novelName") or proj.name
        titles = (plan or {}).get("titles") or [
            {"title": name, "technique": "恢复", "why": "规划中断后重建"}]
        create_project(cfg, titles, pdir=proj.path, name=name)
        plan = proj.plan()
    except Exception as e:
        proj.log(f"💥 重建规划失败：{e}")
        plan = proj.plan()
    if not plan or not (plan.get("chapters") or []):
        try:
            p = proj.plan() or {}
            p["status"] = "planning"
            proj.save_plan(p)
        except Exception:
            pass
        proj.log("⛔ 仍无可写章节，停止（请检查模型规划调用是否正常后再「继续」）")
        return None
    return plan


def start_writing(proj: Project, batch_size=None) -> bool:
    """启动写作线程。返回 True=已启动；False=被防重入拦截（已有线程在写）。
    v4.20.1：此前被拦时静默返回 None，调用方无法区分「已启动」和「已在写」。
    v5.5.1：进入前先做注册表自检——上次批量线程已死但登记残留时先清再启，
    否则防重入会把这本书永远拦在「已在创作中」。"""
    _bk = os.path.basename(proj.path)
    try:
        registry_selfcheck(_bk, proj)
    except Exception:
        pass
    # v5.1：旧实现先查后设，两个入口同时点「创建/继续」会同时通过，起两条写线程。
    # 现在把 check+set 放进同一把进程锁；线程内仍保留原有实例/注册表双保险。
    with _START_LOCK:
        if proj.running or _book_running(_bk):
            # 线程对象确实活着才拦；登记残留（线程已死）上面自检已清过一轮
            _t = _RUNNING_THREADS.get(_bk)
            if not (_book_running(_bk) and isinstance(_t, threading.Thread) and _t.is_alive()):
                _set_book_running(_bk, False)
                proj.running = False
            if proj.running or _book_running(_bk):
                return False
        _set_book_running(_bk, True)
        proj.running = True
    th = threading.Thread(target=_write_loop_safe, args=(proj, batch_size), daemon=True)
    with _RUNNING_LOCK:
        _RUNNING_THREADS[_bk] = th
    th.start()
    return True

# ---------- v0.4：暂停 / 恢复 / 即时指令队列（读者像 Agent 聊天一样随时控）----------

# ---------- v4.15.13：改书名后的 key 别名映射（旧 key → 新 key） ----------
RENAME_MAP_FILE = os.path.join(ROOT, "data", "rename_map.json")
# v5.5：mtime 缓存——_project_dir 变成高频路径（写作循环/每次读盘都过这里），
# 每次调用都读 JSON 会拖慢写作；文件一变（record_rename/手工改）缓存即失效。
_RENAME_MAP_CACHE = {"mtime": None, "map": {}}
_RENAME_MAP_LOCK = threading.RLock()

def _load_rename_map() -> dict:
    with _RENAME_MAP_LOCK:
        try:
            mt = os.path.getmtime(RENAME_MAP_FILE)
        except FileNotFoundError:
            mt = None
        c = _RENAME_MAP_CACHE
        if c.get("mtime") == mt and isinstance(c.get("map"), dict):
            return c["map"]
        if mt is None:               # 文件不存在 = 合法的空表
            c["mtime"], c["map"], c["bad"] = None, {}, ""
            return c["map"]
        try:
            with open(RENAME_MAP_FILE, encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                raise ValueError("顶层不是对象")
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as e:
            # 仅内容损坏走留证重建；权限/瞬时 I/O 失败必须向上传递，不能当空表覆盖。
            c["mtime"], c["bad"] = mt, str(e)
            c.setdefault("map", {})
            return c["map"]
        c["mtime"], c["map"], c["bad"] = mt, d, ""
        return d


def _resolve_map_key(mapping: dict, key: str) -> str:
    seen = set()
    current = key
    while current in mapping and current not in seen:
        seen.add(current)
        nxt = mapping.get(current)
        if not isinstance(nxt, str) or not nxt or nxt == current:
            break
        current = nxt
    return current


def record_rename(old_key: str, new_key: str):
    """目录改名后记录别名；旧 key 的所有请求自动跳到新 key（避免「项目不存在」与幽灵重建）。"""
    if not old_key or not new_key or old_key == new_key:
        return
    with _RENAME_MAP_LOCK:
        m = dict(_load_rename_map())
        if _RENAME_MAP_CACHE.get("bad"):
            bak = f"{RENAME_MAP_FILE}.corrupt-{int(time.time())}"
            os.replace(RENAME_MAP_FILE, bak)
            print(f"[writer] 改名映射表损坏，已另存 {os.path.basename(bak)}，别名表重建", file=sys.stderr, flush=True)
            m = {}
        final_new = _resolve_map_key(m, new_key)
        for alias, target in list(m.items()):
            if target == old_key or alias == old_key:
                m[alias] = final_new
        m[old_key] = final_new
        if new_key != final_new:
            m[new_key] = final_new
        atomic_write_json(RENAME_MAP_FILE, m)
        _RENAME_MAP_CACHE.update(mtime=os.path.getmtime(RENAME_MAP_FILE), map=m, bad="")
    rename_pipeline(old_key, new_key)
    try:
        from . import livejob as _lj
        _lj.rename(old_key, new_key)
    except Exception:
        pass

def resolve_key(key: str) -> str:
    """解析完整别名链并防止环；解析不到返回原 key。"""
    return _resolve_map_key(_load_rename_map(), key)


def _row_sig(d) -> str:
    """聊天/事件行的去重签名（完全一致才算重复，宁多留不误删）。"""
    try:
        return json.dumps(d, ensure_ascii=False, sort_keys=True)[:400]
    except Exception:
        return repr(d)[:400]


def _merge_ghost_history(old_dir: str, new_dir: str) -> list:
    """v5.5：把幻影目录里的对话/事件历史并进真书目录，再清扫。

    改名（选书名）发生在途规划/对话期间时，/api/chat/stream 与创作事件在改名
    瞬间之后仍按旧 key 落盘，旧目录被部分复活——聊天记录从此劈成两半（实测：
    新家有前 4 条、旧目录有改名后的「继续」问答）。别名读保证今后一切读写落新家；
    这里负责把历史损伤里散落在旧目录的那部分按 (整行 JSON) 去重后追加回新家，
    避免 sweep_rename_zombies rmtree 时把用户的聊天记录一起删掉。
    只动 chat_log.jsonl 与 创作事件.jsonl 两个上下文文件，绝不碰正文与规划文件。
    返回发生合并的文件名列表。"""
    merged = []
    if not old_dir or not new_dir or os.path.realpath(old_dir) == os.path.realpath(new_dir):
        return merged
    with path_lock(new_dir):
        for fn in ("chat_log.jsonl", "创作事件.jsonl"):
            src = os.path.join(old_dir, fn)
            if not os.path.exists(src):
                continue
            # 任一读取/解析失败都必须向上抛：调用方只有确认历史完整合并后才能删旧目录。
            with open(src, encoding="utf-8") as f:
                src_rows = [json.loads(x) for x in f.read().splitlines() if x.strip()]
            if not src_rows:
                continue
            dst = os.path.join(new_dir, fn)
            dst_rows = []
            if os.path.exists(dst):
                with open(dst, encoding="utf-8") as f:
                    dst_rows = [json.loads(x) for x in f.read().splitlines() if x.strip()]
            seen = {_row_sig(x) for x in dst_rows}
            add = [x for x in src_rows if _row_sig(x) not in seen]
            if add:
                # 整表原子替换，避免追加中途失败留下半行，导致下次合并永久卡住。
                rows = [json.dumps(x, ensure_ascii=False) for x in (*dst_rows, *add)]
                atomic_write_text(dst, "\n".join(rows) + "\n")
            merged.append(fn)
    return merged


def sweep_rename_zombies() -> list:
    """v4.34.1：清扫「改名后复活」的幻影目录（历史损伤一次性修复）。

    rename_map 的语义是 os.rename——改名成功后旧目录不应存在。别名源目录仍然
    存在 = 旧版本「在途线程写盘复活旧目录」的残留：同一本书被规划了两遍，
    用户看到「一个任务变成两本书」（一本真书 + 一本 0 字的任务描述书）。

    处置（保守）：
    · 目标目录存在 + 残留目录账面非 completed + 磁盘 0 个完成章 → 物理删除；
    · 残留有正文（罕见）→ 改名 .zombie- 前缀隔离，交人工处理，绝不静默删正文。
    返回被清理/隔离的目录名列表。"""
    import shutil as _shutil
    removed = []
    m = _load_rename_map()
    if not m:
        return removed
    for old_key, new_key in list(m.items()):
        try:
            if old_key == new_key:
                continue
            old_dir = os.path.join(PROJECTS_DIR, old_key)
            new_dir = os.path.join(PROJECTS_DIR, new_key)
            if not os.path.isdir(old_dir) or not os.path.isdir(new_dir):
                continue   # 旧目录不存在（正常）或目标不存在（不是别名残留）
            try:
                plan = json.load(open(os.path.join(old_dir, "02-写作计划.json"),
                                      encoding="utf-8"))
            except Exception:
                plan = {}
            plan = plan if isinstance(plan, dict) else {}
            if str(plan.get("status") or "") == "completed":
                continue   # 账面已完结的书绝不自动动
            done = 0
            for c in (plan.get("chapters") or []):
                fp = str(c.get("filePath") or "")
                if fp and os.path.exists(os.path.join(old_dir, fp)):
                    done += 1
            if done == 0:
                # v5.5：清扫前先把幻影目录里残留的聊天/事件历史并进真书目录——
                # 别名读保证今后读写落新家，但改名瞬间后写进旧路径的那段历史
                # 只在这里有机会回家，直接 rmtree 会把它一起删掉。
                try:
                    _merge_ghost_history(old_dir, new_dir)
                except Exception as e:
                    print(f"[writer] 保留幻影目录 {old_key}：历史合并失败（{e}）", file=sys.stderr, flush=True)
                    continue
                try:
                    _shutil.rmtree(old_dir)
                except Exception as e:
                    print(f"[writer] 幻影目录 {old_key} 删除失败：{e}", file=sys.stderr, flush=True)
                    continue
                removed.append(old_key)
            else:
                quarantine = os.path.join(PROJECTS_DIR, f".zombie-{old_key}")
                try:
                    os.rename(old_dir, quarantine)
                    removed.append(os.path.basename(quarantine))
                except Exception:
                    pass
        except Exception:
            continue
    if removed:
        try:
            journal_log = os.path.join(ROOT, "data", "zombie_sweep.log")
            with open(journal_log, "a", encoding="utf-8") as f:
                f.write(f"{datetime.datetime.now().isoformat()} swept: {removed}\n")
        except Exception:
            pass
    return removed


def _project_dir(key):
    """作品 key → 磁盘目录。

    v5.5：别名优先解析——选书名（用户手选 / 总编辑定名 / 极速自动定名）会把目录
    os.rename 走并 record_rename 记别名。此后旧 key 的一切请求（读计划、读聊天
    历史、续写、状态查询）都必须落到新家：os.rename 已经把目录连同 chat_log.jsonl、
    创作事件.jsonl、任务档案.json 整体迁移，所以这里选择「别名读」而不是「迁移/
    双写」——聊天上下文天然就在新目录里，旧路径若因在途线程写盘被复活也只是幻影，
    绝不能再当事实源（实测开书断层根因：会话与 /api/chat/stream 都绑着旧 key，
    总编辑读到被复活的空目录，回答《未命名》空书）。"""
    p = safe_join(PROJECTS_DIR, key, label="作品 key")
    try:
        nk = resolve_key(str(key or ""))
        if nk and nk != key:
            np = safe_join(PROJECTS_DIR, nk, label="作品 key")
            if os.path.isdir(np):
                return np
    except Exception:
        pass
    return p

def is_paused(proj):
    return bool((proj.plan() or {}).get("meta", {}).get("paused"))

def pause_book(key):
    """置暂停位：写线程在下一检查点停，status=paused。"""
    p = Project(_project_dir(key), key)
    with p.lock:
        p._follow_rename()
        plan = p.plan()
        if not plan:
            return False
        plan.setdefault("meta", {})["paused"] = True
        plan["meta"]["pausedReason"] = "pause_requested"
        plan["status"] = "paused"
        p.save_plan(plan)
    # 任务档案同步标暂停：即使写线程当时不在检查点上，「继续」也知道上次干到哪儿了
    journal.update(p.path, status="paused", note="已请求暂停")
    p.log("⏸ 已请求暂停（在下一检查点停，停在当前进度，可点「▶继续」恢复）")
    # 进度面板同步反映暂停（线程要等当前章结束才真正退出，这期间不能再显示「正在跑」）
    _RW_PROGRESS.get(key, {}).update(paused=True)
    _PARA_RW_PROGRESS.get(key, {}).update(paused=True)
    return True


# ---------- v5.8.0：人机共同创作模式（逐章确认） ----------
# 哲学对齐易创：AI 只产候选，作者确认才成为正式内容。协作体现在「每章写完暂停
# 等作者拍板再继续」——复用既有暂停机制（meta.paused / status=paused），落盘模型
# 不变（章节照常成稿），防重入与断点恢复天然兼容：重启后书仍停在待确认章，
# 「继续」= 采用该章并写下一章。

#: 协作检查点的 pausedReason 格式（n=待确认章号）。解析/恢复/前端协作条都认它。
COLLAB_REASON_FMT = "await_collab:{n}"

#: 协作模式下的对话提示行（追加在章节卡尾；带章号避免历史回放去重误伤）。
COLLAB_CHAT_HINT = ("🤝 第 {n} 章已完成，等待你把关：说「继续」采用并写下一章 / "
                    "「重写本章」重新生成 / 去工作台改稿后说「采用继续」。")

#: 协作模式待确认章进入重写时的暂存（key → 章号）：重写必须能跑（run_guided_rewrite
#: 的 is_paused 检查点会拦），所以先解除暂停位，重写收尾由 end_collab_rewrite 恢复
#  「仍停在本章待确认」——不自动继续写下一章。进程重启丢失该暂存是可接受的边界
#: （书回到未暂停态，「继续」按普通续写处理）。
_COLLAB_REWRITE_PENDING: dict = {}


def await_collab_no(reason) -> int:
    """pausedReason=await_collab:<n> → n；非该原因返回 0。"""
    m = re.match(r"await_collab:(\d+)", str(reason or "").strip())
    return int(m.group(1)) if m else 0


def collab_review_on(proj) -> bool:
    """本书是否开启逐章确认。与极速开关同款动态语义：每次检查点实时读盘，
    用户中途开关下一章即生效（写在半章不换档）。"""
    try:
        meta = (proj.plan() or {}).get("meta") or {}
        return bool(meta.get("collab_review"))
    except Exception:
        return False


def collab_awaiting_key(key) -> int:
    """这本书当前是否停在「待作者确认」检查点；返回待确认章号（0=不在该状态）。
    必须同时满足 paused=True 且 pausedReason=await_collab:<n>——paused 但原因不是
    协作的（人工暂停/预算停）绝不能被「继续」误当成采用。"""
    try:
        p = Project(_project_dir(key), key)
        meta = (p.plan() or {}).get("meta") or {}
        if meta.get("paused"):
            return await_collab_no(meta.get("pausedReason") or "")
    except Exception:
        pass
    return 0


def _collab_pause_now(proj, no: int) -> bool:
    """协作检查点落位：置暂停位 + pausedReason，章节卡尾追加协作提示行。
    只做落位与提示；任务档案/日志/实时作业收口交给 _write_loop 的暂停尾部统一处理。
    返回 False（异常或本章未完成）时调用方继续走既有流程。"""
    try:
        plan = proj.plan() or {}
        ch = next((c for c in (plan.get("chapters") or [])
                   if (c.get("chapterNumber") or 0) == no), None)
        if not ch or ch.get("status") != "completed":
            return False    # 本章没写成（failed）→ 不进入确认，交给既有失败处理
        with proj.lock:
            plan2 = proj.plan() or plan
            _m2 = plan2.setdefault("meta", {})
            _m2["paused"] = True
            _m2["pausedReason"] = COLLAB_REASON_FMT.format(n=no)
            plan2["status"] = "paused"
            proj.save_plan(plan2)
        _bk = os.path.basename(proj.path)
        # 进度面板同步（与 pause_book 同款）：线程退出期间不能再显示「正在跑」
        _RW_PROGRESS.get(_bk, {}).update(paused=True)
        _PARA_RW_PROGRESS.get(_bk, {}).update(paused=True)
        # 章节卡尾追加协作提示行（chat_log 永久留档，刷新后原样回放）
        try:
            from bot.v2api import _save_chat_msg
            _save_chat_msg(proj, "assistant", COLLAB_CHAT_HINT.format(n=no),
                           {"type": "collab_review", "no": no})
        except Exception:
            pass
        try:
            _evt(_bk, "system", phase="warn", title=f"第{no}章待作者确认（协作模式）",
                 chapter=no, output="说「继续」采用并写下一章；「重写本章」重新生成")
        except Exception:
            pass
        proj.log(f"🤝 协作模式：第 {no} 章已完成，暂停等你把关"
                 f"（说「继续」采用并写下一章 /「重写本章」重新生成 / 工作台改稿后说「采用继续」）")
        return True
    except Exception:
        return False


def begin_collab_rewrite(key) -> int:
    """协作模式待确认章进入重写（「重写本章」/ 会话里说「重写第 n 章」）：
    记下待确认章号并解除暂停位——重写链路（run_guided_rewrite 的 is_paused 检查点、
    start_writing 防重入等）只在未暂停时能动。返回待确认章号（0=不在协作待确认态）。
    配对调用 end_collab_rewrite 恢复「仍停在本章待确认」。"""
    n = collab_awaiting_key(key)
    if not n:
        return 0
    _COLLAB_REWRITE_PENDING[key] = n
    clear_pause(key)    # 解除暂停位让重写能跑；pausedReason 一并清掉，由 end 恢复
    try:
        p = Project(_project_dir(key), key)
        p.log(f"🤝 协作模式：第 {n} 章进入重写——重写完成后仍停在本章待确认（不自动继续）")
    except Exception:
        pass
    return n


def end_collab_rewrite(key, res=None) -> None:
    """协作重写收尾：恢复「停在本章待确认」（paused + pausedReason=await_collab:<n>）。
    重写被取消/被新指令取代时不恢复旧待确认位（新指令自己接管状态）。"""
    n = _COLLAB_REWRITE_PENDING.pop(key, 0)
    if not n:
        return
    if isinstance(res, dict) and (res.get("cancelled") or res.get("superseded")):
        return
    try:
        p = Project(_project_dir(key), key)
        plan = p.plan() or {}
        if not plan:
            return
        _m = plan.setdefault("meta", {})
        _m["paused"] = True
        _m["pausedReason"] = COLLAB_REASON_FMT.format(n=n)
        plan["status"] = "paused"
        p.save_plan(plan)
        journal.update(p.path, status="paused", stage="await_collab",
                       note=f"第 {n} 章重写完成，仍在等待作者确认（协作模式）")
        p.log(f"🤝 协作模式：第 {n} 章重写完成，仍停在本章待你确认"
              f"（说「继续」采用并写下一章）")
    except Exception:
        pass


def stop_creation(key, reason: str = "已出书，创作停止"):
    """v4.34.0 状态规则统一收口：出书/成书后必须彻底停止创作。

    - supervisor.stop：停看护线程，防止体检 tick 再次自动拉起（省 token、降并发）；
    - livejob.finish：清掉实时作业登记，前端不再显示「正在创作中」；
    - pause_book 语义落盘：写线程在下一检查点自停（现有唯一安全停止手段，
      不强杀线程、不新增并发）；
    - 账面归位：正文已齐 → completed（成书）；未齐 → paused（保留断点）。
    """
    out = {"stopped": False, "state": ""}
    try:                                   # 局部导入：supervisor 反向依赖 writer
        from . import supervisor as _sv
        _sv.stop(key)
    except Exception:
        pass
    try:
        from . import livejob
        livejob.finish(key, ok=True, detail=reason)
    except Exception:
        pass
    try:
        p = Project(_project_dir(key), key)
        plan = p.plan() or {}
        if plan:
            try:
                _done = done_chapters(plan, p.path)
            except Exception:
                _done = 0
            _total = len(plan.get("chapters") or [])
            plan.setdefault("meta", {})["paused"] = True
            plan["meta"].pop("pausedReason", None)   # v5.8.0：创作停止后不再处于任何待确认态
            plan["status"] = "completed" if (_total and _done >= _total) else "paused"
            p.save_plan(plan)
            if plan["status"] == "completed":
                journal.update(p.path, status="done", note=reason)
            else:
                journal.update(p.path, status="paused", note=reason)
            out["stopped"] = True
            out["state"] = plan["status"]
            p.log(f"🛑 {reason}（正文 {_done}/{_total}，创作流程已停止）")
    except Exception:
        pass
    return out

def resume_plan(key) -> dict:
    """「继续」到底会从哪儿接着跑 —— 供回复文案与规划器使用。

    优先级：任务档案（上次在做什么）→ 章内草稿（上次停在第几段）→ 第一个未完成章。
    """
    out = {"kind": "", "label": "", "chapter": 0, "draft_words": 0,
           "done": 0, "total": 0, "note": "", "exists": False}
    try:
        p = Project(_project_dir(key), key)
        plan = p.plan() or {}
        chapters = plan.get("chapters") or []
        out["total"] = len(chapters)
        # v4.32.2：与 /api/status 同源。旧实现只数 status，还拿任务档案里的
        # 历史快照取 max（本书快照 84），于是「继续」文案说 84、进度条说 74，
        # 而磁盘上其实 100 章正文齐备——三套口径互相打架。
        out["done"] = done_chapters(plan, p.path)
        task = journal.current_task(p.path)
        if isinstance(task, dict):
            out["exists"] = True
            out["kind"] = task.get("kind") or ""
            out["label"] = journal.KIND_LABEL.get(out["kind"], out["kind"])
            out["note"] = task.get("note") or ""
            out["chapter"] = int(task.get("current") or 0)
            if isinstance(task.get("total"), int):
                out["total"] = max(out["total"], task["total"])
            # v4.32.2：不再用任务档案的历史快照抬高 done——它是某一时刻的
            # 计数，状态被回退后不会同步，只会制造「84 / 74 / 100」三套数字。
        if out["kind"] in ("", "writing"):
            if not out["chapter"]:
                out["chapter"] = next((int(c.get("chapterNumber") or 0) for c in chapters
                                       if not chapter_file_exists(p.path, c)), 0)
            if out["chapter"]:
                info = draft_info(p, out["chapter"])
                out["draft_words"] = info["words"]
    except Exception:
        pass
    return out


def _resume_text(key) -> str:
    """一句人话，说明「继续」会接着做什么。"""
    rp = resume_plan(key)
    if rp["kind"] and rp["kind"] != "writing":
        return f"接着上次没做完的「{rp['label']}」，已完成 {rp['done']}/{rp['total'] or '?'}"
    if rp["chapter"]:
        seg = f"从第 {rp['chapter']} 章接着写"
        if rp["draft_words"]:
            seg += f"（该章已有中断前草稿 {rp['draft_words']} 字，从末尾续写）"
        return seg
    return "从当前进度接着写"


def cancel_pause(key) -> bool:
    """仅撤销人工暂停请求；协作检查点必须等作者明确采用，不能在收尾时误清。"""
    try:
        p = Project(_project_dir(key), key)
        with p.lock:
            plan = p.plan() or {}
            if not plan:
                return False
            meta = plan.setdefault("meta", {})
            if not meta.get("paused"):
                return True
            reason = str(meta.get("pausedReason") or "")
            if reason and reason != "pause_requested":
                return False
            meta["paused"] = False
            meta.pop("pausedReason", None)
            for flag in ("batch_stopped", "plan_blocked", "budget_stopped"):
                meta.pop(flag, None)
            if plan.get("status") == "paused":
                plan["status"] = "in_progress"
            p.save_plan(plan)
        journal.update(p.path, status="running")
        return True
    except Exception:
        return False


def resume_book(key, batch_size=None) -> bool:
    """清暂停位 + 续写剩余章节。batch_size 从 plan.config 取（未传参时）。
    返回 True=已启动新写作线程；False=无法启动（无计划/已完成/已有线程在写）。
    v4.20.1：此前被防重入拦截时也写「▶ 继续写作」日志并返回 True，
    前端据此误报成功——现在只有真正启动才记日志、才算成功。
    v4.22.2：续跑点由任务档案 + 章内草稿决定，回复里明确说「从第几章／第几字接着写」。
    v5.5.1：入口先做停摆自检——上次批量线程已死但注册表残留（_RUNNING_BOOKS /
    Project.running / mark_pipeline / livejob / 任务档案 running）时先清再启，
    「继续」不再被防重入拦死。"""
    p = Project(_project_dir(key), key)
    try:
        if registry_selfcheck(key, p):
            p.log("🧹 停摆自检：上次写作线程已死亡但登记残留，已清理注册表/实时作业后重启")
    except Exception:
        pass
    with p.lock:
        p._follow_rename()
        plan = p.plan()
        if not plan:
            return False
        if plan.get("status") == "completed":
            p.log("ℹ️ 该作品已完成，无需继续（想加章请用「续写」）")
            return False
        # v4.34.0 状态规则：正文已齐就绝不启动写作线程——哪怕账面状态还没归位。
        # 「继续」只在存在明确待写章节时有意义；顺手把账面归位成 completed，
        # 消除「100% 已完成却显示创作中」的账面残留。
        try:
            _done = done_chapters(plan, p.path)
        except Exception:
            _done = 0
        _total = len(plan.get("chapters") or [])
        if _total and _done >= _total:
            plan["status"] = "completed"
            plan.setdefault("meta", {})["paused"] = False
            plan["meta"].pop("pausedReason", None)
            p.save_plan(plan)
            p.log(f"✅ 全书正文已齐（{_done}/{_total}），账面归位为已完成，不重复启动创作")
            return False
        # v5.8.0：协作模式待确认章的「继续」= 采用该章。先记下章号（下面要清 pausedReason），
        # 断点恢复语义：重启后书仍停在待确认章，「继续/采用继续」落在同一章的确认位上。
        _ac = collab_awaiting_key(key)
        _missing = object()
        _prev_status = plan.get("status", _missing)
        _prev_meta = plan.get("meta", _missing)
        if isinstance(_prev_meta, dict):
            _prev_meta = dict(_prev_meta)
        plan.setdefault("meta", {})["paused"] = False
        # v5.8.0：继续是明确指令——待确认/暂停原因一并清掉（协作检查点会在下一章重新落位）
        plan["meta"].pop("pausedReason", None)
        # v4.34.1：清掉各种「系统停」标记——继续是明确指令，上一轮的停机原因不再生效
        for _flag in ("batch_stopped", "plan_blocked", "budget_stopped"):
            plan["meta"].pop(_flag, None)
        plan["status"] = "in_progress"
        p.save_plan(plan)
        # v4.15.0：batch_size 从 cfg 取
        if batch_size is None:
            cfg = plan.get("config") or {}
            batch_size = cfg.get("batch_size", "1")
        _where = _resume_text(key)
        if _ac:
            _where = f"第 {_ac} 章已按你确认采用，继续第 {_ac + 1} 章"
        started = False
        try:
            started = start_writing(p, batch_size=batch_size)
        finally:
            if not started:
                current = p.plan() or plan
                if _prev_status is _missing:
                    current.pop("status", None)
                else:
                    current["status"] = _prev_status
                if _prev_meta is _missing:
                    current.pop("meta", None)
                else:
                    meta = current.setdefault("meta", {})
                    for _field in ("paused", "pausedReason"):
                        if _field in _prev_meta:
                            meta[_field] = _prev_meta[_field]
                        else:
                            meta.pop(_field, None)
                p.save_plan(current)
    if not started:
        p.log("ℹ️ 收到「继续」请求，但该作品已在创作中，无需重复启动")
        return False
    p.log(f"▶ 继续写作：{_where}")
    journal.remember(p.path, "user", f"继续（{_where}）")
    # v4.21.0：创作事件——恢复线程启动（前端活动流显示「继续创作」进行中）
    _bshow = "全部" if (batch_size is None or str(batch_size).lower() in ("all", "0")) else str(batch_size)
    _evt(_bkey(p), "system", phase="start", title="继续创作", output=f"{_where} · 本批 {_bshow} 章")
    return True


def resume_task(key, batch_size=None) -> dict:
    """按任务档案恢复「上次那件事」——委托给 tasks 注册表统一判定。

    v4.23.0：这里原来是一串 if/elif，只认识 writing / rewrite / score；
    认不出的一律掉到 resume_book 去写新章（想接着做重写，系统却开写新章）。
    现在判定逻辑搬到 bot/tasks.py 的注册表，新增任务类型只要 @runs(kind)，
    不会再出现「新任务忘了登记续跑」这类漏洞。

    返回 {"ok": bool, "kind": str, "text": 人话说明}
    """
    from . import tasks
    return tasks.resume(key, batch_size=batch_size)


def start_task(key, kind, title, chapters, per_chapter=None, batch=None, params=None) -> dict:
    """登记并后台启动一类「按章推进」的长任务（重写 / 评分 / 补章卡都走这里）。

    统一入口的意义：登记、跑、逐章记进度、收尾、异常改档这五件事只写一遍。
    以前每个调用点各写一份，只要有一处漏掉 journal.begin，「继续」就认不出这个任务
    —— 漏登记等于没法续跑，而且是静默的，测试也发现不了。

    per_chapter(n, i)：逐章处理（评分、补章卡）
    batch(left)：整批处理（并行重写，内部自己控并发）
    两者给一个即可。
    """
    p = Project(_project_dir(key), key)
    todo = []
    for n in chapters or []:
        try:
            todo.append(int(n))
        except (TypeError, ValueError):
            continue
    _params = dict(params or {})
    _params["chapters"] = todo
    task = journal.begin(p.path, kind, title, params=_params, total=len(todo))
    total = len(todo)
    tid = task.get("id")

    def _mine():
        """当前活动任务还是不是本 job——旧 job 被新指令取代后绝不能再改档案。"""
        t = journal.current_task(p.path)
        return isinstance(t, dict) and t.get("id") == tid

    def _left():
        t = journal.current_task(p.path)
        if not isinstance(t, dict) or t.get("id") != tid:
            return []
        params = t.get("params") if isinstance(t.get("params"), dict) else {}
        done = set()
        for x in params.get("done_chapters") or []:
            try:
                done.add(int(x))
            except (TypeError, ValueError):
                continue
        return [c for c in todo if c not in done]

    def _close(partial_note="", force_done=False):
        if not _mine():
            return
        left = _left()
        if left and not force_done:
            head = "、".join(str(x) for x in left[:6]) + ("…" if len(left) > 6 else "")
            journal.update(p.path, status="paused", stage="partial",
                           note=(partial_note or f"还剩 {len(left)} 章（{head}）——点「继续」接着做"))
            journal.remember(p.path, "system", f"{title}：还剩 {len(left)} 章未完成，已存档")
        else:
            journal.finish(p.path, "done", note=f"{title}完成 {total} 章")
            journal.remember(p.path, "system", f"{title}完成 {total} 章")

    def _job():
        try:
            if not _mine():
                return          # 还没开跑就被更新的指令取代
            journal.update(p.path, status="running", stage=kind)
            if callable(batch):
                batch(todo)
                # 批处理正常返回 = 它负责的章都处理过了；只有用户暂停/取消时
                # 才保留剩余队列（此时逐章完成记录会告诉我们还剩哪些）。
                _close(force_done=not is_paused(p) and key not in _RW_CANCEL)
            else:
                # 「做完」的定义是**真的做完了**：失败的章不记 done，
                # 这样「继续」会把它重新捡起来重试。
                # 但同一章连续失败 3 次就放弃它（多半是文件坏了，不是模型的事），
                # 否则这本书永远收不了尾、用户每次点继续都在等同一章。
                stuck = []
                for i, n in enumerate(todo, 1):
                    if not _mine():
                        return  # 被新指令取代：立刻停手，不碰新任务的档案
                    try:
                        per_chapter(n, i)
                    except Exception as e:
                        c = journal.bump_fail(p.path, n)
                        if c >= 3:
                            p.log(f"⛔ 第{n}章连续 {c} 次失败，本次跳过（请在章节工作台单独处理）")
                            journal.mark_chapter_done(p.path, n, done=i, total=total, stage=kind)
                        else:
                            stuck.append(n)
                            p.log(f"⚠️ 第{n}章处理失败（第 {c} 次，稍后「继续」会重试）：{e}")
                        continue
                    journal.clear_fail(p.path, n)
                    journal.mark_chapter_done(p.path, n, done=i, total=total, stage=kind)
                _close(f"{len(stuck)} 章没做完（第 {stuck[:6]}）——点「继续」重试这些章"
                       if stuck else "")
        except Exception as e:
            if _mine():
                journal.update(p.path, status="paused", stage="interrupted",
                               note=f"{title}中断：{str(e)[:80]}")
                journal.remember(p.path, "system", f"{title}中断：{str(e)[:100]}")

    threading.Thread(target=_job, daemon=True).start()
    return {"ok": True, "task": task, "total": total}

# ---------- v3.1.0：陈旧状态恢复（服务重启/线程死亡后的 validating 卡死） ----------

# ---------- v3.1.0：非小说流水线运行标志（跨实例可见；计数器防多线程误清） ----------
_PIPELINE_LOCK = threading.Lock()
_PIPELINE_COUNT: dict[str, int] = {}


def _pipeline_key(key) -> str:
    k = os.path.basename(str(key or ""))
    return resolve_key(k) if k else ""


def rename_pipeline(old_key: str, new_key: str) -> None:
    """把运行占用从旧目录键迁移到新键，旧线程的 finally 仍能正确收口。"""
    old = os.path.basename(str(old_key or ""))
    new = os.path.basename(str(new_key or ""))
    if not old or not new or old == new:
        return
    with _PIPELINE_LOCK:
        previous = _PIPELINE_COUNT.pop(old, 0)
        if previous:
            _PIPELINE_COUNT[new] = max(previous, _PIPELINE_COUNT.get(new, 0))


def mark_pipeline(key, on=True):
    """按作品 key 增/减流水线运行计数（线程启动 +1，结束 -1）。

    v4.26.0：总编辑看护线程在此收口上下车——0→1 孵化监制（九文体通用），→0 延迟判定
    （暂停待命 / 完稿终审 / 意外停滞自愈）。
    v4.33.1：
    * 总编辑只看护**小说**——它的判定全是章节/章卡/放行门禁，对剧本、诗词等
      非小说毫无意义，此前在改编短剧上输出「全书约 50 场 / 0/0 章完成」的荒诞汇报，
      还往剧本目录写 18-状态库 / 19-伏笔账本 / 22-规划体检；
    * 同步维护 livejob：上车写「创作线程已启动」，下车收口，前端据此结束等待动画。
    """
    k = _pipeline_key(key)
    if not k:
        return
    with _PIPELINE_LOCK:
        prev = _PIPELINE_COUNT.get(k, 0)
        _PIPELINE_COUNT[k] = max(0, prev + (1 if on else -1))
        now = _PIPELINE_COUNT[k]
    try:
        from . import livejob as _lj
    except Exception:
        _lj = None
    try:
        med = medium_of_key(k)
    except Exception:
        med = ""
    try:
        if on and prev == 0 and now == 1:
            if _lj is not None:
                # 只推进阶段，不覆盖接口层写的具体文案（「正在写第 3/50 集」比
                # 「线程已启动」有用得多）
                _lj.update(k, phase="running")
            if med == "novel":
                from . import supervisor as _sv
                _sv.ensure(k)
        elif not on and prev == 1 and now == 0:
            if _lj is not None and _lj.is_active(k):
                _lj.finish(k, ok=True, detail="本轮已结束")
            if med == "novel":
                from . import supervisor as _sv
                _sv.pipeline_stopped(k)
    except Exception:
        pass


def claim_pipeline(key) -> bool:
    """原子占用作品运行位，防止双击恢复启动多条线程。"""
    k = _pipeline_key(key)
    if not k:
        return False
    with _PIPELINE_LOCK:
        if _PIPELINE_COUNT.get(k, 0) > 0:
            return False
        _PIPELINE_COUNT[k] = 1
    try:
        from . import livejob as _lj
        _lj.update(k, phase="running")
    except Exception:
        pass
    return True


def pipeline_running(key) -> bool:
    return _PIPELINE_COUNT.get(_pipeline_key(key), 0) > 0


def _chapter_has_content(proj, c, min_words):
    """章文件是否有实质内容（≥ 0.6*min 字），供陈旧恢复判定。"""
    fp = _chapter_file_path(proj, c)
    if not fp or not os.path.exists(fp):
        return False
    try:
        txt = open(fp, encoding="utf-8").read()
        wc = len(txt.replace(" ", "").replace("\n", ""))
        return wc >= int(min_words * 0.6)
    except Exception:
        return False


def recover_stale_book(key, live_proj=None):
    """v3.1.0：校验中/放行中但写作线程已死（服务重启）的书自动救回：
    有实质内容的 in_progress/failed 章复位 completed，status 回 in_progress（可「继续」）。
    幂等：非 stale 状态直接返回 None。返回复位章数或 None。
    live_proj：调用方若持有写作线程使用的同一 Project 实例（app.PROJECT_INDEX），
    其 running 标志才是「线程还活着」的权威来源；临时实例一律 False 不可信。"""
    try:
        p = live_proj if live_proj is not None else Project(_project_dir(key), key)
        if p.path != _project_dir(key):
            return None
    except ValueError:
        return None
    plan = p.plan()
    if not plan or plan.get("status") not in ("validating", "releasing"):
        return None
    if p.running:
        return None   # 线程还活着，不动
    min_words = plan.get("minWordsPerChapter", 3000)
    changed = 0
    for c in (plan.get("chapters") or []):
        if c.get("status") in ("in_progress", "failed") and _chapter_has_content(p, c, min_words):
            c["status"] = "completed"
            if not c.get("wordCount"):
                try:
                    fp = _chapter_file_path(p, c)
                    c["wordCount"] = len(open(fp, encoding="utf-8").read().replace(" ", "").replace("\n", ""))
                except Exception:
                    pass
            changed += 1
    plan["status"] = "in_progress"
    p.save_plan(plan)
    p.log(f"🛟 检测到「{plan.get('status') or 'validating'}」状态残留（写作线程已中断），"
          f"已复位 {changed} 章并恢复为可继续；说「继续」即可续跑校验收尾。")
    try:
        rebuild_book(p)   # 成书文件同步到当前章节状态
    except Exception:
        pass
    return changed


def recover_all_stale():
    """启动时全量扫一遍（后台线程调用，绝不阻塞 boot）。"""
    n = 0
    try:
        for d in sorted(os.listdir(PROJECTS_DIR)):
            if not os.path.isdir(os.path.join(PROJECTS_DIR, d)):
                continue
            if recover_stale_book(d) is not None:
                n += 1
    except Exception:
        pass
    return n


def queue_msg(key, text, immediate=False):
    """存一条读者即时指令。immediate=下一章立即用；否则下一条生效（用完标 consumed）。"""
    p = Project(_project_dir(key), key)
    plan = p.plan()
    if not plan:
        return False
    text = (text or "").strip()
    if not text:
        return False
    qs = plan.setdefault("meta", {}).setdefault("queued_msgs", [])
    qs.append({"text": text, "immediate": bool(immediate), "consumed": False,
               "ts": datetime.datetime.now().isoformat()})
    p.save_plan(plan)
    p.log(("⚡ 立即修正指令：「" if immediate else "📝 待发送指令（下一条生效）：「") + text[:40] + "」")
    # v2.3.0 任务三：用户即时改稿指令计入学习样本（技能进化界面可见改稿口味）；异常吞掉不影响入队
    try:
        from . import learn as _learn
        _learn.note_user_directive(key, text)
    except Exception:
        pass
    # ── v2.4.0 修复：queue_msg 存完后自动触发写作 ──
    # 原问题：queue_msg 只存消息不启动写作线程，导致"并入创作"后无后续
    # 修复：如果没有写作线程在跑且存在 pending 章节，自动 start_writing
    try:
        _has_pending = any(
            ch.get("status") not in ("completed", "writing", "in_progress")
            for ch in (plan.get("chapters") or [])
        )
        if _has_pending and not p.running:
            plan["status"] = "in_progress"
            p.save_plan(plan)
            # v4.15.2：尊重向导的批量写作设置（此前绕过 batch_size 直接全写）
            start_writing(p, batch_size=((plan.get("config") or {}).get("batch_size")))
            p.log("▶ 检测到未完成章节，自动启动写作线程")
    except Exception:
        pass
    return True

def pending_queue(key):
    """尚未消化的读者指令列表（给 UI 显示「待发送」），带原始下标 i 供移除/标记用。"""
    p = Project(_project_dir(key), key)
    qm = (p.plan() or {}).get("meta", {}).get("queued_msgs") or []
    return [{"i": i, "text": q.get("text", ""), "immediate": bool(q.get("immediate"))}
            for i, q in enumerate(qm) if not q.get("consumed")]


def queue_action(key, index, action):
    """对某条待发送指令：'remove'=移除 / 'imm'=标记立即生效。返回剩余（未消化）列表。"""
    # v4.24.16：目录已删（硬删除后 PROJECT_INDEX 缓存残留）→ 拒绝写入，
    # 否则 atomic_write_json 会把已删除的作品目录连同空壳计划「复活」。
    pdir = _project_dir(key)
    if not os.path.isdir(pdir):
        return []
    p = Project(pdir, key)
    plan = p.plan() or {}
    qm = plan.get("meta", {}).get("queued_msgs") or []
    if 0 <= index < len(qm):
        if action == "remove":
            qm.pop(index)
        elif action == "imm":
            qm[index]["immediate"] = True
    p.save_plan(plan)
    return [q for q in qm if not q.get("consumed")]

def _pop_queue_note(proj, ch_no):
    with proj.lock:
        plan = proj.plan() or {}
        qs = (plan.get("meta") or {}).get("queued_msgs") or []
        if not qs:
            return ""
        active = [q for q in qs if not q.get("consumed")]
        if not active:
            return ""
        imm = [q for q in active if q.get("immediate")]
        pick = imm[-1] if imm else active[-1]
        pick["consumed"] = True   # 无论「立即」还是「排队」，本章用一次即消，避免同一指令重复注入后续每章
        try:
            proj.save_plan(plan)   # 必须保存被修改的这一份；重新 plan() 会丢掉 consumed 标记
        except Exception:
            pass
    return (pick.get("text") or "").strip()

def _chapter_file_path(proj, ch):
    return os.path.join(proj.path, ch["filePath"])


# ---------- v4.22.2：章内草稿检查点（中断不重来）----------
# 「继续」以前只能按章粒度续跑：一章写到 2000 字被上游断流，重试就是整章重写，
# 用户看到的就是「又从第一段开始」。这里把每个阶段的中间稿落到 .draft/，
# 续跑时字数够就直接接着补，不够才重写。
_DRAFT_DIR = ".draft"


def _draft_path(proj, no) -> str:
    return os.path.join(proj.path, _DRAFT_DIR, f"第{int(no):02d}章.partial.md")


def _read_draft(proj, no) -> str:
    try:
        p = _draft_path(proj, no)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                return purity.sanitize_chapter(f.read())
    except Exception:
        pass
    return ""


def _save_draft(proj, no, body) -> None:
    try:
        body = purity.sanitize_chapter(body or "")
        if not body.strip():
            return
        p = _draft_path(proj, no)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        atomic_write_text(p, body)
    except Exception:
        pass


def _clear_draft(proj, no) -> None:
    try:
        p = _draft_path(proj, no)
        if os.path.exists(p):
            os.remove(p)
    except Exception:
        pass


def draft_info(proj, no) -> dict:
    """给「继续」提示与规划器看的草稿状态。"""
    txt = _read_draft(proj, no)
    return {"chapter": int(no), "words": len(re.sub(r"\s", "", txt)) if txt else 0,
            "has": bool(txt.strip())}

def _book_skills_into(cfg, plan):
    """v3.0.0：把计划 meta.agent_skills（按作品岗位技能绑定）注入 cfg，
    供 workflow.agent_skills_block 双维度合并。原 cfg 就地补键。"""
    try:
        if isinstance(cfg, dict) and isinstance(plan, dict):
            cfg.setdefault("_book_agent_skills",
                           (plan.get("meta") or {}).get("agent_skills") or {})
    except Exception:
        pass
    return cfg


def _director_brief(proj, chapter=None):
    """v4.37.0：把总编辑工作单渲染成写作用提示块；没有/失败返回空串。"""
    try:
        from . import brief
        return brief.render_block(proj.path, "writer", chapter=chapter)
    except Exception:
        return ""


def _build_ctx(proj, ch):
    """v2：优先用分层上下文编译器（章卡/状态库/伏笔/预算/参考资料）；
    任何异常都退回旧版拼装，保证老项目与弱环境仍可写。"""
    plan = proj.plan() or {}
    cfg = plan.get("config") if isinstance(plan.get("config"), dict) else {}
    _book_skills_into(cfg, plan)   # v3.0.0：按作品岗位技能绑定
    _lf = cfg.get("longform") if isinstance(cfg.get("longform"), dict) else None
    _lf = _lf or (_cfg_defaults().get("longform") or {})
    if _lf.get("enabled", True):
        try:
            from . import context as _context
            ctx = _context.build(proj, ch, cfg, None)
            # 每章按本章问题动态检索参考资料，覆盖建档时的静态摘要
            try:
                from . import references as _refs
                ids = _refs.project_ref_ids(os.path.basename(proj.path))
                if ids:
                    q = " ".join(str(x) for x in (
                        ch.get("title") or "",
                        (ctx.get("longform_card") or {}).get("goal") or "",
                        (ctx.get("prev_tail") or "")[-500:]) if x)
                    block = _refs.context_block(q, ids,
                                                max_chars=int(_lf.get("context_chars", 4000)))
                    if block:
                        ctx["references_block"] = block
            except Exception:
                pass
            ctx["queue_note"] = ""
            ctx["director_brief"] = _director_brief(proj, ch.get("chapterNumber"))
            return ctx
        except Exception as e:
            try:
                proj.log(f"⚠️ 分层上下文不可用，已回退旧版：{e}")
            except Exception:
                pass
    return _build_ctx_legacy(proj, ch)


def _build_ctx_legacy(proj, ch):
    plan = proj.plan()
    cfg = plan["config"]
    def _rf(fname):
        fp = os.path.join(proj.path, fname)
        return open(fp, encoding="utf-8").read() if os.path.exists(fp) else ""
    outline_text = _rf("01-大纲.md") or open(os.path.join(proj.path, "01-大纲.md"), encoding="utf-8").read()
    characters_text = _rf("00-人物档案.md")
    style_text = _rf("03-文风基准.md")
    # v0.3 P2：题材×风格技能（style.json）→ 追加到 style_text，write/expand craft 自动带上
    try:
        import json as _js
        _sp = os.path.join(proj.path, "style.json")
        if os.path.exists(_sp):
            _sk = _js.load(open(_sp, encoding="utf-8"))
            _d = _sk.get("style") or {}
            _parts = [f"{k}：{v}" for k, v in [
                ("题材", _sk.get("genre", "")), ("基调", _sk.get("tone", "")), ("视角", _sk.get("perspective", "")),
                ("金手指", _d.get("金手指", "")), ("风格基调", _d.get("基调", "")), ("节奏", _d.get("节奏", "")),
                ("语言", _d.get("语言", "")), ("卷", _d.get("卷", "")),
                ("发布平台", _sk.get("platform", "")),
                ("卖点", "、".join(str(s) for s in (_sk.get("sells") or [])))] if v]
            if _parts:
                style_text += "\n\n## 创作风格技能（本作品按此技能设定书写，严格遵守）\n" + "\n".join(_parts)
            if _sk.get("platform_note"):
                style_text += ("\n\n## 平台节奏要求（" + str(_sk.get("platform", "")) + "）\n"
                               + str(_sk["platform_note"]))
    except Exception:
        pass
    # v0.3.4：专属蒸馏风格（style_ref.json）→ 追加注入，按该风格技法书写
    try:
        import json as _js2
        _sr = os.path.join(proj.path, "style_ref.json")
        if os.path.exists(_sr):
            _sc = _js2.load(open(_sr, encoding="utf-8"))
            if _sc.get("style_prompt"):
                style_text += ("\n\n## 专属蒸馏风格（" + str(_sc.get("name", "")) + "，按此技法写，不改变剧情）\n"
                               + _sc["style_prompt"])
    except Exception:
        pass
    prev_tail = ""
    if ch["chapterNumber"] > 1:
        prev = plan["chapters"][ch["chapterNumber"] - 2]
        pp = os.path.join(proj.path, prev["filePath"])
        if os.path.exists(pp):
            prev_tail = open(pp, encoding="utf-8").read()[-1200:]
    from .workflow import outline_chapter_row
    chapter_plan = outline_chapter_row(outline_text, ch["chapterNumber"])
    ctx = {"chapter_no": ch["chapterNumber"], "chapter_title": ch["title"],
           "outline_text": outline_text, "chapter_plan": chapter_plan,
           "characters_text": characters_text[:8000], "style_text": style_text[:6000],
           "prev_tail": prev_tail, "cfg": cfg,
           "continuation": bool(ch.get("continuation")),
           # 连续性结构（旧项目缺失则为空串，_continuity_block 自动省略）
           "story_bible": _rf("09-故事圣经.md"), "clue_ledger": _rf("10-线索账本.md"),
           "chapter_summaries": _rf("11-章节摘要.md"), "timeline": _rf("12-时间线与连续性.md")}
    # Lorebook：只注入本章相关的设定词条（避免整本圣经塞满上下文）
    ctx["lore_relevant"] = ""
    if _cfg_defaults().get("lorebook", True):
        try:
            from . import lorebook
            q = f"{ch['title']} {chapter_plan[:300]} {prev_tail[-500:]}"
            ctx["lore_relevant"] = lorebook.relevant(proj.path, q)
        except Exception:
            pass
    # P5：故事图谱相关实体 + 语义检索既往片段（可配 p5_pipeline 关；旧项目无 15 文件则降级为空）
    ctx["graph_ctx"], ctx["retrieval_ctx"] = {}, []
    if _cfg_defaults().get("p5_pipeline", True):
        try:
            from . import graph as _graph, retrieval as _retr
            ctx["graph_ctx"] = _graph.active_context(proj.path, ch["chapterNumber"])
            q = f"{ch['title']} {chapter_plan[:140]}"
            ctx["retrieval_ctx"] = _retr.retrieve(q, proj.path, k=3, exclude_ch=(ch["chapterNumber"] - 1))
        except Exception as e:
            ctx["graph_ctx"], ctx["retrieval_ctx"] = {}, []
    # v0.6 B：总架构蓝图注入（写任何一章前先对齐全局设定/人物/文风/连续性）
    try:
        ctx["blueprint"] = blueprint_block(proj, ch["chapterNumber"])
    except Exception:
        ctx["blueprint"] = ""
    # v0.9.0：写作骨架注入 —— 续写/改写前先读总体状态（写到哪/多少/重点/为何/续写提示），快速对齐
    try:
        _sk = _rf("17-写作骨架.md")
        if _sk.strip():
            ctx["blueprint"] = (ctx.get("blueprint") or "") + "\n\n## 写作骨架（总体状态，动手前先读）\n" + _sk.strip()
    except Exception:
        pass
    ctx["director_brief"] = _director_brief(proj, ch.get("chapterNumber"))
    return ctx

# ---------- v0.6 B：总架构（蓝图）+ 并行章节创作 ----------
BLUEPRINT_JSON = "02b-总架构.json"
BLUEPRINT_MD = "02b-总架构.md"

def _rule_blueprint(proj, plan):
    """无 LLM 熔炼时的规则式兜底蓝图（从散件提取，保证并行写作始终有『总架构』可读）。"""
    def _rf(f):
        p = os.path.join(proj.path, f)
        return open(p, encoding="utf-8").read() if os.path.exists(p) else ""
    from .workflow import outline_chapter_row
    outline = _rf("01-大纲.md")
    beats = []
    for c in (plan.get("chapters") or []):
        no = c.get("chapterNumber")
        row = (outline_chapter_row(outline, no) or "").strip() if outline else ""
        beats.append({"no": no, "title": c.get("title", f"第{no}章"), "goal": row[:160],
                     "events": "", "hook": "", "continuity": ""})
    chars = []
    for m in re.finditer(r'(?:^|\n)\s*[-#*]?\s*\**([^：:*\n]{1,16})\**\s*[：:]\s*(.+)', _rf("00-人物档案.md")):
        chars.append({"name": m.group(1).strip(), "role": m.group(2).strip()[:60], "arc": "", "quirk": ""})
        if len(chars) >= 24:
            break
    return {"world": _rf("09-故事圣经.md")[:800], "characters": chars,
            "style": _rf("03-文风基准.md")[:500], "beats": beats,
            "continuity_rules": _rf("12-时间线与连续性.md")[:600]}

def ensure_blueprint(proj):
    """生成/复用『总架构』单一事实源（02b-总架构）：先熔炼成单一蓝图，失败则规则式兜底。
    所有并行写作的 Agent 写任何一章前都先读它，保证又快又一致。"""
    jpath = os.path.join(proj.path, BLUEPRINT_JSON)
    if os.path.exists(jpath):
        try:
            cached = json.load(open(jpath, encoding="utf-8"))
            # v0.6 B：缓存命中但 .md 缺失/为空（旧 bug 遗留）→ 从 .json 重生成，保证查看器有内容
            mdpath = os.path.join(proj.path, BLUEPRINT_MD)
            if (not os.path.exists(mdpath) or os.path.getsize(mdpath) == 0):
                try:
                    open(mdpath, "w", encoding="utf-8").write(_blueprint_md(cached))
                except Exception:
                    pass
            return cached
        except Exception:
            pass
    plan = proj.plan() or {}
    cfg = plan.get("config") or {}
    bp = None
    if _cfg_defaults().get("blueprint", True):
        try:
            proj.log("🧩 熔炼『总架构』全局蓝图（写任何一章前统一对齐）…")
            def _f(n):
                p = os.path.join(proj.path, n)
                return open(p, encoding="utf-8").read() if os.path.exists(p) else ""
            ch_list = "\n".join(f"第{c.get('chapterNumber')}章 {c.get('title','')}" for c in (plan.get("chapters") or []))
            src = (f"【大纲】\n{_f('01-大纲.md')[:4000]}\n\n【人物】\n{_f('00-人物档案.md')[:2500]}\n\n"
                   f"【文风】\n{_f('03-文风基准.md')[:1500]}\n\n【故事圣经】\n{_f('09-故事圣经.md')[:2000]}\n\n"
                   f"【时间线/连续性】\n{_f('12-时间线与连续性.md')[:1500]}\n\n【章节列表】\n{ch_list}")
            bp = llm.chat_json([
                {"role": "system", "content": "你是『总架构熔炼师』。把散落的小说设定熔炼成一份唯一、紧凑、机器可读的全局蓝图 JSON，供多个写作 Agent 并行写章时严格对齐。只抽取设定/技法，不复制他人文字。严格输出 JSON，不要 markdown 代码块。"},
                {"role": "user", "content": src + '\n\n请输出 JSON：{"world":"一句话到一段的世界观/硬性设定","characters":[{"name","role","arc","quirk"}],"style":"文风基调一句话","beats":[{"no","title","goal","events","hook","continuity"}],"continuity_rules":"连续性铁律要点"}'}
            ], cfg=cfg, stage="planning")
            if not isinstance(bp, dict) or "beats" not in bp:
                raise ValueError("熔炼结果缺 beats 字段")
        except Exception as e:
            proj.log(f"⚠️ 总架构熔炼失败，改用规则式蓝图：{e}")
            bp = None
    if not bp:
        bp = _rule_blueprint(proj, plan)
    atomic_write_json(jpath, bp)
    open(os.path.join(proj.path, BLUEPRINT_MD), "w", encoding="utf-8").write(_blueprint_md(bp))
    proj.log("🧩 总架构就绪（02b-总架构，写任何一章前先读它）")
    return bp

def _s(x, cap=0):
    """v0.6 B：把蓝图字段规整成纯文本（LLM 可能给 list/dict），空给 ''。"""
    if x is None:
        return ""
    if isinstance(x, (list, tuple)):
        v = "；".join(str(y) for y in x if y not in (None, ""))
    elif isinstance(x, dict):
        v = "；".join(f"{k}:{val}" for k, val in x.items() if val not in (None, ""))
    else:
        v = str(x).strip()
    return v[:cap] if cap else v

def _blueprint_md(bp):
    L = ["# 总架构（全局蓝图 · 所有写作 Agent 写章前统一对齐）", ""]
    L += ["## 世界观/设定", _s(bp.get("world")) or "（略）", ""]
    L += ["## 人物", ""]
    for c in (bp.get("characters") or [])[:30]:
        if isinstance(c, str):
            L.append("- " + c); continue
        L.append(f"- **{c.get('name','')}**（{_s(c.get('role'))}" + (f" 弧线：{_s(c.get('arc'))}" if c.get("arc") else "") + (f"；{_s(c.get('quirk'))}" if c.get("quirk") else "") + "）")
    L += ["", "## 全章节拍", ""]
    for b in (bp.get("beats") or []):
        if isinstance(b, str):
            L.append("- " + b); continue
        L.append(f"### 第{b.get('no','?')}章 {b.get('title','')}")
        L.append(f"- 目标：{_s(b.get('goal'))}\n- 事件：{_s(b.get('events'))}\n- 钩子：{_s(b.get('hook'))}\n- 承接：{_s(b.get('continuity'))}")
    L += ["", "## 文风", _s(bp.get("style")) or "（略）", "", "## 连续性铁律", _s(bp.get("continuity_rules")) or "（略）"]
    return "\n".join(L)

def blueprint_block(proj, ch_no):
    """给单章写作注入的『总架构』紧凑块（全局 + 本章/邻章节拍），写任何一章前必读。"""
    jpath = os.path.join(proj.path, BLUEPRINT_JSON)
    if not os.path.exists(jpath):
        return ""
    try:
        bp = json.load(open(jpath, encoding="utf-8"))
    except Exception:
        return ""
    L = ["【总架构 · 全局蓝图（写本章前必读，严格对齐设定/人物/文风/连续性）】"]
    if bp.get("world"):
        L.append("· 世界观/设定：" + _s(bp["world"], 400))
    if bp.get("characters"):
        cs = "；".join(f"{_s(c.get('name'))}(角色:{_s(c.get('role'))}" + (f"/弧线:{_s(c.get('arc'))}" if c.get("arc") else "") + ")"
                       for c in (bp["characters"] if isinstance(bp["characters"], list) else [bp["characters"]])[:14]
                       if isinstance(c, dict))
        L.append("· 人物：" + cs[:900])
    if bp.get("style"):
        L.append("· 文风：" + _s(bp["style"], 300))
    if bp.get("continuity_rules"):
        L.append("· 连续性铁律：" + _s(bp["continuity_rules"], 400))
    beats = bp.get("beats") or []
    no_set = [b.get("no") for b in beats if isinstance(b, dict)]
    def _bt(no):
        b = next((x for x in beats if isinstance(x, dict) and x.get("no") == no), None)
        if not b:
            return f"第{no}章（无独立节拍）"
        return (f"第{b.get('no')}章「{b.get('title','')}」目标:{b.get('goal','')} "
                f"事件:{b.get('events','')} 钩子:{b.get('hook','')} 承接:{b.get('continuity','')}")
    if ch_no > 1:
        L.append("· 上一章（承接）：" + _bt(ch_no - 1))
    L.append("· 本章（重点）：" + _bt(ch_no))
    if no_set and ch_no < max(no_set):
        L.append("· 下一章（预告对齐）：" + _bt(ch_no + 1))
    return "\n".join(L)[:3500]

_LF_GUARD: dict[str, int] = {}
_LF_GUARD_LOCK = threading.Lock()


def _longform_cfg(proj):
    plan = proj.plan() or {}
    cfg = plan.get("config") if isinstance(plan.get("config"), dict) else {}
    lf = cfg.get("longform") if isinstance(cfg.get("longform"), dict) else None
    return cfg, (lf or (_cfg_defaults().get("longform") or {}))


def _ensure_layered_plan(proj):
    """老项目开写前迁移成卷/弧/章卡；纯文件操作，不花 LLM，失败不阻断。"""
    cfg, lf = _longform_cfg(proj)
    if not lf.get("enabled", True):
        return
    try:
        from . import longform as _lfmod
        _lfmod.ensure_plan(proj, cfg)
    except Exception as e:
        try:
            proj.log(f"⚠️ 分层规划迁移失败（沿用扁平大纲）：{e}")
        except Exception:
            pass


# ---------- v5.5.1：章卡闸门自愈闭环（修补 → 降级放行，绝不因章卡卡死停整批） ----------
# 实测停摆形态（《实习生掉马那天》）：LLM 规划被代理 120s 读超时打掉 → plan_chapter_now
# 返回 {} → 章卡永远是占位卡 → v5 写前闸门拒收 → _ensure_card_planned 返回 False →
# _write_loop 置 plan_blocked 停批 → 用户点「继续」原样重来 → 再拒 → 死循环。
# 闭环：拒收原因结构化 → 确定性补全（零 LLM）→ LLM 定向修补（原因回喂规划师）→
# 两轮仍不过 → 降级放行为 legacy 章卡并记录质量账本（不静默）。闸门判定本身一行未改。

_GATE_GENERIC_CAST_NAMES = ("主角", "主人公", "男主", "女主", "")
_EXT_FIELD_MAP = (("身份/资源", "role"), ("身份", "role"), ("性格内核", "personality"),
                  ("外在目标", "want"), ("想要 Want", "want"), ("想要", "want"),
                  ("欠缺 Need", "need"), ("欠缺", "need"), ("致命缺陷", "flaw"),
                  ("缺陷", "flaw"), ("说话方式", "voice"), ("关系/立场", "relations"),
                  ("知情范围", "knowledge"), ("弧光", "arc"), ("标志细节", "mark"))

def _profile_field(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:600]


def _profile_extended_cast(pdir: str) -> list[dict]:
    """扩展头人物档案解析（确定性）：兼容
    `## 一、主角：沈知遥` / `## 三、反派：沈廷深` / `### 唐糖（团宠担当）` 这些
    story_kernel._parse_cast 不认识的常见头。零 LLM，解析失败返回 []。"""
    fp = os.path.join(pdir or "", "00-人物档案.md")
    try:
        text = open(fp, encoding="utf-8", errors="replace").read()
    except OSError:
        return []
    out: list[dict] = []
    cur: dict | None = None
    # 小节标题里的非人物结构段（五要素/对照表/速查…）不能当成人物
    _not_char = ("要素", "对照表", "速查", "雪球", "声音", "立场表", "时间线", "关系网", "大纲")
    for ln in text.splitlines():
        m3 = re.match(r"^###\s*([^#\n]+)", ln)
        m2 = re.match(r"^##\s+([^#\n]+)", ln)
        if m3:
            name = re.sub(r"[（(].*?[）)]", "", m3.group(1)).strip()
            paren = re.search(r"[（(]([^）)]*)[）)]", m3.group(1))
            if name and len(name) <= 12 and not any(k in name for k in _not_char):
                cur = {"name": name, "role": _profile_field(paren.group(1)) if paren else "配角",
                       "aliases": [], "first_chapter": 1, "exit_chapter": 0}
                out.append(cur)
            else:
                cur = None
            continue
        if m2:
            head = m2.group(1)
            if re.search(r"(?:人物档案|人物)[：:]", head):
                cur = None   # 标准头交给 story_kernel._parse_cast，避免重复登记
                continue
            name_m = re.search(r"[：:]\s*([^：:\n]+)$", head)
            name = re.sub(r"[（(].*?[）)]", "", name_m.group(1)).strip() if name_m else ""
            if not name or len(name) > 12 or any(k in name for k in _not_char):
                cur = None
                continue
            if re.search(r"二号|副主角|第二主角", head):
                role = "主要角色"
            elif re.search(r"反派|对手|敌", head):
                role = "反派"
            elif re.search(r"配角|次要", head):
                role = "配角"
            else:
                role = "主角"
            cur = {"name": name, "role": role, "aliases": [], "first_chapter": 1,
                   "exit_chapter": 0}
            out.append(cur)
            continue
        if cur is not None:
            fm = re.match(r"^\s*[-*]\s*\*{0,2}([^：:*]{1,24})\*{0,2}[：:]\s*(.*)$", ln)
            if not fm:
                continue
            key = _profile_field(fm.group(1)).strip("* ").strip()
            val = _profile_field(fm.group(2))
            if not val:
                continue
            # 「想要/欠缺/代价」合并行：想要X；欠缺Y；代价Z
            if key in ("想要/欠缺/代价", "想要/欠缺"):
                for seg in re.split(r"[；;]", val):
                    seg = seg.strip()
                    mm = re.match(r"^想要(.*)$", seg)
                    if mm:
                        cur.setdefault("want", _profile_field(mm.group(1)))
                    mm = re.match(r"^欠缺(.*)$", seg)
                    if mm:
                        cur.setdefault("need", _profile_field(mm.group(1)))
                continue
            for pat, field in _EXT_FIELD_MAP:
                if key == pat or key.startswith(pat):
                    cur.setdefault(field, val)
                    break
    # 角色位归一：标题含主角字样的配角小节
    for c in out:
        role_txt = str(c.get("role") or "")
        if any(k in role_txt for k in ("主角", "反派", "配角", "担当", "软肋", "中间人")) and \
                str(c.get("role")) not in ("主角", "反派", "配角", "主要角色"):
            if "反派" in role_txt or "对手" in role_txt:
                c["role"] = "反派"
            elif "主角" in role_txt and "软肋" not in role_txt:
                c["role"] = "主要角色"
            else:
                c["role"] = "配角" if len(role_txt) > 6 else c["role"]
    return [c for c in out if c.get("name")]


_LOCATION_SUFFIX_RE = re.compile(
    r"会议室|办公室|办公区|大厦|大楼|总部|病房|病床|实验室|资料室|档案室|茶水间|楼梯间|"
    r"天台|餐厅|食堂|咖啡店|咖啡馆|酒吧|酒店|机场|车站|地铁站|公寓|小区|客厅|书房|卧室|"
    r"车库|码头|厂房|园区|门店|现场|谈判室|监控室|会议室")
_LOCATION_LEAD_STOP = set("的了在与到去和与或把被将为由于进出入回上下里中个每是从对着往叫让用拿有就也都她他它你我其再还又便才刚正要封锁第次本场次")


def extract_locations(*texts, limit: int = 6) -> list[str]:
    """从书的大纲/档案文本里确定性地抽候选地点（去重、最多 limit 个）；抽不到给通用兜底。

    抽法：找地点后缀词（会议室/病房/茶水间…），向前最多取 3 个连续汉字当前缀，
    遇停用字（的/在/和/她/进…）截断——避免把「她必须在现场」「为由封锁病房」这类
    动宾短语整段当成地点。"""
    out: list[str] = []
    for t in texts:
        s = str(t or "")
        for m in _LOCATION_SUFFIX_RE.finditer(s):
            j = m.start() - 1
            prefix = ""
            while j >= 0 and len(prefix) < 3 \
                    and "\u4e00" <= s[j] <= "\u9fff" and s[j] not in _LOCATION_LEAD_STOP:
                prefix = s[j] + prefix
                j -= 1
            loc = (prefix + m.group(0)).strip()
            if len(loc) < 2 or loc in out:
                continue
            out.append(loc)
            if len(out) >= max(1, int(limit)):
                return out
    return out or ["故事主场景"]


def repair_degenerate_facts(proj) -> dict:
    """事实源退化/书名错位修补（确定性、零 LLM、只在新项目里发生）。

    修三件事（都只发生在「确实退化」时，健康书原样返回）：
    1. protagonist 是占位词（「主角」）或 core_cast 少于 2 人 → 用扩展头/标准头解析
       00-人物档案.md 登记真实人物（story_kernel.ensure_project 只认标准头，判定不许动）；
    2. facts.locations 为空 → 从人物档案/大纲里抽候选地点；
    3. facts.title 与计划书名错位（选名 os.rename 后事实源没跟上，V5F01 会拦住整本书）
       → 对齐到 plan.novelName，旧名进 aliases。
    返回 {"fixed": [...]}。"""
    from . import story_kernel as _v5
    out = {"fixed": []}
    try:
        facts = _v5.load_facts(proj)
        if not facts:
            return out
        plan = proj.plan() or {}
        pdir = proj.path
        changed = False
        cast = [c for c in (facts.get("core_cast") or []) if isinstance(c, dict)]
        names = {str(c.get("name") or "").strip() for c in cast}
        protagonist = str(facts.get("protagonist") or "").strip()
        need_cast = protagonist in _GATE_GENERIC_CAST_NAMES or len(cast) < 2
        if need_cast:
            chars_text = ""
            try:
                chars_text = open(os.path.join(pdir, "00-人物档案.md"),
                                  encoding="utf-8", errors="replace").read()
            except OSError:
                pass
            ext = _profile_extended_cast(pdir)
            std = _v5._parse_cast(chars_text) if chars_text else []
            fresh = ext or std
            for c in fresh:
                if c.get("name") and c["name"] not in names:
                    cast.append(c)
                    names.add(c["name"])
                    changed = True
            # 占位人物（name=「主角」这类）有真名可替换时丢弃，避免 seed 占位条目
            # 长期霸占 core_cast[0]（实测：protagonist 永远选回占位词）
            real = [c for c in cast if str(c.get("name") or "").strip()
                    not in _GATE_GENERIC_CAST_NAMES]
            if real and len(real) != len(cast):
                cast = real
                names = {str(c.get("name") or "").strip() for c in cast}
                changed = True
            if protagonist in _GATE_GENERIC_CAST_NAMES and cast:
                lead = next((c for c in cast if str(c.get("role")) == "主角"
                             and str(c.get("name")) not in _GATE_GENERIC_CAST_NAMES), None)
                facts["protagonist"] = (lead or cast[0])["name"]
                out["fixed"].append(f"protagonist={facts['protagonist']}")
                changed = True
            if not str(facts.get("deuteragonist") or "").strip() and len(cast) > 1:
                second = next((c for c in cast if str(c.get("role")) == "主要角色"), None)
                facts["deuteragonist"] = (second or cast[1])["name"]
                out["fixed"].append(f"deuteragonist={facts['deuteragonist']}")
                changed = True
        if len(cast) >= 2:
            facts["core_cast"] = cast[:12]
        # 对手阶梯为空时从角色 role 兜底一级（V5C07/V5C07 冲突具体化要用具名对手）
        if not (facts.get("antagonist_ladder") or []):
            opp = next((c for c in cast if "反派" in str(c.get("role") or "")
                        or any(k in str(c.get("role") or "") for k in ("总裁", "董事", "对手", "敌"))), None)
            if opp:
                facts["antagonist_ladder"] = [{"level": 1, "name": opp["name"], "goal": "",
                                               "resource": str(opp.get("role") or "")[:80],
                                               "weakness": "", "defeat_chapter": 0}]
                out["fixed"].append(f"antagonist={opp['name']}")
                changed = True
        if not (facts.get("locations") or []):
            prof = ""
            outline = ""
            try:
                prof = open(os.path.join(pdir, "00-人物档案.md"), encoding="utf-8",
                            errors="replace").read(40000)
            except OSError:
                pass
            try:
                outline = open(os.path.join(pdir, "01-大纲.md"), encoding="utf-8",
                               errors="replace").read(40000)
            except OSError:
                pass
            locs = extract_locations(prof, outline)
            if locs:
                facts["locations"] = locs[:6]
                out["fixed"].append(f"locations={','.join(locs[:3])}…")
                changed = True
        # 书名错位对齐（选名后事实源没跟上）
        plan_title = str(plan.get("novelName") or plan.get("title") or "").strip()
        fact_title = str(facts.get("title") or "").strip()
        if plan_title and fact_title and _norm_title_of(fact_title) != _norm_title_of(plan_title):
            aliases = [a for a in (facts.get("aliases") or []) if a and a != plan_title]
            if fact_title not in aliases:
                aliases.append(fact_title)
            facts["aliases"] = aliases[:8]
            facts["title"] = plan_title
            out["fixed"].append(f"title={plan_title}")
            changed = True
            try:
                con = _v5.load_contract(proj) or {}
                if str(con.get("title") or "").strip() and con.get("title") != plan_title:
                    con["title"] = plan_title
                    con["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                    atomic_write_json(_v5.contract_path(proj), con)
                    out["fixed"].append("contract_title")
            except Exception:
                pass
        if changed:
            facts["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
            atomic_write_json(_v5.facts_path(proj), facts)
    except Exception:
        pass
    return out


def _norm_title_of(s: str) -> str:
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", str(s or ""))


def _gate_card_blocks(proj, card, no) -> list:
    """同一套 v5 判定（card_lint 原样调用），取 block 级结果供自愈闭环判定。"""
    try:
        from . import story_kernel as _v5
        from . import longform as _lf
        cards = _lf.load_cards(proj)
        return [x for x in _v5.card_lint(proj, card, int(no), cards) if x.get("level") == "block"]
    except Exception:
        return []


def _fill_card_hard_fields(proj, no, card, facts, blocks=None) -> dict:
    """按闸门拒绝原因对章卡做确定性补全（零 LLM）。只填缺失/占位/超限字段，已有的真实内容不动。

    这不是「高质量规划」，是把卡补成闸门可接受的 legacy 等价物（来源标注 repaired_by=
    deterministic），真内容仍靠写作时的 LLM 与写后闸门兜底。"""
    c = dict(card or {})
    c.setdefault("n", int(no))
    from . import story_kernel as _v5
    facts = facts if isinstance(facts, dict) and facts else {}
    cast_facts = [x for x in (facts.get("core_cast") or []) if isinstance(x, dict) and x.get("name")]
    protagonist = str(facts.get("protagonist") or "").strip() or \
        (cast_facts[0]["name"] if cast_facts else "")
    deuteragonist = str(facts.get("deuteragonist") or "").strip()
    opp = ""
    for x in (facts.get("antagonist_ladder") or []):
        if isinstance(x, dict) and x.get("name"):
            opp = str(x["name"])
            break
    if not opp:
        opp = next((x["name"] for x in cast_facts if "反派" in str(x.get("role") or "")), "")
    if not opp and len(cast_facts) > 1:
        opp = cast_facts[-1]["name"]

    # ---- goal：空 / 占位套话 / 超长 → 用大纲行或确定性模板重建
    goal = str(c.get("goal") or "").strip()
    if not goal or len(goal) > 240 or any(m in goal for m in
                                          ("承接本弧", "承接「", "本章为弧内第", "本章推进本卷目标")):
        row = {}
        try:
            from . import longform as _lf
            row = (_lf._outline_rows(proj) or {}).get(int(no)) or {}
        except Exception:
            row = {}
        if row.get("goal"):
            goal = str(row["goal"]).strip()
        elif row.get("title"):
            goal = f"{protagonist or '主角'}推进「{str(row['title'])[:24]}」：完成一件可验收的具体事，并为此付出明确代价"
        else:
            goal = (f"{protagonist or '主角'}在本章主动推进主线：完成一个可验收的小目标"
                    f"（与{opp or '对手'}正面交锋），并在章内付出具体代价")
        c["goal"] = goal[:240]
    conflict = str(c.get("conflict") or "").strip()
    if not conflict:
        conflict = (f"{opp or '对手'}直接阻拦{protagonist or '主角'}达成本章目标——"
                    f"{str(c.get('goal') or '')[:60]}；双方正面碰撞，"
                    "主角必须当场做出取舍并付出代价")
        c["conflict"] = conflict[:240]
    if not str(c.get("turn") or "").strip():
        c["turn"] = f"局面在章末反转：{opp or '对手'}亮出准备好的后手，主角的初版方案失效"
    if not str(c.get("payoff") or "").strip():
        c["payoff"] = "兑现上一章埋下的线索，让本章行动有前因可循"
    if not str(c.get("cliffhanger") or "").strip():
        c["cliffhanger"] = f"章末钩子：{opp or '对手'}抛出一个让{protagonist or '主角'}无法回避的新麻烦"
    # ---- cast：至少 2 人且主角必须在场
    cast = [str(x).strip() for x in (c.get("cast") or []) if str(x).strip()]
    if protagonist and protagonist not in cast:
        cast.insert(0, protagonist)
    for nm in (deuteragonist, opp):
        if nm and nm not in cast:
            cast.append(nm)
    if len(cast) < 2 and cast_facts:
        for x in cast_facts:
            if x["name"] not in cast:
                cast.append(x["name"])
            if len(cast) >= 2:
                break
    c["cast"] = cast[:8]
    # ---- locations
    locs = [str(x).strip() for x in (c.get("locations") or []) if str(x).strip()]
    if not locs:
        locs = [str(x) for x in (facts.get("locations") or [])][:4] or ["故事主场景"]
    c["locations"] = locs[:6]
    # ---- 主角行动 / 线程 / 场景链 / 时间 / 场景类型
    if not str(c.get("protagonist_action") or "").strip():
        c["protagonist_action"] = (f"{protagonist or '主角'}主动出击：围绕「{str(c.get('goal') or '')[:40]}」"
                                   "采取具体行动，逼对手当场回应")
    threads = [t for t in (c.get("threads_advance") or []) if isinstance(t, dict) and t.get("change")]
    if not threads:
        threads = [{"thread": "主线", "change": str(c.get("goal") or "")[:80], "irreversible": True}]
    if not any(t.get("irreversible") for t in threads):
        threads.append({"thread": "主线", "change": "本章推进无法撤回，局面就此改变", "irreversible": True})
    c["threads_advance"] = threads
    scenes = [s for s in (c.get("scenes") or []) if isinstance(s, dict)]
    if len(scenes) < 3:
        base = [
            {"want": f"推进「{str(c.get('goal') or '')[:30]}」的第一步", "obstacle": f"{opp or '对手'}的当面阻拦",
             "choice": "正面交锋而不是绕开", "cost": "暴露部分底牌", "outcome": "拿到局部优势",
             "value_shift": "进攻"},
            {"want": "确认关键信息", "obstacle": "信息被封锁或说谎",
             "choice": "用交换条件换真相", "cost": "欠下一个人情", "outcome": "拿到半份真相",
             "value_shift": "试探"},
            {"want": "把优势落袋", "obstacle": "对手的后手突然亮出",
             "choice": "放弃小胜保住主线的下一步", "cost": "本轮成果打折", "outcome": "埋下章末钩子",
             "value_shift": "蓄力"},
        ]
        want_keys = ("want", "obstacle", "choice", "cost", "outcome", "value_shift")
        merged = []
        for i in range(3):
            s = dict(base[i % len(base)])
            if i < len(scenes) and isinstance(scenes[i], dict):
                for k in want_keys:
                    if str(scenes[i].get(k) or "").strip():
                        s[k] = scenes[i][k]
            merged.append(s)
        c["scenes"] = merged
    stype = str(c.get("scene_type") or "").strip()
    if stype not in _v5.SCENE_TYPES:
        # 10 类轮转，天然避开「连续 3 章同场景类型」
        c["scene_type"] = _v5.SCENE_TYPES[(int(no) - 1) % len(_v5.SCENE_TYPES)]
    if not str(c.get("story_time") or "").strip():
        c["story_time"] = f"第{int(no)}日 {'上午' if no % 3 == 1 else ('下午' if no % 3 == 2 else '晚')}"
    if not int(c.get("word_target") or 0):
        c["word_target"] = int(facts.get("target_words_per_chapter") or 3000)
    if str(c.get("title") or "").strip() in ("", f"第{int(no)}章"):
        try:
            from . import longform as _lf
            row = (_lf._outline_rows(proj) or {}).get(int(no)) or {}
            if row.get("title"):
                c["title"] = str(row["title"])[:40]
        except Exception:
            pass
    c["repaired_by"] = "deterministic"
    c["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    return c


def _gate_repair_card_via_llm(proj, no, cfg, card, blocks) -> dict | None:
    """带闸门拒绝原因回喂规划师的定向章卡修补（1 次 LLM 调用；失败/超时返回 None）。

    schema 与 longform.plan_chapter_now 的输出契约一致，规划师拿到的是
    「哪几个字段被谁以什么理由拒收」，而不是盲目重生成。"""
    from . import story_kernel as _v5
    from . import longform as _lf
    try:
        card_json = json.dumps(card or {}, ensure_ascii=False)[:4000]
        directive = _v5.repair_directive_text(blocks or [])
        user = (f"全书正在写作中，请修补**第 {int(no)} 章**这张章卡（不要规划别的章）。\n"
                f"当前章卡：{card_json}\n写前闸门拒收原因：\n{directive}\n"
                '只输出修补后的完整章卡 JSON：{"title":"","goal":"","conflict":"","turn":"",'
                '"payoff":"","cliffhanger":"","cast":[],"locations":[],"scene_type":"谈判",'
                '"story_time":"第X日 上午/下午/晚","protagonist_action":"",'
                '"relationship_delta":"",'
                '"threads_advance":[{"thread":"主线/副线","change":"具体变化","irreversible":true}],'
                '"scenes":[{"want":"","obstacle":"","choice":"","cost":"","outcome":"","value_shift":""}],'
                '"engine":{"opponent":"","opponent_action":"","emotion_beat":"",'
                '"humanity_choice":"","promise_hits":[],"mystery_move":"none","title_hit":"",'
                '"elements":[]}}。所有拒收字段必须补齐且具体，不许留空、不许写「待定」。')
        out = llm.chat_json([{"role": "system", "content": "你是长篇网文的章卡修补师，只输出严格 JSON。"},
                             {"role": "user", "content": user}],
                            cfg=cfg, stage="longform_chapter", agent="planner",
                            temperature=0.4, use_cache=False)
        if not isinstance(out, dict) or not out:
            return None
        c = dict(card or {})
        for key in ("title", "goal", "conflict", "turn", "payoff", "cliffhanger",
                    "story_time", "protagonist_action", "relationship_delta"):
            val = _lf._text(out.get(key), 500)
            if val:
                c[key] = val
        for key, cap in (("cast", 8), ("locations", 6)):
            val = _lf._str_list(out.get(key), 80, cap)
            if val:
                c[key] = val
        scenes = _lf._norm_scenes(out.get("scenes"))
        if scenes:
            c["scenes"] = scenes
        threads = _lf._norm_threads(out.get("threads_advance"))
        if threads:
            c["threads_advance"] = threads
        stype = _lf._one_scene_type(out.get("scene_type"))
        if stype:
            c["scene_type"] = stype
        c["repaired_by"] = "llm_gate_repair"
        return c
    except Exception:
        return None


def _save_repaired_card(proj, no, card, via: str) -> None:
    """把修补后的章卡写回 02d-章卡.jsonl（经 longform._norm_card 规整 + 锁内原子写）。"""
    try:
        from . import longform as _lf
        cards = _lf.load_cards(proj)
        card = dict(card or {})
        card["n"] = int(no)
        card["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        cards[int(no)] = card
        _lf._write_cards(proj, cards)
    except Exception as e:
        try:
            proj.log(f"⚠️ 章卡写回失败（第{no}章，via={via}）：{e}")
        except Exception:
            pass


def _record_gate_fallback(proj, no, blocks, note: str = "") -> None:
    """降级放行留痕：v5-质量账本 + 运行日志（绝不静默）。"""
    try:
        from . import story_kernel as _v5
        rec = {"stage": "gate_fallback", "chapter": int(no),
               "blocks": [b for b in (blocks or []) if isinstance(b, dict)][:10],
               "note": note or "章卡修补两轮未过，降级放行为 legacy 章卡",
               "ts": datetime.datetime.now().isoformat(timespec="seconds")}
        with open(os.path.join(proj.path, _v5.LEDGER_FILE), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass
    try:
        codes = "、".join(str(b.get("code")) for b in (blocks or [])[:6] if isinstance(b, dict))
        proj.log(f"⚠️ 第{no}章降级放行（legacy 章卡）：闸门拒绝 {codes or '未知'}；"
                 "已记入质量账本，写后闸门仍会追责")
    except Exception:
        pass


# 降级放行的持久化登记（side-car）：02d-章卡.jsonl 经 longform._norm_card 规整时会
# 丢掉非契约字段，legacy 标记必须落在独立文件里才能跨批次生效。
_GATE_LEGACY_FILE = "v5-闸门降级.json"


def _load_gate_legacy(pdir: str) -> dict:
    d = {}
    try:
        with open(os.path.join(pdir, _GATE_LEGACY_FILE), encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = {}
    return d if isinstance(d, dict) else {}


def _mark_gate_legacy(proj, no, reason: str) -> None:
    """把某章登记为「legacy 放行」——后续批次写前闸门对该章不再拒停（确定性幂等）。"""
    try:
        d = _load_gate_legacy(proj.path)
        d[str(int(no))] = {"reason": str(reason or "")[:300],
                           "at": datetime.datetime.now().isoformat(timespec="seconds")}
        atomic_write_json(os.path.join(proj.path, _GATE_LEGACY_FILE), d)
    except Exception:
        pass


def _gate_legacy_exempt(proj, no) -> bool:
    try:
        return str(int(no or 0)) in _load_gate_legacy(proj.path)
    except Exception:
        return False


def card_gate_selfheal(proj, no, cfg, blocks, card=None, rounds: int = 2) -> dict:
    """写前闸门拒收章卡后的自愈闭环主入口。

    轮次（最多 rounds=2）：
      ① 确定性补全（零 LLM，立刻见效）：按拒收字段补 cast/locations/场景链/threads…；
      ② LLM 定向修补（拒收原因回喂规划师，1 次调用）；
    每轮后用同一套 card_lint 复检；两轮仍不过 → 降级放行 legacy 章卡并记录质量账本。
    返回 {"ok": 放行与否, "card": 最终章卡, "degraded": 是否降级, "via": 修补途径,
          "blocks": 复检后的拒绝块, "facts_fixed": 事实源修补项}。
    闸门判定本身未改（红线）：复检走的就是 story_kernel.card_lint。"""
    from . import story_kernel as _v5
    no = int(no or 1)
    facts_fixed: list = []
    try:
        _fr = repair_degenerate_facts(proj)
        facts_fixed = _fr.get("fixed") or []
    except Exception:
        pass
    facts = _v5.load_facts(proj)
    result = {"ok": False, "card": card if isinstance(card, dict) else {},
              "degraded": False, "via": "", "blocks": list(blocks or []),
              "facts_fixed": facts_fixed, "rounds": 0}
    if facts_fixed:
        try:
            proj.log("🩹 事实源退化已修补：" + "；".join(facts_fixed[:6]))
        except Exception:
            pass
    if not result["card"]:
        try:
            from . import longform as _lf
            result["card"] = (_lf.load_cards(proj) or {}).get(no) or {}
        except Exception:
            result["card"] = {}
    last_blocks = list(blocks or [])
    for r in range(1, max(1, int(rounds)) + 1):
        result["rounds"] = r
        if r == 1:
            result["card"] = _fill_card_hard_fields(proj, no, result["card"], facts,
                                                    blocks=last_blocks)
            result["via"] = "deterministic_fill"
        else:
            got = _gate_repair_card_via_llm(proj, no, cfg, result["card"], last_blocks)
            if got:
                result["card"] = got
                result["via"] = "llm_gate_repair"
            else:
                # LLM 仍不可用：再确定性兜一轮（只补上轮复检仍未过的字段）
                result["card"] = _fill_card_hard_fields(proj, no, result["card"], facts,
                                                        blocks=last_blocks)
                result["via"] = "deterministic_fill"
        _save_repaired_card(proj, no, result["card"], result["via"])
        last_blocks = _gate_card_blocks(proj, result["card"], no)
        if not last_blocks:
            result.update(ok=True, blocks=[], degraded=False)
            try:
                proj.log(f"🧭 第{no}章闸门自愈成功（{result['via']}，第 {r} 轮）："
                         f"{str(result['card'].get('goal') or '')[:60]}")
                _evt(_bkey(proj), "planner", phase="done", title=f"第{no}章章卡闸门自愈",
                     output=str(result["card"].get("goal") or "")[:120], chapter=no)
            except Exception:
                pass
            return result
        try:
            proj.log(f"⚠️ 第{no}章闸门自愈第 {r} 轮后仍拒收："
                     + "；".join(f"[{b.get('code')}]" for b in last_blocks[:6]))
        except Exception:
            pass
    # 两轮仍不过：降级放行为 legacy 章卡（记录，不静默），绝不因章卡卡死停整批
    result["card"]["v5_legacy_fallback"] = True
    result["card"]["legacy_reason"] = "；".join(f"[{b.get('code')}] {b.get('message')}" for b in last_blocks[:6])[:300]
    result["card"]["repaired_by"] = (result["card"].get("repaired_by") or "") + "+legacy_fallback"
    _save_repaired_card(proj, no, result["card"], "legacy_fallback")
    _mark_gate_legacy(proj, no, result["card"]["legacy_reason"])
    _record_gate_fallback(proj, no, last_blocks, note="章卡闸门自愈两轮未过，降级放行")
    result.update(ok=True, degraded=True, blocks=last_blocks)
    try:
        _evt(_bkey(proj), "planner", phase="warn", title=f"第{no}章章卡降级放行",
             output=result["card"].get("legacy_reason") or "", chapter=no, level="warn")
    except Exception:
        pass
    return result


def _ensure_card_planned(proj, no, tries: int = 2) -> bool:
    """临写前最后一道规划闸门：章卡是占位卡就补一张真卡。

    长篇跑偏的真正病根不是「重规划不够勤」，而是**没有大纲也照写**：滚动规划窗口
    一旦 LLM 返回空，就会用弧目标套话兜底生成占位卡，之后几十章全靠模型自由发挥
    （《入赘三年》第41–50 章实证：conflict 全空，写到 90 章已成高维科幻）。
    这里在动笔前把该章补实；补不出来就大声告警，让问题在日志里可见，而不是静默跑偏。
    """
    cfg, lf = _longform_cfg(proj)
    if not lf.get("enabled", True):
        return True
    # v5.5.1：已有 legacy 放行登记的章不再重复补规划/自愈（幂等，防每批空烧 LLM）
    try:
        from . import story_kernel as _v5x
        if _v5x.enabled(proj) and _gate_legacy_exempt(proj, no):
            return True
    except Exception:
        pass
    try:
        from . import longform as _lf
        cards = _lf.load_cards(proj)
        card = cards.get(int(no))

        def _v5_card_ok(c):
            # v5 新项目：旧占位卡即使有 goal，也可能缺 cast/locations/场景链，
            # 必须用质量内核同一套 card_lint 判定，不能只看 goal/conflict。
            try:
                from . import story_kernel as _v5
                if _v5.enabled(proj):
                    return not [x for x in _v5.card_lint(proj, c, int(no), cards)
                                if x.get("level") == "block"]
            except Exception:
                return True
            return True

        if card and not _lf.card_is_placeholder(card):
            if _v5_card_ok(card):
                return True
            proj.log(f"🧭 第{no}章章卡是旧版占位结构，按 v5 契约补全…")
        for i in range(max(1, tries)):
            got = _lf.plan_chapter_now(proj, int(no), cfg, reason="before_write")
            if isinstance(got, dict) and got and not _lf.card_is_placeholder(got):
                if not _v5_card_ok(got):
                    proj.log(f"⚠️ 第{no}章补规划第 {i + 1} 次：章卡仍缺 v5 硬字段")
                    continue
                proj.log(f"🧭 第{no}章补出真章卡：《{got.get('title') or ''}》"
                         f"（目标：{str(got.get('goal') or '')[:40]}…）")
                _evt(_bkey(proj), "planner", phase="done", title=f"第{no}章临写补规划",
                     output=str(got.get("goal") or "")[:120], chapter=int(no))
                return True
            proj.log(f"⚠️ 第{no}章补规划第 {i + 1} 次未成功（章卡仍缺本章目标/冲突）")
        # v5.5.1：常规补规划两轮失败 → 进入章卡闸门自愈闭环（确定性补全 → LLM 定向
        # 修补[拒绝原因回喂] → 降级放行 legacy），绝不因章卡卡死停止整批。
        # 闸门判定本身一行未改（红线）：这里只是给拒收结果加了「修补/降级」出口。
        try:
            from . import story_kernel as _v5m
            if _v5m.enabled(proj):
                cards = _lf.load_cards(proj)
                _card0 = cards.get(int(no)) or {}
                _blocks = [x for x in _v5m.card_lint(proj, _card0, int(no), cards)
                           if x.get("level") == "block"]
                if not _blocks and _lf.card_is_placeholder(_card0):
                    _blocks = [{"level": "block", "code": "V5C01", "message":
                                "goal 是占位套话，不是一句话目标", "chapter": int(no)}]
                if _blocks:
                    _heal = card_gate_selfheal(proj, int(no), cfg, _blocks, card=_card0)
                    if _heal.get("ok"):
                        if _heal.get("degraded"):
                            proj.log(f"⚠️ 第{no}章章卡两轮修补未过，已降级放行（legacy），本批继续")
                        return True
        except Exception as e:
            proj.log(f"⚠️ 章卡闸门自愈异常：{e}")
        proj.log(f"⛔ 第{no}章没有可用章卡（缺目标/冲突），已跳过该章——"
                 f"请在「规划」里重建本章或检查模型可用性")
        _evt(_bkey(proj), "planner", phase="warn", title=f"第{no}章缺章卡，已跳过",
             output="章卡无本章目标/冲突，未动笔", chapter=int(no), level="warn")
        return False
    except Exception as e:
        proj.log(f"⚠️ 章卡体检异常（继续写）：{e}")
        return True


def _maybe_replan(proj, next_no):
    """每 N 章 / 弧卷边界 / 伏笔逾期时，滚动规划未来窗口的章卡。"""
    cfg, lf = _longform_cfg(proj)
    if not lf.get("enabled", True):
        return
    try:
        from . import longform as _lfmod
        need, reason = _lfmod.should_replan(proj, next_no, cfg)
        if not need:
            return
        with _LF_GUARD_LOCK:
            if _LF_GUARD.get(proj.path, 0) >= next_no:
                return
            _LF_GUARD[proj.path] = next_no
        window = max(4, int(cfg.get("window_chapters") or lf.get("window_chapters") or 12))
        start, end = int(next_no), int(next_no) + window - 1
        proj.log(f"🧭 滚动重规划：{reason}（第{start}–{end}章）")
        res = _lfmod.plan_window(proj, start, end, reason=reason)
        if isinstance(res, dict) and res.get("updated"):
            proj.log(f"🧭 已更新 {res['updated']} 张章卡（{res.get('source')}）")
    except Exception as e:
        with _LF_GUARD_LOCK:
            if _LF_GUARD.get(proj.path) == next_no:
                _LF_GUARD.pop(proj.path, None)
        try:
            proj.log(f"⚠️ 滚动重规划失败（继续按现有规划写）：{e}")
        except Exception:
            pass


def _audit_at_boundary(proj, cfg, no):
    """弧/卷收束时做确定性体检，把问题写进 22-规划体检.json，供下一轮重规划参考。"""
    lf = (cfg or {}).get("longform") if isinstance((cfg or {}).get("longform"), dict) else None
    lf = lf or (_cfg_defaults().get("longform") or {})
    if not lf.get("enabled", True):
        return
    try:
        from . import longform as _lfmod
        plan = _lfmod.ensure_plan(proj) or {}
        no = int(no)
        vol_end = None
        arc_end = None
        for v in plan.get("volumes") or []:
            if not isinstance(v, dict):
                continue
            if int(v.get("end_chapter") or 0) == no:
                vol_end = int(v.get("no") or 0)
            for a in v.get("arcs") or []:
                if isinstance(a, dict) and int(a.get("end_chapter") or 0) == no:
                    arc_end = int(a.get("no") or 0)
        if vol_end:
            scope, issues = f"volume:{vol_end}", _lfmod.audit_volume(proj, vol_end)
        elif arc_end:
            scope, issues = f"arc:{arc_end}", _lfmod.audit_arc(proj, arc_end)
        else:
            return
        total = int((plan.get("scale") or {}).get("chapters") or 0)
        if total and no >= total:
            scope = "book"
            issues = _lfmod.audit_book(proj) or issues
        if issues:
            proj.log(f"🩺 规划体检（{scope}）：{len(issues)} 项待关注，已记录")
            atomic_write_json(os.path.join(proj.path, "22-规划体检.json"),
                              {"at": datetime.datetime.now().isoformat(),
                               "scope": scope, "chapter": no, "issues": issues[:50]})
    except Exception as e:
        try:
            proj.log(f"⚠️ 规划体检失败（不阻断）：{e}")
        except Exception:
            pass


def _index_chapter_continuity(proj, ch, cfg):
    """成章定稿后写状态库：摘要/伏笔/知情范围；参考重合只告警。绝不阻断成章。"""
    lf = (cfg or {}).get("longform") if isinstance((cfg or {}).get("longform"), dict) else None
    lf = lf or (_cfg_defaults().get("longform") or {})
    if not lf.get("enabled", True):
        return
    no = ch["chapterNumber"]
    fp = _chapter_file_path(proj, ch)
    if not os.path.exists(fp):
        return
    try:
        text = open(fp, encoding="utf-8").read()
    except OSError:
        return
    try:
        from . import longform as _lfmod
        res = _lfmod.summarize_and_extract(proj, no, _strip_chatter(text), cfg)
        proj.log(f"🧠 第{no}章连续性入库：摘要 {len(res.get('summary') or '')} 字，"
                 f"伏笔操作 {len(res.get('foreshadow_ops') or [])} 条，"
                 f"问题 {len(res.get('issues') or [])} 条")
    except Exception as e:
        proj.log(f"⚠️ 第{no}章连续性提取失败（不阻断）：{e}")
    try:
        from . import references as _refs
        ids = _refs.project_ref_ids(os.path.basename(proj.path))
        if ids:
            ov = _refs.overlap_check(text, ids)
            if ov.get("matches"):
                proj.log(f"⚠️ 第{no}章与参考资料存在 {len(ov['matches'])} 处长句重合，建议改为转述")
    except Exception:
        pass
    _audit_at_boundary(proj, cfg, no)


# ---------- v2.3.0：里程碑标题回流（基于已成稿内容再生成书名候选） ----------
TITLE_CANDIDATES_FILE = "05-标题候选.json"   # 与另一 Agent 的接口约定文件名
_TITLE_MILESTONE_STEP = 10                    # 每累计完成 10 章触发一次
_TITLE_CAP = 20                               # 候选封顶条数


def _recent_chapter_digests(proj, k=3) -> str:
    """取最近 k 章的成稿摘要（供标题回流的提示词）；来自 longform 的章摘要账本，缺失则空串。"""
    try:
        from . import longform as _lf
        rows = _lf._load_chapter_summaries(proj) or {}
        out = []
        for n in sorted(rows, reverse=True)[:k]:
            sm = (rows[n] or {}).get("summary") if isinstance(rows[n], dict) else ""
            if sm:
                out.append(f"第{n}章：{str(sm)[:200]}")
        return "\n".join(reversed(out))
    except Exception:
        return ""


def _gen_milestone_titles(proj, plan, cfg):
    """基于大纲摘要 + 最近 3 章成稿摘要，让 LLM 给出 3 个更贴合已成稿、更能抓读者的书名候选。
    走 llm.chat_json（与 gen_titles 内部同一风格，但能吃进真实成稿内容，更贴合'基于实际写出的内容'）。
    返回 [{title, technique, why}]；解析不出返回 []（异常由上层 _maybe_backflow_titles 兜住）。"""
    outline = ""
    try:
        op = os.path.join(proj.path, "01-大纲.md")
        if os.path.exists(op):
            outline = open(op, encoding="utf-8").read()[:1200]
    except OSError:
        outline = ""
    digests = _recent_chapter_digests(proj)
    sys_p = (
        "你是「一幕·一幕·YIMU 神笔」的书名策划。这本书已在连载，请基于【已实际成稿】的内容（不是仅凭初始设定），"
        "再想 3 个更贴合已成稿卖点/爽点、更能抓住读者的书名。每个书名注明所用技巧与一句话理由。"
        '严格输出 JSON：{"titles":[{"title":..,"technique":..,"why":..}]}。只输出 JSON。')
    user_p = (
        f"【初始配置】{json.dumps({k: cfg.get(k) for k in ('genre','idea','conflict','protagonist','theme','tone') if cfg.get(k)}, ensure_ascii=False)}\n"
        f"【大纲摘要】\n{outline or '（无）'}\n"
        f"【最近成稿摘要】\n{digests or '（暂无摘要，按大纲与配置给名）'}\n"
        "【要求】结合上面已成稿剧情给出 3 个书名，比初始候选更抓读者。")
    out = llm.chat_json([{"role": "system", "content": sys_p},
                         {"role": "user", "content": user_p}], cfg=cfg, stage="planning")
    titles = out.get("titles") if isinstance(out, dict) else None
    if not isinstance(titles, list):
        return []
    res = []
    for t in titles[:3]:
        if isinstance(t, dict) and str(t.get("title") or "").strip():
            res.append({"title": str(t["title"]).strip(),
                        "technique": str(t.get("technique") or "").strip(),
                        "why": str(t.get("why") or "").strip()})
    return res


def _append_title_candidates(proj, items) -> int:
    """把 items 追加进 <作品目录>/05-标题候选.json；按 title 去重、封顶 _TITLE_CAP 条。返回实际新增条数。
    契约格式（与另一 Agent 一字不差）：{"updated_at":..., "items":[{"title","technique","why","at"}]}。"""
    fp = os.path.join(proj.path, TITLE_CANDIDATES_FILE)
    existing = []
    if os.path.exists(fp):
        try:
            loaded = json.load(open(fp, encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = [x for x in (loaded.get("items") or []) if isinstance(x, dict)]
        except Exception:
            existing = []
    seen = {str(x.get("title") or "").strip() for x in existing}
    now = datetime.datetime.now().isoformat(timespec="seconds")
    added = 0
    for it in items or []:
        title = str(it.get("title") or "").strip()
        if not title or title in seen:
            continue
        existing.append({"title": title, "technique": it.get("technique", ""),
                         "why": it.get("why", ""), "at": now})
        seen.add(title)
        added += 1
    doc = {"updated_at": now, "items": existing[-_TITLE_CAP:]}
    atomic_write_json(fp, doc)
    return added


# ---------- v3.1.0：章名回流（默认“第N章”的章写完/里程碑时起真名） ----------

def _set_chapter_title(proj, no, title):
    """回填章名：计划 + 章节文件头 + 02d 章卡 + 规范文件名（v5.1 起 filePath 跟随计划）。
    旧文件改名前后会先复制到 .versions/chNNN，版本/快照仍可回溯。"""
    title = re.sub(r'[\\/:*?"<>|\n\r]', "", str(title or "").strip())[:16]
    if not title:
        return False
    ch = None
    with proj.lock:
        plan = proj.plan() or {}
        ch = next((c for c in (plan.get("chapters") or []) if c.get("chapterNumber") == no), None)
        if not ch:
            return False
        old = ch.get("title") or ""
        if old == title:
            return False
        ch["title"] = title
        proj.save_plan(plan)
    # 章节文件头：# 第NN章 旧名 → 新名
    try:
        fp = _chapter_file_path(proj, ch)
        if fp and os.path.exists(fp):
            head = f"# 第{no:02d}章 "
            txt = open(fp, encoding="utf-8").read()
            if txt.startswith(head):
                rest = txt.split("\n", 1)
                new_head = f"# 第{no:02d}章 {title}"
                open(fp, "w", encoding="utf-8").write(new_head + ("\n" + rest[1] if len(rest) > 1 else "\n"))
    except Exception:
        pass
    # 02d 章卡标题同步（best-effort，失败不影响计划）
    try:
        from . import longform as _lf
        cards_fp = os.path.join(proj.path, "02d-章卡.jsonl")
        if os.path.exists(cards_fp):
            lines = [l for l in open(cards_fp, encoding="utf-8").read().splitlines() if l.strip()]
            changed = False
            out = []
            for l in lines:
                try:
                    d = json.loads(l)
                except Exception:
                    out.append(l); continue
                if d.get("n") == no and d.get("title") != title:
                    d["title"] = title
                    changed = True
                out.append(json.dumps(d, ensure_ascii=False))
            if changed:
                atomic_write_text(cards_fp, "\n".join(out) + "\n")
    except Exception:
        pass
    # v5.1：计划标题是唯一事实源；改名后同步文件名/正文 H1，避免三套标题漂移。
    try:
        chapter_identity.sync_project(proj, rename=True, persist=True)
    except Exception:
        pass
    return True


def _is_default_title(t):
    return bool(re.fullmatch(r"第\d+章", (t or "").strip()))


def _name_chapter(proj, no, digest):
    """写完一章后用本章摘要起 4-8 字章名（已有真名则跳过）。零额外读盘：digest 来自 chapter_meta。"""
    try:
        if not digest or len(digest) < 20 or not _cfg_defaults().get("chapter_naming", True):
            return
        plan = proj.plan() or {}
        ch = next((c for c in (plan.get("chapters") or []) if c.get("chapterNumber") == no), None)
        if not ch or not _is_default_title(ch.get("title")):
            return
        # v5.9.0 死规律：章名生成也必须用本书绑定模型——cfg 传 plan.config（含 _provider_id/_model）
        out = llm.chat_json(
            [{"role": "system",
              "content": "给小说章节起名。根据本章摘要输出 4-8 字章名，像实体书目录那样有信息量与悬念，"
                         "不剧透结局，不要出现“第X章”字样或书名号。只输出 JSON：{\"title\": \"...\"}"},
             {"role": "user", "content": str(digest)[:600]}],
            cfg=plan.get("config") if isinstance(plan.get("config"), dict) else None,
            stage="naming")
        t = str((out or {}).get("title") or "").strip()
        if t and _set_chapter_title(proj, no, t):
            proj.log(f"🏷️ 第{no}章定名「{t}」")
    except Exception:
        pass


def _backfill_chapter_names(proj, limit=10):
    """里程碑批量回填：把仍是默认标题的已完成章，用 21-章摘要.jsonl 批量起名（1 次 LLM 调用）。"""
    try:
        plan = proj.plan() or {}
        todo = [c for c in (plan.get("chapters") or [])
                if c.get("status") == "completed" and _is_default_title(c.get("title"))][:limit]
        if not todo:
            return 0
        summaries = {}
        fp = os.path.join(proj.path, "21-章摘要.jsonl")
        if os.path.exists(fp):
            for line in open(fp, encoding="utf-8"):
                try:
                    d = json.loads(line)
                    summaries[d.get("n")] = d.get("summary") or ""
                except Exception:
                    pass
        items = [{"no": c["chapterNumber"], "summary": (summaries.get(c["chapterNumber"]) or "")[:300]}
                 for c in todo]
        items = [i for i in items if i["summary"]]
        if not items:
            return 0
        out = llm.chat_json(
            [{"role": "system",
              "content": "给下列小说章节各起一个 4-8 字章名，像实体书目录那样有信息量与悬念，不剧透结局。"
                         '只输出 JSON：{"names":[{"no":1,"title":"..."},...]}，no 必须与输入一致。'},
             {"role": "user", "content": json.dumps(items, ensure_ascii=False)}],
            cfg=(plan.get("config") or {}) if isinstance(plan.get("config"), dict) else None,
            stage="naming")
        n = 0
        for it in (out or {}).get("names") or []:
            try:
                if _set_chapter_title(proj, int(it.get("no") or 0), str(it.get("title") or "")):
                    n += 1
            except (TypeError, ValueError):
                continue
        if n:
            proj.log(f"🏷️ 章名回填：{n} 章定名")
        return n
    except Exception as e:
        try:
            proj.log(f"⚠️ 章名回填失败（不阻断写作）：{e}")
        except Exception:
            pass
        return 0


def _maybe_backflow_titles(proj, ch_no=None):
    """v2.3.0 任务一挂点：每累计完成 10 章触发一次标题回流，追加 3 个更贴合的书名候选。
    用 plan['meta']['title_milestone'] 记录上次回流时的里程碑（10 的整数倍）；在 proj.lock 内读改写，
    先把里程碑推到位再生成，并行 worker 下不会双跑。全流程防御：任何异常都不抛出、不中断写作。"""
    try:
        with proj.lock:
            plan = proj.plan() or {}
            done = sum(1 for c in (plan.get("chapters") or []) if c.get("status") == "completed")
            target = (done // _TITLE_MILESTONE_STEP) * _TITLE_MILESTONE_STEP
            meta = plan.setdefault("meta", {})
            last = int(meta.get("title_milestone") or 0)
            if target <= 0 or target <= last:
                return None
            meta["title_milestone"] = target
            proj.save_plan(plan)
        cfg = plan.get("config") if isinstance(plan.get("config"), dict) else {}
        items = _gen_milestone_titles(proj, plan, cfg)
        if not items:
            return None
        added = _append_title_candidates(proj, items)
        if added:
            proj.log(f"📚 新增 {added} 个标题候选（第{target}章里程碑）")
        _backfill_chapter_names(proj)   # v3.1.0：里程碑同时批量回填默认章名
        return added
    except Exception as e:
        try:
            proj.log(f"⚠️ 标题候选回流失败（不阻断写作）：{e}")
        except Exception:
            pass
        return None


def _parallel_role_label(proj, wid):
    """本书绑定的创作岗位轮流署名（Agent#1（作家）），未绑定返回空。v4.16.6。"""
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


def _write_loop_parallel(proj, n_workers=5, rounds=None):
    """v0.6 B：单本书内 N 个 worker 分章齐写（工作窃取）——薄壳。
    v4.24.16：纳入 _acq_book 同书串行——此前只串行了 重写/门禁，并行写作与它们
    同时落到同一本书时（如「继续」触发的并行写作 + 用户手动改写）会并发写章节文件。
    锁在调用期获取（_acq_book 定义在本文件后部，装饰器会在 import 期求值所以不能用）。"""
    return _write_loop_parallel_locked(os.path.basename(proj.path), proj,
                                       n_workers=n_workers, rounds=rounds)


def _write_loop_parallel_locked(key, proj, n_workers=5, rounds=None):
    with _acq_book(key):
        # v5.3.0：并行分章与串行 _write_loop 同口径——批次启动冻结提示词生效版本，
        # 运行中用户改提示词不串批次；thaw 在 finally，异常路径也解冻（引用计数可嵌套）。
        try:
            prompts_store.freeze()
        except Exception:
            pass
        try:
            return _write_loop_parallel_body(proj, n_workers=n_workers, rounds=rounds)
        finally:
            try:
                prompts_store.thaw()
            except Exception:
                pass


def _write_loop_parallel_body(proj, n_workers=5, rounds=None):
    """v0.6 B：单本书内 N 个 worker 分章齐写（工作窃取）。
    先熔炼『总架构』，各 worker 领 1..N 章，写完一个立即取下一未完成章；
    真 LLM 并发由 providers.ConcurrencyGuard 兜底防 429。
    v4.16.6：rounds=每岗位写几轮（总量=岗位数×轮数，写满即停）；启动时清残留暂停位
    （此前 batch 停止置 meta.paused 后，分章齐写会被 is_paused 立即打断——Windows 实证）。"""
    _p0 = proj.plan()
    if _p0:
        _p0.setdefault("meta", {})["paused"] = False
        if _p0.get("status") == "paused":
            _p0["status"] = "in_progress"
        proj.save_plan(_p0)
    n_workers = max(1, int(n_workers or 5))
    llm.book(os.path.basename(proj.path), "writing")   # v2.9.0 修复：并行模式下主线程（蓝图/规划）token 也要归集到书
    ensure_blueprint(proj)                       # 写任何一章前先读总架构
    _ensure_layered_plan(proj)
    plan = _ensure_writable_plan(proj)
    if not plan:
        return
    plan["status"] = "in_progress"; proj.save_plan(plan)
    # v2.5.4：检查标记 completed 但实际无内容/内容过短的章节，重置为 pending
    _reset = []
    for c in plan["chapters"]:
        if c.get("status") == "completed":
            fp = _chapter_file_path(proj, c)
            has_content = False
            if fp and os.path.exists(fp):
                try:
                    txt = open(fp, encoding="utf-8").read()
                    wc = len(txt.replace(" ", "").replace("\n", ""))
                    has_content = wc >= 200
                except Exception:
                    has_content = False
            if not has_content:
                c["status"] = "pending"
                _reset.append(c.get("chapterNumber"))
    if _reset:
        proj.save_plan(plan)
        proj.log(f"🔧 检测到 {_reset} 章标记完成但无实际内容，已重置为待写")
    _start_done = sum(1 for c in plan["chapters"] if c.get("status") == "completed")
    _total_limit = (n_workers * int(rounds)) if rounds else None
    pend = [c.get("chapterNumber") for c in plan["chapters"] if c.get("status") != "completed"]
    if not pend:
        proj.log("ℹ️ 所有章节均已完成且有内容，无需并行创作")
        plan["status"] = "completed"; proj.save_plan(plan)
        return
    proj.log(f"📋 待写章节 {len(pend)} 章：{pend[:10]}{'…' if len(pend) > 10 else ''}")
    # v4.21.0：创作事件——并行分章创作启动（多作家分身可视化）
    _evt(_bkey(proj), "system", phase="start", title="并行分章创作",
         output=f"待写 {len(pend)} 章 · {n_workers} 个作家分身")
    q = queue.Queue()
    for n in pend:
        q.put(n)
    min_words = plan.get("minWordsPerChapter", 3000)
    done_log = []

    def _worker(wid):
        # v2.9.0 修复：worker 是新线程，threading.local 不继承——不打标记的话
        # 并行模式的写作 token 全部漏记（usage.json 少计 + 每章 token 无法归集）
        llm.book(os.path.basename(proj.path), "writing")
        deferred = []   # v4.8.0：前一章未完成的章先搁置，队列空了再回来领（半序依赖）
        while True:
            if is_paused(proj):
                break
            if _total_limit:
                _p2 = proj.plan() or {}
                _done_now = sum(1 for c in (_p2.get("chapters") or []) if c.get("status") == "completed")
                if _done_now - _start_done >= _total_limit:
                    proj.log(f"⏸ 本轮已完成 {_done_now - _start_done} 章（{n_workers} 岗位 × {rounds} 轮），停在当前进度。")
                    _p2["status"] = "paused"
                    proj.save_plan(_p2)
                    return
            _msg = budget_blocked(proj)
            if _msg:
                _pause_for_budget(proj, _msg)
                break
            try:
                no = q.get_nowait()
            except queue.Empty:
                if deferred:
                    for d in sorted(deferred):
                        q.put(d)
                    deferred.clear()
                    continue
                break
            if no and no > 1:
                prev_done = False
                try:
                    _p = proj.plan() or {}
                    for _c in _p.get("chapters") or []:
                        if _c.get("chapterNumber") == no - 1:
                            _fp = _chapter_file_path(proj, _c)
                            prev_done = bool(_fp and os.path.exists(_fp))
                            break
                except Exception:
                    prev_done = True
                if not prev_done:
                    deferred.append(no)   # 上一章还没写出来：先搁置，防止「前情为空」撞车
                    continue
            p = proj.plan()
            ch = next((c for c in p["chapters"] if c.get("chapterNumber") == no), None)
            if not ch:
                q.task_done(); continue
            try:
                proj.log(f"🧵 Agent#{wid}{_parallel_role_label(proj, wid)} 领第{no}章（总架构已注入，写完立即取下一章）")
                _maybe_replan(proj, no)
                # v4.22.2：占位卡不许硬写（并行路径同样闸门，防长篇跑偏）
                if not _ensure_card_planned(proj, no):
                    q.task_done()
                    continue
                _write_chapter(proj, ch, min_words, 3)   # 内部 LLM 走 ConcurrencyGuard
            except llm.BudgetExceeded as e:
                _pause_for_budget(proj, str(e))
                break
            except Exception as e:
                proj.log(f"⚠️ Agent#{wid} 第{no}章异常：{e}")
                _evt(_bkey(proj), "writer", phase="warn", title=f"写第{no}章异常",
                     output=str(e)[:120], chapter=no)
            q.task_done()
    threads = [threading.Thread(target=_worker, args=(i,), daemon=True) for i in range(1, n_workers + 1)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if is_paused(proj):
        p = proj.plan(); p["status"] = "paused"; proj.save_plan(p)
        proj.log("⏸ 并行写作已暂停（点「▶ 继续」恢复剩余章）")
        _evt(_bkey(proj), "system", phase="warn", title="并行分章创作",
             output="已暂停（点「继续」恢复剩余章）")
        return
    _validate_and_finish(proj)
    proj.log(f"🧵 并行写作完成（{n_workers} 个 Agent，总架构对齐）")
    _evt(_bkey(proj), "system", phase="done", title="并行分章创作",
         output=f"{n_workers} 个分身完工 · 交全书终审")
    _skeleton_refresh(os.path.basename(proj.path))   # v0.9.0：并行写完 → 刷新写作骨架

# v0.6 B 起：让 _write_chapter 的『领章/完成』在并行下不互踩 —— 由 providers.ConcurrencyGuard 限真 LLM 并发；
# 章状态落盘仍走 proj.save_plan（各 worker 写不同章文件；plan 更新按章号区分，末尾 _validate 汇总）。


def _ch_review_ctx(proj, ch_no):
    """给 chapter_review 的参照上下文（文风基准节选 + 人物档案节选 + 上一章尾）。"""
    def _rf(f):
        p = os.path.join(proj.path, f)
        return open(p, encoding="utf-8").read() if os.path.exists(p) else ""
    style = _rf("03-文风基准.md")[:1500]
    chars = _rf("00-人物档案.md")[:1500]
    chs = proj.plan().get("chapters", [])
    prev = ""
    if ch_no > 1 and ch_no - 1 < len(chs):
        pp = chs[ch_no - 2].get("filePath", "")
        if pp and os.path.exists(os.path.join(proj.path, pp)):
            prev = open(os.path.join(proj.path, pp), encoding="utf-8").read()[-800:]
    return (f"【文风基准节选】\n{style or '（无）'}\n【人物档案节选】\n{chars or '（无）'}\n"
            f"【上一章尾】\n{prev or '（第1章，无）'}")

def score_chapter(proj, ch_no):
    """评单章 0-100，写 meta.chapter_scores，返回 total（None=无法评）。"""
    chs = proj.plan().get("chapters", [])
    ch = next((c for c in chs if c.get("chapterNumber") == ch_no), None)
    if not ch:
        return None
    fp = os.path.join(proj.path, ch.get("filePath", ""))
    if not os.path.exists(fp):
        return None
    body = open(fp, encoding="utf-8").read()
    cfg = proj.plan().get("config") or {}
    llm.book(os.path.basename(proj.path), "review")           # 评分 token 归集
    _t0 = time.perf_counter()   # v4.21.0：评分耗时（创作事件 ms）
    _ctx_txt = _ch_review_ctx(proj, ch_no)
    try:
        # v4.21.0：key/chapter_no 为 chapter_review 新增可选埋点参数；
        # 旧签名/测试替身不识别时回落旧调用（保证评分主流程永不被埋点破坏）。
        r = workflow.chapter_review(body, cfg, _ctx_txt,
                                    key=os.path.basename(proj.path), chapter_no=ch_no,
                                    director=_director_brief(proj, ch_no))
    except TypeError:
        r = workflow.chapter_review(body, cfg, _ctx_txt)
    total = workflow.score_dimensions(r.get("scores")) if r else None
    if total is not None:   # v4.21.0：评分成功 → 创作事件（百分制）
        _evt(os.path.basename(proj.path), "reviewer", phase="done", title=f"第{ch_no}章评分",
             output=f"{total} 分", chapter=ch_no, ms=int((time.perf_counter() - _t0) * 1000))
    # v4.33.9：语义哨兵——评分时顺带报与前文矛盾/未登记名词/复述前情（零额外调用）
    for _c in ((r.get("conflicts") if r else None) or [])[:3]:
        proj.log(f"🧭 第{ch_no}章语义哨兵：{str(_c)[:90]}")
    with proj.lock:   # v0.6 B：并行写作下 meta.chapter_scores 读改写原子化
        plan = proj.plan()
        if not isinstance(plan.get("meta"), dict):
            plan["meta"] = {}
        cs = plan["meta"].setdefault("chapter_scores", {})
        pl = _pass_line()
        _body_sha = hashlib.sha1(
            _clean_chapter_text(body).encode("utf-8", "replace")).hexdigest()
        cs[str(ch_no)] = {"score": total, "dims": r.get("scores", {}) if r else {},
                          "weak": (r.get("weak", []) if r else []), "verdict": (r.get("verdict", "") if r else ""),
                          "evidence": (r.get("evidence") or [])[:6] if r else [],
                          "conflicts": (r.get("conflicts") or [])[:6] if r else [],
                          "sha": _body_sha,
                          "status": "unscored" if total is None else ("pass" if total >= pl else "below"),
                          "ts": int(datetime.datetime.now().timestamp())}
        proj.save_plan(plan)
    return total

_RW_GUARD_FILE = "重写保护.json"
_RW_GUARD_LOCK = threading.RLock()


def _sha_text(t: str) -> str:
    import hashlib
    return hashlib.sha1((t or "").encode("utf-8", "replace")).hexdigest()[:16]


def _guard_path(proj) -> str:
    return os.path.join(proj.path, _RW_GUARD_FILE)


def _guard_load(proj) -> dict:
    try:
        with open(_guard_path(proj), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _guard_save(proj, d: dict) -> None:
    with _RW_GUARD_LOCK:
        try:
            if d:
                atomic_write_json(_guard_path(proj), d)
            elif os.path.exists(_guard_path(proj)):
                os.remove(_guard_path(proj))
        except Exception:
            pass


def _guard_set(proj, no: int, orig: str, candidate: str) -> None:
    """新稿落盘前记下「改前原文 + 新稿指纹」：评分中途崩溃也能还原。"""
    d = _guard_load(proj)
    d[str(int(no))] = {"orig": orig or "", "sha": _sha_text(candidate), "state": "scoring",
                       "ts": int(time.time())}
    _guard_save(proj, d)


def _guard_drop(proj, no: int) -> None:
    d = _guard_load(proj)
    d.pop(str(int(no)), None)
    _guard_save(proj, d)


def recover_pending_rewrites(proj, ch_no=None) -> int:
    """恢复上次「新稿已落盘、评分还没回来」时中断的章节：没验证过的稿子不留在书里。"""
    d = _guard_load(proj)
    if not d:
        return 0
    plan = proj.plan() or {}
    chmap = {int(c.get("chapterNumber") or 0): c for c in (plan.get("chapters") or [])}
    restored = 0
    for k, ent in list(d.items()):
        try:
            no = int(k)
        except (TypeError, ValueError):
            d.pop(k, None)
            continue
        if ch_no and no != int(ch_no):
            continue
        orig = str(ent.get("orig") or "")
        ch = chmap.get(no)
        fp = os.path.join(proj.path, ch.get("filePath") or "") if ch else ""
        cur = ""
        try:
            if fp and os.path.exists(fp):
                cur = open(fp, encoding="utf-8").read()
        except OSError:
            cur = ""
        if orig and cur and _sha_text(cur) == ent.get("sha"):
            try:
                atomic_write_text(fp, orig)
                proj.log(f"🛟 第{no}章上次重写在评分中途中断，已还原改前原文")
                restored += 1
            except Exception:
                continue   # 还原失败就保留标记，下次再试
        d.pop(k, None)
    _guard_save(proj, d)
    return restored


def _engine_directives(proj, ch_no, body, cfg=None, limit=6):
    """把本章的引擎对账 + 工艺告警翻成改写要求（零 token 生成，写进重写提示）。"""
    out = []
    try:
        from . import engine_check, craft_check, canon, longform, state
        cards = longform.load_cards(proj)
        motifs = canon.title_motifs(canon.book_title(proj))
        try:
            opps = engine_check.opponent_names(state.load(proj.path))
        except Exception:
            opps = []
        for f in engine_check.check_chapter(body or "", ch_no, cards.get(ch_no) or {},
                                            motifs, opps):
            if f.get("level") in ("high", "warn") or f.get("code") in ("E03", "E04", "E06"):
                out.append(f"【{f['code']}】{f.get('message')}")
        for f in craft_check.check_chapter(body or "", n=ch_no, cfg=cfg or {}):
            if f.get("gate") in ("C24", "C15") or f.get("severity") == "block":
                out.append(f"【{f['gate']}】{f.get('message')}")
    except Exception:
        pass
    return out[:limit]


def _auto_rewrite_chapter(proj, ch_no, max_rounds=None, pass_line=None, extra_dims=None, skip_deslop=False):
    """低于线就局部重写该章（weak 维度当要求）→ 重评，最多 max_rounds 次。返回最终分。
    v4.20：skip_deslop=True 供 _write_chapter 在「去味必跑」拆出后复用（避免同章 deslop 两次）；
    改写师（rewriter）被停用时跳过重写轮（评分也会因 reviewer 停用得 None 而自然跳过）。"""
    plan = proj.plan()
    d = _cfg_defaults()
    if max_rounds is None:
        max_rounds = int(d.get("max_ch_rounds", 2))
    if pass_line is None:
        pass_line = _pass_line()
    chs = plan.get("chapters", [])
    ch = next((c for c in chs if c.get("chapterNumber") == ch_no), None)
    if not ch:
        return None
    fp = os.path.join(proj.path, ch.get("filePath", ""))
    recover_pending_rewrites(proj, ch_no)   # 上次评分中途中断 → 先还原，绝不在坏稿上叠加
    # 先记一个基线分（原章），重写只保留「真的更高分」，避免 LLM 评分波动把章节改坏
    base_score = score_chapter(proj, ch_no)
    orig_body = open(fp, encoding="utf-8").read()
    versions.snapshot(proj.path, ch_no, orig_body, label="自动重写前")
    if not skip_deslop:
        # deslop 定点去味（规则层定位 + LLM 最小改法；LLM 失败自动保留原文）
        try:
            ds = workflow.deslop_chapter(orig_body, {"cfg": plan.get("config") or {}},
                                         key=_bkey(proj), chapter_no=ch_no)
            _ds_clean = purity.sanitize_chapter(ds.get("cleaned") or "") if ds.get("cleaned") else ""
            _ds_why = rewrite_reject_reason(orig_body, _ds_clean) if (_ds_clean and _ds_clean != orig_body) else ""
            if _ds_clean and _ds_clean.strip() and _ds_clean != orig_body and not _ds_why:
                _w = book_health.save_chapter(proj, ch_no, _ds_clean, label="去味前",
                                              kind="deslop", orig=orig_body)
                if _w.get("ok"):
                    proj.log(f"🧹 第{ch_no}章 deslop 定点去味 {len(ds.get('findings') or [])} 处")
                    orig_body = _ds_clean
                    base_score = score_chapter(proj, ch_no) or base_score
                else:
                    proj.log(f"↩️ 第{ch_no}章 deslop 结果被门禁拒绝（{_w.get('reason')}），保留原稿")
            elif _ds_why and _ds_clean != orig_body:
                proj.log(f"↩️ 第{ch_no}章 deslop 结果被拒（{_ds_why}），保留原稿")
        except Exception:
            pass
    try:
        from . import agents as _agents_mod
        _rewriter_off = "rewriter" in _agents_mod.disabled_agents()
    except Exception:
        _rewriter_off = False
    rounds = 0
    while rounds < max_rounds and not _rewriter_off:
        sc = score_chapter(proj, ch_no)
        if sc is None or sc >= pass_line:
            break
        weak = ((proj.plan().get("meta") or {}).get("chapter_scores", {}).get(str(ch_no), {}).get("weak", []))
        body = open(fp, encoding="utf-8").read()
        _eng = _engine_directives(proj, ch_no, body, plan.get("config") or {})
        # v4.41.4：只有「评分给出的弱项」才敢改，是旧版重写频繁空转的原因——
        # 评分解析失败/未评分时 weak 为空，系统直接 break，作者看到的就是「重写失败」。
        # 现在：显式审稿问题、故事引擎/工艺硬指令都能驱动改写；三者都没有才不做。
        if not weak and not extra_dims and not _eng:
            break
        fix = "\n".join(f"【第{ch_no}章·主攻】提升【{w}】维度" for w in weak[:3])
        if extra_dims:
            fix += "\n【审稿问题（逐条落实）】\n" + "\n".join(f"- {d}" for d in extra_dims[:6])
        if _eng:
            fix += "\n【故事引擎/工艺（逐条消除，不许只改措辞）】\n" + "\n".join(f"- {d}" for d in _eng)
        if not fix.strip():
            fix = f"【第{ch_no}章·主攻】在不改变情节走向的前提下，提升本章的可读性与完成度"
        _db = _director_brief(proj, ch_no)
        if _db:
            fix += "\n" + _db
        try:
            ctx = _build_ctx(proj, ch)
        except Exception:
            ctx = {}
        cons = (f"人物：{ctx.get('characters_text','')[:2000]}\n文风：{ctx.get('style_text','')[:1000]}\n"
                f"大纲要点：{ctx.get('outline_text','')[:1500]}\n上一章结尾：{(ctx.get('prev_tail') or '')[-400:]}\n"
                f"世界观/故事圣经：{(ctx.get('story_bible') or '')[:1200]}\n"
                f"设定词典（本章相关）：{(ctx.get('lore_relevant') or '')[:1200]}\n"
                f"线索账本（须兑现/不得乱揭）：{(ctx.get('clue_ledger') or '')[:1200]}")
        cfg = plan.get("config") or {}
        new = workflow.guided_rewrite(body, fix, cons, cfg)
        new = _clean_chapter_text(new or "")
        if not new or not new.strip():
            break   # 重写产出为空：无材料可保留，继续轮次只会重复失败
        _why = rewrite_reject_reason(body, new)
        if _why:
            proj.log(f"↩️ 第{ch_no}章重写稿被拒（{_why}），保留原章")
            break
        _guard_set(proj, ch_no, body, new)
        _w = book_health.save_chapter(proj, ch_no, new, label="重写前",
                                      kind="rewrite", orig=body)
        if not _w.get("ok"):
            _guard_drop(proj, ch_no)
            proj.log(f"↩️ 第{ch_no}章重写稿被门禁拒绝（{_w.get('reason')}），保留原章")
            break
        try:
            sc2 = score_chapter(proj, ch_no)
        except Exception:
            sc2 = None
        if sc2 is None or sc is None:
            # v4.41.4：评分服务不可用（JSON 解析失败/超时/供应商异常）时，
            # 旧逻辑一律回滚——于是「重写很多次都失败」，作者永远看不到改稿。
            # 改稿已过写盘门禁（完整正文、完整收尾、篇幅不塌陷），按内容保留，
            # 并明确告知「未验证分数」，等评分恢复后可再评。
            _guard_drop(proj, ch_no)
            proj.log(f"📌 第{ch_no}章评分不可用，改稿已过完整性门禁，保留改稿（分数待复核）")
            break
        if sc2 > sc:
            _guard_drop(proj, ch_no)
            proj.log(f"🔁 第{ch_no}章 {sc}→{sc2}（提分，保留），按[{','.join(weak[:3])}]局部重写（第{rounds+1}/{max_rounds}轮）")
            # v4.26.1 分数停滞止损：提分 <2 分视为模型能力已到顶（实测分数在 ±5 内随机震荡，
            # 继续抽卡每轮白烧 ~2 万 token），接受当前版本直接前进。
            if (sc2 - sc) < 2:
                proj.log(f"⏹ 第{ch_no}章提分不足（{sc}→{sc2}），止损接受，继续下一章")
                break
        else:
            book_health.save_chapter(proj, ch_no, body, label="重写未提分备份",
                                     kind="revert")
            _guard_drop(proj, ch_no)
            sc2 = sc
            proj.log(f"↩️ 第{ch_no}章重写未提分（{sc2}），已还原原章（防 LLM 波动改坏）")
            # v4.26.1：未提分同样止损——还原后继续下一轮只是重新抽卡
            break
        rounds += 1
    try:
        final = score_chapter(proj, ch_no)
    except Exception:
        final = base_score
    # 若最终分低于最初基线，还原到原章基线（保守：只进不退）。
    # 分数为 None 时绝不按 0 分处理——那会把「评分失败」误判成「改差了」。
    if base_score is not None and final is not None and final < base_score:
        book_health.save_chapter(proj, ch_no, orig_body, label="评分回退备份",
                                 kind="revert")
        final = base_score
    # v4.21.2 字数底线复核：重写/还原可能让字数缩水，跌破验收线（标准字数 90%）时
    # 一次轻量续写补足（不整章重写，不做多轮——与字数新标准同一策略）。
    try:
        _pl = proj.plan() or {}
        _minw = int(_pl.get("minWordsPerChapter") or 3000)
        _floor = int(_minw * 0.9)
        _ch = next((c for c in (_pl.get("chapters") or []) if c.get("chapterNumber") == ch_no), None)
        _body = open(fp, encoding="utf-8").read()
        from bot import wordguard as _wguard
        _wc = _wguard.cn_len(_clean_chapter_text(_body))
        if _ch and _wc < _floor:
            _need = max(300, _floor - _wc + 150)
            proj.log(f"📏 第{ch_no}章重写后 {_wc} 字（低于验收线 {_floor}），轻量补足约 {_need} 字…")
            _evt(os.path.basename(proj.path), "writer", phase="warn", title="重写后字数低于验收线，轻量补足",
                 output=f"{_wc} 字，续写约 {_need} 字", chapter=ch_no)
            try:
                _ctx = _build_ctx(proj, _ch)
            except Exception:
                _ctx = {}
            _cont = purity.strip_fragment(workflow.continue_chapter(_body, _ctx, need_words=_need))
            if _wguard.cn_len(_cont) >= 120:
                _joined = _body.rstrip() + "\n\n" + _cont
                _w2 = book_health.save_chapter(proj, ch_no, _joined, label="轻量补足前",
                                               kind="draft", target=_minw)
                if _w2.get("ok"):
                    proj.log(f"➕ 重写后补足完成（验收线 {_floor} 字）")
                else:
                    proj.log(f"⚠️ 重写后补足被门禁拒绝（{_w2.get('reason')}），保留原稿")
    except Exception:
        pass
    return final

def per_chapter_scores(proj):
    """[{ch, score, dims, weak, status, verdict, evidence}]（meta.chapter_scores，按章号排序）。
    v4.22.2：补回 dims（六维明细）与 evidence——质量弹窗的数据源。
    v4.24.15：plan 读不到（项目被删/移到别处，成书后后台线程仍在跑）时返回空表，
    而不是让 AttributeError 打死放行门禁那条线程。"""
    cs = ((proj.plan() or {}).get("meta") or {}).get("chapter_scores", {}) or {}
    out = []
    for k in sorted(cs, key=lambda x: int(x) if str(x).isdigit() else 9999):
        v = cs[k]
        out.append({"ch": int(k) if str(k).isdigit() else k, "score": v.get("score"),
                    "dims": v.get("dims") or {}, "weak": v.get("weak", []),
                    "status": v.get("status", "unscored"),
                    "verdict": v.get("verdict", ""), "evidence": v.get("evidence") or []})
    return out

def _strip_generated_heading(body: str) -> str:
    """模型若自带「# 第NN章 …」题头行则剥掉——规范题头由落盘统一写入，避免双题头。"""
    if re.match(r"^#{1,3}\s*第\s*\d+\s*章", (body or "").lstrip()):
        return re.sub(r"(?m)^#{1,3}\s*第\s*\d+\s*章[^\n]*\n?", "", body.lstrip(), count=1)
    return body

def _world_banned_terms(plan) -> list:
    """项目世界观红线词表（config.world_rules.banned_terms），原始部落禁打火机这类穿帮。"""
    cfg = (plan or {}).get("config") if isinstance((plan or {}).get("config"), dict) else {}
    wr = cfg.get("world_rules") if isinstance(cfg.get("world_rules"), dict) else {}
    out = []
    for t in (wr.get("banned_terms") or []):
        t = str(t).strip()
        if t:
            out.append(t)
    return out

def _prev_body_overlap(body: str, prev_full: str, *, win: int = 500, step: int = 250) -> float:
    """复述前情检测：章首 win 字与上一章全文滑窗的最大 3-gram Jaccard。
    既有撞车门只比「开头 vs 开头」；整段复述可以发生在正文中部（第2/3章实测）。"""
    head = re.sub(r"\s+", "", body or "")[:win]
    prevz = re.sub(r"\s+", "", prev_full or "")
    if len(head) < 100 or len(prevz) < 150:
        return 0.0
    hg = _trigrams(head)
    best = 0.0
    for s in range(0, max(1, len(prevz) - win + 1), step):
        sim = _jaccard(hg, _trigrams(prevz[s:s + win]))
        if sim > best:
            best = sim
            if best > 0.85:
                break
    return best

def _missing_chapter_nos(proj, plan) -> list:
    """v4.33.8 成书对账：返回正文文件缺失/为空的章号列表。状态只认磁盘，不认账面。"""
    out = []
    for c in plan.get("chapters") or []:
        fp = _chapter_file_path(proj, c)
        txt = ""
        try:
            txt = open(fp, encoding="utf-8").read().strip() if os.path.exists(fp) else ""
        except OSError:
            txt = ""
        if not txt:
            out.append(c.get("chapterNumber"))
    return out

def _record_craft_blocks(proj, no, findings):
    """把本章未清零的硬伤记进 plan.meta.craft_blocks，供交付闸门与 UI 读取。"""
    try:
        with proj.lock:
            plan = proj.plan() or {}
            meta = plan.setdefault("meta", {})
            cb = meta.setdefault("craft_blocks", {})
            cb[str(no)] = [{"gate": f.get("gate"), "layer": f.get("layer"),
                            "message": str(f.get("message") or "")[:200],
                            "evidence": str(f.get("evidence") or "")[:160]}
                           for f in findings[:6]]
            if len(cb) > 300:
                for k in sorted(cb, key=lambda x: int(x) if str(x).isdigit() else 0)[:-300]:
                    cb.pop(k, None)
            proj.save_plan(plan)
    except Exception:
        pass


def _clear_craft_blocks(proj, no):
    """本章硬伤已清零：从记录里移除（避免旧记录一直挂在交付报告上）。"""
    try:
        with proj.lock:
            plan = proj.plan() or {}
            cb = ((plan.get("meta") or {}).get("craft_blocks") or {})
            if str(no) in cb:
                cb.pop(str(no), None)
                proj.save_plan(plan)
    except Exception:
        pass


def _prepare_chapter_contract(proj, ctx, no, bk):
    """写前契约与章卡自愈；返回 False 表示本章应标失败跳过。"""
    try:
        from . import story_kernel as _v5
        if _v5.enabled(proj):
            _v5_pre = _v5.preflight(proj, ctx.get("longform_card") or {}, no, ctx.get("cfg"))
            ctx["v5_preflight"] = _v5_pre
            if _v5_pre.get("blocks"):
                if _gate_legacy_exempt(proj, no):
                    ctx["v5_preflight_downgraded"] = True
                    proj.log(f"⚠️ 第{no}章按既有 legacy 放行记录继续写作；写后闸门照常追责")
                else:
                    _msg = "；".join(f"[{f['code']}] {f['message']}" for f in _v5_pre["blocks"][:4])
                    proj.log(f"⛔ 第{no}章 v5 写前契约未通过：{_msg}")
                    _evt(bk, "writer", phase="warn", title="v5 写前契约未通过，进入章卡自愈",
                         output=_msg[:220], chapter=no)
                    _heal = card_gate_selfheal(proj, no, ctx.get("cfg"), _v5_pre.get("blocks"),
                                               card=ctx.get("longform_card") or {})
                    ctx["v5_gate_selfheal"] = {k: _heal.get(k) for k in
                                               ("ok", "degraded", "via", "rounds", "blocks")}
                    if _heal.get("ok"):
                        ctx["longform_card"] = _heal.get("card") or ctx.get("longform_card") or {}
                        if _heal.get("degraded"):
                            ctx["v5_preflight_downgraded"] = True
                            proj.log(f"⚠️ 第{no}章章卡降级放行（legacy），继续写作；写后闸门照常追责")
                        else:
                            proj.log(f"🧭 第{no}章章卡闸门自愈通过（{_heal.get('via')}），继续写作")
                    else:
                        with proj.lock:
                            _pl0 = proj.plan() or {}
                            for _c0 in _pl0.get("chapters") or []:
                                if _c0.get("chapterNumber") == no:
                                    _c0["status"] = "failed"
                                    _c0["v5Blocks"] = _v5_pre["blocks"][:8]
                            proj.save_plan(_pl0)
                        return False
            if _v5_pre.get("directives"):
                ctx["v5_directives"] = _v5_pre["directives"]
    except Exception as _e:
        proj.log(f"⚠️ v5 写前闸门异常（不阻断）：{_e}")
    return True


def _enrich_chapter_context(proj, ctx, plan, no, min_words):
    """注入本书级约束、近期钩子与即时指令，返回 (极速模式, 禁词)。"""
    expr = express.on(ctx.get("cfg") or {})
    current_plan = proj.plan() or {}
    meta = current_plan.get("meta") or {}
    banned = _world_banned_terms(plan)
    if banned:
        ctx["world_banned"] = banned
    try:
        done_units = sum(1 for c in current_plan.get("chapters", [])
                         if c.get("status") == "completed")
        lex = lexicon_ledger.banned_block(proj.path, units_done=done_units)
        if lex:
            ctx["lexicon_note"] = lex
            proj.log("📖 " + lex.strip().splitlines()[1][:100])
    except Exception:
        pass
    try:
        drift = str(meta.get("drift_guidance") or "").strip()
        if drift:
            ctx["drift_guidance"] = drift
    except Exception:
        pass
    try:
        fill_plan = meta.get("fill_plan") or []
        live = [f for f in fill_plan if isinstance(f, dict) and f.get("pit") and not f.get("filled_in")]
        if live:
            ctx["fill_plan"] = live[:6]
    except Exception:
        pass
    try:
        fp = os.path.join(proj.path, "21-章摘要.jsonl")
        hooks = []
        if os.path.exists(fp):
            for line in tail_lines(fp, 5):
                try:
                    d = json.loads(line)
                    q = d.get("quality_signals") or {}
                    hooks.append({"n": d.get("n"),
                                  "hook_type": q.get("hook_type") or "",
                                  "emotion": q.get("emotion") or "",
                                  "tension": q.get("tension")})
                except Exception:
                    continue
        ctx["recent_hooks"] = hooks[-5:]
    except Exception:
        pass
    ctx["min_words_target"] = int(min_words * (1.0 if expr else 1.1))
    note = _pop_queue_note(proj, no)
    if note:
        ctx["queue_note"] = note
        proj.log(f"📌 第{no}章注入读者即时指令：「{note[:30]}」")
    return expr, banned


def _check_chapter_craft(proj, ctx, body, no):
    """工艺硬伤自愈与事实回查；返回可能已自愈的正文。"""
    try:
        from . import craft_check as craft
        cfg = ctx.get("cfg") or {}
        findings = craft.check_chapter(body, n=no, cfg=cfg)
        blocks = [x for x in findings if x.get("severity") == "block"]
        if blocks:
            cleaned, applied = craft.autofix(body, blocks)
            if applied:
                body = cleaned
                proj.log(f"🧹 第{no}章工艺自愈：{'、'.join(applied)}")
                findings = craft.check_chapter(body, n=no, cfg=cfg)
                blocks = [x for x in findings if x.get("severity") == "block"]
        try:
            from . import factcard as facts
            failed = facts.validate(ctx.get("factcard") or {}, body, no)
            blocks += [{"gate": x["code"], "layer": "A", "severity": "block",
                        "chapter": no, "message": x["message"], "evidence": x["evidence"]}
                       for x in failed if x.get("level") == "block"]
        except Exception:
            pass
        if blocks:
            proj.log(f"⚠️ 第{no}章仍有 {len(blocks)} 项硬伤："
                     + "；".join(str(x.get("message"))[:44] for x in blocks[:3]))
            _record_craft_blocks(proj, no, blocks)
        else:
            _clear_craft_blocks(proj, no)
    except Exception:
        pass
    return body


def _recent_chapter_openings(proj, no):
    openings = []
    for chapter in sorted((proj.plan() or {}).get("chapters") or [],
                          key=lambda x: x.get("chapterNumber") or 0):
        if chapter.get("chapterNumber") == no or chapter.get("status") != "completed":
            continue
        path = _chapter_file_path(proj, chapter)
        if path and os.path.exists(path):
            openings.append(_clean_chapter_text(open(path, encoding="utf-8").read())[:300])
        if len(openings) >= 3:
            break
    return openings


def _rewrite_chapter_purity(proj, ctx, body, ch, no, bk, banned, recent_opens, from_draft):
    """落盘前三查；命中且非草稿续写时回灌一次，仍失败则保留原稿。"""
    purity_text = purity.chapter_body(body)
    blocks = delivery_gate.chapter_purity_blocks(purity_text, title=ch["title"], chapter_no=no,
                                                 banned_terms=banned,
                                                 allowed_latin=latin_allowlist(proj))
    if not blocks or from_draft:
        return body
    proj.log(f"🚨 第{no}章落盘预检命中 {', '.join(f['code'] for f in blocks)}（{blocks[0]['name']}），带指令回灌重写…")
    _evt(bk, "writer", phase="warn", title="落盘前三查命中，回灌重写",
         output="；".join(f"{f['code']} {f['detail'][:48]}" for f in blocks), chapter=no)
    rewrite_ctx = dict(ctx)
    if recent_opens:
        rewrite_ctx["ban_openings"] = recent_opens
    rewrite_ctx["delivery_directives"] = delivery_gate.rewrite_directives(blocks)
    rewritten = _strip_generated_heading(
        purity.sanitize_chapter(_strip_chatter(workflow.write_chapter(rewrite_ctx))))
    remaining = delivery_gate.chapter_purity_blocks(purity.chapter_body(rewritten),
                                                    title=ch["title"], chapter_no=no,
                                                    banned_terms=banned,
                                                    allowed_latin=latin_allowlist(proj))
    if not remaining:
        body = rewritten
        proj.log(f"✅ 第{no}章重写后落盘预检通过")
    else:
        proj.log(f"⚠️ 第{no}章重写后仍命中 {', '.join(f['code'] for f in remaining)}，"
                 "保留原稿并标记人工复核（导出闸会拦截）")
        _evt(bk, "writer", phase="warn", title="落盘前三查未清除，标记人工复核",
             output=f"{remaining[0]['code']} {remaining[0]['detail'][:48]}", chapter=no)
    return body


def _previous_chapter_text(proj, no):
    try:
        candidates = [c for c in (proj.plan() or {}).get("chapters") or []
                      if c.get("chapterNumber") != no and c.get("status") == "completed"
                      and (c.get("chapterNumber") or 0) < (no or 0)]
        if candidates:
            chapter = max(candidates, key=lambda x: x.get("chapterNumber") or 0)
            path = _chapter_file_path(proj, chapter)
            if path and os.path.exists(path):
                return _clean_chapter_text(open(path, encoding="utf-8").read())
    except Exception:
        pass
    return ""


def _rewrite_chapter_recap(proj, ctx, body, no, bk, recent_opens, from_draft):
    previous = _previous_chapter_text(proj, no)
    overlap = 0.0 if from_draft else _prev_body_overlap(body, previous)
    if overlap <= 0.55 or not previous:
        return body
    proj.log(f"🚨 第{no}章章首与上一章正文大面积重合（{overlap:.2f}），判定复述前情，自动重写…")
    _evt(bk, "writer", phase="warn", title="复述前情检测命中，回灌重写",
         output=f"章首与上一章相似度 {overlap:.2f}", chapter=no)
    rewrite_ctx = dict(ctx)
    if recent_opens:
        rewrite_ctx["ban_openings"] = recent_opens
    rewrite_ctx["ban_openings"] = (rewrite_ctx.get("ban_openings") or []) + [previous[:300]]
    rewritten = _strip_generated_heading(
        purity.sanitize_chapter(_strip_chatter(workflow.write_chapter(rewrite_ctx))))
    if _prev_body_overlap(rewritten, previous) <= 0.55:
        body = rewritten
        proj.log(f"✅ 第{no}章重写后复述前情检测通过")
    else:
        proj.log(f"⚠️ 第{no}章重写后仍与上一章高度重合（{overlap:.2f}），保留并标记人工复核")
        _evt(bk, "writer", phase="warn", title="复述前情未清除，标记人工复核",
             output=f"相似度 {overlap:.2f}", chapter=no)
    return body


def _ensure_chapter_length(proj, ch, body, ctx, no, min_words, max_retries, expr, fp):
    """字数保障：优先末尾续写，扩写结果劣于当前时丢弃。"""
    from bot import wordguard
    cn_len = wordguard.cn_len
    word_floor = int(min_words * (express.WORD_FLOOR_RATIO if expr else 0.9))
    soft_floor = word_floor if expr else int(min_words * 0.7)
    rounds = 0 if expr else max_retries
    words, ok, i = 0, False, 0
    for i in range(rounds + 1):
        draft = f"# 第{no:02d}章 {ch['title']}\n\n{body}"
        saved = book_health.save_chapter(proj, no, draft, kind="draft",
                                         target=min_words, snapshot=False)
        if not saved.get("ok"):
            proj.log(f"⛔ 第{no}章初稿被门禁拒绝（{saved.get('reason')}），本轮不写盘")
            ch["status"] = "failed"
            break
        ok, words = skill.check_words(fp, word_floor)
        if ok:
            _clear_draft(proj, no)
            break
        prev_len = cn_len(body)
        last_round = (i == max_retries)
        pct = f"{words * 100 // min_words}%" if min_words else "?"
        if not last_round and words >= soft_floor:
            need = max(300, word_floor - words + 150)
            proj.log(f"⚠️ 第{no}章 {words} 字（标准的 {pct}，验收线 {word_floor}），末尾轻量续写补足约 {need} 字…")
            _evt(os.path.basename(proj.path), "writer", phase="warn", title="字数未达 90% 线，轻量续写补足",
                 output=f"{words} 字（{pct}），续写约 {need} 字", chapter=no)
            cont = purity.strip_fragment(workflow.continue_chapter(body, ctx, need_words=need))
            cont_len = cn_len(cont)
            if cont_len >= 120:
                body = body.rstrip() + "\n\n" + cont
                _save_draft(proj, no, body)
                proj.log(f"➕ 续写拼接 {cont_len} 字（拼接后约 {prev_len + cont_len} 字）")
            else:
                proj.log(f"⚠️ 续写返回 {cont_len} 字（过短），保留原稿交由验收阶段处理")
            continue
        if last_round:
            need = max(600, word_floor - words + 200)
            proj.log(f"⚠️ 第{no}章仅 {words} 字（标准的 {pct}，验收线 {word_floor}），末轮从结尾续写补足约 {need} 字…")
            _evt(os.path.basename(proj.path), "writer", phase="warn", title="字数不足，末轮续写补足",
                 output=f"{words} 字，续写约 {need} 字", chapter=no)
            cont = purity.strip_fragment(workflow.continue_chapter(body, ctx, need_words=need))
            cont_len = cn_len(cont)
            if cont_len >= 120:
                body = body.rstrip() + "\n\n" + cont
                _save_draft(proj, no, body)
                proj.log(f"➕ 续写拼接 {cont_len} 字（拼接后约 {prev_len + cont_len} 字）")
            else:
                proj.log(f"⚠️ 续写返回 {cont_len} 字（过短），保留原稿交由验收阶段处理")
            if expr:
                draft = f"# 第{no:02d}章 {ch['title']}\n\n{body}"
                saved = book_health.save_chapter(proj, no, draft, kind="draft",
                                                 target=min_words, snapshot=False)
                if saved.get("ok"):
                    ok, words = skill.check_words(fp, word_floor)
                else:
                    proj.log(f"⛔ 第{no}章续写终稿被门禁拒绝（{saved.get('reason')}），本章按失败处理")
                    ch["status"] = "failed"
            continue
        proj.log(f"⚠️ 第{no}章仅 {words} 字（不足标准的 70%），按 content-expansion.md 扩写（第{i+1}轮）")
        _evt(os.path.basename(proj.path), "writer", phase="warn", title=f"字数不足标准的70%，扩写第{i+1}轮",
             output=f"{words} 字，少于软线 {soft_floor}", chapter=no)
        expanded = _strip_chatter(workflow.expand_chapter(body, ctx, min_words=min_words, current_words=prev_len))
        new_len = cn_len(expanded)
        if new_len < max(prev_len, int(min_words * 0.8)):
            proj.log(f"⚠️ 扩充结果仅 {new_len} 字（劣于当前 {prev_len}），本轮结果已丢弃")
            _evt(os.path.basename(proj.path), "writer", phase="warn", title="扩写结果劣于当前，丢弃",
                 output=f"{new_len} 字，劣于当前 {prev_len}", chapter=no)
            continue
        body = expanded
        _save_draft(proj, no, body)
    return body, ok, words, i


def _update_chapter_metadata(proj, ch, ctx, no, fp):
    """章节摘要、设定词典、线索账本与修复计划回收。"""
    summary = ""
    try:
        meta = workflow.chapter_meta(_strip_chatter(open(fp, encoding="utf-8").read())[:9000], ctx)
        summary = meta.get("summary", "")
        with open(os.path.join(proj.path, "01-大纲.md"), "a", encoding="utf-8") as f:
            f.write(f"\n### 第{no:02d}章 摘要\n{summary}\n")
            for term in (meta.get("new_terms") or [])[:10]:
                f.write(f"- 设定：{term.get('name','')}（已知：{term.get('known','')}，真相：{term.get('truth','')}，揭示：待定）\n")
        continuity_path = os.path.join(proj.path, "11-章节摘要.md")
        if os.path.exists(continuity_path):
            with open(continuity_path, "a", encoding="utf-8") as f:
                f.write(f"\n## 第{no:02d}章 {ch['title']}\n- 摘要：{summary}\n"
                        "- 未解决连贯性问题：（本章写后自检，若有则填写，否则「无」）\n")
        clues_path = os.path.join(proj.path, "10-线索账本.md")
        if os.path.exists(clues_path):
            with open(clues_path, "a", encoding="utf-8") as f:
                f.write(f"\n_第{no:02d}章后新增/强化线索（登记，控制数量）：_\n")
                for term in (meta.get("new_terms") or [])[:5]:
                    f.write(f"- 线索：{term.get('name','')}（已知：{term.get('known','')}，真相：{term.get('truth','')}）→ 需计划兑现\n")
    except Exception as e:
        proj.log(f"⚠️ 第{no}章元数据提取失败：{e}")
        summary = ""
    return summary


def _run_chapter_stage_checkup(proj, no):
    if not no or not str(no).isdigit() or int(no) % 10:
        return
    try:
        rows = []
        for chapter in sorted((proj.plan() or {}).get("chapters") or [],
                              key=lambda x: x.get("chapterNumber") or 0):
            if chapter.get("chapterNumber") == no or chapter.get("status") != "completed":
                continue
            path = _chapter_file_path(proj, chapter)
            if path and os.path.exists(path):
                rows.append({"n": chapter.get("chapterNumber"),
                             "title": chapter.get("title") or "",
                             "text": _clean_chapter_text(open(path, encoding="utf-8").read())})
            if len(rows) >= 10:
                break
        if rows:
            checkup.stage_checkup(proj, rows, kind="novel")
        try:
            from . import story_kernel as kernel
            if kernel.enabled(proj):
                result = kernel.structure_check(proj, upto=no)
                if result.get("issues"):
                    severe = [x for x in result["issues"] if x.get("level") == "block"]
                    message = "；".join(str(x.get("message")) for x in result["issues"][:4])
                    proj.log(("🚨 v5 结构体检：" if severe else "⚠️ v5 结构提醒：") + message)
        except Exception:
            pass
    except Exception as e:
        proj.log(f"⚠️ 阶段体检失败（不影响创作）：{e}")


def _run_chapter_post_gate(proj, ctx, no, fp, body, bk):
    try:
        from . import story_kernel as kernel
        if kernel.enabled(proj):
            final_text = open(fp, encoding="utf-8").read() if os.path.exists(fp) else body
            result = kernel.post_gate(proj, no, final_text, ctx.get("longform_card") or {}, ctx.get("cfg"))
            if result.get("blocks"):
                _record_craft_blocks(proj, no, result["blocks"])
                message = "；".join(f"[{f['code']}] {f['message']}" for f in result["blocks"][:4])
                proj.log(f"⛔ 第{no}章 v5 章后闸门未通过：{message}")
                _evt(bk, "writer", phase="warn", title="v5 章后闸门未通过，本章标记失败",
                     output=message[:220], chapter=no)
                return True
            if result.get("warns"):
                proj.log("⚠️ v5 章后提醒：" + "；".join(
                    f"[{f['code']}] {f['message']}" for f in result["warns"][:3]))
    except Exception as e:
        proj.log(f"⚠️ v5 章后闸门异常（不阻断）：{e}")
    return False


def _run_chapter_quality(proj, no, fp, expr, ok, bk, words):
    if expr:
        proj.log(f"⚡ 极速模式：第{no}章跳过去味与逐章评分（只保留摘要与连续性索引）")
        _evt(bk, "writer", phase="done", title=f"第{no}章完成（极速模式：不评分、不重写）",
             output=f"{words} 字", chapter=no)
        return
    if not ok:
        return
    try:
        cfg = (proj.plan() or {}).get("config") or {}
        body = open(fp, encoding="utf-8").read()
        result = workflow.deslop_chapter(body, {"cfg": cfg}, key=bk, chapter_no=no)
        cleaned = purity.sanitize_chapter(result.get("cleaned") or "") if result.get("cleaned") else ""
        if cleaned and cleaned.strip() and cleaned != body:
            saved = book_health.save_chapter(proj, no, cleaned, label="去味前",
                                             kind="deslop", orig=body)
            if saved.get("ok"):
                proj.log(f"🧹 第{no}章 deslop 定点去味 {len(result.get('findings') or [])} 处")
            else:
                proj.log(f"↩️ 第{no}章去味稿被门禁拦下（{saved.get('reason')}），保留原稿")
    except Exception as e:
        proj.log(f"⚠️ 第{no}章去味失败（不阻断）：{e}")
    try:
        from . import agents as agents_mod
        reviewer_off = "reviewer" in agents_mod.disabled_agents()
    except Exception:
        reviewer_off = False
    if reviewer_off:
        proj.log(f"⏭️ 审稿人岗位已停用：第{no}章跳过逐章评分/自动重写")
    elif _cfg_defaults().get("chapter_quality", True):
        try:
            defaults = _cfg_defaults()
            proj.log(f"📊 第{no}章逐章评分（低于 {_EARLY_REWRITE_LINE} 分立即局部重写，"
                     f"60–{final_review.POLICY['defer']} 分留到全书终审再判，最多 {defaults.get('max_ch_rounds', 2)} 轮）…")
            score = _auto_rewrite_chapter(proj, no, skip_deslop=True,
                                          pass_line=_EARLY_REWRITE_LINE,
                                          max_rounds=int(defaults.get("max_ch_rounds", 2)))
            status = ((proj.plan().get("meta") or {}).get("chapter_scores", {}).get(str(no), {}).get("status"))
            proj.log(f"📊 第{no}章 {score if score is not None else '?'} 分（{status}）")
        except Exception as e:
            proj.log(f"⚠️ 第{no}章逐章评分失败（不阻断）：{e}")


def _finish_chapter_bookkeeping(proj, ch, ctx, plan, no, fp, expr, bk, words, soft_ok, started_at):
    _index_chapter_continuity(proj, ch, ctx.get("cfg"))
    try:
        from bot import audit
        audit.maybe_auto(bk, no)
    except Exception:
        pass
    try:
        evolution_cfg = (_cfg_defaults().get("skill_evolution") or {})
        if evolution_cfg.get("auto_propose", True) and no > 0 and no % 25 == 0:
            import threading as th

            def propose():
                try:
                    from bot import skill_evo
                    result = skill_evo.auto_upgrade("novel", cfg=plan.get("config") or {})
                    if isinstance(result, dict) and result.get("ok") and result.get("action") == "promoted":
                        proj.log(f"🧬 写作技能已自动升级（第 {no} 章节点，评测 delta={result.get('delta')}）——新技能注入后续写作")
                    elif isinstance(result, dict) and result.get("ok") and result.get("action") == "rejected":
                        proj.log(f"🧬 进化候选未达标已自动驳回（delta={result.get('delta')}），继续收集数据")
                    elif isinstance(result, dict) and result.get("error"):
                        proj.log(f"🧬 进化未触发：{result.get('error')}")
                except Exception as e:
                    proj.log(f"🧬 进化升级失败（不阻断）：{e}")

            th.Thread(target=propose, daemon=True).start()
    except Exception:
        pass
    if not expr:
        _maybe_backflow_titles(proj, no)
    try:
        from bot.v2api import _save_chat_msg
        final_score = ((proj.plan().get("meta") or {}).get("chapter_scores") or {}).get(str(no), {}).get("score")
        _save_chat_msg(proj, "assistant", _clean_chapter_text(open(fp, encoding="utf-8").read()),
                       {"type": "chapter", "no": no, "title": ch.get("title") or f"第{no}章",
                        "words": words, "quality": final_score,
                        "tokens": llm.book_chapter_tokens(bk, no),
                        "completedAt": started_at if soft_ok else ""})
    except Exception:
        pass
    llm.set_chapter(None)


def _write_chapter(proj, ch, min_words, max_retries):
    no = ch["chapterNumber"]
    proj.log(f"✍️ 开始第{no}章「{ch['title']}」")
    paused = is_paused(proj)
    if paused:
        proj.log(f"⏸ 第{no}章未开写即暂停")
        return
    # v2.9.0：每章 token 消耗精确记账（线程标记章号 → usage.json by_chapter，
    # 并行写作下各章互不串账；含本章的重试/扩充/评分重写全部消耗）
    _bk = os.path.basename(proj.path)
    llm.set_chapter(no)
    # v4.22.2：把「正在写第N章」写进存档——中断后「继续」才知道停在哪一章
    journal.progress(proj.path, current=no, stage="writing")
    _ch_started_at = datetime.datetime.now().isoformat(timespec="seconds")
    # v4.21.0：创作事件——本章开写（串行/并行分章共用此处，活动流 + 多作家分身可视化数据源）
    _evt(_bk, "writer", phase="start", title=f"写第{no}章「{ch['title']}」", chapter=no,
         thinking="先回读前情摘要与活跃伏笔，按章卡场景顺序推进，结尾留钩")
    with proj.lock:   # 必须读最新计划再改；ch 是调用方手里的旧快照，直接 save 会覆盖并发写入
        plan0 = proj.plan() or {}
        for c in plan0.get("chapters", []):
            if c.get("chapterNumber") == no:
                c["status"] = "in_progress"
        if plan0:
            proj.save_plan(plan0)
    ctx = _build_ctx(proj, ch)
    # v5.0：写前契约闸门——事实源/章卡不完整，先自愈再决定写不写。
    # v5.5.1：拒收不再直接弃章——自动进入章卡闸门自愈闭环（确定性补全 → LLM 定向
    # 修补[拒绝原因回喂] → 两轮仍不过降级放行 legacy），绝不因章卡卡死停止整批。
    if not _prepare_chapter_contract(proj, ctx, no, _bk):
        return
    # v4.36.0：本章事实卡（零 token、确定性）。把「谁能出场 / 该兑现什么 / 能新增几个专名」
    # 在写之前钉死——这是「写前契约」，而不是写完再查。
    try:
        from . import factcard as _factcard
        _fc = _factcard.build(proj, no, ctx.get("cfg") or {}, card=ctx.get("longform_card"))
        if _fc:
            ctx["factcard"] = _fc
            ctx["factcard_text"] = _factcard.render(_fc)
    except Exception:
        ctx["factcard_text"] = ""
    # v4.24.0：极速模式是**本书级**开关。只问 express.on()，不在这里拼 cfg 条件。
    _expr, _banned = _enrich_chapter_context(proj, ctx, plan0, no, min_words)
    # ── v4.22.2：章内断点续写 ──────────────────────────────────────────────
    # 中断（人工暂停 / 上游断流）后点「继续」，必须接着草稿写，而不是从第一段重来。
    _draft = _read_draft(proj, no)
    _draft_words = len(re.sub(r"\s", "", _draft)) if _draft else 0
    _from_draft = _draft_words >= max(300, int(min_words * 0.35))
    if _from_draft:
        body = _draft
        proj.log(f"♻️ 第{no}章有中断前草稿 {_draft_words} 字，从其末尾接着写（不重新开始）")
        _evt(_bk, "writer", phase="warn", title="从中断前草稿续写（断点续跑）",
             output=f"已有 {_draft_words} 字，从末尾接着写", chapter=no)
    else:
        body = _strip_chatter(workflow.write_chapter(ctx))
        # v4.22.1：写盘前净化结构——只留 概要/引子/正文/备注 四段，重写说明/评分表等一律不落盘
        body = purity.sanitize_chapter(body)
    # v4.8.0：模型若自带「# 第NN章 …」题头行则剥掉——规范题头由本函数统一写入，避免双题头
    body = re.sub(r"(?m)^#{1,3}\s*第\s*\d+\s*章[^\n]*\n?", "", body.lstrip(), count=1) \
        if re.match(r"^#{1,3}\s*第\s*\d+\s*章", body.lstrip()) else body
    # v4.36.0：工艺闸门——写后立刻做确定性体检（零 token）。
    # 能自愈的（复读/元信息泄漏/数数穿帮/格式污染）当场修掉；
    # 修不了的（半句截断、禁出场人物）记档并告警，交给重写或作者处理。
    body = _check_chapter_craft(proj, ctx, body, no)
    _save_draft(proj, no, body)      # 首段落地即存档：之后的任何中断都能接着写
    fp = _chapter_file_path(proj, ch)
    if os.path.exists(fp):
        try:
            versions.snapshot(proj.path, no, open(fp, encoding="utf-8").read(), label="重新生成前")
        except OSError:
            pass
    # v4.8.0：重复检测门禁——与最近 3 章正文做 3-gram Jaccard，>0.5 判定撞车，
    # 带「禁抄开头」指令自动重写一次；仍重复则告警（不无限重试）。
    recent_opens = _recent_chapter_openings(proj, no)
    _sim = _jaccard(_trigrams(body), _trigrams("".join(recent_opens))) if recent_opens else 0.0
    if (not _from_draft) and recent_opens and _sim > 0.5:
        if _expr:
            # 极速模式不重写（那是一次整章长调用），但「撞车」必须留痕：
            # 事后人工核对的成本远低于让用户以为两章不一样。
            proj.log(f"⚠️ 第{no}章与近期章节相似度 {_sim:.2f}（>0.5）；极速模式不重写，已记录供事后核对")
            _evt(_bk, "writer", phase="warn", title="与前章相似度偏高（极速模式不重写）",
                 output=f"Jaccard {_sim:.2f}", chapter=no)
        else:
            proj.log(f"🚨 第{no}章与近期章节内容高度相似，自动重写（禁抄开头）…")
            ctx2 = dict(ctx)
            ctx2["ban_openings"] = recent_opens
            body2 = purity.sanitize_chapter(_strip_chatter(workflow.write_chapter(ctx2)))
            body2 = re.sub(r"(?m)^#{1,3}\s*第\s*\d+\s*章[^\n]*\n?", "", body2.lstrip(), count=1) \
                if re.match(r"^#{1,3}\s*第\s*\d+\s*章", body2.lstrip()) else body2
            if _jaccard(_trigrams(body2), _trigrams("".join(recent_opens))) <= 0.5:
                body = body2
            else:
                proj.log(f"⚠️ 第{no}章重写后仍与近期章节相似，已保留第二次结果并标记人工复核")
    # v4.33.8：落盘前三查（统一交付标准 N01 非中文残留 / N02 元信息·工作残留）——
    # 不等导出闸才发现：命中即带处置指令回灌重写一次；仍命中则留痕放行（导出闸 enforcing 兜底）。
    # 只查读者可见正文（chapter_body 口径），概要/备注小节不参与判定；极速模式也不例外——
    # 污染类残留（diagonally、「继续写」式独白）进稿的成本远高于一次重写调用。
    body = _rewrite_chapter_purity(proj, ctx, body, ch, no, _bk, _banned,
                                   recent_opens, _from_draft)
    # v4.33.9：复述前情检测——章首 500 字与上一章全文滑窗比对（撞车门只看开头 vs 开头，
    # 整段复述可以发生在正文中部；《收服十万巨兽》第2/3章实测）。
    body = _rewrite_chapter_recap(proj, ctx, body, no, _bk, recent_opens, _from_draft)
    # v4.16.2：字数保障体系——
    #   首写目标 = min_words × 1.1（写作提示带硬下限）；
    #   扩充结果有采纳门禁（比当前短 = LLM 抽风，丢弃防「2858→458」倒退）；
    #   最后一轮改用末尾续写拼接（增量保证，不再全文重写）。
    body, ok, words, i = _ensure_chapter_length(
        proj, ch, body, ctx, no, min_words, max_retries, _expr, fp)
    # 章节元数据 → 大纲摘要 + 设定词典 + 章节摘要/线索账本（复用同一 meta，不加 LLM 调用）
    summary = _update_chapter_metadata(proj, ch, ctx, no, fp)
    # v4.33.9：口癖账本记账 + 每 10 章阶段体检（确定性、零 LLM、不阻断）
    try:
        _final_txt = _strip_chatter(open(fp, encoding="utf-8").read()) if os.path.exists(fp) else body
        lexicon_ledger.record(proj.path, no, _final_txt)
    except Exception:
        pass
    _run_chapter_stage_checkup(proj, no)
    # v3.1.0：默认章名 → 用本章摘要起真名（写完即定名，不额外读全文）
    if summary:
        _name_chapter(proj, no, summary)
    # v4.24.4：修复计划验证——本章摘要若回收了巡检登记的坑则标记（防重复注入，闭环可追溯）
    try:
        _fp_all = ((proj.plan() or {}).get("meta") or {}).get("fill_plan") or []
        if _fp_all and summary:
            _changed = False
            for f in _fp_all:
                if isinstance(f, dict) and f.get("pit") and not f.get("filled_in") and str(f["pit"]) in summary:
                    f["filled_in"] = no
                    _changed = True
                    proj.log(f"✅ 修复计划验证：「{f['pit']}」已在第{no}章回收")
            if _changed:
                with proj.lock:
                    _pl2 = proj.plan() or {}
                    _pl2.setdefault("meta", {})["fill_plan"] = _fp_all
                    proj.save_plan(_pl2)
    except Exception:
        pass
    # v5.0：章后闸门——主角缺席/场景循环/声音同质/长度失控，不过不标完成。
    _v5_hard = _run_chapter_post_gate(proj, ctx, no, fp, body, _bk)
    # 第1章：文风校准回填（极速模式跳过——这是一次纯质量相关的 LLM 调用）
    if no == 1 and not _expr:
        try:
            cal = workflow.style_calibrate(open(fp, encoding="utf-8").read(), cfg=ctx.get("cfg"))
            sp = os.path.join(proj.path, "03-文风基准.md")
            txt = open(sp, encoding="utf-8").read()
            atomic_write_text(sp, txt.rstrip() + f"\n\n## 本书校准段落（第1章定稿回填）\n{cal.strip()}\n")
        except Exception:
            pass
    with proj.lock:   # v0.6 B：并行下读改写 02-写作计划.json 原子化，避免多 worker 互踩
        plan = proj.plan()
        # v1.2.2：扩写 3 轮仍不足 min_words，但有实质内容（≥60% 目标）→ 视为完成（soft pass），
        # 不再把整章标 failed（真实 LLM 常给 2600-2900 字；标 failed 会误导用户以为没写出来）
        # v4.24.0：极速模式「不追求字数」——只要写得出正文就算完成，字数是否达标只记在 wordCountPass
        soft_ok = ((words > 0) if _expr else (ok or words >= int(min_words * 0.6))) and not _v5_hard
        for c in plan["chapters"]:
            if c["chapterNumber"] == no:
                c["status"] = "completed" if soft_ok else "failed"
                c["wordCount"] = words
                c["wordCountPass"] = ok
                c["retryCount"] = i
                # v2.9.0：章节完成卡片数据源（对话卡片展示：完成时间/字数/token/质量分）
                if soft_ok:
                    c["completedAt"] = _ch_started_at
                    try:
                        c["tokens"] = llm.book_chapter_tokens(_bk, no)
                    except Exception:
                        c["tokens"] = None
        proj.save_plan(plan)
    _soft_ok = ((words > 0) if _expr else (ok or words >= int(min_words * 0.6))) and not _v5_hard
    proj.log(f"✅ 第{no}/{len(plan['chapters'])}章完成（{words}字）"
             if _soft_ok else f"❌ 第{no}章未达标（{words}字）")
    # v4.21.0：创作事件——本章完成（output=字数；未达标标 warn）
    _evt(_bk, "writer", phase="done" if _soft_ok else "warn",
         title=f"写第{no}章「{ch['title']}」", chapter=no,
         output=f"{words} 字" if _soft_ok else f"{words} 字（未达下限 {min_words}）")
    # v0.5 M1：逐章评分 + 低于 90 自动局部重写（可配关，失败不阻断主流程）
    # v4.20 C4：去味师是必经环节——正文定稿（字数达标）后总是先跑 deslop，与质量门禁开关解耦
    #（deslopper 被停用时 deslop_chapter 内部自动跳过原样返回；LLM 失败保留原文，绝不阻断）。
    # v4.24.0：极速模式整块跳过——去味与评分/重写都不产出新剧情，却是每章最贵的两次长调用。
    _run_chapter_quality(proj, no, fp, _expr, ok, _bk, words)
    _finish_chapter_bookkeeping(proj, ch, ctx, plan, no, fp, _expr, _bk,
                                words, _soft_ok, _ch_started_at)

def _validate_and_finish(proj):
    try:
        recover_pending_rewrites(proj)   # v4.38.1：终审前先把上次中断的重写还原
    except Exception:
        pass
    try:
        book_health.preflight(proj, "成书终审")
    except Exception as e:
        proj.log(f"⚠️ 终审前体检失败（不阻断成书）：{e}")
    llm.book(os.path.basename(proj.path), "review")   # v0.3.x：五角色审校 token 归集
    plan = proj.plan()
    if not (plan.get("chapters") or []):
        # 兜底红线：0 章绝不完结（成书 0 字 + 标记 completed 是最难恢复的死局）
        proj.log("⛔ 没有可成书的章节，取消完结；请重新「继续」以重建规划")
        plan["status"] = "planning"
        proj.save_plan(plan)
        return
    plan["status"] = "validating"
    proj.save_plan(plan)
    min_words = plan.get("minWordsPerChapter", 3000)
    soft_floor = int(min_words * 0.6)
    _expr = express.on(plan.get("config") or {})
    if _expr:
        # 极速模式：不重写失败章、不跑五角色审校、不触发放行门禁。
        # 成书编译照常——用户要的就是「最短时间内拿到一本完整的书」。
        proj.log("⚡ 极速模式：跳过失败章重写与全书审校，直接成书（初稿）")
    else:
        for round_no in range(3):
            # v3.1.0：只重写「真失败」的章。旧逻辑把 soft-pass（完成但未达标，wcp=False）
            # 也当失败整章重写，几百章的书等效无限循环、服务一重启就永远卡在「校验中」。
            failed = [c for c in plan["chapters"]
                      if c.get("status") == "failed"
                      or (c.get("status") == "completed" and (c.get("wordCount") or 0) < soft_floor)]
            if not failed:
                break
            capped, overflow = failed[:10], failed[10:]
            proj.log(f"🔁 校验第{round_no+1}轮：{len(failed)}章真失败，本轮重写 {len(capped)} 章"
                     + (f"（其余 {len(overflow)} 章下轮继续）" if overflow else ""))
            for ch in capped:
                ch["status"] = "failed"
                _write_chapter(proj, ch, min_words, 3)
            plan = proj.plan()
    # 分层编辑审稿（可配关；report=出修订记录，autofix=有界重写 high 项）
    val = _cfg_defaults().get("validation") or {}
    _fr_cfg = _cfg_defaults().get("final_review")
    _fr_on = True if not isinstance(_fr_cfg, dict) else bool(_fr_cfg.get("enabled", True))
    if not _expr and (val.get("enabled", True) or _fr_on):
        try:
            # v4.38.0：成书终审按作者定的顺序一次跑完——
            # ①字数 → ②评分（<60 立即改，60–80 待定）→ ③全书校验。
            # 它内部会调用 _run_layered 写 13/14 报告，并额外写 15-成书终审.md。
            res = final_review.run_novel(proj, trigger="auto")
            if res.get("ok"):
                proj.log(f"🧾 成书终审：字数补足 {res['words']['fixed']} 章；"
                         f"全书总评 {res['book']['total']}（结构"
                         f"{'可接受' if res['book']['structure_ok'] else '需处理'}）；"
                         f"60–80 分章节裁决 {res['deferred_decision']} → 15-成书终审.md")
            else:
                proj.log(f"⚠️ 成书终审未完成：{res.get('error') or '未知原因'}")
        except Exception as e:
            proj.log(f"⚠️ 成书终审失败（不影响成书）：{e}")
        plan = proj.plan() or plan   # 终审可能补字数/重写章节：重新读盘再编译

    # v4.32.2：成书 = 所有正文文件齐备。此刻把「状态与磁盘分叉」一次性对账：
    # 总编辑看护打回的 pending、校验轮标 failed 都只改状态不删文件，而下面
    # 的编译按文件拼。不对账就会留下「100 章正文 + 进度条 74」的永久错位，
    # 且「极速续写」会把这 26 章当待写章重新覆盖一遍。
    _repaired = reconcile_completed_chapters(plan, proj.path)
    if _repaired:
        proj.log(f"🧩 成书对账：{_repaired} 章正文齐备但状态未标完成，已回填（不重写正文）")

    # v4.33.8：成书对账二道闸——正文文件不齐不编译、不标 completed（48/50 也算未完成）。
    # reconcile_completed_chapters 已把「有文件但状态缺」的章回填，走到这里还缺文件就是真缺章：
    # 状态置 paused，点「继续」补齐后自然重新走到成书。
    _missing = _missing_chapter_nos(proj, plan)
    if _missing:
        plan["status"] = "paused"
        proj.save_plan(plan)
        proj.log(f"🛑 成书拦截：正文缺 {len(_missing)}/{len(plan['chapters'])} 章"
                 f"（缺：{_missing[:12]}{'…' if len(_missing) > 12 else ''}），不标 completed；点「继续」补齐后再成书")
        _evt(os.path.basename(proj.path), "writer", phase="warn",
             title="成书对账拦截：正文不齐不放行",
             output=f"缺 {len(_missing)} 章：{_missing[:12]}")
        return

    # 成书编译（剥离规划元信息，只保留章题/引子/正文）
    parts, total = [], 0
    for ch in plan["chapters"]:
        fp = _chapter_file_path(proj, ch)
        if os.path.exists(fp):
            parts.append(_clean_chapter_text(open(fp, encoding="utf-8").read()))
            total += ch.get("wordCount") or 0
    book_path = os.path.join(proj.path, f"成书-{plan['novelName']}.md")
    # v4.15.3：成书署名——向导笔名（plan.config.penname）→ 作品 meta.author
    _author = (str((plan.get("config") or {}).get("penname") or "").strip()
               or str(((plan.get("meta") or {}).get("author")) or "").strip())
    _byline = f"\n> 作者：{_author}" if _author else ""
    atomic_write_text(book_path,
                      f"# {plan['novelName']}\n\n> 共 {len(plan['chapters'])} 章 · 约 {total} 字{_byline}\n\n"
                      + "\n\n---\n\n".join(parts))
    plan["status"] = "completed"
    plan["totalWords"] = total
    proj.save_plan(plan)
    proj.log(f"📚 《{plan['novelName']}》成书完成：{total} 字，文件：成书-{plan['novelName']}.md")
    # 放行门禁：成书后自动（后台线程）带要求重写到 ≥达标线，不阻断成书；已放行则跳过
    # v0.7：一键完稿驱动时由 ⑤ 统一门控，此处不再二次触发（避免同书 6 轮冗余 LLM）
    # v4.24.0：极速模式不触发放行门禁——它本质是「全书重写到 90 分」，与极速模式互相矛盾
    # v4.38.0：成书终审已按 60/80/75 政策做完评分与有界重写；旧门禁会把 60–80 的章
    # 无差别重写到 90，正好推翻作者刚定的策略——默认不再自动触发（手动 /api/release 仍可用）。
    if (_cfg_defaults().get("release_gate", True) and not _fr_on and not _expr
            and not ((plan.get("meta") or {}).get("released"))
            and not one_shot_driving(os.path.basename(proj.path))):
        _gkey = os.path.basename(proj.path)
        threading.Thread(target=lambda: run_release_gate(_gkey), daemon=True).start()
        proj.log("🔓 成书后自动触发放行门禁（后台定向重写到 ≥ 达标线，约几分钟）…")
    # 偏好记忆
    p = workflow.load_prefs()
    p["preferences"]["creationHistory"].append(
        {"novel": plan["novelName"], "date": datetime.date.today().isoformat(),
         "chapters": len(plan["chapters"]), "words": total, "genre": plan["config"].get("genre")})
    p["preferences"]["typicalChapterCount"] = len(plan["chapters"])
    g = p["preferences"]["favoriteGenres"]
    if plan["config"].get("genre") and plan["config"]["genre"] not in g:
        g.append(plan["config"]["genre"])
    workflow.save_prefs(p)

def _run_layered(proj, mode, max_rounds, progress_cb=None):
    """L1 确定性引擎 + 五角色审校 + 百分制；autofix 且未达标时对 high 项有界重写并重评。
    写 13-修订记录.md + 14-质量报告.md。v4.17.1：progress_cb 透传给分层采样评审。"""
    plan = proj.plan(); cfg = plan["config"]
    _book_skills_into(cfg, plan)   # v3.0.0：审校/总编同样吃到本书绑定
    pdir = proj.path
    min_words = plan.get("minWordsPerChapter", 3000)
    _t0 = time.perf_counter()   # v4.21.0：终审耗时
    # v4.21.0：创作事件——全书终审开始（agent=editor；自动完结与手动审稿共用此入口）
    _evt(_bkey(proj), "editor", phase="start", title="全书终审",
         thinking="先跑确定性引擎 L1，再五角色分工评审，按权重合成百分制并判达标线")

    def _book():
        return "\n\n".join(_clean_chapter_text(open(_chapter_file_path(proj, c), encoding="utf-8").read())
                           for c in plan["chapters"] if os.path.exists(_chapter_file_path(proj, c)))

    book_text = _book()
    l1 = continuity.run_project(pdir, min_words=min_words)
    pass_line = int((_cfg_defaults().get("validation") or {}).get("pass_line", workflow.PASS_LINE))
    # v4.17.0：超长篇走分层采样评审——此前只读前 3 万字就给全书打分，几百万字的书
    # 评审只见到开头 3%，必然评出假低分。双轨合成：段评均分×0.6 + 逐章分均分×0.4。
    _book_cn = len(re.findall(r"[\u4e00-\u9fff]", book_text))
    if _book_cn > 60000 and _cfg_defaults().get("layered_book_review", True):
        proj.log(f"📖 超长篇（约 {_book_cn // 10000} 万字）→ 分层采样评审（8 段并行 + 逐章分合成）…")
        _pcs = [p.get("score") for p in per_chapter_scores(proj) if isinstance(p.get("score"), (int, float))]
        _ch_avg = (sum(_pcs) / len(_pcs)) if _pcs else None
        review = workflow.longform_book_review(book_text, cfg, l1["findings"], chapter_avg=_ch_avg,
                                               progress_cb=progress_cb) or {}
        _meta = review.get("_meta") or {}
        proj.log(f"📊 分层评审完成：{_meta.get('slices', '?')} 段采样 × 五角色；"
                 + (f"双轨合成 {_meta.get('blended_total')} 分（逐章均分 {_meta.get('chapter_avg')}）" if _meta.get("chapter_avg") else "（无逐章分，仅段评）"))
    else:
        review = workflow.five_role_review(book_text, cfg, l1["findings"], key=_bkey(proj)) or {}
    total = workflow.score_dimensions(review.get("scores"))
    if isinstance((review.get("_meta") or {}).get("blended_total"), (int, float)):
        # 双轨合成总分作为最终总分（段评均分×0.6 + 逐章分均分×0.4）
        _blend = review["_meta"]["blended_total"]
        proj.log(f"📊 双轨合成：段评均分与逐章分加权 → {total} → 最终 {_blend}")
        total = int(round(_blend))
    fixed = 0
    if mode == "autofix" and total < pass_line:
        for act in (review.get("fix_actions") or [])[:max_rounds]:
            cno = act.get("chapter")
            if not isinstance(cno, int):
                continue
            ch = next((c for c in plan["chapters"] if c["chapterNumber"] == cno), None)
            if not ch:
                continue
            fp = _chapter_file_path(proj, ch)
            old = open(fp, encoding="utf-8").read()
            base_score = score_chapter(proj, cno)
            new = re.sub(r"```[a-zA-Z]*\n?", "", workflow.fix_chapter(old, act.get("action", ""), {"cfg": cfg})).strip()
            # v4.22.1：审稿修复稿也过净化——只留四段结构，修复说明/评分不落盘
            new = purity.sanitize_chapter(new) if new else ""
            _why = rewrite_reject_reason(old, new)
            if not _why:
                _g = book_health.save_chapter(proj, cno, new, label="审稿修复前",
                                              kind="fix", orig=old)
                if _g.get("ok"):
                    new_score = score_chapter(proj, cno)
                    if (base_score is not None and new_score is not None
                            and new_score < base_score):
                        _rb = book_health.save_chapter(
                            proj, cno, old, label="修复后评分更低，回退", kind="restore")
                        proj.log(f"↩️ 第{cno}章审稿修复后 {new_score} < 原稿 {base_score}，"
                                 f"已回退原稿{'（回退失败）' if not _rb.get('ok') else ''}")
                    else:
                        fixed += 1
                else:
                    proj.log(f"↩️ 第{cno}章审稿修复被门禁拦下（{_g.get('reason')}），保留原稿")
            else:
                proj.log(f"↩️ 第{cno}章审稿修复被拒（{_why}），保留原稿")
        if fixed:
            book_text = _book()
            review = workflow.five_role_review(book_text, cfg, l1["findings"], key=_bkey(proj)) or {}
            total = workflow.score_dimensions(review.get("scores"))
    reader_data = workflow.reader_panel(book_text, cfg)[:3] if _cfg_defaults().get("reader_panel") else []
    _write_quality_report(proj, l1, review, total, mode, fixed, pass_line, reader_data=reader_data)
    _write_revision_log(proj, review, mode, fixed, total)
    # v4.17.2：findings/fix_actions 持久化（多岗位并行改写时一次性下发问题清单）
    try:
        atomic_write_json(os.path.join(pdir, "20b-审稿findings.json"), {
            "at": datetime.datetime.now().isoformat(timespec="seconds"),
            "total": total, "pass_line": pass_line,
            "findings": (review.get("findings") or [])[:60],
            "fix_actions": (review.get("fix_actions") or [])[:12]})
    except Exception:
        pass
    # v4.21.0：创作事件——全书终审完成（结论摘要 + 耗时）
    _evt(_bkey(proj), "editor", phase="done", title="全书终审",
         output=f"百分制 {total}（达标线 {pass_line}，{'达标' if total >= pass_line else '未达标'}）"
                + (f" · autofix {fixed} 处" if fixed else ""),
         ms=int((time.perf_counter() - _t0) * 1000))
    return {"scores": review.get("scores"), "total": total, "pass": total >= pass_line,
            "findings": review.get("findings"), "l1": l1["findings"], "fixed": fixed, "book": book_text}

def _write_revision_log(proj, review, mode, fixed, total):
    """写 13-修订记录.md（五角色结论 + 评分 + 待改进清单）。"""
    scores = review.get("scores") or {}
    findings = review.get("findings") or []
    lines = ["# 修订记录", f"> 五角色审校 · 模式 {mode} · autofix 已修 {fixed} 处 · 百分制 {total} · {datetime.datetime.now():%Y-%m-%d %H:%M}", ""]
    lines.append("## 五角色结论（证据→结论）")
    for fd in findings[:40]:
        lines.append(f"- 【{fd.get('role','?')}·{fd.get('severity','?')}】第{fd.get('chapter','?')}章 {fd.get('problem','')}\n  证据：{fd.get('evidence','')}")
    lines.append("\n## 评分（各维 0-10，权重见 14-质量报告）")
    lines.append("| 维度 | 分 |\n|---|---|" + "".join(f"\n| {k} | {v} |" for k, v in scores.items()))
    items = [f"{i}. 第{a.get('chapter','?')}章：{a.get('action','')}" for i, a in enumerate((review.get("fix_actions") or [])[:8], 1)]
    lines.append("\n## 待改进清单（按优先级）\n" + "\n".join(items) if items else "\n## 待改进清单（按优先级）\n（无 high 项）")
    lines.append("\n_百分制合计见 14-质量报告（权重：结构20/因果20/人物15/连续性20/语言15/读者体验10）。_")
    atomic_write_text(os.path.join(proj.path, "13-修订记录.md"), "\n".join(lines) + "\n")

def _write_quality_report(proj, l1, review, total, mode, fixed, pass_line, reader_data=None):
    """写 14-质量报告.md（L1 + 五角色 + 百分制 + 达标判定 + P5 读者人格）。"""
    w = workflow.SCORE_WEIGHTS
    scores = review.get("scores") or {}
    l1rows = "\n".join(f"| {f.get('check')} | 命中 | {f.get('severity')} | {f.get('location')} |"
                       for f in l1["findings"]) or "| — | 无命中 | — | — |"
    revrows = "\n".join(f"| {fd.get('role')} | {fd.get('problem','')} | {fd.get('evidence','')} |"
                        for fd in (review.get("findings") or [])[:12]) or "| — | — | — |"
    scorows = "\n".join(f"| {k} | {w[k]} | {scores.get(k,'—')} |" for k in w)
    ok = "是" if total >= pass_line else "否"
    body = (f"# 质量报告\n> 五角色审校 + 确定性引擎 · 模式 {mode} · autofix {fixed} 处 · {datetime.datetime.now():%Y-%m-%d %H:%M}\n\n"
            f"## 1) 确定性规则（bot/continuity.py，零成本）\n| 检查 | 命中 | severity | 位置 |\n|---|---|---|---|\n{l1rows}\n\n"
            f"## 2) 五角色 LLM 审校\n| 角色 | 结论 | 证据 |\n|---|---|---|\n{revrows}\n\n"
            f"## 3) 百分制评分与达标\n| 维度 | 权重 | 得分(0-10) |\n|---|---|---|\n{scorows}\n"
            f"| **合计（百分制）** | 100 | **{total}** |\n\n"
            f"- 达标线：**{pass_line}** · 达标：**{ok}** · 修订：{'autofix ' + str(fixed) + ' 处' if fixed else '无（report）'}\n"
            f"- 是否可出书：**{ok}**\n")
    # v0.5 M1：逐章评分表（<90 标红 ⚠️，可据此单独重写）
    pcs = per_chapter_scores(proj)
    if pcs:
        _rows = "\n".join(
            f"| 第{c['ch']}章 | **{c['score'] if c['score'] is not None else '—'}** | {'、'.join(c['weak'] or []) or '—'} "
            f"| {'⚠️ 未达标' if (c['status'] == 'below') else ('✅ 达标' if c['status']=='pass' else '未评')} |"
            + (f" {c['verdict'][:30]}" if c.get('verdict') else "") + " |"
            + ("<br>".join(f"「{e.get('quote','')[:40]}」{e.get('why','')[:30]}" for e in (c.get("evidence") or [])[:2])
               or "—") + " |"
            for c in pcs)
        body += (f"\n## 4) 逐章评分（M1 · <{pass_line} 自动/手动重写）\n"
                 f"| 章节 | 百分制 | 薄弱维度 | 达标 | 判定 | 评分证据 |\n|---|---|---|---|---|---|\n{_rows}\n")
    if reader_data:
        body += ("\n## P5 读者人格 beta 读（3 类读者试读）\n"
                 + "".join(f"- **{r.get('persona','读者')}**：追读「{str(r.get('追读点',''))[:50]}」｜弃书「{str(r.get('弃书点',''))[:50]}」｜建议「{str(r.get('建议',''))[:70]}」\n"
                           for r in reader_data[:3]))
    elif _cfg_defaults().get("reader_panel"):
        body += "\n## P5 读者人格 beta 读\n- （本次未产生数据）\n"
    atomic_write_text(os.path.join(proj.path, "14-质量报告.md"),
                      body + "\n_模板：quality-report（一幕·一幕·YIMU 神笔 · 一幕·神笔 NovelCraft）。_")

def validate_project(proj, mode="report", max_rounds=2, progress_cb=None):
    """端点用：对已完成/任意项目按需跑分层审稿（report 或 autofix），返回 JSON 摘要。"""
    plan = proj.plan()
    plan["status"] = "validating"
    proj.save_plan(plan)
    proj.log(f"🔍 手动分层审稿（{mode}）…")
    res = {}
    try:
        res = _run_layered(proj, mode, max_rounds, progress_cb=progress_cb)
        proj.log(f"✅ 五角色审校 + 确定性引擎完成：百分制 {res.get('total')}（达标 {'是' if res.get('pass') else '否'}），"
                 f"autofix {res.get('fixed', 0)} 处 → 14-质量报告.md")
    except Exception as e:
        proj.log(f"⚠️ 分层审稿失败：{e}")
    finally:
        p2 = proj.plan()
        p2["status"] = "completed"
        proj.save_plan(p2)
    return res

def _write_loop_safe(proj: Project, batch_size=None):
    """v5.5.1 外层收口壳：写作线程走任何异常路径（包括主 try 之前的崩溃、finally 自身
    再抛错）都必须保证 _RUNNING_BOOKS / Project.running / mark_pipeline / livejob /
    线程登记全部收口。v4.39.1 的 reconcile 只救「进程重启」，救不了「进程活着但批量
    线程已死」——那种残留会把「继续」永远拦在防重入上（实测《实习生掉马那天》停摆形态）。"""
    _bk = os.path.basename(proj.path)
    with _RUNNING_LOCK:
        _RUNNING_THREADS[_bk] = threading.current_thread()
    try:
        _write_loop(proj, batch_size)
    except Exception as e:
        try:
            proj.log(f"💥 写作线程外层兜底收口（线程即将退出）：{type(e).__name__}: {str(e)[:120]}")
        except Exception:
            pass
        try:
            journal.update(proj.path, status="paused", stage="interrupted",
                           note=f"写作线程崩溃：{str(e)[:80]}（点「继续」重启）")
            journal.remember(proj.path, "system", f"写作线程异常退出：{str(e)[:100]}（已收口，可继续）")
        except Exception:
            pass
    finally:
        with _RUNNING_LOCK:
            _RUNNING_THREADS.pop(_bk, None)
        try:
            proj.running = False
        except Exception:
            pass
        _set_book_running(_bk, False)
        try:
            mark_pipeline(_bk, False)
        except Exception:
            pass
        try:
            from . import livejob as _lj2
            if _lj2.is_active(_bk):
                _lj2.finish(_bk, ok=False, detail="写作线程已退出，登记收口")
        except Exception:
            pass


def _write_loop(proj: Project, batch_size=None):
    _sem = _write_semaphore()          # v0.3 P3：并发（默认 2 本同时写，超出排队）
    _sem.acquire()
    llm.book(os.path.basename(proj.path), "writing")   # v0.3.x：写稿 token 归集到该书
    # v4.24.12：运行标志在这里设，而不是只在 start_writing 里设。
    # 一键完稿（one_shot）直接调 _write_loop 绕过了 start_writing，
    # 于是写作期间 running 一直是 False —— 前端创作状态按钮显示成「继续」
    # （点下去其实正在写），/api/book-live 也报 running:false。
    # finally 里有对称的清除，这里重复设也无副作用（set 幂等）。
    _bk = os.path.basename(proj.path)
    _set_book_running(_bk, True)
    proj.running = True
    mark_pipeline(_bk, True)   # v4.26.0：小说主链路也纳入 mark_pipeline 收口（总编辑上下车）
    # v5.3.0：批量任务启动时冻结提示词生效版本——本批全程用启动那一刻的提示词，
    # 运行中用户改提示词不串批次（引用计数快照，见 bot/prompts_store.freeze；thaw 在 finally）。
    try:
        prompts_store.freeze()
    except Exception:
        pass
    # v4.34.2：实时作业登记必须由写作循环自己收口。此前 /api/continue 先 livejob.begin()
    # 登记「正在继续写作」，而这里退出时只清 running / mark_pipeline，从不 finish——
    # 于是每点一次「继续」，就留一条永远「未结束」的登记，前端按
    # `data.running || (job && !job.finished)` 判定，整本书会一直显示「创作中」，
    # 直到 30 分钟活性超时才自愈。用户看到的就是「明明停了却一直说在创作」。
    try:
        from . import livejob as _lj
    except Exception:      # 埋点模块缺失不该影响写作
        _lj = None
    try:
        recover_pending_rewrites(proj)   # v4.38.1：上次重写评分中断的章节先还原
    except Exception:
        pass
    _stop_note = ""        # 收口说明（写进实时作业登记，前端据此说「为什么停」）
    _stop_ok = True
    try:
        plan = _ensure_writable_plan(proj)
        if not plan:
            _stop_note, _stop_ok = "没有可写的章节（规划缺失或章节已全部完成）", False
            return
        plan["status"] = "in_progress"
        proj.save_plan(plan)
        _ensure_layered_plan(proj)
        # v4.24.0：极速模式——不评分、不重写、不按批停，一口气写完
        _expr = express.on(plan.get("config") or {})
        if _expr:
            proj.log("⚡ 极速模式：不评分、不重写，一口气写完全部章节（保留章卡与前情摘要，连续性不打折）")

        def _live_express() -> bool:
            """v4.24.15：每章重新问一次——极速开关是**动态**的，用户随时可切。

            原实现把启动那一刻的速度存进 `_expr` 用到底：中途切开关会出现
            「界面变了、这批还是不评分/还是按批停」的分叉。写作线程只持有一个
            Project，`proj.plan()` 每次读盘，所以这里拿到的就是用户刚刚点的值。
            开关只在章与章之间生效——一章写到一半不会换档（换档会把同章的
            字数线与评分逻辑撕成两半）。
            """
            try:
                return express.on((proj.plan() or {}).get("config") or {})
            except Exception:
                return _expr

        # v4.22.2：登记任务档案——「继续」据此知道上次在做什么、做到第几章
        _pdir = proj.path
        _bkey_ = os.path.basename(_pdir)
        _total_ch = len(plan.get("chapters") or [])
        _done0 = sum(1 for c in (plan.get("chapters") or []) if c.get("status") == "completed")
        _cur = journal.current_task(_pdir)
        if not (isinstance(_cur, dict) and _cur.get("kind") == "writing"):
            journal.begin(_pdir, "writing", f"写《{proj.name}》",
                          params={"batch_size": str(batch_size)}, total=_total_ch,
                          note=f"从第 {_done0 + 1} 章继续" if _done0 else "")
            journal.progress(_pdir, done=_done0, total=_total_ch)
        else:
            journal.progress(_pdir, done=_done0, total=_total_ch, stage="writing")

        # v4.15.0：batch_size 控制每批写多少章
        # v4.24.15：判据改成实时值——启动时是标准、写到一半切极速，这一批也不该再按批停。
        wrote = 0
        _plan_blocked = False
        batch_limit = None
        if batch_size is not None and not _live_express():
            if str(batch_size).lower() in ("all", "0"):
                batch_limit = None  # 全部写完
            else:
                try:
                    batch_limit = int(batch_size)
                except (ValueError, TypeError):
                    batch_limit = None

        for ch in plan["chapters"]:
            if is_paused(proj):
                break
            if batch_limit is not None and wrote >= batch_limit and not _live_express():
                # v4.15.6：本批额度用尽——仅当后面还有未完成章时才停；
                # 若刚好写完全书，落到循环自然结束走 _validate_and_finish 正常完结。
                _no = ch.get("chapterNumber") or 0
                _rest = [c for c in (plan.get("chapters") or [])
                         if (c.get("chapterNumber") or 0) > _no and c.get("status") != "completed"]
                if _rest:
                    # v4.20 C3：批次收尾 → 规划师校准（每批一次，盯规划有没有跑偏；失败不阻断暂停返回）
                    try:
                        workflow.plan_drift_check(proj, plan.get("config") or {}, wrote)
                    except Exception:
                        pass
                    proj.log(f"📦 本批已写 {wrote} 章（batch={batch_limit}），停在当前进度。说「再写N章」或「写完全部」继续。")
                    # v4.34.1：批量停是「写完一批的正常停」，不是用户暂停——此前置
                    # meta.paused=True 与用户暂停不可区分，总编辑会说「你点的暂停」，
                    # 界面也显示已暂停。现在 status 留在运行态（running=False → 前端
                    # 显示「待继续」），用 meta.batch_stopped 标记真实原因。
                    plan2 = proj.plan(); plan2["status"] = "in_progress"
                    _m2 = plan2.setdefault("meta", {})
                    _m2.pop("paused", None)
                    _m2["batch_stopped"] = True
                    proj.save_plan(plan2)
                    journal.update(_pdir, status="paused", note=f"本批写完 {wrote} 章，等待下一步指令")
                    journal.remember(_pdir, "system", f"本批已写 {wrote} 章后停下（按每批章数设置），进度已存档")
                    _stop_note = f"本批已写 {wrote} 章（按每批 {batch_limit} 章），停在当前进度"
                    _skeleton_refresh(os.path.basename(proj.path))
                    return
            _msg = budget_blocked(proj)
            if _msg:
                _pause_for_budget(proj, _msg)
                break
            if ch["status"] != "completed":
                _maybe_replan(proj, ch["chapterNumber"])
                # v4.22.2：章卡是占位卡就先补真规划；补不出来不许硬写（防长篇跑偏）
                if not _ensure_card_planned(proj, ch["chapterNumber"]):
                    _plan_blocked = True
                    break
                journal.progress(_pdir, current=ch["chapterNumber"], stage="writing")
                _write_chapter(proj, ch, plan.get("minWordsPerChapter", 3000), 3)
                wrote += 1
                _p_now = proj.plan() or {}
                _done_now = sum(1 for c in (_p_now.get("chapters") or [])
                                if c.get("status") == "completed")
                journal.progress(_pdir, done=_done_now,
                                 current=ch["chapterNumber"], stage="writing")
                # v4.34.2：每章一次心跳——登记里的 updated_at 不刷新的话，一写几小时的
                # 长批次会被 livejob 的 30 分钟活性超时判成「泄漏行」提前抹掉。
                if _lj is not None:
                    try:
                        _lj.update(_bk, detail=f"正在写第 {ch['chapterNumber']} 章",
                                   done=_done_now, total=_total_ch)
                    except Exception:
                        pass
                _skeleton_refresh(os.path.basename(proj.path))   # v0.9.0：每写完一章即刷新写作骨架
                # v5.8.0：人机共同创作检查点——每章写完（写盘+评分/门禁既有链路全部走完）
                # 问一次「本书开了逐章确认吗」：开了就停在这里等作者拍板再写下一章。
                # 与极速开关同款动态语义（collab_review_on 每章实时读盘）；极速模式不启用
                # （保持一键直出，协作位留给用户事后手动开）；一键完稿（one_shot）同样是
                # 明确的「自动驾驶」指令，不中途停；作者已请求暂停的（人工暂停优先）
                # 也不改挂协作位。批量 N 章/一口气写完同样每章都停。
                if not _live_express() and collab_review_on(proj) \
                        and not is_paused(proj) \
                        and _bkey(proj) not in _ONESHOT_DRIVING \
                        and _collab_pause_now(proj, ch["chapterNumber"]):
                    break
                if is_paused(proj):
                    break
        if _plan_blocked:
            # v4.34.1：规划卡停是系统停，不是用户暂停——不置 meta.paused（总编辑
            # 不再误报「你点的暂停」），用 meta.plan_blocked 标记真实原因。
            plan = proj.plan(); plan["status"] = "in_progress"
            _mb = plan.setdefault("meta", {})
            _mb.pop("paused", None)
            _mb["plan_blocked"] = True
            proj.save_plan(plan)
            proj.log("⏸ 因规划不全暂停：上面的章卡缺本章目标/冲突，补齐后点「继续」即可接着写")
            journal.update(_pdir, status="paused", stage="plan_blocked",
                           note="章卡缺目标/冲突，已暂停")
            journal.remember(_pdir, "system", "因章卡不全暂停（不是模型故障）")
            _stop_note, _stop_ok = "章卡不全（缺本章目标/冲突），已停下等补规划", False
            _skeleton_refresh(os.path.basename(proj.path))
            return
        if is_paused(proj):
            plan = proj.plan(); plan["status"] = "paused"; proj.save_plan(plan)
            # v5.8.0：协作检查点的停与「人工暂停」分开口径——账面同样是 paused，
            # 但任务档案、日志与实时作业结论要说清「在等作者逐章确认」，否则总编辑
            # 会回「你点的暂停」、前端也说不出为什么停。
            _ac = await_collab_no(((plan.get("meta") or {}).get("pausedReason")) or "")
            if _ac:
                proj.log(f"🤝 协作模式：第 {_ac} 章已完成，等待你把关"
                         f"（说「继续」采用并写下一章 /「重写本章」重新生成 / 工作台改稿后说「采用继续」）")
                journal.update(_pdir, status="paused", stage="await_collab",
                               note=f"第 {_ac} 章完成，等待作者确认（协作模式）")
                journal.remember(_pdir, "system",
                                 f"第 {_ac} 章已完成，等待你把关：说「继续」采用并写下一章；"
                                 f"「重写本章」重新生成；去工作台改稿后说「采用继续」")
                _stop_note = f"协作模式：第 {_ac} 章完成，等待作者确认后继续"
            else:
                proj.log("⏸ 已暂停（停在当前进度，点「▶继续」恢复；也可「⏹ 停止」）")
                journal.update(_pdir, status="paused", note="人工暂停，进度已存档")
                journal.remember(_pdir, "system", "写作已暂停，点继续可从中断处接着写")
                _stop_note = f"已暂停，停在当前进度（已完成 {wrote} 章）"
            _skeleton_refresh(os.path.basename(proj.path))
            return
        # v4.20 C3：完结收尾前最后一轮规划师校准（纠偏指引会注入校验轮里失败章的重写；失败不阻断完结）
        # v4.24.0：极速模式跳过——纠偏指引只服务于「校验轮里失败章的重写」，而极速不跑校验轮
        # v4.24.15：实时判据——收尾前用户刚开启极速，这一轮校准同样不该跑
        if not _live_express():
            try:
                workflow.plan_drift_check(proj, (proj.plan() or {}).get("config") or {}, wrote)
            except Exception:
                pass
        _validate_and_finish(proj)
        journal.finish(_pdir, "done", note="全书完成")
        journal.remember(_pdir, "system", "全书写作完成")
        _stop_note = f"全书写作完成（本轮写 {wrote} 章）"
        _skeleton_refresh(os.path.basename(proj.path))   # v0.9.0：全书写完 → 刷新写作骨架
    except llm.BudgetExceeded as e:
        _pause_for_budget(proj, str(e))
        # 保留为「可续跑」状态（不能 finish，否则「继续」查不到任务档案）
        journal.update(proj.path, status="paused", stage="interrupted",
                       note=f"预算用尽：{str(e)[:80]}")
        _stop_note, _stop_ok = f"token 预算用尽：{str(e)[:60]}", False
    except Exception as e:
        proj.log(f"💥 写作异常中断（说「继续」可续写）：{e}")
        _evt(os.path.basename(proj.path), "system", phase="warn", title="写作异常中断",
             output=str(e)[:120])
        plan = proj.plan()
        plan["status"] = "in_progress"
        proj.save_plan(plan)
        # 关键：任务档案保留失败现场（阶段 + 当前章 + 草稿），「继续」才能精确接着跑
        journal.update(proj.path, status="paused", stage="interrupted",
                       note=f"上游/异常中断：{str(e)[:80]}")
        journal.remember(proj.path, "system", f"写作异常中断：{str(e)[:100]}（草稿已保存，可继续）")
        _stop_note, _stop_ok = f"写作异常中断：{type(e).__name__}", False
    finally:
        _sem.release()
        proj.running = False
        # v4.34.2：实时作业登记先收口（与 /api/continue 的 livejob.begin 对称），再下车——
        # mark_pipeline 下车时也会兜底 finish，但它只会说「本轮已结束」；先收口才能把
        # 「本批已写 N 章」「章卡不全」「预算用尽」这类真实原因留给前端。
        # 顺序反了就会被兜底文案盖掉。
        if _lj is not None:
            try:
                if _lj.is_active(_bk):
                    _lj.finish(_bk, ok=_stop_ok, detail=_stop_note or "本轮已结束")
            except Exception:
                pass
        _set_book_running(os.path.basename(proj.path), False)
        mark_pipeline(os.path.basename(proj.path), False)   # v4.26.0：对称下车
        try:
            prompts_store.thaw()    # v5.3.0：与本函数开头的 freeze 配对（多余调用无害）
        except Exception:
            pass

# v0.3 P3：并发写（同一时刻最多 N 本在写，N=defaults.concurrency 默认 2，超出排队）
_WRITE_SEM, _WRITE_SEM_N = None, 0
def _write_semaphore():
    global _WRITE_SEM, _WRITE_SEM_N
    try:
        n = int(_cfg_defaults().get("concurrency", 2))
    except Exception:
        n = 2
    if _WRITE_SEM is None or _WRITE_SEM_N != n:
        _WRITE_SEM = threading.Semaphore(max(1, n)); _WRITE_SEM_N = n
    return _WRITE_SEM

# ---------- v0.3 P3：定时任务（批量写 + 调度） ----------
SCHEDULES_FILE = os.path.join(DATA_ROOT_N, "schedules.json")
def load_schedules():
    try:
        return json.load(open(SCHEDULES_FILE, encoding="utf-8"))
    except Exception:
        return {}
def save_schedules(d):
    atomic_write_json(SCHEDULES_FILE, d)

def start_writing_batch(proj, limit):
    """v0.3 P3：只写最多 limit 章（定时批次用），写完停在当前进度，供下次续。
    v4.15.3：与 _write_loop 批量逻辑合并——委托 start_writing(batch_size=limit)，
    复用规划重建 / 暂停 / 预算 / 防重入 / 收束等全部守卫，不再维护第二套循环。"""
    if getattr(proj, "running", False) or _book_running(os.path.basename(proj.path)):
        return False
    try:
        _limit = max(1, int(limit))
    except (TypeError, ValueError):
        return False
    start_writing(proj, batch_size=_limit)
    return True

# ---------- 阶段0 中断续写检测 ----------

def discover_projects():
    out = []
    if not os.path.isdir(PROJECTS_DIR):
        return out
    for d in sorted(os.listdir(PROJECTS_DIR), reverse=True):
        pdir = os.path.join(PROJECTS_DIR, d)
        if os.path.exists(os.path.join(pdir, "02-写作计划.json")):
            try:
                out.append({"key": d, **Project(pdir, d).status()})
            except Exception:
                continue
    return out

# ---------- v0.2：作品库管理 + 审查后定向重写 ----------
import re as _re

_DIM_ADVICE = {
    "结构": "强化节奏曲线与钩子密度，每章结尾必留悬念/转折；检查三幕/章节结构是否失衡。",
    "因果可信": "补因果链：每个关键转折给出动机与代价，消除『突然』『莫名其妙』，设定与规则前后自洽。",
    "人物": "补人物弧与一致性：动机/性格/称谓前后统一，配角不工具化，主角成长可感。",
    "连续性": "修连续性：伏笔全部兑现或明确搁置、时间线/伤势/物品/身份不穿帮、人物姓名称谓不混用。",
    "语言": "去 AI 腔：少用『仿佛/瞬间/不由得』堆砌与空洞形容词，多用具体动作与感官细节，对话去书面腔。",
    "读者体验": "强化爽点/追读：数据化打脸、反转前置、情绪钩子密集，照顾读者代入与期待管理。",
}

def quality_score(pdir):
    """v2.5.0: 从 14-质量报告.md 或计划文件章节级 quality_signals 抽百分制平均分；缺失 → None。"""
    # 1) 优先读质量报告文件（审稿后生成，最准确）
    p = os.path.join(pdir, "14-质量报告.md")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            if "合计（百分制）" not in line:
                continue
            cells = [c for c in line.split("|") if c.strip()]
            for c in reversed(cells):          # 最后一格才是真实合计分
                m = _re.search(r"\d+(?:\.\d+)?", c)
                if m:
                    return float(m.group())
            break
    # 2) v2.5.0: 没有报告文件时，从计划文件的章节级 quality_signals 动态计算
    try:
        med, pj, plan = _plan_of(pdir)
        if not plan:
            return None
        scores = []
        for ch in (plan.get("chapters") or []):
            if not isinstance(ch, dict):
                continue
            qs = ch.get("quality_signals")
            if isinstance(qs, dict):
                s = qs.get("score")
                if s is not None:
                    try:
                        scores.append(float(s))
                    except (ValueError, TypeError):
                        pass
        if scores:
            return round(sum(scores) / len(scores), 1)
    except Exception:
        pass
    # 3) v2.5.1: 没有任何评分数据时，基于已完成章节数估算一个临时分数
    try:
        med, pj, plan = _plan_of(pdir)
        if plan:
            chs = plan.get("chapters") or []
            done = done_chapters(plan, pdir)
            if done > 0:
                return min(85, 55 + done * 2)
    except Exception:
        pass
    return None

def _pass_line():
    return int((_cfg_defaults().get("validation") or {}).get("pass_line", workflow.PASS_LINE))

def _meta(proj):
    return (proj.plan() or {}).get("meta") or {}

# 四套引擎各写各的计划文件；文件名是项目文体唯一的判据。
_PLAN_BY_MEDIUM = (("novel", "02-写作计划.json"), ("script", "剧本计划.json"),
                   ("poetry", "诗词计划.json"), ("prose", "散文计划.json"),
                   ("thesis", "论文计划.json"),   # v4.6.0：论文
                   ("children", "儿童文学计划.json"), ("news", "新闻稿计划.json"),
                   ("copy", "文案计划.json"), ("other", "其他创作计划.json"))   # v4.10-4.13
_NAME_KEY = {"novel": "novelName", "script": "scriptName", "poetry": "poemName", "prose": "proseName", "thesis": "thesisName", "children": "bookName", "news": "newsName", "copy": "copyName", "other": "otherName"}
_FORM_LABEL_KEY = {"novel": "", "script": "formLabel", "poetry": "formLabel", "prose": "genreLabel", "thesis": "degreeLabel", "children": "typeLabel", "news": "typeLabel", "copy": "platformLabel", "other": "templateLabel"}
_OTHER_LABEL = {"completed": "已完成", "planning": "规划中", "writing": "写作中",
                "in_progress": "创作中", "paused": "待继续", "failed": "失败", "unknown": "草稿"}
# v4.33.6：状态徽章只描述「用户该做什么」，不描述计划文件里那个静态字段。
# 实测：一部 48/50 的短剧，引擎早就不在跑，作品库却写「创作中」——因为
# plan.status 还停在 in_progress。人在那儿看半天，以为机器在写，其实在等他点继续。
_RUNNING_STATES = ("in_progress", "planning", "writing", "validating")


def display_state_label(state: str, running: bool, paused: bool,
                        done: int = 0, total: int = 0) -> str:
    """把「计划状态 + 真实线程状态」翻译成一句人话。

    running 为真才叫「创作中」；没在跑但还有活没干完，就叫「待继续」。
    """
    st = str(state or "")
    if st == "completed":
        return "已完成"
    if paused:
        return "已暂停"
    if running:
        return "创作中"
    if st in _RUNNING_STATES:
        if total and done >= total:
            return "待校对"     # 集/章齐了但还没走完收尾流程
        return "待继续"
    return _OTHER_LABEL.get(st, st or "草稿")


def _live_running(key: str, running: bool, state: str) -> bool:
    """计划里的 running 之外，再看一眼实时作业登记（v4.33.1 的 livejob）。

    引擎准备素材的头 1-2 分钟还没起写盘线程，Plan.running 仍是 false；
    这段时间标签不能闪回「待继续」，否则用户以为点了没反应。
    """
    if running:
        return True
    if str(state or "") not in _RUNNING_STATES:
        return False
    try:
        from . import livejob
        return bool(livejob.is_active(key))
    except Exception:
        return False



def _plan_of(pdir):
    """(文体, 计划文件路径, plan)；没有任一计划文件的目录不算作品。"""
    for med, fname in _PLAN_BY_MEDIUM:
        pj = os.path.join(pdir, fname)
        if os.path.exists(pj):
            try:
                return med, pj, json.load(open(pj, encoding="utf-8"))
            except Exception:
                return med, pj, {}
    return "", "", {}


def _book_cfg(key):
    """严格读取全文体作品配置；作品/计划缺失或损坏时不得静默回落全局模型。"""
    pdir = _project_dir(str(key or ""))
    if not pdir or not os.path.isdir(pdir):
        raise FileNotFoundError("作品不存在或已被删除")
    _med, plan_path, plan = _plan_of(pdir)
    if not plan_path:
        raise ValueError("作品计划缺失")
    if not isinstance(plan, dict) or not plan:
        raise ValueError("作品计划不可读")
    cfg = plan.get("config") or {}
    return cfg if isinstance(cfg, dict) else {}


def medium_of_key(key) -> str:
    """v4.32.3：按磁盘计划文件判断文体，与作品库 library_item/library_all 同一事实源。

    key 前缀只是命名约定，不是判据：小说一键转短剧生成的目录叫
    「<小说key>-短剧」，没有 s_ 前缀，但它带着「剧本计划.json」。
    此前 /api/resume、/api/pause、/api/continue 只按前缀认引擎，把这类剧本
    当小说处理（「无法继续，没有未完成的任务」），并在剧本项目里写出小说规划文件。
    """
    try:
        pdir = _project_dir(key)
    except (ValueError, OSError, TypeError):
        return ""
    return _plan_of(pdir)[0]


def _lifecycle(meta):
    """v2.2 作品生命周期字段（展示口径，惰性判定不写盘）。

    archived_at=归档，trashed_at=回收站；旧数据只有 meta.archived=true 时按回收站兼容，
    因为旧版「归档」实际就是前端作品库里的回收站。"""
    meta = meta or {}
    archived_at = meta.get("archived_at")
    trashed_at = meta.get("trashed_at")
    archived = bool(archived_at)
    legacy_trash = bool(meta.get("archived")) and not archived_at and not trashed_at
    return {"archived": archived, "archived_at": archived_at or None,
            "trashed_at": trashed_at or None,
            "trashed": bool(trashed_at) or legacy_trash}


def _stage_label_of(med, code):
    """阶段码 → 中文名（S5=写作 等）；缺失返回空。"""
    try:
        from . import medium as _medium_mod
        return _medium_mod.stage_names(med).get(code or "", "")
    except Exception:
        return ""


def _other_medium_item(key, pdir, med, plan):
    """非小说作品：进度/字数取该文体引擎的 status()，小说专有字段留空而非造假值。
    项目对象用这里已解析好的 pdir 构造，避免各引擎自己的 PROJECTS_DIR 与本模块漂移。"""
    st = {}
    try:
        from bot import poetry_writer, prose_writer, script_writer
        from bot import thesis_writer, other_writer
        cls = {"script": script_writer.ScriptProject, "poetry": poetry_writer.PoetryProject,
               "prose": prose_writer.ProseProject, "thesis": thesis_writer.ThesisProject,
               "other": other_writer.OtherProject}[med]
        st = cls(pdir, key).status() or {}
    except Exception:
        st = {}
    meta = plan.get("meta") or {}
    state = str(st.get("state") or plan.get("status") or "unknown")
    total = int(st.get("total") or 0)
    done = int(st.get("done") or 0)
    # 各引擎的 form 不统一（剧本给码，诗词/散文给标签），展示一律取计划里的 *Label。
    form = plan.get(_FORM_LABEL_KEY[med]) or ""
    cfg = plan.get("config") or {}
    genre = ((cfg.get("genre") or "") if med == "script" else "") or form or "未分类"
    words = int(st.get("words") or 0)
    if state == "completed":
        total = max(total, 1)
        done = total   # 完成态按定稿算：诗词的轮数（如 1/3）只反映改稿轮数，不是完成度
    running = _live_running(key, bool(st.get("running")), state)
    label = display_state_label(state, running, bool(meta.get("paused")), done, total)
    return {"key": key, "name": st.get("name") or plan.get(_NAME_KEY[med]) or key,
            "medium": med, "form": form, "genre": genre,
            "state": state, "status_label": label,
            "done": done, "total": total,
            "progress": round(100 * done / total) if total else 0,
            "total_words": words, "running": running,
            "quality": None, "passing": None, "pass_line": _pass_line(),
            "released": None, "final_quality": None, "awaiting_title": False,
            "gate_rounds": None, "paused": bool(meta.get("paused")), "queued": 0,
            "halted": False, "stage": st.get("stage") or "",
            "stage_label": _stage_label_of(med, st.get("stage")), "verdict": st.get("verdict") or "",
            "created_at": plan.get("createdAt"), "updated_at": plan.get("updatedAt"),
            "favorite": bool(meta.get("favorite")), "tags": meta.get("tags", []),
            "pinned": bool(meta.get("pinned")),
            **_lifecycle(meta)}


def library_item(key, with_quality=True):
    """单个作品富元数据（作品库管理用）；文体由计划文件判定。"""
    try:
        pdir = _project_dir(key)
    except ValueError:
        return {}
    med, pj, plan = _plan_of(pdir)
    if not med:
        return {}
    if med != "novel":
        return _other_medium_item(key, pdir, med, plan)
    st = Project(pdir, key).status()
    genre = (plan.get("config") or {}).get("genre") or plan.get("genre") or "未分类"
    total_words = plan.get("totalWords") or st.get("words") or 0
    q = quality_score(pdir) if with_quality else None
    passing = (q is not None and q >= _pass_line()) if q is not None else None
    meta = _meta_from_plan(plan)
    state = st.get("state") or st.get("status")
    # 放行门禁 / 选名 待处理（来自 02.meta）
    released = meta.get("released")
    final_q = meta.get("final_quality")
    awaiting_title = bool(meta.get("awaiting_title"))
    label = display_state_label(state, _live_running(key, bool(st.get("running", False)), state),
                                bool(meta.get("paused")),
                                int(st.get("done", 0) or 0), int(st.get("total", 0) or 0))
    if state == "completed":
        label = "已出书"
    elif state == "awaiting_title":
        label = "选书名"
    elif state in ("planning", "awaiting_title") and not (st.get("total") or 0):
        label = "规划中"
    return {"key": key, "name": st.get("name") or key, "medium": "novel", "form": "",
            "genre": genre, "state": state,
            "status_label": label, "done": st.get("done", 0), "total": st.get("total", 0),
            "progress": round(100 * st.get("done", 0) / st.get("total", 1)) if st.get("total") else 0,
            "total_words": total_words,
            "running": _live_running(key, bool(st.get("running", False)), state),
            "quality": q, "passing": passing, "pass_line": _pass_line(),
            "released": released, "final_quality": final_q, "awaiting_title": awaiting_title,
            "gate_rounds": meta.get("gate_rounds"),
            "paused": bool(meta.get("paused")),
            "queued": len([q for q in (meta.get("queued_msgs") or []) if not q.get("consumed")]),
            "halted": bool(state == "in_progress" and not meta.get("paused") and total_words == 0),
            "created_at": plan.get("createdAt"), "updated_at": plan.get("updatedAt"),
            "favorite": bool(meta.get("favorite")), "tags": meta.get("tags", []),
            "pinned": bool(meta.get("pinned")),
            **_lifecycle(meta)}

def _meta_from_plan(plan):
    return plan.get("meta") or {}

def library_all(view="active", include_archived=None):
    """作品列表。view: active（默认，排除归档/回收站）/ archived / trash。
    include_archived=True 保留给旧调用方，等价于不过滤、返回全部。"""
    items = [library_item(d) for d in _project_dirs()]
    if include_archived:
        return items
    if view == "archived":
        return [i for i in items if i["archived"] and not i["trashed"]]
    if view == "trash":
        return [i for i in items if i["trashed"]]
    return [i for i in items if not i["archived"] and not i["trashed"]]

def _project_dirs():
    if not os.path.isdir(PROJECTS_DIR):
        return []
    return [d for d in sorted(os.listdir(PROJECTS_DIR), reverse=True)
            if _plan_of(os.path.join(PROJECTS_DIR, d))[0]]

def library_stats(items):
    ts = [i["total"] for i in items]
    qs = [i["quality"] for i in items if i["quality"] is not None]
    genres = {}
    for i in items:
        genres[i["genre"]] = genres.get(i["genre"], 0) + 1
    return {"count": len(items),
            "by_state": {s: sum(1 for i in items if i["state"] == s) for s in sorted({i["state"] for i in items})},
            "passing": sum(1 for i in items if i.get("passing") is True),
            "unrated": sum(1 for i in items if i.get("quality") is None),
            "avg_quality": round(sum(qs) / len(qs), 1) if qs else None,
            "total_words": sum(i["total_words"] for i in items),
            "genres": genres}

def set_meta(key, **fields):
    """收藏/标签/归档 等写入该作品自己的计划文件（文体由计划文件名判定）。"""
    try:
        pdir = _project_dir(key)
    except ValueError:
        return {}
    med, pj, plan = _plan_of(pdir)
    if not med:
        return {}
    plan["meta"] = plan.get("meta") or {}
    for k, v in fields.items():
        if k == "tags":
            plan["meta"]["tags"] = list(v or [])
        else:
            plan["meta"][k] = v
    plan["updatedAt"] = datetime.datetime.now().isoformat(timespec="seconds")
    atomic_write_json(pj, plan)
    return library_item(key)

def _now_iso():
    return datetime.datetime.now().isoformat(timespec="seconds")


def _mutate_meta(key, set_fields=None, drop_fields=()):
    """按 key 改该作品计划文件的 meta 并刷新 updatedAt；返回最新列表项。
    作品不存在/非法 key/缺计划文件 → {}（调用方据此返回 ok=False）。"""
    try:
        pdir = _project_dir(key)
    except ValueError:
        return {}
    if not os.path.isdir(pdir):
        return {}
    med, pj, plan = _plan_of(pdir)
    if not med:
        return {}
    meta = plan.get("meta") or {}
    for k in drop_fields:
        meta.pop(k, None)
    meta.update(set_fields or {})
    plan["meta"] = meta
    plan["updatedAt"] = _now_iso()
    atomic_write_json(pj, plan)
    return library_item(key)


def pin_book(key, on=True):
    """v4.27.2 置顶：侧栏/作品库默认列表把 pinned 项排最前。"""
    if on:
        item = _mutate_meta(key, {"pinned": True, "pinned_at": _now_iso()})
    else:
        item = _mutate_meta(key, {"pinned": False}, drop_fields=("pinned_at",))
    if not item:
        return {"ok": False, "note": "该作品不存在"}
    return {"ok": True, "item": item}


def archive_book(key, on=True):
    """归档：从侧栏/默认列表收起，作品库「归档」页可见、可恢复；与回收站互斥。"""
    if on:
        item = _mutate_meta(key, {"archived_at": _now_iso()}, ("trashed_at", "archived"))
    else:
        item = _mutate_meta(key, drop_fields=("archived_at",))
    if not item:
        return {"ok": False, "note": "该作品不存在"}
    return {"ok": True, "item": item}


def trash_book(key):
    """移入回收站：默认全隐藏、可恢复、可彻底删除；与归档互斥。"""
    item = _mutate_meta(key, {"trashed_at": _now_iso()}, ("archived_at", "archived"))
    if not item:
        return {"ok": False, "note": "该作品不存在"}
    return {"ok": True, "item": item}


def restore_book(key):
    """从归档或回收站恢复：三个生命周期标记一并清除。"""
    item = _mutate_meta(key, drop_fields=("trashed_at", "archived_at", "archived"))
    if not item:
        return {"ok": False, "note": "该作品不存在"}
    return {"ok": True, "item": item}


def purge_book(key, confirm):
    """彻底删除：必须完整输入作品显示名，否则不动任何文件。"""
    item = library_item(key)
    if not item:
        return {"ok": False, "note": "该作品不存在"}
    if (confirm or "").strip() != item.get("name"):
        return {"ok": False, "note": "请完整输入作品名以确认彻底删除"}
    res = delete_book(key, hard=True)
    if not res.get("ok"):
        return res
    return {"ok": True, "note": "已彻底删除（不可恢复）"}


def rename_book(key, new_name):
    """v0.3.3：改书名（只改显示名 novelName + 成书文件名，key/目录不变，避免破坏引用）。"""
    new_name = (new_name or "").strip()
    if not new_name:
        return {"ok": False, "note": "书名不能为空"}
    if any(ch in new_name for ch in '/\\\x00'):
        return {"ok": False, "note": "书名不能包含路径分隔符"}
    try:
        pdir = _project_dir(key)
    except ValueError:
        return {"ok": False, "note": "作品 key 非法"}
    med, pj, plan = _plan_of(pdir)
    if not med:
        return {"ok": False, "note": "作品计划文件缺失"}
    nk = _NAME_KEY[med]
    old = plan.get(nk)
    plan[nk] = new_name
    plan["updatedAt"] = datetime.datetime.now().isoformat(timespec="seconds")
    atomic_write_json(pj, plan)
    result = {"ok": True, "key": key, "name": new_name}
    if old and old != new_name:
        oldf, newf = os.path.join(pdir, f"成书-{old}.md"), os.path.join(pdir, f"成书-{new_name}.md")
        if os.path.exists(oldf) and not os.path.exists(newf):
            try:
                os.rename(oldf, newf)
            except Exception as e:
                print(f"[writer] 成书文件重命名失败: {e} ({oldf} -> {newf})")
                result["renamed"] = False
                result["warn"] = "成书文件重命名失败（旧文件保留）"
    return result

def delete_book(key, hard=False):
    """v0.3.3：删除。soft（默认）=归档进回收站可恢复；hard=彻底删除（删目录+清 schedules，不可逆）。

    v5.5：删除按调用方看到的目录来——_project_dir 现在会按别名解析到新家，
    而删除旧 key（幻影残留/API 直调）应当删旧目录本身，绝不能顺着别名把真书删掉。"""
    try:
        pdir = safe_join(PROJECTS_DIR, key, label="作品 key")
    except ValueError:
        return {"ok": False, "note": "作品 key 非法"}
    if not os.path.isdir(pdir):
        return {"ok": False, "note": "该作品不存在"}
    if hard:
        import shutil
        shutil.rmtree(pdir, ignore_errors=True)
        try:
            sc = json.load(open(SCHEDULES_FILE, encoding="utf-8")) if os.path.exists(SCHEDULES_FILE) else {}
            if isinstance(sc, dict) and sc.pop(key, None) is not None:
                atomic_write_json(SCHEDULES_FILE, sc)
        except Exception: pass
        # v4.24.16 修复「僵尸复活」：硬删除后运行期注册表不清——PROJECT_INDEX 仍持有指向
        # 已删路径的 Project，queue_action 等写入路径会把目录连同空壳计划重建出来；
        # 活动流 ring/落盘水位与流水标志也一并清掉。
        try:
            _RW_PROGRESS.pop(key, None)
        except Exception:
            pass
        try:
            from . import steps as _steps_mod
            _steps_mod.reset(key)
        except Exception:
            pass
        try:
            from . import supervisor as _sv
            _sv.stop(key)   # v4.26.0：总编辑看护线程随书删除下岗
        except Exception:
            pass
        try:
            mark_pipeline(key, False)
        except Exception:
            pass
        return {"ok": True, "hard": True, "note": "已彻底删除（不可恢复）"}
    res = trash_book(key)
    if not res.get("ok"):
        return res
    return {"ok": True, "hard": False, "archived": True,
            "note": "已移入回收站（可恢复）", "item": res.get("item")}

# ---------- v0.7 R3：逐章『保留更好』守护 + 按书任务串行（防并发写同一本书）----------
import contextlib


@contextlib.contextmanager
def _acq_book(key):
    """与 Project.lock 共用同一路径锁，统一计划/章节的读改写临界区。"""
    with path_lock(_project_dir(key)):
        yield

import functools
def _serialize_book(fn):
    """同书任务串行装饰器：取首参 key，整段调用置于该书的 RLock（可重入，嵌套不自我死锁）。
    门禁线程 / 一键任务 / 手动重写 并发落到同一本书时排队执行，避免 proj.lock 竞争 + 章节文件并发写死锁。"""
    @functools.wraps(fn)
    def wrap(*a, **k):
        key = a[0] if a else k.get("key")
        if not key:
            return fn(*a, **k)
        with _acq_book(key):
            return fn(*a, **k)
    return wrap

# v0.7：一键完稿驱动标记（抑制 成书自动放行 与 一键⑤门禁 双重门控，避免同书 6 轮冗余 LLM）
_ONESHOT_DRIVING = set()

def one_shot_driving(key):
    return key in _ONESHOT_DRIVING

def one_shot_begin(key):
    _ONESHOT_DRIVING.add(key)

def one_shot_end(key):
    _ONESHOT_DRIVING.discard(key)

# ---------- 审查后定向重写 ----------

def rewrite_brief(proj, cfg, pass_line=None):
    """从 L1 + 五角色 + 百分制 + 读者 提炼『重写要求书』（全局主攻方向 + 逐章待修）。并写 16-重写要求书.md。"""
    _book_skills_into(cfg, proj.plan())   # v3.0.0：本书绑定在定向重写同样生效
    pass_line = pass_line or _pass_line()
    book = workflow.list_chapters_text(proj.path) or ""
    l1 = continuity.run_project(proj.path, min_words=1)
    l1 = l1.get("findings", []) if isinstance(l1, dict) else []
    review = workflow.five_role_review(book, cfg, l1, key=_bkey(proj)) or {}
    scores = review.get("scores") or {}
    total = workflow.score_dimensions(scores)
    weak = sorted([d for d in workflow.SCORE_WEIGHTS if d in scores],
                  key=lambda d: scores.get(d, 0))[:3]
    per_ch = {}
    for fd in review.get("findings") or []:
        if fd.get("severity") != "high":
            continue
        n = fd.get("chapter")
        if not isinstance(n, int):
            continue
        per_ch.setdefault(n, []).append(
            f"[{fd.get('role','?')}] {fd.get('problem','')}（证据：{str(fd.get('evidence',''))[:60]}）→ 建议：{fd.get('fix','')}")
    for a in review.get("fix_actions") or []:
        n = a.get("chapter")
        if isinstance(n, int):
            per_ch.setdefault(n, []).append(f"【定向修复】{a.get('action','')}")
    for f in l1:
        m = _re.search(r"第(\d+)章", str(f.get("location", "")))
        if m:
            n = int(m.group(1))
            per_ch.setdefault(n, []).append(f"[L1·{f.get('severity','?')}] {f.get('check','')}：{f.get('detail','')}")
    brief = {
        "before_total": total, "pass_line": pass_line, "pass": total >= pass_line,
        "weak_dims": [{"dim": d, "score": scores.get(d), "advice": _DIM_ADVICE.get(d, "")} for d in weak],
        "global_directions": [f"{d}（{scores.get(d)}分）：{_DIM_ADVICE.get(d, '')}" for d in weak],
        "chapters": [{"chapter": n, "requirements": sorted(set(per_ch.get(n, [])))}
                     for n in sorted(per_ch)],
    }
    # 写 16-重写要求书.md
    lines = ["# 重写要求书（16）", f"> 审查基准：百分制 **{total}** / 达标线 **{pass_line}** · {'未达标→建议重写' if not brief['pass'] else '已达标→可选优化'} · {datetime.datetime.now():%Y-%m-%d %H:%M}", ""]
    lines.append("## 全局主攻方向（最低维度）")
    lines += [f"- **{g}**" for g in brief["global_directions"]] or ["- （无明显短板）"]
    lines.append("\n## 逐章待修（severity=high + L1 硬伤）")
    if brief["chapters"]:
        for c in brief["chapters"]:
            lines.append(f"### 第{c['chapter']}章")
            lines += [f"- {r}" for r in c["requirements"]]
    else:
        lines.append("- （无定位到章的高严重度问题）")
    atomic_write_text(os.path.join(proj.path, "16-重写要求书.md"), "\n".join(lines))
    return brief

def _top_targets(brief, max_rounds):
    cs = [c["chapter"] for c in brief["chapters"]]
    return cs[:max_rounds] if cs else []

# ---------- v0.7 R2：重写工作台 = 逐章实时进度 + 可取消（解决"点了重写没反应"）----------
_RW_PROGRESS = {}   # key -> {running,started_at,total,done,cancelled,per_chapter:[{ch,status,before,after,orig_words,new_words,ok}],result}
_RW_CANCEL = set()  # 请求取消的重写 key（逐章检查点生效）
# v4.38.2：改写任务「代际」。作者下达新的改写范围时，旧 job 必须立刻失效——
# 只靠 _RW_CANCEL 不行：新 job 启动时会清取消标记，旧 job 就又活了，
# 于是出现「说继续，却接着改 250 多章旧队列」的局面。代际不匹配即停。
_RW_GEN: dict = {}
_RW_GEN_LOCK = threading.Lock()
#: v4.41.4 供应商级中断：同一代际里出现鉴权/超时/404，后续章不必再重试（重试也不会成功）
_RW_ABORT: dict = {}

def rewrite_progress(key):
    """R2：返回该书重写 job 的实时逐章进度（纯读，供 /api/rewrite-progress 轮询）。"""
    return _RW_PROGRESS.get(key)

def cancel_rewrite(key):
    """R2：请求取消该书重写（下一检查点停，已写章保留）。"""
    _RW_CANCEL.add(key)
    _RW_PROGRESS.get(key, {}).update(cancelled=True)
    return True

def supersede_rewrites(key):
    """让该书所有在跑的改写/扩写立刻失效，给「最新指令」腾位。

    v4.38.2：作者说「前面的批量改写全部不要了，只按最新的来」时，系统必须
    真的把旧 job 停掉，而不是只写一张工作单然后等旧 job 跑完。代际 +1 后，
    旧 job 的每个检查点都会看到代际不匹配并自行退出；已落盘的章节保留。
    """
    with _RW_GEN_LOCK:
        _RW_GEN[key] = int(_RW_GEN.get(key) or 0) + 1
        gen = _RW_GEN[key]
    _RW_PROGRESS.get(key, {}).update(cancelled=True, superseded=True, running=False)
    _PARA_RW_PROGRESS.get(key, {}).update(running=False, superseded=True)
    return gen

def clear_pause(key) -> bool:
    """清掉用户暂停位（「继续」/新指令自动执行时必须先清，否则逐章检查点一进去就停）。
    v5.8.0：pausedReason（协作模式的 await_collab:<n> 等）一并清掉——新指令是明确的，
    旧的待确认位不再生效（协作重写链路由 begin/end_collab_rewrite 自己记忆与恢复）。"""
    try:
        p = Project(_project_dir(key), key)
        plan = p.plan() or {}
        if not plan:
            return False
        plan.setdefault("meta", {})["paused"] = False
        plan["meta"].pop("pausedReason", None)
        for _flag in ("batch_stopped", "plan_blocked", "budget_stopped"):
            plan["meta"].pop(_flag, None)
        if plan.get("status") == "paused":
            plan["status"] = "in_progress"
            p.save_plan(plan)
        else:
            p.save_plan(plan)
        journal.update(p.path, status="running")
        return True
    except Exception:
        return False

def _pset(key, **kw):
    _RW_PROGRESS.setdefault(key, {"running": True, "started_at": int(datetime.datetime.now().timestamp()),
                                  "total": 0, "done": 0, "cancelled": False, "per_chapter": [], "result": None})
    _RW_PROGRESS[key].update(kw)

def _pch_before(proj, ch_no):
    try:
        cs = (proj.plan().get("meta") or {}).get("chapter_scores", {}) or {}
        return (cs.get(str(ch_no)) or {}).get("score")
    except Exception:
        return None

_PARA_RW_PROGRESS: dict = {}

@_serialize_book
def run_ordered_review(key, short_below=None, low_below=60, target=None, workers=3,
                       include_engine=True):
    """按作者定死的顺序跑一遍：①字数不足 → ②评分<60 → ③引擎/工艺问题。

    为什么必须是一个入口：以前三个动作分散在三个意图里，作者说完「按顺序审」，
    系统只做了其中一件；做下一件又要求再说一次，而且「继续」可能捡起上一批的旧清单。
    这里把顺序写死，一次调用依次跑完，中间只有暂停/取消能打断；每阶段都复用
    已有的「保留更好守护」，改稿分不够就回滚原稿。
    """
    proj = Project(_project_dir(key), key)
    plan = proj.plan() or {}
    if not plan.get("chapters"):
        return {"ok": False, "msg": "写作计划缺失或没有章节，无法按顺序审校"}
    cfg = plan.get("config") or {}
    try:
        book_health.preflight(proj, "顺序审校")
    except Exception as e:
        proj.log(f"⚠️ 顺序审校开工体检失败：{e}")
    min_words = int(plan.get("minWordsPerChapter") or cfg.get("min_words_per_chapter") or 3000)
    try:
        below = int(short_below or min_words)
    except (TypeError, ValueError):
        below = min_words
    try:
        low = int(low_below or 60)
    except (TypeError, ValueError):
        low = 60
    try:
        tgt = int(target) if target is not None else None
    except (TypeError, ValueError):
        tgt = None

    report = {"ok": True, "short": [], "low": [], "engine": [], "msg": ""}
    proj.log(f"🧭 顺序审校启动：①<{below}字 → ②<{low}分 → ③引擎/工艺（一次跑完，不用再说继续）")

    # ① 字数不足 / 结尾截断
    try:
        shorts = sorted({x["ch"] for x in short_chapters(proj, below)})
    except Exception:
        shorts = []
    try:
        from . import book_health as _bh
        aud = _bh.audit(proj, below) or {}
        shorts = sorted(set(shorts) | {int(x) for x in (aud.get("truncated") or [])})
    except Exception:
        pass
    if shorts:
        proj.log(f"① 字数不足/截断：{len(shorts)} 章（第 {shorts[:8]}…）")
        try:
            r1 = run_short_expand(key, chapters=shorts, below_words=below, workers=2)
            report["short"] = (r1 or {}).get("results") or []
        except Exception as e:
            proj.log(f"⚠️ ①字数阶段失败（继续下一阶段）：{e}")
    else:
        proj.log("① 字数不足：0 章")

    # ② 评分 < 60
    try:
        lows = sorted({p["ch"] for p in per_chapter_scores(proj)
                       if isinstance(p.get("score"), (int, float)) and p["score"] < low})
    except Exception:
        lows = []
    if lows:
        proj.log(f"② 评分<{low}：{len(lows)} 章（第 {lows[:8]}…）")
        try:
            r2 = run_parallel_rewrite(key, chapters=lows, workers=workers, max_rounds=2,
                                      target=tgt or max(low + 15, 75))
            report["low"] = (r2 or {}).get("results") or []
        except Exception as e:
            proj.log(f"⚠️ ②评分阶段失败（继续下一阶段）：{e}")
    else:
        proj.log(f"② 评分<{low}：0 章")

    # ③ 引擎/工艺（排除前两阶段已处理过的章，避免同一章白改两遍）
    if include_engine:
        touched = set(shorts) | set(lows)
        eng_chs = set()
        try:
            from . import engine_check
            ed = engine_check.scan(proj)
            for f in ed.get("findings") or []:
                if f.get("level") in ("high", "warn") and f.get("chapter"):
                    eng_chs.add(int(f["chapter"]))
        except Exception:
            pass
        try:
            from . import craft_check
            chs = []
            for row in plan.get("chapters") or []:
                n = int(row.get("chapterNumber") or 0)
                fp = _chapter_file_path(proj, row)
                if n and os.path.exists(fp):
                    chs.append({"n": n, "text": open(fp, encoding="utf-8").read()})
            rep = craft_check.check_book(chs, cfg)
            for f in rep.get("findings") or []:
                if f.get("gate") in ("C24", "C15") and f.get("chapter"):
                    eng_chs.add(int(f["chapter"]))
        except Exception:
            pass
        eng_chs -= touched
        eng_chs = sorted(eng_chs)
        if eng_chs:
            proj.log(f"③ 引擎/工艺：{len(eng_chs)} 章（第 {eng_chs[:8]}…）")
            try:
                r3 = run_parallel_rewrite(key, chapters=eng_chs, workers=workers, max_rounds=1,
                                          target=tgt)
                report["engine"] = (r3 or {}).get("results") or []
            except Exception as e:
                proj.log(f"⚠️ ③引擎阶段失败：{e}")
        else:
            proj.log("③ 引擎/工艺：0 章")

    def _kept(rows):
        return sum(1 for r in (rows or []) if isinstance(r, dict) and r.get("kept"))

    report["msg"] = (f"顺序审校完成：①补足/收尾 {_kept(report['short'])}/{len(report['short'])} 章 · "
                     f"②低分改写 {_kept(report['low'])}/{len(report['low'])} 章 · "
                     f"③引擎工艺 {_kept(report['engine'])}/{len(report['engine'])} 章（其余已回滚原稿）")
    proj.log("🧭 " + report["msg"])
    return report


def run_parallel_rewrite(key, chapters=None, workers=3, max_rounds=1, target=None):
    """v4.17.2：多岗位并行改写低分章——
    - 审稿问题（20b-审稿findings.json）一次性按章下发，改写指令带着问题清单
    - 每章独立线程改写，同时最多 workers 个；每章 max_rounds=1 轮（不烧 token）
    - 分数保证：保留更好守护（重写评分必须 ≥ 原分，否则自动还原原稿；最终低于基线也还原）
    返回 [{ch, before, after, delta, kept}]。"""
    import concurrent.futures as _cf
    proj = Project(_project_dir(key), key)
    try:
        book_health.preflight(proj, "低分改写")
    except Exception as e:
        proj.log(f"⚠️ 开工体检失败（低分改写）：{e}")
    plan = proj.plan()
    with _RW_GEN_LOCK:
        # v4.38.2：新 job 领取自己的代际；旧 job 因为代际不匹配会自行退出。
        # 不再 discard(_RW_CANCEL)——那会把「上一批已取消」的语义也清掉。
        _RW_GEN[key] = int(_RW_GEN.get(key) or 0) + 1
        my_gen = _RW_GEN[key]
    _RW_CANCEL.discard(key)
    _RW_ABORT.pop(key, None)
    pass_line = _pass_line()
    # 低分章：未指定时取全部低于达标线的章（有评分的）
    if not chapters:
        chapters = [p["ch"] for p in per_chapter_scores(proj)
                    if isinstance(p.get("score"), (int, float)) and p["score"] < pass_line]
    if not chapters:
        return {"ok": True, "results": [], "msg": "没有低于达标线的章节，无需改写"}
    chapters = sorted(set(int(c) for c in chapters if str(c).isdigit()))
    # 审稿问题按章归集（一次性下发）
    findings_by_ch: dict[int, list] = {}
    try:
        fj = json.load(open(os.path.join(_project_dir(key), "20b-审稿findings.json"), encoding="utf-8"))
        for f in (fj.get("findings") or []):
            chno = f.get("chapter")
            if isinstance(chno, int):
                d = f.get("problem") or ""
                fx = f.get("fix") or ""
                findings_by_ch.setdefault(chno, []).append(f"{d}{('（' + fx + '）') if fx else ''}")
    except Exception:
        pass
    prog = _PARA_RW_PROGRESS.setdefault(key, {"running": True, "done": 0, "total": len(chapters),
                                              "results": [], "started_at": int(time.time())})
    prog.update({"running": True, "done": 0, "total": len(chapters), "results": [], "paused": False})
    llm.book(key, "rewrite")
    sem = threading.Semaphore(max(1, int(workers)))
    proj.log(f"⚡ 多岗位并行改写：{len(chapters)} 个低分章（同时 {workers} 个岗位，每章 {max_rounds} 轮）")

    def _one(ch_no):
        # v4.24.16 修复两连：①线程池新线程的 thread-local 不继承——不补 llm.book 的话
        # 改写消耗全靠 score_chapter 的副作用兜底归到 review，score 提前 return 时整章
        # token 完全不入账（与 v2.9.0 并行写作的修复同型）；②整体 try/finally——此前
        # before=score_chapter 抛错会跳过 set_chapter(None)/进度收尾，进度标志永久卡 running。
        with sem:
            try:
                llm.book(key, "rewrite")
                if _RW_GEN.get(key) != my_gen:
                    return {"ch": ch_no, "kept": False, "delta": 0, "note": "已被新指令取代"}
                if is_paused(proj):
                    return {"ch": ch_no, "kept": False, "delta": 0, "note": "已暂停"}
                if key in _RW_CANCEL:
                    return {"ch": ch_no, "kept": False, "delta": 0, "note": "已取消"}
                if _RW_ABORT.get(key) == my_gen:
                    return {"ch": ch_no, "kept": False, "delta": 0,
                            "abort": True, "note": "模型连接失败，本批改写已停止"}
                # v4.21.9：改写消耗计入该章 token 账本 + 过程并入本章创作活动流
                llm.set_chapter(ch_no)
                _evt(key, "rewriter", phase="start", title=f"定向重写第{ch_no}章", chapter=ch_no,
                     thinking="按审稿问题清单逐条定点改写——改写分必须高于原分，否则自动回滚原稿")
                before = score_chapter(proj, ch_no)
                dims = findings_by_ch.get(ch_no) or []
                # 用磁盘内容判断「改稿是否保留」——评分不可用时不能把改稿当没发生
                _body_before = ""
                try:
                    _ch0 = next((c for c in (proj.plan().get("chapters") or [])
                                 if c.get("chapterNumber") == ch_no), None)
                    if _ch0 and _ch0.get("filePath"):
                        _body_before = open(os.path.join(proj.path, _ch0["filePath"]), encoding="utf-8").read()
                except Exception:
                    _body_before = ""
                # v4.17.3：target 驱动——改写评分达到目标分即停（每章最多 2 轮，不烧 token）
                _stop_at = max(_pass_line(), int(target)) if target else _pass_line()
                try:
                    _auto_rewrite_chapter(proj, ch_no, max_rounds=max_rounds, pass_line=_stop_at, extra_dims=dims or None)
                except Exception as e:
                    _note = provider_error_note(e)
                    if _note:
                        _RW_ABORT[key] = my_gen
                        proj.log(f"⛔ 第{ch_no}章改写中止：{_note}")
                        return {"ch": ch_no, "kept": False, "delta": 0, "abort": True, "note": _note}
                    proj.log(f"⚠️ 第{ch_no}章并行改写异常：{e}")
                after = score_chapter(proj, ch_no)
                _body_after = ""
                try:
                    _ch1 = next((c for c in (proj.plan().get("chapters") or [])
                                 if c.get("chapterNumber") == ch_no), None)
                    if _ch1 and _ch1.get("filePath"):
                        _body_after = open(os.path.join(proj.path, _ch1["filePath"]), encoding="utf-8").read()
                except Exception:
                    _body_after = ""
                _changed = _body_after.strip() != _body_before.strip()
                delta = (after or 0) - (before or 0)
                # v5 走查修复：评分为 None 时，旧逻辑只要改稿内容有变化就保留，
                # 会把 2265 字的合格稿换成 1124 字的残缺稿（走查实录总提升 -62.5）。
                # 评分不可用 ≠ 可以无条件接受；至少要求改稿不短于原稿 90%。
                _len_ok = True
                if _changed and _body_before.strip():
                    _old_n = len("".join(_body_before.split()))
                    _new_n = len("".join(_body_after.split()))
                    # 分数提高也不能以砍掉 10% 以上正文为代价：走查实录第13章
                    # 74→76 分，正文却从 2500+ 缩到 1785，随后又要靠续写补。
                    _len_ok = _new_n >= int(_old_n * 0.9)
                    if not _len_ok:
                        proj.log(f"⚠️ 第{ch_no}章改稿 {_new_n} 字 < 原稿 {_old_n} 字的 90%，即使提分也回滚")
                kept = _changed and _len_ok and (before is None or after is None or (after or 0) > (before or 0))
                r = {"ch": ch_no, "before": before, "after": after, "delta": round(delta, 1),
                     "kept": kept,
                     **({"note": "评分不可用，按内容完整度保留"} if (kept and after is None) else {})}
                if kept and after is None:
                    proj.log(f"📌 第{ch_no}章评分不可用，改稿已过完整性门禁，保留改稿")
                else:
                    proj.log(f"{'✅' if kept else '🔒'} 第{ch_no}章 {before}→{after}（{'保留改稿' if kept else '未改动/已回滚，质量优先'}）")
                _evt(key, "rewriter", phase="done" if kept else "warn",
                     title=f"定向重写第{ch_no}章", chapter=ch_no,
                     output=f"{before}→{after} 分（{'保留改稿' if kept else '已回滚原稿'}）")
                # v4.21.9：改稿保留后更新对话流章节卡（同 no 追加最新记录、completedAt 保持
                # 原值 → 读取端按章去重后章节卡仍在原位，只更新内容/评分/token）。
                if kept:
                    try:
                        from bot.v2api import _save_chat_msg
                        _pl2 = proj.plan()
                        _ch2 = next((c for c in (_pl2.get("chapters") or []) if c.get("chapterNumber") == ch_no), None)
                        _fp2 = os.path.join(proj.path, _ch2.get("filePath")) if _ch2 and _ch2.get("filePath") else None
                        if _ch2 and _fp2 and os.path.exists(_fp2):
                            _save_chat_msg(proj, "assistant", _clean_chapter_text(open(_fp2, encoding="utf-8").read()),
                                           {"type": "chapter", "no": ch_no,
                                            "title": _ch2.get("title") or f"第{ch_no}章",
                                            "words": _ch2.get("wordCount"), "quality": after,
                                            "tokens": llm.book_chapter_tokens(os.path.basename(proj.path), ch_no),
                                            "ts": int(time.time()),
                                            "completedAt": _ch2.get("completedAt") or ""})
                    except Exception:
                        pass
                with proj.lock:
                    prog["done"] += 1
                    prog["results"].append(r)
                # v4.23.0：把「这一章改完了」写进任务档案。
                # 以前进度只存在 _PARA_RW_PROGRESS（内存），进程一重启就归零，
                # 「继续」会把整批已改好的章再改一遍——白烧 token，还可能把好稿改坏。
                journal.mark_chapter_done(proj.path, ch_no, total=len(chapters), stage="rewriting")
                return r
            finally:
                llm.set_chapter(None)

    with _cf.ThreadPoolExecutor(max_workers=max(1, int(workers))) as ex:
        list(ex.map(_one, chapters))
    if _RW_GEN.get(key) == my_gen:
        prog["running"] = False
    results = prog.get("results") or []
    improved = sum(1 for r in results if r.get("kept"))
    total_delta = sum(r.get("delta") or 0 for r in results)
    _aborted = any(r.get("abort") for r in results)
    if _aborted:
        proj.log(f"⛔ 并行改写中止：{improved}/{len(results)} 章已改，模型连接不可用，其余未再重试")
        return {"ok": False, "results": results, "improved": improved,
                "aborted": True, "total_delta": round(total_delta, 1),
                "msg": "模型连接失败，改写已停止；已改好的章节保留，可直接导出原稿"}
    proj.log(f"⚡ 并行改写完成：{improved}/{len(results)} 章保留改稿，总提升 {total_delta} 分"
             f"（未提分/未验证的章节按完整性判定）")
    return {"ok": True, "results": results, "improved": improved,
            "total_delta": round(total_delta, 1),
            "msg": f"并行改写完成：{improved}/{len(results)} 章保留改稿"}


def short_chapters(proj, below_words=3000):
    """正文少于 below_words 的已完成章（按磁盘实测字数，不信计划里的旧 wordCount）。

    v4.38.2：作者说「只改写字数少于 3000 字的章节」时，筛选必须按正文实测，
    否则刚补过字/刚截断的章会被计划里的陈旧数字带错。
    """
    from bot import wordguard
    out = []
    try:
        plan = proj.plan() or {}
    except Exception:
        return out
    for c in plan.get("chapters") or []:
        fp = os.path.join(proj.path, c.get("filePath") or "")
        if not c.get("filePath") or not os.path.exists(fp):
            continue
        try:
            body = open(fp, encoding="utf-8", errors="replace").read()
            words = wordguard.cn_len(_clean_chapter_text(body))
        except Exception:
            continue
        if words < int(below_words):
            out.append({"ch": int(c.get("chapterNumber") or 0), "words": words,
                        "title": c.get("title") or "", "file": fp})
    return sorted(out, key=lambda x: x["ch"])


def _expand_should_revert(is_cut, base_score, after_score):
    """补写后是否回滚到原章。

    半句截断（is_cut）永不回滚：原稿的「高分」建立在没写完的正文上，
    补全后分数略降也必须保留，否则导出下一轮仍是同一处半句。
    """
    if is_cut or base_score is None or after_score is None:
        return False
    return after_score < base_score - 5 or (after_score < 60 <= base_score)


def expand_short_chapter(proj, ch_no, target_words=3000, max_rounds=3):
    """把篇幅不足的章节扩写到 target_words，保持情节/人物不变。

    v4.38.2：按字数重写和按评分重写是两件事——评分够但只有 300 字的章，
    _auto_rewrite_chapter 会直接跳过。这里走扩充通道，并在写盘后评分复核：
    分数明显下降就还原原章（与「改坏就用原来的」同一纪律）。
    """
    from bot import wordguard
    plan = proj.plan() or {}
    ch = next((c for c in (plan.get("chapters") or [])
               if int(c.get("chapterNumber") or 0) == int(ch_no)), None)
    if not ch or not ch.get("filePath"):
        return {"ch": ch_no, "kept": False, "note": "章节不存在"}
    fp = os.path.join(proj.path, ch["filePath"])
    if not os.path.exists(fp):
        return {"ch": ch_no, "kept": False, "note": "正文文件缺失"}
    recover_pending_rewrites(proj, ch_no)
    try:
        body = open(fp, encoding="utf-8").read()
    except OSError as e:
        return {"ch": ch_no, "kept": False, "note": f"读取失败：{e}"}
    restored = False
    if looks_like_model_note(body):
        # 坏稿（模型说明文字）不能拿去扩写：先还原版本库里的原稿
        txt, w, ts = restore_best_version(proj, ch_no, min_words=int(target_words))
        if txt:
            book_health.save_chapter(proj, ch_no, txt, label="坏稿备份",
                                     kind="restore", target=int(target_words))
            proj.log(f"♻️ 第{ch_no}章原稿是模型说明文字，已从版本库还原 {w} 字"
                     + (f"（{ts}）" if ts else ""))
            body = txt
            restored = True
        else:
            return {"ch": ch_no, "kept": False, "note": "原稿是模型说明文字，版本库没有可还原的正文"}
    before_words = wordguard.cn_len(_clean_chapter_text(body))
    if before_words < int(target_words):
        txt, w, ts = restore_longer_version(proj, ch_no, before_words, int(target_words))
        if txt:
            book_health.save_chapter(proj, ch_no, txt, label="短稿备份",
                                     kind="restore", target=int(target_words))
            proj.log(f"♻️ 第{ch_no}章正文 {before_words} 字（疑似截断），"
                     f"已还原版本库完整稿 {w} 字" + (f"（{ts}）" if ts else ""))
            body, before_words, restored = txt, w, True
    # v4.39.0：字数够但结尾停在半句，也要收尾——不能以「已达字数」为由跳过
    is_cut = before_words >= book_health.MIN_RESTORE_WORDS and not _ends_clean(body)
    if before_words >= int(target_words) and not is_cut:
        return {"ch": ch_no, "kept": restored, "before_words": before_words,
                "after_words": before_words,
                "note": "已从版本库还原原稿（已达字数）" if restored else "已达字数"}
    base_score = None
    try:
        base_score = score_chapter(proj, ch_no)
    except Exception:
        base_score = None
    versions.snapshot(proj.path, ch_no, body, label="补字前")
    try:
        ctx = _build_ctx(proj, ch)
    except Exception:
        ctx = {}
    cur, cur_w = body, before_words
    for _ in range(max(1, int(max_rounds))):
        try:
            cand = workflow.expand_chapter(cur, ctx, min_words=int(target_words),
                                           current_words=cur_w)
        except Exception as e:
            proj.log(f"⚠️ 第{ch_no}章扩写失败：{e}")
            break
        cand = _clean_chapter_text(cand or "")
        cn = wordguard.cn_len(cand)
        _no_gain = (cn < cur_w) if is_cut else (cn <= cur_w + 80)
        if not cand.strip() or looks_like_model_note(cand) or _no_gain or not _ends_clean(cand):
            # 模型偶尔只回一版等长改写/半句稿；别一次失败就收工，换一轮再试
            proj.log(f"⚠️ 第{ch_no}章补字第{_ + 1}轮不合格"
                     f"（{cn}/{cur_w}{'，结尾未收全' if cand.strip() and not _ends_clean(cand) else ''}），重试")
            continue
        cur, cur_w = cand, cn
        if cur_w >= int(target_words * 0.98):
            break
    _no_gain = (cur_w < before_words) if is_cut else (cur_w <= before_words + 80)
    if _no_gain:
        if restored:
            return {"ch": ch_no, "kept": True, "before_words": before_words,
                    "after_words": before_words, "note": "已从版本库还原原稿"}
        return {"ch": ch_no, "kept": False, "before_words": before_words,
                "after_words": before_words, "note": "扩写没有增加有效字数"}
    _guard_set(proj, ch_no, body, cur)
    _wrote = book_health.save_chapter(proj, ch_no, cur, label="补字前",
                                      kind="expand", orig=body, target=int(target_words))
    if not _wrote.get("ok"):
        _guard_drop(proj, ch_no)
        return {"ch": ch_no, "kept": False, "before_words": before_words,
                "after_words": before_words,
                "note": f"补字稿被门禁拒绝：{_wrote.get('reason') or '未知原因'}"}
    after_score = None
    try:
        after_score = score_chapter(proj, ch_no)
    except Exception:
        after_score = None
    if _expand_should_revert(is_cut, base_score, after_score):
        book_health.save_chapter(proj, ch_no, body, label="补字后降分备份",
                                 kind="revert", target=int(target_words))
        _guard_drop(proj, ch_no)
        proj.log(f"↩️ 第{ch_no}章扩写后评分 {base_score}→{after_score}，已还原原章")
        return {"ch": ch_no, "kept": False, "before_words": before_words,
                "after_words": before_words, "before": base_score, "after": after_score,
                "note": "扩写后质量下降，已还原"}
    if is_cut and base_score is not None and after_score is not None and after_score < base_score:
        # 截断原章的分数不代表完整度：把半句写完才是交付底线，
        # 即便评分略降也必须保留完整稿，否则下一轮导出又看到同一处半句。
        proj.log(f"📌 第{ch_no}章原稿为半句截断，补全后评分 {base_score}→{after_score}，"
                 f"保留完整稿（完整性优先于评分）")
    _guard_drop(proj, ch_no)
    proj.log(f"📏 第{ch_no}章补字 {before_words}→{cur_w} 字"
             + (f"（评分 {base_score}→{after_score}）" if after_score is not None else ""))
    _evt(os.path.basename(proj.path), "rewriter", phase="done",
         title=f"补足第{ch_no}章篇幅", chapter=ch_no,
         output=f"{before_words}→{cur_w} 字")
    return {"ch": ch_no, "kept": True, "before_words": before_words,
            "after_words": cur_w, "before": base_score, "after": after_score}


_PROVIDER_FAIL_HINTS = (
    "API 密钥无效", "密钥无效", "HTTP 401", "HTTP 403", "404 Not Found",
    "timed out", "Timeout", "连接被拒绝", "Connection refused", "无法连接",
)


def provider_error_note(e) -> str:
    """把供应商/网络错误识别出来：这类失败重试 100 次也不会成功，必须立刻停手。

    返回 "" 表示不是供应商问题（内容不达标等），可以继续下一轮；否则返回人话提示。
    """
    s = str(e or "")
    if any(h.lower() in s.lower() for h in _PROVIDER_FAIL_HINTS):
        return (f"模型连接失败：{s[:120]}。请先在「设置 → 模型与供应商」测试连接，"
                f"修好后再重写；这次可以直接导出原稿。")
    return ""


def _drop_overlap(tail: str, cont: str) -> str:
    """续写稿开头常把已有结尾复读一遍：摘掉与原文尾部重叠的部分，避免章内复读。"""
    a = (tail or "").strip()
    b = (cont or "").strip()
    if not a or not b:
        return b
    for n in range(min(len(a), len(b), 120), 10, -1):
        if a[-n:] == b[:n]:
            return b[n:].lstrip()
    # 近似重叠：比对末句与续写首句
    _last = re.split(r"(?<=[。！？…])", a)[-1].strip()
    if len(_last) >= 12 and b.startswith(_last[:12]):
        k = b.find(_last)
        if 0 <= k <= 40:
            return b[k + len(_last):].lstrip()
    return b


def finish_truncated_chapter(proj, ch_no, max_rounds=2, need_words=1200):
    """硬伤修复：只补结尾，不重写全章（v4.41.4）。

    导出被 N03（半句截断）拦下时，正确动作是「接着写完整」——
    整章重写会重烧 token，还可能把已经合格的章节改坏、评分没涨又被回滚。
    这里从当前正文的真实断点续写，拼回原章，只要求「结尾收在完整句」，
    不以分数作为保留条件（完整性优先于评分）。
    """
    plan = proj.plan() or {}
    ch = next((c for c in (plan.get("chapters") or [])
               if int(c.get("chapterNumber") or 0) == int(ch_no)), None)
    if not ch or not ch.get("filePath"):
        return {"ch": ch_no, "kept": False, "note": "章节不存在"}
    fp = os.path.join(proj.path, ch["filePath"])
    if not os.path.exists(fp):
        return {"ch": ch_no, "kept": False, "note": "正文文件缺失"}
    recover_pending_rewrites(proj, ch_no)
    try:
        body = open(fp, encoding="utf-8").read()
    except OSError as e:
        return {"ch": ch_no, "kept": False, "note": f"读取失败：{e}"}
    if looks_like_model_note(body):
        txt, w, ts = restore_best_version(proj, ch_no, min_words=int(need_words))
        if not txt:
            return {"ch": ch_no, "kept": False,
                    "note": "原稿是模型说明文字，版本库没有可还原的正文"}
        body = txt
    if _ends_clean(body):
        return {"ch": ch_no, "kept": False, "note": "结尾已完整，无需补全",
                "before_words": len(re.sub(r"\s+", "", body)), "after_words": len(re.sub(r"\s+", "", body))}
    try:
        ctx = _build_ctx(proj, ch)
    except Exception:
        ctx = {}
    base = body
    cur = body
    tried = 0
    for i in range(max(1, int(max_rounds))):
        tried = i + 1
        try:
            cont = workflow.continue_chapter(cur, ctx, need_words=int(need_words))
        except Exception as e:
            note = provider_error_note(e)
            if note:
                proj.log(f"⚠️ 第{ch_no}章补全中断：{note}")
                return {"ch": ch_no, "kept": False, "abort": True, "note": note,
                        "before_words": len(re.sub(r"\s+", "", base)),
                        "after_words": len(re.sub(r"\s+", "", cur))}
            proj.log(f"⚠️ 第{ch_no}章补全第{tried}轮失败：{str(e)[:100]}")
            continue
        cont = _clean_chapter_text(cont or "")
        cont = _drop_overlap(cur[-400:], cont)
        if len(re.sub(r"\s+", "", cont)) > int(need_words) * 3:
            # 模型把「续写」当成了「整章重写」：拼上去必然章内复读，这一轮不收
            proj.log(f"⚠️ 第{ch_no}章补全第{tried}轮返回了整章稿（不是续写），跳过")
            continue
        if not cont.strip() or looks_like_model_note(cont):
            proj.log(f"⚠️ 第{ch_no}章补全第{tried}轮不合格（空稿/说明文字），重试")
            continue
        cand = cur.rstrip() + cont
        if len(re.sub(r"\s+", "", cand)) <= len(re.sub(r"\s+", "", cur)) + 80:
            proj.log(f"⚠️ 第{ch_no}章补全第{tried}轮没增加有效内容，重试")
            continue
        cur = cand
        if _ends_clean(cur):
            break
        proj.log(f"⚠️ 第{ch_no}章补全第{tried}轮结尾仍未收全，继续补")
    before_w = len(re.sub(r"\s+", "", base))
    after_w = len(re.sub(r"\s+", "", cur))
    if not _ends_clean(cur) or after_w <= before_w + 80:
        return {"ch": ch_no, "kept": False,
                "note": "补全未成功（模型没有把结尾写完）", "before_words": before_w,
                "after_words": after_w}
    w = book_health.save_chapter(proj, ch_no, cur, label="补全前", kind="expand", orig=base)
    if not w.get("ok"):
        return {"ch": ch_no, "kept": False,
                "note": f"补全稿被门禁拒绝：{w.get('reason') or '未知原因'}",
                "before_words": before_w, "after_words": after_w}
    proj.log(f"🩹 第{ch_no}章硬伤补全：{before_w}→{after_w} 字（只补结尾，未整章重写）")
    _evt(os.path.basename(proj.path), "rewriter", phase="done",
         title=f"补全第{ch_no}章截断结尾", chapter=ch_no,
         output=f"{before_w}→{after_w} 字（局部补全）")
    return {"ch": ch_no, "kept": True, "before_words": before_w, "after_words": after_w,
            "note": "已局部补全结尾"}


def run_short_expand(key, chapters=None, below_words=3000, workers=2):
    """按「正文少于 below_words」逐章补足。可被「继续」复用，也支持新指令取代。

    v4.39.0：开工前统一体检——说明文字/半句截断先从版本库还原；没有完整旧稿的
    截断章也进入本批（字数够也要把半句写完）。"""
    import concurrent.futures as _cf
    proj = Project(_project_dir(key), key)
    pf = {}
    try:
        pf = book_health.preflight(proj, "按字数补足", int(below_words))
    except Exception as e:
        proj.log(f"⚠️ 开工体检失败（继续补字）：{e}")
    my_gen = int(_RW_GEN.get(key) or 0)
    _RW_CANCEL.discard(key)
    chapters = sorted({int(c) for c in (chapters or [])
                       if str(c).strip().isdigit()})
    if pf:
        _need = {x["ch"] for k in ("short", "truncated") for x in pf["audit"][k]}
        _need |= set(pf["repair"].get("needs_finish") or [])
        if chapters:
            chapters = [c for c in chapters if c in _need]
        else:
            chapters = sorted(_need)
    if not chapters:
        return {"ok": True, "results": [], "msg": "没有需要补字的章节"}
    prog = _PARA_RW_PROGRESS.setdefault(key, {"running": True, "done": 0, "total": len(chapters),
                                              "results": [], "started_at": int(time.time())})
    prog.update({"running": True, "done": 0, "total": len(chapters), "results": [],
                 "paused": False, "mode": "expand_short", "below_words": int(below_words)})
    llm.book(key, "rewrite")
    proj.log(f"📏 按字数补足：{len(chapters)} 章正文少于 {below_words} 字（{workers} 个岗位）")

    def _one(ch_no):
        if int(_RW_GEN.get(key) or 0) != my_gen:
            return {"ch": ch_no, "kept": False, "note": "已被新指令取代"}
        if is_paused(proj):
            return {"ch": ch_no, "kept": False, "note": "已暂停"}
        if key in _RW_CANCEL:
            return {"ch": ch_no, "kept": False, "note": "已取消"}
        llm.book(key, "rewrite")
        llm.set_chapter(ch_no)
        try:
            _evt(key, "rewriter", phase="start", title=f"补足第{ch_no}章篇幅", chapter=ch_no,
                 thinking="正文不足目标字数，按原有情节扩写补足；写后评分复核，明显降分即还原")
            r = expand_short_chapter(proj, ch_no, target_words=below_words)
            with proj.lock:
                prog["done"] += 1
                prog["results"].append(r)
            if (r.get("kept")
                    or int(r.get("after_words") or 0) >= int(below_words)):
                journal.mark_chapter_done(proj.path, ch_no, total=len(chapters), stage="rewriting")
            else:
                proj.log(f"⚠️ 第{ch_no}章补字未成功（{r.get('note') or '未达标'}），留在队列里")
            return r
        finally:
            llm.set_chapter(None)

    with _cf.ThreadPoolExecutor(max_workers=max(1, min(4, int(workers)))) as ex:
        list(ex.map(_one, chapters))
    if int(_RW_GEN.get(key) or 0) == my_gen:
        prog["running"] = False
    results = prog.get("results") or []
    improved = sum(1 for r in results if r.get("kept"))
    proj.log(f"📏 补字完成：{improved}/{len(results)} 章达到目标字数（未增字/降分的章已保留原稿）")
    return {"ok": True, "results": results, "improved": improved,
            "msg": f"补字完成：{improved}/{len(results)} 章已补足"}


def run_guided_rewrite(key, chapters=None, dimensions=None, max_rounds=6, cfg_over=None):
    """执行『审查后定向重写』：把要求书逐条带进目标章重写，重评出前后对比，写 16-重写记录.md。
    v0.7 R2：逐章实时进度写 _RW_PROGRESS[key]（供 /api/rewrite-progress 轮询）+ 支持取消（_RW_CANCEL）。"""
    proj = Project(_project_dir(key), key)
    try:
        recover_pending_rewrites(proj)   # v4.38.1：上次评分中断的重写先还原
    except Exception:
        pass
    try:
        book_health.preflight(proj, "定向重写")
    except Exception as e:
        proj.log(f"⚠️ 开工体检失败（定向重写）：{e}")
    llm.book(key, "rewrite")            # v0.3.x：定向重写 token 归集
    with _RW_GEN_LOCK:
        _RW_GEN[key] = int(_RW_GEN.get(key) or 0) + 1
        _rw_gen = _RW_GEN[key]
    _RW_CANCEL.discard(key)             # 新 job 清旧取消标记
    plan = proj.plan() or {}
    # v4.23.2：plan 可能不存在（目录在但计划文件缺失/损坏/刚创建还没规划）。
    # 此前直接 plan.get() 会在后台线程抛 AttributeError，用户只看到「没反应」，
    # 堆栈只落在 stderr。这里直接给出可读的失败原因，不空转。
    if not plan.get("chapters"):
        proj.log("⚠️ 定向重写跳过：写作计划缺失或没有章节（请先打开该书确认计划正常）")
        return {"ok": False, "msg": "写作计划缺失或没有章节，无法定向重写"}
    cfg = dict((plan.get("config") or {}))
    cfg.update(cfg_over or {})
    _book_skills_into(cfg, plan)   # v3.0.0：本书绑定
    brief = rewrite_brief(proj, cfg)
    targets = chapters or _top_targets(brief, int(_cfg_defaults().get("max_rewrite_rounds", max_rounds)))
    chmap = {c["chapterNumber"]: c for c in plan.get("chapters", [])}
    # R2：初始化逐章进度（before 分来自 meta，免费）
    _pset(key, running=True, total=len(targets), done=0, cancelled=False, result=None,
          per_chapter=[{"ch": n, "status": "queued", "before": _pch_before(proj, n), "after": None,
                        "orig_words": None, "new_words": None, "ok": False} for n in targets])
    changed = []
    for n in targets:
        if _RW_GEN.get(key) != _rw_gen:
            _pset(key, running=False, cancelled=True, superseded=True,
                  result={"cancelled": True, "superseded": True})
            proj.log(f"⏹ 定向重写已被新指令取代（已写 {len(changed)} 章保留）")
            return {"cancelled": True, "superseded": True}
        if is_paused(proj):
            _pset(key, running=False, paused=True, result={"paused": True})
            proj.log(f"⏸ 定向重写已暂停（已写 {len(changed)} 章保留）")
            return {"paused": True}
        if key in _RW_CANCEL:           # R2：取消检查点
            for p in _RW_PROGRESS[key]["per_chapter"]:
                if p["status"] == "queued":
                    p["status"] = "skipped"
            _RW_PROGRESS[key].update(cancelled=True, running=False, result={"cancelled": True})
            proj.log(f"⏹ 第{key} 重写已取消（已写 {len(changed)} 章保留，余章跳过）")
            return {"cancelled": True}
        p = next((x for x in _RW_PROGRESS[key]["per_chapter"] if x["ch"] == n), None)
        if p: p["status"] = "rewriting"
        ch = chmap.get(n)
        fp = os.path.join(proj.path, ch["filePath"]) if ch and ch.get("filePath") else None
        if not fp or not os.path.exists(fp):
            if p: p["status"] = "skipped"
            continue
        orig = open(fp, encoding="utf-8").read()
        ctx = _build_ctx(proj, ch)
        cons = (f"人物：{ctx.get('characters_text','')[:2500]}\n文风：{ctx.get('style_text','')[:1200]}\n"
                f"大纲要点：{ctx.get('outline_text','')[:2000]}\n上一章结尾：{(ctx.get('prev_tail') or '')[-500:]}\n"
                f"世界观/故事圣经：{(ctx.get('story_bible') or '')[:1500]}\n"
                f"设定词典（本章相关）：{(ctx.get('lore_relevant') or '')[:1500]}\n"
                f"线索账本（须兑现/不得乱揭）：{(ctx.get('clue_ledger') or '')[:1500]}")
        reqs = [f"【全局主攻】{g}" for g in brief["global_directions"]]
        reqs += [f"【第{n}章】{r}" for r in next((c["requirements"] for c in brief["chapters"] if c["chapter"] == n), [])]
        if dimensions:
            reqs += [f"【重点维度】{d}" for d in dimensions]      # R2：只带所选维度
        if not any("总编辑工作单" in str(d) for d in (dimensions or [])):
            _db = _director_brief(proj, n)
            if _db:
                reqs.append(_db)
        reqs += [f"【引擎/工艺】{d}" for d in _engine_directives(proj, n, orig, cfg)]
        new = workflow.guided_rewrite(orig, "\n".join(reqs), cons, cfg)
        new = _clean_chapter_text(new or "")
        _why = rewrite_reject_reason(orig, new)
        if _why:
            if p: p.update(status="reverted", ok=False, orig_words=len(orig), new_words=len(new),
                           note=f"{_why} → 保留原稿")
            proj.log(f"↩️ 第{n}章重写稿被拒（{_why}），保留原稿")
            continue
        # ---- v0.7 R3：逐章『保留更好』守护：写新稿→逐章评分→新稿分低于该章原分则回滚原稿（绝不把书改差）----
        # v4.38.1：原章必须先有真实基线分（不能拿别的正文的旧分冒充）；评不出来就不冒进，保留原稿。
        before_sc = _pch_before(proj, n)
        if before_sc is None:
            try:
                before_sc = score_chapter(proj, n)
            except Exception:
                before_sc = None
        _guard_set(proj, n, orig, new)
        _w = book_health.save_chapter(proj, n, new, label="定向重写前",
                                      kind="guided", orig=orig)
        if not _w.get("ok"):
            _guard_drop(proj, n)
            if p: p.update(status="reverted", ok=False,
                           orig_words=len(orig), new_words=len(new),
                           note=f"门禁拒绝：{_w.get('reason')} → 保留原稿")
            proj.log(f"↩️ 第{n}章定向重写稿被门禁拒绝（{_w.get('reason')}），保留原稿")
            continue
        new_sc = None
        try:
            new_sc = score_chapter(proj, n)          # 评新稿（读=新稿）
        except Exception:
            new_sc = None
        keep = (before_sc is not None and new_sc is not None and new_sc >= before_sc)
        if not keep:
            book_health.save_chapter(proj, n, orig, label="定向重写回滚备份",
                                     kind="revert")   # 回滚原稿（没验证过 / 更差，一律不留）
            _guard_drop(proj, n)
            why = ("评分不可用" if new_sc is None else
                   ("原章无基线分" if before_sc is None else f"新稿 {new_sc} < 原稿 {before_sc}"))
            if p: p.update(status="reverted", ok=False, orig_words=len(orig), new_words=len(new),
                           before=before_sc, after=before_sc, keep_better=True,
                           note=f"{why} → 保留原稿（守护）")
            proj.log(f"🔒 第{n}章 保留更好守护：{why} → 已回滚原稿")
            continue
        _guard_drop(proj, n)
        changed.append({"chapter": n, "injected": reqs, "orig_words": len(orig), "new_words": len(new),
                        "kept_better": True, "before_score": before_sc, "after_score": new_sc})
        if p: p.update(status="done", ok=True, orig_words=len(orig), new_words=len(new),
                       before=before_sc, after=new_sc, keep_better=True)
        _RW_PROGRESS[key]["done"] = len(changed)
    # 重评（保留：书级 before→after + 逐章 after）
    book = workflow.list_chapters_text(proj.path) or ""
    l1 = continuity.run_project(proj.path, min_words=1).get("findings", [])
    review2 = workflow.five_role_review(book, cfg, l1, key=key) or {}
    after = workflow.score_dimensions(review2.get("scores") or {})
    weak2 = sorted([d for d in workflow.SCORE_WEIGHTS if d in (review2.get("scores") or {})],
                   key=lambda d: (review2.get("scores") or {}).get(d, 0))[:3]
    delta = round(after - brief["before_total"], 1)
    rec = ["# 重写记录（16）",
           f"> 模式：审查后定向重写 · 改写 {len(changed)} 章 · 百分制 {brief['before_total']} → {after}（{delta:+.1f}）· "
           f"达标线 {brief['pass_line']} · 现{'已达标 ✅' if after >= brief['pass_line'] else '未达标'} · {datetime.datetime.now():%Y-%m-%d %H:%M}", ""]
    rec.append("## 各章改写（注入的要求）")
    for c in changed:
        rec.append(f"### 第{c['chapter']}章（{c['orig_words']}→{c['new_words']} 字）")
        rec += [f"- {r}" for r in c["injected"][:8]]
    rec.append("\n## 改写后仍弱维度")
    rec += [f"- **{d}**：{_DIM_ADVICE.get(d, '')}" for d in weak2] or ["- （无明显短板）"]
    atomic_write_text(os.path.join(proj.path, "16-重写记录.md"), "\n".join(rec))
    # v0.5 M1 + v0.7 R2：改写后逐章重评（刷新 meta + 回填进度 after）
    for c in changed:
        try:
            af = score_chapter(proj, c["chapter"])
            p = next((x for x in _RW_PROGRESS[key]["per_chapter"] if x["ch"] == c["chapter"]), None)
            if p: p["after"] = af
        except Exception:
            pass
    _RW_PROGRESS[key].update(running=False, result={"before": brief["before_total"], "after": after, "delta": delta,
                                                    "changed": changed, "pass": after >= brief["pass_line"],
                                                    "weak_after": weak2, "brief": brief,
                                                    "per_chapter": per_chapter_scores(proj)})
    proj.log(f"🔁 定向重写 {len(changed)} 章：{brief['before_total']} → {after}（{delta:+.1f}）")
    _skeleton_refresh(key)   # v0.9.0：定向重写完成 → 刷新写作骨架（本次重点/仍弱维度）
    return {"before": brief["before_total"], "after": after, "delta": delta,
            "changed": changed, "pass": after >= brief["pass_line"],
            "weak_after": weak2, "brief": brief,
            "per_chapter": per_chapter_scores(proj)}

# ---------- v0.2.1：放行门禁（未达标自动带要求重写直到 ≥pass_line） ----------
_GATE_CANCEL = set()   # 请求取消的门禁 key（下一轮检查点生效）

def _write_gate_report(proj, before, after, released, pass_line, rounds, gate_results, cancelled=False):
    """把放行判定追加进 14-质量报告.md。"""
    p = os.path.join(proj.path, "14-质量报告.md")
    base = open(p, encoding="utf-8").read() if os.path.exists(p) else ""
    if cancelled:
        ok = f"⏹️ 已取消（beta，质量 {after}/{pass_line}）"
        tail = "已取消·门禁未跑完，仅作 beta 阅读"
    else:
        ok = "✅ 已放行（可出书）" if released else f"⚠️ 未放行（beta·未达标，质量 {after}/{pass_line}）"
        tail = "已放行可出书" if released else "未放行·仅作 beta 阅读，未达放行线"
    sec = [f"\n## 放行判定（{datetime.datetime.now():%Y-%m-%d %H:%M}）",
           f"- 判定：**{ok}** · 达标线 **{pass_line}** · 自动重写 {len(gate_results)} 轮",
           f"- 门禁前 → 门禁后：{before} → {after}"]
    for g in gate_results:
        sec.append(f"  - 第{g['round']}轮：{g['before']} → {g['after']}{'（已达标停）' if g.get('stopped') else ''}")
    sec.append(f"- 成书状态：{tail}")
    atomic_write_text(p, base + "\n".join(sec))

@_serialize_book
def run_release_gate(key, cfg_over=None):
    """放行门禁：循环「重评→未达标则带要求书定向重写→再评」，直到 ≥pass_line 或到轮数上限。写 02.meta + 14 放行判定。"""
    proj = Project(_project_dir(key), key)
    llm.book(key, "gate")               # v0.3.x：门禁重写 token 归集
    plan = proj.plan() or {}
    cfg = dict(plan.get("config") or {}); cfg.update(cfg_over or {})
    d = _cfg_defaults(); pl = _pass_line()
    rounds = int(d.get("max_release_rounds", 3))
    rwp = min(int(d.get("max_release_rewrite", 3)), int(d.get("max_rewrite_rounds", 6)))  # 每轮只改 top-3 章，控时长
    before = None; final = None; released = False; gate_results = []; cancelled = False
    for r in range(rounds):
        if key in _GATE_CANCEL:
            cancelled = True; break
        brief = rewrite_brief(proj, cfg)
        cur = brief["before_total"]
        if before is None:
            before = cur
        # v0.5 M1：优先重写「逐章<90 的章」，没有逐章分则回落到整书 top-3
        below = [x["ch"] for x in per_chapter_scores(proj)
                 if x.get("score") is not None and x["score"] < pl]
        if cur >= pl and not below:
            released = True; final = cur; break
        targets = (below or _top_targets(brief, rwp))[:rwp]
        if not targets:
            released = bool(cur >= pl); final = cur; break
        res = run_guided_rewrite(key, chapters=targets, cfg_over=cfg_over)
        after = res.get("after", cur)
        step = {"round": r + 1, "before": cur, "after": after}
        if res.get("pass"):
            released = True; step["stopped"] = True
        final = after
        gate_results.append(step)
        if released:
            break
    meta = plan.get("meta") or {}
    meta["released"] = bool(released and final is not None and final >= pl)
    meta["final_quality"] = final; meta["gate_rounds"] = len(gate_results); meta["gate_results"] = gate_results
    if cancelled:
        meta["gate_cancelled"] = True
    with proj.lock:   # 重读最新计划再合并 meta：门禁跑几分钟，期间收藏/暂停/指令可能已写入
        latest = proj.plan() or plan
        latest_meta = latest.get("meta") or {}
        latest_meta.update(meta)
        latest["meta"] = latest_meta
        # v4.34.0 状态规则：审核（放行门禁）通过即成书——此前只写 meta.released，
        # plan.status 若因故不是 completed（中途崩溃被 recover_stale_book 复位等），
        # 这本书会永远停在运行态账面。
        if latest_meta.get("released") and latest.get("status") != "completed":
            latest["status"] = "completed"
        proj.save_plan(latest)
    meta = latest_meta
    _write_gate_report(proj, before, final, meta["released"], pl, len(gate_results), gate_results, cancelled=cancelled)
    _GATE_CANCEL.discard(key)
    proj.log(f"🔓 放行门禁 {before} → {final}：{'取消' if cancelled else ('放行✅' if meta['released'] else '未放行⚠️')}（{len(gate_results)} 轮）")
    _skeleton_refresh(key)   # v0.9.0：放行门禁结束 → 刷新写作骨架
    return {"before": before, "after": final, "released": meta["released"], "cancelled": cancelled,
            "pass_line": pl, "rounds": len(gate_results), "gate_results": gate_results}

def pick_title(key, title, autostart=True):
    """选定书名：改名（同步 02.meta.name + 成书文件名）；autostart 控制是否立即开写。"""
    try:
        proj = Project(_project_dir(key), key)
        with proj.lock:
            plan = proj.plan()
            if not plan:
                return None
            meta = plan.get("meta") or {}; meta["awaiting_title"] = False; meta["selected_title"] = title
            newdir = _safe_dir_name(title)
            base = os.path.basename(proj.path)
            _parts = base.split("-", 2); prefix = "-".join(_parts[:2]) + "-" if len(_parts) >= 2 else base + "-"
            try:
                target = safe_join(PROJECTS_DIR, prefix + newdir, label="目录名")
            except ValueError:
                target = proj.path
            if target != proj.path and not os.path.exists(target):
                os.rename(proj.path, target); proj.path = target
                record_rename(base, os.path.basename(target))   # v4.15.13：旧 key 别名，旧请求自动跳新 key
            plan["novelName"] = title
            plan["projectPath"] = proj.path
            proj.save_plan({**plan, "meta": meta, "novelName": title, "projectPath": proj.path})
    except ValueError:
        return None
    # v4.15.2：尊重批量写作设置；规划链可先补全元数据，再统一启动一次。
    if autostart:
        start_writing(proj, batch_size=((plan.get("config") or {}).get("batch_size")))
    # v5.5：交接语——选名换 key 后，新会话的聊天历史里必须有完整上下文
    # （书名/进度/下一步动作）。总编辑读 chat_log 接「继续」全靠这一段，
    # 没有它就会把新书当《未命名》空书（实测开书断层）。
    try:
        from .v2api import _save_chat_msg
        _pnow = proj.plan() or {}
        _hc = _pnow.get("chapters") or []
        _hd = done_chapters({"chapters": _hc}, proj.path)
        _ht = len(_hc) or int(_pnow.get("totalChapters") or 0)
        _hn = next((int(c.get("chapterNumber") or 0) for c in _hc
                    if str(c.get("status")) != "completed"), 0)
        _save_chat_msg(proj, "assistant",
                       f"📌 书名已确定为《{title}》，创作已在新会话继续。当前进度 {_hd}/{_ht} 章；"
                       + (f"接下来从第 {_hn} 章接着写。" if _hn else "规划就绪后立即开写第 1 章。")
                       + "说「继续」我就按这个进度推进。",
                       {"type": "note", "handoff": True, "key": os.path.basename(proj.path)})
    except Exception:
        pass
    return os.path.basename(proj.path)

def _safe_dir_name(title):
    return _re.sub(r'[\\/:*?"<>|\s]+', "", title or "") or "未命名"
