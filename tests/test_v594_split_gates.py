"""v5.9.4：app.py 分片装配门禁（审查报告 D-13 关闭验证）。

D-13：app.py 曾是近万行巨型单文件，v5.9.4 拆为 app_sections/ 分片，
由 app.py 装配器按序 exec 到 app 模块全局命名空间。本文件守住三件事：
  1. 分片文件齐全且各自语法可编译（顺序与装配器 _SECTION_FILES 一致）；
  2. 装配后 app 模块拥有全部关键符号（tests 的 monkeypatch.setattr(app, ...) 依赖）；
  3. 打包清单 build.py DIRS 包含 app_sections（桌面 zip 不丢分片）。
"""
import os
import re

import app

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECTION_DIR = os.path.join(ROOT, "app_sections")

# 与 app.py 装配器保持一致的分片顺序
EXPECTED_SECTIONS = (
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


def test_app_py_kept_thin_with_assembler():
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    assert "_SECTION_FILES" in src
    assert len(src.splitlines()) < 400, "app.py 应保持装配器体量，业务代码写进分片"


def test_sections_exist_and_compile():
    files = sorted(f for f in os.listdir(SECTION_DIR) if f.endswith(".py"))
    assert tuple(files) == EXPECTED_SECTIONS
    for name in EXPECTED_SECTIONS:
        path = os.path.join(SECTION_DIR, name)
        code = open(path, encoding="utf-8").read()
        compile(code, path, "exec")  # 语法门禁：分片必须独立可编译


def test_assembler_order_matches_sections():
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    block = re.search(r"_SECTION_FILES = \((.*?)\)", src, re.S).group(1)
    declared = tuple(re.findall(r'"(\d+_[a-z_]+\.py)"', block))
    assert declared == EXPECTED_SECTIONS


def test_app_module_exposes_key_symbols():
    # monkeypatch.setattr(app, ...) 的常用目标 + OpenAPI 关键路由处理函数
    for name in ("app", "SESSIONS", "PROJECT_INDEX", "chat", "_get_project",
                 "_express_into", "_rw_finish_batch",
                 "api_create", "api_export", "api_lib_batch", "writer"):
        assert hasattr(app, name), f"app.{name} 缺失——分片装配被破坏"


def test_app_routes_survive_assembly():
    inst = vars(app)["app"]
    paths = {getattr(r, "path", None) for r in inst.routes}
    for p in ("/", "/api/chat", "/api/create", "/api/export",
              "/api/library", "/api/skillkit/list", "/api/script/projects",
              "/api/thesis/status", "/api/poetry/projects", "/api/prose/create"):
        assert p in paths, f"路由 {p} 未注册——分片装配顺序被破坏"


def test_sections_resolved_via_resource_root_not_file():
    """冻结（PyInstaller）模式下 __file__ 不在资源根，分片必须走 RESOURCE_ROOT。"""
    import bot.paths as paths
    assert app._SECTION_DIR == os.path.join(paths.RESOURCE_ROOT, "app_sections")
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    assert "_SECTION_DIR = os.path.join(ROOT" in src, "分片目录必须从资源根解析"


def test_desktop_specs_pack_app_sections():
    """桌面端两个 spec 必须把分片作为数据文件打进包，否则启动即失败。"""
    for name in ("yimulit_mac.spec", "yimulit_win.spec"):
        src = open(os.path.join(ROOT, "desktop", name), encoding="utf-8").read()
        assert '"app_sections"' in src, f"{name} 的 datas 缺少 app_sections，桌面版会启动失败"


def test_build_packs_app_sections():
    src = open(os.path.join(ROOT, "build.py"), encoding="utf-8").read()
    assert '"app_sections"' in src, "build.py DIRS 必须打包 app_sections，否则桌面 zip 缺分片"
