# -*- mode: python ; coding: utf-8 -*-
# Windows 安装包专用（windowed 原生窗口，无黑框控制台；日志落盘到数据目录）
import os
from PyInstaller.utils.hooks import collect_all

ROOT = os.path.dirname(os.path.abspath(SPECPATH))

wv_datas, wv_bins, wv_hidden = collect_all("webview")

a = Analysis(
    [os.path.join(ROOT, "desktop", "launcher.py")],
    pathex=[ROOT],
    binaries=wv_bins,
    datas=[
        (os.path.join(ROOT, "static"), "static"),
        # v5.9.3：app.py 的路由分片是运行时 open() 的只读资源，必须随应用分发，
        # 否则冻结模式启动时装配器找不到 app_sections/*.py，服务起不来。
        (os.path.join(ROOT, "app_sections"), "app_sections"),
        (os.path.join(ROOT, "skillkit"), "skillkit"),
        (os.path.join(ROOT, "samples"), "samples"),
        (os.path.join(ROOT, "VERSION"), "."),
        (os.path.join(ROOT, "config.example.json"), "."),
    ] + wv_datas,
    hiddenimports=[
        "uvicorn.logging", "uvicorn.loops", "uvicorn.loops.auto",
        "uvicorn.protocols", "uvicorn.protocols.http", "uvicorn.protocols.http.auto",
        "uvicorn.protocols.websockets", "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan", "uvicorn.lifespan.on",
        "bot.script_writer", "bot.poetry_writer", "bot.prose_writer", "bot.thesis_writer",
        "bot.children_writer", "bot.news_writer", "bot.copy_writer", "bot.other_writer",
        "bot.mini_writer_base", "bot.skill_evo", "bot.feedback", "bot.eval",
        "bot.audit", "bot.supervisor", "bot.planner", "bot.nlu", "bot.assist",
        "bot.longform", "bot.export", "bot.platforms", "bot.model_rules",
        "bot.wordguard", "bot.slop_checker", "bot.purity", "bot.context",
        "bot.journal", "bot.chatsum", "bot.ingest", "bot.state",
        # v4.36.0：形态标尺 / 工艺体检 / 写前事实卡（均为函数内 import，显式登记防漏打）
        "bot.taste", "bot.craft_check", "bot.factcard",
        # v4.37.0：总编辑中枢 + 导演工作单
        "bot.chief", "bot.brief",
        "bot.delivery_gate", "bot.delivery_spec",
        # v4.39.0 / v4.40.0：写盘门禁 + 正典体检 + 引擎对账 + 旧书整改 + 元件库
        "bot.book_health", "bot.canon", "bot.engine_check", "bot.retrofit", "bot.elements", "bot.export_repair",
    ] + wv_hidden,
    excludes=["pytest", "tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="YiMuLit",
    icon=os.path.join(ROOT, "desktop", "icon", "icon.ico"),
    debug=False,
    strip=False,
    upx=False,
    console=False,   # 原生窗口应用，无黑框
)
coll = COLLECT(exe, a.binaries, a.zipfiles, a.datas, name="YiMuLit")
