"""一幕·YIMU 神笔文学创作台 主应用：聊天即开写（9 种文体统一入口）"""
import glob, json, os, re, shutil, sys, threading, traceback, uuid, time, secrets
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from bot import llm, workflow, writer, providers, version, distill, learn, agents, skeleton
from bot import medium as medium_mod, skillkit, script_writer, poetry_writer, poetry_checker
from bot import prose_writer, slop_checker, security, jobs, versions, platforms
from bot import webai, webstats, weblib, webprompts, webbreakdown, webrank, webbench, webcanvas, webcover, webflow  # v5.2-5.8：增量路由（APIRouter）
from bot import thesis_writer
from bot import children_writer, news_writer, copy_writer, other_writer
from bot import chatsum
from bot import desktop_bridge
from bot import syslog as syslog_mod
from bot import steps as steps_mod
from bot import export as export_mod
from bot import purity, journal, express
from bot import livejob
from bot import audit as audit_mod
from bot import brief as brief_mod
from bot import chief as chief_mod
from bot.safeio import atomic_write_json, atomic_write_text, safe_join

# v4.28.0：双根路径——ROOT 语义保留为「资源根」（static/samples，桌面版随应用包只读）；
# 用户可写数据（config/projects/data…）一律走 bot.paths（桌面版在用户数据目录）。
from bot.paths import RESOURCE_ROOT as ROOT, DATA_ROOT as _DATA_ROOT, CONFIG_PATH as _CONFIG_PATH, DATA_ROOT
SAMPLE_DIR = os.path.join(ROOT, "samples", "示例书-雨夜出租车")

# 未绑定可用供应商时的统一兜底：v2 流式接口（bot/v2api.py）与旧版 /api/chat 说同一句话
_NO_MODEL_REPLY = ("您的消息已收到。由于未配置大模型，请配置模型。"
                   "在「设置 → 模型供应商」里绑定一个可用模型后，再发一次主题。")

# 打招呼/求助类闲聊不进主题提取（E2E 实测：「你好」被当成悬疑小说主题提取出整份配置）
_GREETING_RE = re.compile(
    r"(你好|您好|hi|hello|嗨|哈喽|在吗|在不在|你是谁|你叫什么|你能(做|干)(什么|啥)|"
    r"你都会(什么|啥)|怎么用|帮助|help|谢谢|多谢|感谢|辛苦了)[!！?？。~～\s]*", re.I)

_GREETING_REPLY = (
    "👋 你好！我是你的创作助手，支持 9 种文体：**小说 / 剧本 / 诗词 / 散文 / 论文 / 儿童文学 / 新闻稿 / 文案 / 其他**。\n"
    "· 开新书：直接说主题（如「写一部悬疑小说」），或点左侧『新建作品』走向导；\n"
    "· 继续创作：打开作品后说「继续」「把第3章重写一下」「节奏再紧一点」；\n"
    "· 查进度：随时问「进度」；导出在作品面板的「导出」按钮。")

def _journal_pdirs() -> list[str]:
    """任务档案对账要的是完整目录；writer._project_dirs() 只给目录名。"""
    return [os.path.join(writer.PROJECTS_DIR, d) for d in writer._project_dirs()]


# 前向占位：真实实现见 app_sections/08_wizard_ops.py（v0.3 P3 定时任务段），
# 装配器按序 exec 后该名字即被真实函数覆盖；lifespan 在服务启动时才查找它。
_scheduler_loop = None


@asynccontextmanager
async def _lifespan(_app):
    syslog_mod.log_event("system", "服务启动", {"version": version.current(), "platform": f"{os.name}/{sys.platform}"},
                         f"服务启动（v{version.current()}）")
    threading.Thread(target=_scheduler_loop, daemon=True).start()
    # v3.1.0：启动时后台恢复「校验中/放行中但线程已死」的书（服务重启遗留卡死）
    def _recover():
        try:
            n = writer.recover_all_stale()
            if n:
                print(f"[recover] 已救回 {n} 本陈旧卡死状态的书", flush=True)
        except Exception as e:
            print(f"[recover] 陈旧状态恢复失败：{e}", flush=True)
        # v4.23.0：任务档案启动对账——进程被上游断流/关机杀掉时来不及写「已暂停」，
        # 档案会永远停在 running，「继续」因此不肯接手。启动一次，全部改标为可续跑。
        try:
            # _project_dirs() 返回的是目录名，对账必须传完整路径；
            # 传名字会让任务档案读不到，僵尸任务永远停在 running。
            k = journal.reconcile_all(_journal_pdirs())
            if k:
                print(f"[recover] 已将 {k} 个中断任务标记为可继续", flush=True)
        except Exception as e:
            print(f"[recover] 任务档案对账失败：{e}", flush=True)
        # v4.26.1：总编辑开机孤儿扫描——服务重启杀掉了看护线程，重启后
        # 「计划说在写、实际没人在跑」的书此前只能等用户人工发现。
        # 现在启动 15 秒后扫描全部 in_progress（未暂停）的书，总编辑逐本接手
        # （ensure 后首检发现无引擎在跑 → 预算内自动断点恢复）。
        import time as _t
        _t.sleep(15)
        try:
            from bot import supervisor as _sv
            _sv.sweep_orphans()
        except Exception as e:
            print(f"[recover] 总编辑孤儿扫描失败：{e}", flush=True)
    threading.Thread(target=_recover, daemon=True).start()
    yield

app = FastAPI(title="一幕·YIMU 神笔文学创作台", lifespan=_lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=security.trusted_hosts())

@app.middleware("http")
async def _static_no_cache(request: Request, call_next):
    """v2.9.0：静态资源禁缓存。run.py 主打热更新，升级后浏览器必须立刻拿到新
    JS/CSS；Chromium 对 ES module 的启发式/内存缓存会长期复用旧模块，
    导致界面与后端版本错位（E2E 实测踩坑：升级后界面仍跑旧逻辑）。"""
    resp = await call_next(request)
    p = request.url.path
    if p.startswith("/v2/") or p in ("/classic",) or p.endswith((".js", ".css", ".html")):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.middleware("http")
async def _auth_guard(request: Request, call_next):
    """只保护 /api/*：本机网页若没有启动时下发的一次性令牌，就不能调用写操作。"""
    if security.AUTH_ENABLED and request.url.path.startswith("/api/"):
        got = request.cookies.get(security.COOKIE_NAME) or request.headers.get("x-shenbi-token") or ""
        if not got or not secrets.compare_digest(got, security.TOKEN):
            return JSONResponse({"error": "未授权：请通过 http://127.0.0.1 打开首页获取访问令牌"},
                                status_code=401)
    return await call_next(request)


# v5.2.0：AI 辅助（幽灵字/快捷续写/调用账本/敏感词）与码字统计、灵感速记的增量路由。
# 独立 APIRouter 模块挂载，不进主路由表——见 bot/webai.py、bot/webstats.py。
app.include_router(webai.router)
app.include_router(webstats.router)
# v5.5.2：全书查找替换（bench）。
app.include_router(webbench.router)
# v5.6.0：资料画布（角色关系图/故事线思维导图）。
app.include_router(webcanvas.router)
# v5.7.0：AI 生成封面（图像模型配置与生成）。
app.include_router(webcover.router)
# v5.8.0：无限画布（创作工作流白板）。
app.include_router(webflow.router)
# v5.3.0：书架（封面/分组）与提示词开放编辑。挂载点必须在既有 /api/library/{key}
# 通配路由之前，否则 groups/cover 会被通配吞掉（weblib 硬约束）。
app.include_router(weblib.router)
app.include_router(webprompts.router)
# v5.4.0：拆书台与榜单风向、灵感补充端点。
app.include_router(webbreakdown.router)
app.include_router(webrank.router)


# ======================================================================
# v5.9.4 路由分片装配（修复审查报告 D-13：app.py 巨型单文件 → 分片）
# ----------------------------------------------------------------------
# 以下分片在本模块的全局命名空间中按原 app.py 顺序依次 exec：
#   · 顶层符号（SESSIONS / _get_project / chat / api_* …）仍在 app 模块上，
#     tests 的 monkeypatch.setattr(app, ...) 与 from app import X 完全兼容；
#   · 路由装饰器按原顺序注册，OpenAPI 路由集合与拆分前一致。
# 约定：新增路由放入职责对应的分片；分片间引用符号无需 import。
# ======================================================================
# v5.9.3 桌面打包修复：分片是随应用分发的只读资源，必须走 RESOURCE_ROOT。
# 冻结模式下 __file__ 指向 _MEIPASS 里的 app.pyc，dirname 拿不到资源根；
# ROOT（bot.paths.RESOURCE_ROOT）在开发/冻结/overlay 三种模式下都指向分片所在目录。
_SECTION_DIR = os.path.join(ROOT, "app_sections")
_SECTION_FILES = (
    "01_sessions.py",
    "02_chat_attach.py",
    "03_core_routes.py",
    "04_create.py",
    "05_library.py",
    "06_maintenance.py",
    "07_writing_ops.py",
    "08_wizard_ops.py",
    "09_chapters_export.py",
    "10_book_models.py",
    "11_skillkit_script.py",
    "12_adaptation_paper.py",
    "13_ui_static.py",
)
for _section_name in _SECTION_FILES:
    _section_path = os.path.join(_SECTION_DIR, _section_name)
    with open(_section_path, encoding="utf-8") as _section_file:
        exec(compile(_section_file.read(), _section_path, "exec"), globals())
del _section_name, _section_path, _section_file
