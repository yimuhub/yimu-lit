"""
自然语言意图理解层（NLU v2）
将用户在聊天框输入的任意自然语言提炼为结构化意图，再由路由分发器匹配到可执行操作。

设计：
  1. 优先用 LLM（llm.chat_json）做语义理解——任意自然语言均可解析
  2. LLM 不可用或返回异常时，自动降级到规则匹配
  3. 规则匹配覆盖主力文体（novel/script/poetry/prose），其余文体继续由 LLM 语义理解与默认规则兜底

调用入口：
  from bot.nlu import parse_intent
  result = parse_intent(text, project_status=None, cfg=book_plan.config)
  # result = {"intent": "start_writing", "confidence": 0.95, "params": {...}, "source": "llm"|"rule", "raw": text}
"""

import json
import re

# ── 意图定义 ──────────────────────────────────────────────

INTENTS = {
    "start_writing":     "启动或继续创作（全部章节 / 整本 / 开写）",
    "start_writing_all": "一次性写完全部章节（不等逐章确认）",
    "rewrite_chapter":   "重写 / 修改指定章节",
    "resume_writing":    "继续 / 续写 / 接着写下一章",
    "batch_writing":     "批量写 N 章 / 写完全部 / 再写 N 章",
    "rewrite_low_score": "改写低分章（如「低于65分的全部重写目标80分」「70分以下的章节都改好」）",
    "rewrite_all_below": "重写所有未达标/不达标/低于标准的章节（不带章号与分数，如「重写所有未达标的章节」）",
    "score_all_unscored": "给所有未评分/未打分的章节评分（如「给所有未评分的章节进行评分」）",
    "pause_writing":     "暂停写作",
    "query_status":      "查询进度 / 看看写到哪了",
    "set_title":         "修改标题或书名",
    "new_project":       "新建作品 / 重新开始",
    "set_style":         "调整风格 / 语调 / 人称 / 叙事视角",
    "add_constraint":    "追加创作要求 / 设定限制（融入后续创作）",
    "query_outline":     "查看大纲 / 目录 / 章节列表",
    "export_book":       "导出 / 下载成书",
    "creative_hint":     "普通创作建议或修改指令（并入创作）",
    "unknown":           "无法识别",
}

# ── LLM Prompt ────────────────────────────────────────────

_NLU_SYSTEM_PROMPT = """你是文学创作系统的自然语言意图理解引擎（Agent）。用户会用任意口语化表达提出诉求，你的职责是**理解意图本身**，然后翻译成一条结构化执行指令——不匹配关键词，不照搬例句，只看语义。

## 可执行意图（intent 只能取以下之一）
- start_writing_all —— 连续写到底：用户希望一口气把剩余内容全部写完、中途不停（"写完全部""一直写下去""不要停""一口气搞完""写到底""剩下的都写了"）
- batch_writing —— 定量推进：用户希望写**指定的数量**后停下（"再写3章""今天先来5章""往下推10场""写两章就歇"）。params.batch_size = 数字（理解为"多少章/场"），若用户表达的是"全部/写到底"则用 start_writing_all 而不是 batch_writing
- start_writing —— 启动创作（还没开始写，"开一本""帮我写个开头"）
- resume_writing —— 按当前设定继续推进（"继续""接着来""往下写"——用户没有指定数量，按作品既定节奏走）
- rewrite_chapter —— 重写/修改某一章（任何含具体章号的修改诉求，params.chapter_number=章号数字）
- pause_writing —— 暂停（"先到这""今天算了""停下""别写了""写完这章就歇"）
- query_status —— 问进度/状态（"写到哪了""多少字了""今天写了多少"）
- set_title —— 改书名/标题（params.title=新标题全文）
- new_project —— 想另开新书/重新开始
- set_style —— 调整文风语气视角（params.style_desc=风格要求原文）
- add_constraint —— 追加设定/要求/人物/背景（params.constraint_text=要求原文）
- query_outline —— 看大纲/目录/章节列表
- export_book —— 导出/下载/打包成书
- creative_hint —— 以上都不是的创作建议、内容修改意见、闲聊

## params 字段语义（只填对应意图需要的字段）
- batch_writing: {"batch_size": 整数}；表达"写到底/不停"时不要用 batch_writing，用 start_writing_all
- rewrite_chapter: {"chapter_number": 整数}；中文数字（三→3、十二→12）也要转成数字
- set_title: {"title": 字符串}；set_style: {"style_desc": 字符串}；add_constraint: {"constraint_text": 字符串}

## 判断原则
1. 数量语义优先：用户表达里有明确数量 → batch_writing；表达"全部/到底/不停" → start_writing_all；两者都没有的"继续" → resume_writing
2. 章号 + 修改 → rewrite_chapter（即使句子看起来像"继续写"）
3. 置信度反映语义清晰度：明确的诉求 0.85+，模糊但可判断 0.6-0.8，无法判断 < 0.6
4. 只返回 JSON，不要任何其他文字或 markdown 标记
"""

# ── 规则匹配（LLM 降级方案） ──────────────────────────────

# start_writing_all: 一次性全写
_PAT_ALL = re.compile(
    r"全部.*?(创作|写|完)|整本.*?写|全书.*?写|所有章节.*?(写|创作)|"
    r"从头到尾.*?写|一次.*?(写完|全写)|批量.*?写|全部章节|"
    r"请.*?(写完|创作完|全部.*?创作)|一气呵成|一口气.*?写",
    re.I,
)

# start_writing: 启动创作（非全部）
_PAT_START = re.compile(
    r"开始.*?(写|创作)|开写|启动.*?创作|进入.*?创作|"
    r"生成.*?(正文|内容)|写.*?正文|动手.*?写|"
    r"(剧本|诗词|散文|小说|诗歌).{0,6}(创作|来一部|来一个)|"
    r"写.{0,4}(正文|内容)",
    re.I,
)

# rewrite_all_below: 重写所有未达标章节——「重写/改写」+「所有/全部」+「未达标/不达标/低于标准」，无具体章号与分数
# score_all_unscored: 给所有未评分章节评分——「评分/打分」+「所有/全部/未评分的章节」
# rewrite_all_below: 重写所有未达标章节（无章号/分数——「重写所有未达标的章节」）
_PAT_RW_ALL = re.compile(
    r"(重写|改写|换新|重做)[^。]{0,14}(所有|全部|每一个)[^。]{0,10}(未达标|不达标|低于标准|低于验收|未达到标准|不合格|低于要求)"
    r"|(所有|全部)[^。]{0,10}(未达标|不达标|低于标准|未达到标准|不合格|低于要求)[^。]{0,12}(章节|内容)?[^。]{0,8}(重写|改写|换新|重做)",
    re.I,
)

# score_all_unscored: 给所有未评分章节评分
_PAT_SCORE_ALL = re.compile(
    r"(给|把|对)[^。]{0,6}(所有|全部)[^。]{0,8}(未评分|未打分|没有评分|没有打分)[^。]{0,10}(评分|打分)"
    r"|(评分|打分)[^。]{0,10}(所有|全部)[^。]{0,8}(未评分|未打分)",
    re.I,
)

# rewrite_low_score: 按分数阈值改写低分章
_PAT_RW_LOW = re.compile(
    r"((低于|不到|不足|小于)\s*(\d{2})\s*分?|(\d{2})\s*分?(以下|之内|之下)).{0,24}?(重写|改写|修改|改好|提到|提升|达标)"
    r"|(重写|改写|改好).{0,16}((低于|不到|不足|小于)\s*(\d{2})\s*分?|(\d{2})\s*分?(以下|之下))",
    re.I,
)

# v4.24.16：目标分数的语义绑定提取（「提到/改到/提升到/达到/目标 X 分」）
_PAT_TARGET_SCORE = re.compile(r"(?:提到?|提升到?|改到|达到?|目标|冲到)\s*(\d{2,3})(?:\s*分)?")
# 「低于/以下」就近绑定的下限数字（不依赖与目标分数的先后顺序）
_PAT_BELOW_NUM = re.compile(r"(?:低于|不到|不足|小于)\s*(\d{2,3})(?:\s*分)?|\s*(\d{2,3})\s*分?\s*(?:以下|之内|之下)")


def _extract_thresholds(t: str):
    """从「低于X分的重写，改到Y分」这类句子里提取 (below, target)。
    v4.24.16 修复：此前按文本出现顺序取数（nums[0]=below, nums[1]=target），
    「改到95分，低于85分的重写」会得出 below=95/target=110 的颠倒语义；
    且 \\d{2} 会把「100」切成「10」。现在按下限词/目标词就近绑定，数字取 2-3 位并过滤 ≤100。"""
    def _clean(v):
        try:
            v = int(v)
        except (TypeError, ValueError):
            return None
        return v if 30 <= v <= 100 else None
    below = None
    m = _PAT_RW_LOW.search(t or "")
    if m:
        for gi in (3, 4, 9, 10):      # 模式内与「低于/以下」绑定的数字组
            below = _clean(m.group(gi))
            if below is not None:
                break
    if below is None:
        mb = _PAT_BELOW_NUM.search(t or "")
        if mb:
            below = _clean(mb.group(1) or mb.group(2))
    mt = _PAT_TARGET_SCORE.search(t or "")
    target = _clean(mt.group(1)) if mt else None
    if target is None:
        mt2 = re.search(r"到\s*(\d{2,3})\s*分", t or "")   # 「写到90分以上」这类兜底
        target = _clean(mt2.group(1)) if mt2 else None
    if below is None:
        below = 65
    if target is None or target <= below:
        target = max(below + 15, 80)
    target = min(target, 100)   # 目标分不可能超过满分
    return below, target

# batch_writing: 批量写N章 / 全部写完
_PAT_BATCH = re.compile(
    r"(再写|继续写|往下写|接着写|接下来写|然后写).*?(\d+|[零一二三四五六七八九十百千两]+).*?(章|回|场)",
    re.I,
)
_PAT_BATCH_ALL = re.compile(
    r"(写完全部|全部写完|把所有.*?写完|全部章节写完|写完所有|全部写完|一次性写完)",
    re.I,
)

# resume_writing: 续写
_PAT_RESUME = re.compile(
    r"继续|续写|接着写|写下去|往下写|下一章|下一回|接着.*?写|"
    r"继续写|往下|接下去|再写.*?(章|回)",
    re.I,
)

# rewrite_chapter: 重写指定章节（支持阿拉伯数字和中文数字）
_CH_NUM = r"(\d+|[零一二三四五六七八九十百千两]+)"
_PAT_REWRITE = re.compile(
    r"(第\s*" + _CH_NUM + r"\s*[章回节话].*?(重写|重新写|再写|改写|改|修改|修订|重做|调整|换))"
    r"|((重写|重新写|再写|改写|改|修改|修订|重做|调整|换).*?第\s*" + _CH_NUM + r"\s*[章回节话])",
    re.I,
)

# 中文数字转int
_CN_DIGIT = {"零":0,"一":1,"二":2,"三":3,"四":4,"五":5,"六":6,"七":7,"八":8,"九":9,"两":2}
_CN_UNIT = {"十":10,"百":100,"千":1000}

def _cn_to_int(s):
    """将中文数字字符串转为 int，失败返回 None。"""
    if s.isdigit():
        return int(s)
    if not s:
        return None
    result = 0
    current = 0
    for ch in s:
        if ch in _CN_DIGIT:
            current = _CN_DIGIT[ch]
        elif ch in _CN_UNIT:
            unit = _CN_UNIT[ch]
            if current == 0:
                current = 1
            result += current * unit
            current = 0
        else:
            return None
    result += current
    return result if result > 0 else None

# pause
_PAT_PAUSE = re.compile(r"暂停|停一下|先停|别写了|停止.*?写|halt|pause", re.I)

# query_status
_PAT_STATUS = re.compile(
    r"写到哪|进度|怎么样了|几章了|完成.*?多少|状态|看看.*?(进度|状态)|"
    r"现在.*?(写到|完成)|还剩.*?(章|多少)",
    re.I,
)

# set_title
_PAT_TITLE = re.compile(
    r"(改名叫|改名|标题改|书名改|名称改|名字改|改.*?标题|改.*?书名|"
    r"标题.*?换成|书名.*?换成|改名为|重命名)",
    re.I,
)

# new_project
_PAT_NEW = re.compile(
    r"新建.*?(作品|书|一本)|重新开始|换个.*?(题材|书|作品)|"
    r"另写.*?(本|部|篇)|再来(一本|一部|一篇)|再写(一本|一部|一篇)|"
    r"开.*?新书|创建.*?(作品|书)",
    re.I,
)

# new_project（文体+内容关键词：如"剧本 写一个短片""诗词 写一首七律""散文 创作一篇"）
_PAT_NEW_MEDIUM = re.compile(
    r"(剧本|诗词|散文|诗歌|小说|七律|五律|绝句|词牌|现代诗|短剧|舞台剧|电影剧本|话剧)"
    r".{0,8}(写|创作|来|弄|搞|做|出一个|一首|一篇|一段|一部)"
    r"|"
    r"(写|创作|来|弄|搞|做|出一个|一首|一篇|一段|一部)"
    r".{0,8}(剧本|诗词|散文|诗歌|七律|五律|绝句|词牌|现代诗|短剧|舞台剧|电影剧本|话剧)",
    re.I,
)

# set_style
_PAT_STYLE = re.compile(
    r"风格|语气|人称|视角|文风|叙事|笔法|调子|基调|"
    r"(幽默|严肃|轻松|文艺|口语化|正式|悬疑|浪漫|纪实).*?(一点|些|风格|调)",
    re.I,
)

# query_outline
_PAT_OUTLINE = re.compile(
    r"(查看|看看|看一下|显示).*(大纲|目录|章节.*?列表|结构|框架)|"
    r"大纲.*?(是什么|看看|显示)|目录.*?(是什么|看看|显示)",
    re.I,
)

# export
_PAT_EXPORT = re.compile(
    r"导出|下载|生成.*?(pdf|文档)|打包|保存.*?文件|成书",
    re.I,
)

# add_constraint: 追加设定
_PAT_CONSTRAINT = re.compile(
    r"主角.*?(叫|是|名字)|增加.*?(角色|人物|设定|反派|主角)|"
    r"背景.*?(设定|在|放到)|设定.*?(在|为)|"
    r"加入.*?(元素|设定|角色|情节)|要求.*?(加入|增加|设定)|"
    r"需要.*?(加入|增加|设定)|必须.*?(有|包含|加入)",
    re.I,
)


def _rule_parse(text):
    """规则匹配降级方案。返回 (intent, params, confidence)。"""
    t = (text or "").strip()
    if not t:
        return "unknown", {}, 0.0

    # rewrite_chapter 优先（因为含章号）
    m = _PAT_REWRITE.search(t)
    if m:
        # 提取章号（支持阿拉伯数字和中文数字）
        nums = re.findall(r"第\s*" + _CH_NUM + r"\s*[章回节话]", t)
        ch_no = None
        if nums:
            ch_no = _cn_to_int(nums[0])
        return "rewrite_chapter", {"chapter_number": ch_no}, 0.85

    # v4.21.9：rewrite_all_below / score_all_unscored——无章号与分数的「全部重写未达标」「全部评分」诉求
    if _PAT_RW_ALL.search(t):
        return "rewrite_all_below", {}, 0.86
    if _PAT_SCORE_ALL.search(t):
        return "score_all_unscored", {}, 0.86

    # rewrite_low_score: 按分数阈值改写低分章（规则兜底，LLM 优先）
    m = _PAT_RW_LOW.search(t)
    if m:
        below, target = _extract_thresholds(t)
        return "rewrite_low_score", {"below": below, "target": target}, 0.85

    # batch_writing: 再写N章 / 写完全部（优先于 start_writing_all 的泛化匹配）
    m = _PAT_BATCH.search(t)
    if m:
        nums = re.findall(r"(\d+|[零一二三四五六七八九十百千两]+)", t)
        batch = None
        for n in nums:
            val = _cn_to_int(n)
            if val and val > 0 and val < 10000:
                batch = val
                break
        return "batch_writing", {"batch_size": batch or "1"}, 0.82
    if _PAT_BATCH_ALL.search(t):
        return "batch_writing", {"batch_size": "all"}, 0.82

    if _PAT_ALL.search(t):
        return "start_writing_all", {}, 0.85

    # new_project 优先于 start_writing（文体+内容关键词先匹配）
    if _PAT_NEW_MEDIUM.search(t):
        return "new_project", {}, 0.80
    if _PAT_NEW.search(t):
        return "new_project", {}, 0.75

    if _PAT_RESUME.search(t):
        return "resume_writing", {}, 0.80
    if _PAT_START.search(t):
        return "start_writing", {}, 0.75
    if _PAT_PAUSE.search(t):
        return "pause_writing", {}, 0.85
    if _PAT_STATUS.search(t):
        return "query_status", {}, 0.80
    if _PAT_TITLE.search(t):
        # 提取标题
        title_match = re.search(r"(?:改名叫|改名|标题改|书名改|改名为|重命名|换成)\s*[「「『\"]?(.+?)[」」』\"]?$", t)
        title = title_match.group(1).strip() if title_match else ""
        return "set_title", {"title": title}, 0.75
    if _PAT_NEW.search(t):
        return "new_project", {}, 0.75
    if _PAT_OUTLINE.search(t):
        return "query_outline", {}, 0.80
    if _PAT_EXPORT.search(t):
        return "export_book", {}, 0.80

    # 第N章 + 额外反馈（无显式「重写/修改」动词）→ 也按局部重写处理，
    # 如「第十二章节奏慢了」；纯查询（看看/查看第3章）不在此列。
    m_ch = re.search(r"第\s*" + _CH_NUM + r"\s*[章回节话]", t)
    if m_ch and not re.match(r"^(看看|查看|看一下|显示|预览|打开|读|讲|翻)", t):
        rest = t.replace(m_ch.group(0), "", 1).strip(" ，。,.！!？?")
        if rest and not re.search(r"大纲|目录|列表|结构|框架|导出|下载|进度|状态", rest):
            ch_no = _cn_to_int(m_ch.group(1))
            return "rewrite_chapter", {"chapter_number": ch_no}, 0.75

    if _PAT_STYLE.search(t):
        return "set_style", {"style_desc": t}, 0.70
    if _PAT_CONSTRAINT.search(t):
        return "add_constraint", {"constraint_text": t}, 0.65

    # 兜底：如果消息较长且有创作相关词，当作 creative_hint
    if len(t) > 5 and re.search(
        r"写|创作|故事|情节|人物|角色|章节|内容|对话|描写|叙述|节奏|"
        r"开头|结尾|过渡|伏笔|悬念|冲突|高潮|转折|情感|心理|"
        r"环境|场景|细节|修辞|文采|笔触|张力|氛围",
        t,
    ):
        return "creative_hint", {}, 0.50

    return "unknown", {}, 0.0


# ── LLM 意图理解 ──────────────────────────────────────────

def _llm_parse(text, cfg=None):
    """用 LLM 做自然语言意图理解。返回 (intent, params, confidence) 或 None。"""
    try:
        from . import llm, providers
    except ImportError:
        try:
            import bot.llm as llm
            import bot.providers as providers
        except ImportError:
            return None

    messages = [
        {"role": "system", "content": _NLU_SYSTEM_PROMPT},
        {"role": "user", "content": text},
    ]
    try:
        raw = llm.chat_json(
            messages,
            cfg=cfg,
            temperature=0.1,
            stage="nlu",
            agent="nlu_parser",
            use_cache=True,
        )
    except providers.ProviderError:
        raise
    except Exception:
        return None

    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            # 尝试提取 JSON 块
            m = re.search(r"\{[\s\S]*\}", raw)
            if m:
                try:
                    raw = json.loads(m.group(0))
                except json.JSONDecodeError:
                    return None
            else:
                return None

    if not isinstance(raw, dict):
        return None

    intent = str(raw.get("intent", "")).strip()
    if intent not in INTENTS:
        # 尝试模糊匹配
        for key in INTENTS:
            if key in intent or intent in key:
                intent = key
                break
        else:
            return None

    confidence = float(raw.get("confidence", 0.5))
    params = raw.get("params") or {}
    if not isinstance(params, dict):
        params = {}

    # 章号整数化
    if "chapter_number" in params and params["chapter_number"]:
        try:
            params["chapter_number"] = int(params["chapter_number"])
        except (ValueError, TypeError):
            params["chapter_number"] = None

    # v4.15.7：batch_writing 参数名归一——LLM 自由发挥返回 chapter_count/count/chapters 等，
    # 后端只认 batch_size → 全部回落 1 章（实测「再写3章」解析成 chapter_number:3）
    if intent == "batch_writing" and "batch_size" not in params:
        for alt in ("chapter_count", "count", "chapters", "chapter_number", "batch", "n"):
            if alt in params and params[alt]:
                try:
                    params["batch_size"] = max(1, int(params[alt]))
                except (TypeError, ValueError):
                    params["batch_size"] = str(params[alt])
                break
        params.pop("chapter_number", None)   # 该键另有语义（重写第N章），防误用

    return intent, params, confidence


# ── 公开接口 ──────────────────────────────────────────────

def parse_intent(text, project_status=None, cfg=None):
    """
    解析用户输入的自然语言，返回结构化意图。

    参数：
        text: 用户原始输入文本
        project_status: 可选，当前作品状态 dict（如 {"state": "in_progress", "medium": "novel"}）
                       用于上下文消歧（例如"继续"在 idle 时可能意图是 start_writing）
        cfg: 可选，当前作品完整模型配置；已绑定作品必须传入，避免绕过书级模型

    返回：
        {
            "intent": str,        # 意图名称
            "confidence": float,  # 0.0-1.0
            "params": dict,       # 意图参数
            "source": str,        # "llm" 或 "rule"
            "raw": str,           # 原始输入
        }
    """
    text = (text or "").strip()
    if not text:
        return {"intent": "unknown", "confidence": 0.0, "params": {}, "source": "rule", "raw": text}

    # 优先 LLM
    llm_result = _llm_parse(text, cfg=cfg)
    if llm_result and llm_result[2] >= 0.6:
        intent, params, conf = llm_result
        # v4.15.7：LLM 解析 batch_writing 时常不给数量参数（实测「再写3章」→{}），
        # 规则兜底——从原文提取数字/中文数字
        if intent == "batch_writing" and not params.get("batch_size"):
            _m = re.search(r"(\d+|[零一二三四五六七八九十百千两]+)", text or "")
            if _m:
                try:
                    _v = _cn_to_int(_m.group(1))
                    if _v and 0 < _v < 10000:
                        params["batch_size"] = _v
                except Exception:
                    pass
            elif re.search(r"全部|所有|整本|整个|完|一直写|连续写|不停|别停|写到底|不要停", text or ""):
                params["batch_size"] = "all"   # 「写完全部」「一直写下去」→ 连续写到底
        # v4.17.3：分数阈值改写语义强制校验——「X分以下/低于X分 + 重写/改好」这类表达
        # LLM 常误判为 creative_hint/rewrite_chapter，规则命中即覆盖
        if intent != "rewrite_low_score":
            _m = _PAT_RW_LOW.search(text or "")
            if _m:
                _below, _target = _extract_thresholds(text or "")
                return {"intent": "rewrite_low_score",
                        "params": {"below": _below, "target": _target},
                        "confidence": max(conf, 0.85), "source": "rule", "raw": text}
        # v4.21.9：高精度规则覆盖——「重写所有未达标」「全部评分」这类固定句式，
        # 规则比 LLM 可靠（LLM 连续误判为 rewrite_chapter / creative_hint），命中即覆盖。
        if _PAT_RW_ALL.search(text or ""):
            return {"intent": "rewrite_all_below", "params": {}, "confidence": 0.9,
                    "source": "rule", "raw": text}
        if _PAT_SCORE_ALL.search(text or ""):
            return {"intent": "score_all_unscored", "params": {}, "confidence": 0.9,
                    "source": "rule", "raw": text}
        return {"intent": intent, "confidence": conf, "params": params, "source": "llm", "raw": text}

    # 降级规则
    intent, params, conf = _rule_parse(text)

    # 上下文消歧
    if project_status:
        state = str(project_status.get("state", "")).lower()
        # idle 状态下"继续"应理解为 start_writing（还没开始写，继续 = 开始）
        # 但如果明确说了"下一章""续写"等，保持 resume_writing
        if intent == "resume_writing" and state in ("idle", "", "awaiting_title"):
            if not re.search(r"下一章|下一回|续写|接着写|往下写|再写", text):
                intent = "start_writing"
                conf = max(conf, 0.70)
        # 已经在写，"开始写"理解为 resume
        if intent == "start_writing" and state in ("in_progress", "paused"):
            intent = "resume_writing"
            conf = max(conf, 0.75)
        # 已经在写且全部完成，"继续"理解为 start_writing_all（重新审视未完成项）
        if intent == "resume_writing" and state == "completed":
            intent = "start_writing_all"
            conf = max(conf, 0.70)

    return {"intent": intent, "confidence": conf, "params": params, "source": "rule", "raw": text}


def format_intent_result(parsed):
    """格式化意图解析结果，用于日志/调试。"""
    return (
        f"[NLU] intent={parsed['intent']} "
        f"confidence={parsed['confidence']:.2f} "
        f"source={parsed['source']} "
        f"params={parsed['params']} "
        f"raw={parsed['raw'][:50]!r}"
    )
