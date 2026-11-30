"""桌面版自动更新（v4.29.0）——overlay 运行时模型。

原理：PyInstaller 冻结包里的代码（PYZ）无法被覆盖更新，所以桌面版采用
「overlay 运行时层」：launcher 启动时若发现 DATA_ROOT/runtime/ 里有 bot 代码，
就把这一层插到 sys.path 最前（冻结 importer 对 app/bot* 让路），应用代码
即从可写的 overlay 层加载——更新 = 覆盖 overlay + 重启进程，无需管理员、无需重装。

流程（/api/self-update 桌面分支）：
  1. GitHub releases/latest 取最新 tag，与当前 VERSION（overlay 优先）比较；
  2. 下载 zipball → 白名单解压到 runtime_staging（bot/static/skillkit/VERSION/
     config.example.json；projects/config.json 等用户数据绝不动）；
  3. 校验 staging 完整性（VERSION + bot/paths.py 存在）→ 原子换名到 runtime；
  4. 响应 need_restart → 前端确认 → /api/restart 桌面分支重启整个进程。

依赖边界：更新只覆盖本项目代码；新版本若引入新的第三方依赖，冻结包里没有的
会在重启时报 ImportError——launcher 会把错误写日志并回退浏览器提示（v1 边界）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import time
import zipfile

from .paths import DATA_ROOT

REPO = "yimuhub/yimu-lit"
RUNTIME_DIR = os.path.join(DATA_ROOT, "runtime")
STAGING_DIR = os.path.join(DATA_ROOT, "runtime_staging")
#: 允许从更新包覆盖的路径（白名单——用户数据绝不在此列）
#: v4.34.0：补 "app.py"——launcher 的 FrozenImporter 让路本来就覆盖 app 模块，
#: 但白名单漏了它，接口层（/api/*）的修复永远到不了已装客户端，每次改
#: app.py 都被迫重装。launcher._bootstrap_overlay 已验证 overlay 层的 app 可加载。
WHITELIST = ("bot", "static", "skillkit", "app.py", "VERSION", "config.example.json", "requirements.txt")
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
MAX_EXTRACT_BYTES = 512 * 1024 * 1024
MAX_EXTRACT_FILES = 20000


def _safe_target(root: str, relative: str) -> str:
    root_real = os.path.realpath(root)
    target = os.path.realpath(os.path.join(root, relative))
    if os.path.commonpath([root_real, target]) != root_real:
        raise RuntimeError(f"更新包路径越界：{relative[:120]}")
    return target


def _extract_zip(zf: zipfile.ZipFile, staging: str, whitelist) -> int:
    """只落白名单普通文件；解压前校验路径、总字节与文件数，绝不 extractall。"""
    names = [n for n in zf.namelist() if n and not n.endswith("/")]
    if not names:
        raise RuntimeError("更新包为空")
    tops = {n.split("/", 1)[0] for n in names}
    if len(tops) != 1:
        raise RuntimeError(f"更新包结构异常：顶层 {len(tops)} 项")
    top = next(iter(tops)) + "/"
    selected = []
    total = 0
    for info in zf.infolist():
        name = info.filename
        if not name.startswith(top) or info.is_dir():
            continue
        rel = name[len(top):]
        if not rel or not any(rel == item or rel.startswith(item + "/") for item in whitelist):
            continue
        if os.path.isabs(rel) or ".." in rel.replace("\\", "/").split("/"):
            raise RuntimeError(f"更新包路径越界：{rel[:120]}")
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            raise RuntimeError(f"更新包包含符号链接，已拒绝：{rel[:120]}")
        _safe_target(staging, rel)
        total += max(0, info.file_size)
        if total > MAX_EXTRACT_BYTES:
            raise RuntimeError("更新包解压后体量异常，已拒绝安装")
        selected.append((info, rel))
    if len(selected) > MAX_EXTRACT_FILES:
        raise RuntimeError("更新包文件数异常，已拒绝安装")
    written = 0
    for info, rel in selected:
        target = _safe_target(staging, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as dst:
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_EXTRACT_BYTES:
                    raise RuntimeError("更新包解压后体量异常，已拒绝安装")
                dst.write(chunk)
    return len(selected)


def extract_zip_bytes(blob: bytes, staging: str, whitelist) -> int:
    import io
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        return _extract_zip(zf, staging, whitelist)


class UpdateRollbackError(RuntimeError):
    """安装失败且至少一项未能恢复；调用方不得声称已回滚。"""

    def __init__(self, original, failures, backup_dir):
        self.original = original
        self.failures = failures
        self.backup_dir = backup_dir
        super().__init__(f"回滚未完成：{'；'.join(failures)}；备份在 {backup_dir}")


def install_staged(staging: str, root: str, whitelist, backup_dir: str) -> list[str]:
    """暂存目录 → 安装目录。先完整备份，任一失败即从备份回滚已替换项。"""
    if os.path.realpath(staging) == os.path.realpath(root):
        raise RuntimeError("暂存目录不能与安装目录相同")
    os.makedirs(backup_dir, exist_ok=True)
    items = [item for item in whitelist if os.path.exists(os.path.join(staging, item))]
    for item in items:
        src = os.path.join(root, item)
        if not os.path.exists(src):
            continue
        dst = os.path.join(backup_dir, item)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.isdir(src):
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
    installed = []
    try:
        for item in items:
            src = os.path.join(staging, item)
            dst = os.path.join(root, item)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            installed.append(item)
            if os.path.isdir(dst):
                shutil.rmtree(dst)
            os.replace(src, dst)
    except Exception as exc:
        failures = []
        for item in reversed(installed):
            dst = os.path.join(root, item)
            try:
                if os.path.isdir(dst) and not os.path.islink(dst):
                    shutil.rmtree(dst)
                elif os.path.lexists(dst):
                    os.remove(dst)
                backup = os.path.join(backup_dir, item)
                if os.path.exists(backup):
                    if os.path.isdir(backup):
                        shutil.copytree(backup, dst)
                    else:
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        shutil.copy2(backup, dst)
            except Exception as restore_exc:
                failures.append(f"{item}: {type(restore_exc).__name__}: {restore_exc}")
        if failures:
            raise UpdateRollbackError(exc, failures, backup_dir) from exc
        raise
    return installed


def overlay_active() -> bool:
    """当前进程是否正运行在 overlay 层上。"""
    return bool(os.environ.get("YIMU_OVERLAY"))


def current_version() -> str:
    """当前生效版本：overlay 的 VERSION 优先，回落冻结包的。"""
    for base in (RUNTIME_DIR, ):
        try:
            with open(os.path.join(base, "VERSION"), encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            continue
    try:
        from .paths import resource
        with open(resource("VERSION"), encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return "0.0.0"


def _ver_tuple(v: str):
    parts = []
    for x in v.strip().lstrip("v").split("."):
        try:
            parts.append(int(x))
        except ValueError:
            parts.append(0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def fetch_latest() -> dict:
    """GitHub latest release：{ok, has_update, remote, local, tag, zipball, notes}。

    v4.29.0：首选 releases/latest 的 302 重定向解析（github.com 页面跳转不走
    API 限流池——未认证 API 只有 60 次/h，共享出口 IP 必撞 403）；API 作为后备。
    可用环境变量 YIMU_GITHUB_TOKEN 提升配额。"""
    import urllib.request
    local = current_version()

    def _auth_header():
        tok = os.environ.get("YIMU_GITHUB_TOKEN") or ""
        return {"Authorization": f"token {tok}"} if tok else {}

    tag = ""
    try:
        # 首选：releases/latest 页面 302 → Location 带 tag（不受 API 限流影响）
        req = urllib.request.Request(
            f"https://github.com/{REPO}/releases/latest", method="HEAD",
            headers={**_auth_header(), "User-Agent": "yimu-lit"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            final = resp.geturl()
        m = re.search(r"/tag/([^/]+)$", final.rstrip("/"))
        if m:
            tag = m.group(1).lstrip("v")
    except Exception:
        tag = ""
    if not tag:
        try:
            url = f"https://api.github.com/repos/{REPO}/releases/latest"
            req = urllib.request.Request(url, headers=_auth_header())
            with urllib.request.urlopen(req, timeout=15) as resp:
                rel = json.load(resp)
            tag = str(rel.get("tag_name") or "").lstrip("v")
        except Exception as e:
            return {"ok": False, "error": f"检查更新失败（网络/GitHub 不可达）：{type(e).__name__}"}
    if not tag:
        return {"ok": False, "error": "GitHub 上没有可用的 Release"}
    has_update = _ver_tuple(tag) > _ver_tuple(local)
    return {"ok": True, "local": local, "remote": tag, "tag": "v" + tag,
            "has_update": has_update,
            "zipball": f"https://github.com/{REPO}/archive/refs/tags/v{tag}.zip",
            "notes": ""}


def _download(zipball_url: str, dest: str) -> None:
    import urllib.request
    total = 0
    with urllib.request.urlopen(zipball_url, timeout=120) as resp, open(dest, "wb") as f:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_DOWNLOAD_BYTES:
                raise RuntimeError("更新包超过 512MB，已拒绝下载")
            f.write(chunk)


def _extract_whitelist(zip_path: str, staging: str) -> int:
    """只解压白名单普通文件到 staging，剥掉 zipball 顶层目录前缀。"""
    with zipfile.ZipFile(zip_path) as zf:
        return _extract_zip(zf, staging, WHITELIST)


def _validate_staging(staging: str) -> None:
    for must in ("VERSION", os.path.join("bot", "paths.py"), os.path.join("bot", "__init__.py")):
        if not os.path.exists(os.path.join(staging, must)):
            raise RuntimeError(f"更新包不完整：缺 {must}")
    _check_new_dependencies(staging)


def _check_new_dependencies(staging: str) -> None:
    """依赖预检：新版 requirements 引入了冻结包没有的第三方包 → 拒绝本次更新
    （提示重新下载完整安装包），避免重启后 ImportError 把应用搞挂。"""
    import importlib.util
    req = os.path.join(staging, "requirements.txt")
    if not os.path.exists(req):
        return
    missing = []
    try:
        for line in open(req, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith(("#", "-")):
                continue
            top = re.split(r"[\[<>=!~;\s]", line)[0].strip().lower()
            if not top:
                continue
            # 依赖名 → 导入名的已知差异（先查映射再做 -→_ 归一，python-docx→docx 才能命中）
            top = {"pyyaml": "yaml", "python-docx": "docx", "pypdf": "pypdf",
                   "python-multipart": "multipart", "pillow": "pil",
                   "beautifulsoup4": "bs4", "pywebview": "webview"}.get(top, top.replace("-", "_"))
            if importlib.util.find_spec(top) is None:
                missing.append(top)
    except Exception as _e:
        # v4.29.0：静默吞异常会让预检失效——至少留痕
        print(f"[updater] 依赖预检异常：{type(_e).__name__}: {_e}", file=sys.stderr, flush=True)
        return
    if missing:
        raise RuntimeError("此更新需要新依赖：" + "、".join(missing) +
                           "——请到 Release 重新下载完整安装包升级")


def desktop_update(cfg=None) -> dict:
    """桌面版一键更新主体。返回 {ok, updated, need_restart, from, to, msg}。"""
    latest = fetch_latest()
    if not latest.get("ok"):
        return {"ok": False, "msg": latest.get("error")}
    if not latest.get("has_update"):
        return {"ok": True, "updated": False,
                "msg": f"已是最新版本 v{latest.get('local')}"}
    # 幂等保护：runtime 层已装到目标版本 → 无需更新
    if _ver_tuple(current_version()) >= _ver_tuple(latest["remote"]):
        return {"ok": True, "updated": False, "msg": f"已是最新版本 v{current_version()}"}
    zipball = latest["zipball"]
    tmp_zip = os.path.join(tempfile.gettempdir(), f"yimulit_update_{latest['remote']}.zip")
    try:
        _download(zipball, tmp_zip)
        if os.path.exists(STAGING_DIR):
            shutil.rmtree(STAGING_DIR, ignore_errors=True)
        os.makedirs(STAGING_DIR, exist_ok=True)
        _extract_whitelist(tmp_zip, STAGING_DIR)
        _validate_staging(STAGING_DIR)
    except Exception as e:
        return {"ok": False, "msg": f"更新包下载/解压失败：{e}"}
    finally:
        try:
            os.remove(tmp_zip)
        except OSError:
            pass
    # 换名式安装：旧 runtime 完整保留；新层入位失败立即回滚。
    backup = os.path.join(DATA_ROOT, f"runtime_backup_v{latest['remote']}_{int(time.time())}")
    had_runtime = os.path.exists(RUNTIME_DIR)
    runtime_moved = False
    install_started = False
    try:
        if had_runtime:
            shutil.move(RUNTIME_DIR, backup)
            runtime_moved = True
        install_started = True
        shutil.move(STAGING_DIR, RUNTIME_DIR)
    except Exception as exc:
        failures = []
        if install_started and os.path.lexists(RUNTIME_DIR):
            try:
                if os.path.isdir(RUNTIME_DIR) and not os.path.islink(RUNTIME_DIR):
                    shutil.rmtree(RUNTIME_DIR)
                else:
                    os.remove(RUNTIME_DIR)
            except Exception as cleanup_exc:
                failures.append(f"清理新 runtime: {type(cleanup_exc).__name__}: {cleanup_exc}")
        if runtime_moved and os.path.exists(backup):
            try:
                if os.path.lexists(RUNTIME_DIR):
                    raise RuntimeError("新 runtime 未能清理，拒绝合并恢复")
                shutil.move(backup, RUNTIME_DIR)
            except Exception as restore_exc:
                failures.append(f"恢复旧 runtime: {type(restore_exc).__name__}: {restore_exc}")
        if failures:
            raise UpdateRollbackError(exc, failures, backup) from exc
        raise
    return {"ok": True, "updated": True, "need_restart": True,
            "from": latest["local"], "to": latest["remote"],
            "msg": f"已更新 v{latest['local']} → v{latest['remote']}（overlay 层），重启进程生效"}


def desktop_restart() -> None:
    """重启桌面进程：新进程带 YIMU_OVERLAY 环境变量加载 runtime 层。"""
    import subprocess
    import sys
    exe = sys.executable
    argv = [exe] + sys.argv
    env = dict(os.environ)
    env["YIMU_OVERLAY"] = RUNTIME_DIR
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        subprocess.Popen(argv, env=env, creationflags=flags, close_fds=True)
        os._exit(0)
    try:
        os.execve(exe, argv, env)   # Mac/Linux：原地换镜像，无端口竞争
    except Exception:
        subprocess.Popen(argv, env=env, start_new_session=True)
        os._exit(0)
