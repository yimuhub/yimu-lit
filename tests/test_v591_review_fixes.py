"""v5.9.1 系统化审查修复回归。

覆盖：重启沿用原始 --host/--reload、在途创作拦截（重启/自更新 409 + force）、
自更新包路径校验（zip-slip）、改名映射表损坏不被空表覆盖、在途任务查询。"""
import gc
import io
import json
import os
import shutil
import sys
import threading
import time
import types
import zipfile

import pytest
from fastapi.testclient import TestClient

import app as appmod
from bot import llm, safeio, script_writer, writer


@pytest.fixture()
def client(monkeypatch):
    """只换与本组相关的全局量；不进 lifespan（不启恢复线程/调度器）。"""
    c = TestClient(appmod.app)
    c.headers.update({"X-Shenbi-Token": appmod.security.TOKEN})
    return c


# ---------- 重启沿用原始参数 ----------

@pytest.mark.parametrize("argv, env, docker, want", [
    (["/x/uvicorn/__main__.py", "app:app", "--host", "0.0.0.0", "--port", "46821"], {}, False, ("0.0.0.0", [])),
    (["uvicorn", "app:app", "--host=192.168.1.8", "--port", "9000"], {}, False, ("192.168.1.8", [])),
    (["uvicorn", "app:app", "--host", "127.0.0.1", "--port", "1", "--reload",
      "--reload-dir", "/r", "--reload-include", "*.py", "--reload-delay", "2"], {}, False,
     ("127.0.0.1", ["--reload", "--reload-dir", "/r", "--reload-include", "*.py", "--reload-delay", "2"])),
    # 命令行没给 host：环境变量 → 容器 0.0.0.0 → 本机回环
    (["uvicorn", "app:app", "--port", "1"], {"YIMU_HOST": "10.0.0.5"}, False, ("10.0.0.5", [])),
    (["uvicorn", "app:app", "--port", "1"], {}, True, ("0.0.0.0", [])),
    (["pytest", "-q"], {}, False, ("127.0.0.1", [])),
])
def test_restart_inherits_original_host(monkeypatch, argv, env, docker, want):
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.delenv("YIMU_HOST", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(os.path, "exists", lambda p: docker if p == "/.dockerenv" else _real_exists(p))
    assert appmod._original_server_args() == want


_real_exists = os.path.exists


def test_restart_refuses_while_writing(client, monkeypatch):
    monkeypatch.setattr(writer, "inflight_books", lambda: ["novel_a", "novel_b"])
    monkeypatch.setattr(threading, "Timer", lambda *a, **k: pytest.fail("被拦截时不该触发重启"))
    r = client.post("/api/restart")
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "busy" and body["busy"] == ["novel_a", "novel_b"]


def test_restart_force_goes_through_on_desktop(client, monkeypatch):
    """桌面分支不拉 uvicorn、不杀进程，是验证 force 透传的安全落点。"""
    monkeypatch.setenv("YIMU_DESKTOP", "1")
    monkeypatch.setattr(writer, "inflight_books", lambda: ["novel_a"])
    seen = {}

    class _T:
        def __init__(self, delay, fn):
            seen["fn"] = fn

        def start(self):
            pass
    monkeypatch.setattr(threading, "Timer", _T)
    from bot import updater
    monkeypatch.setattr(updater, "desktop_restart", lambda: seen.setdefault("restarted", True))
    r = client.post("/api/restart", json={"force": True})
    assert r.status_code == 200 and r.json()["ok"] is True
    seen["fn"]()
    assert seen.get("restarted") is True


# ---------- 自更新：在途拦截 ----------

def _desktop_off(monkeypatch):
    monkeypatch.delenv("YIMU_DESKTOP", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)


def test_self_update_refuses_while_writing(client, monkeypatch):
    _desktop_off(monkeypatch)
    monkeypatch.setattr(writer, "inflight_books", lambda: ["novel_a"])
    monkeypatch.setattr(appmod, "_gh_fetch", lambda *a, **k: pytest.fail("被拦截时不该联网"))
    r = client.post("/api/self-update")
    assert r.status_code == 409 and r.json()["code"] == "busy"
    assert "novel_a" in r.json()["error"]


def test_self_update_force_reaches_desktop_branch(client, monkeypatch):
    monkeypatch.setenv("YIMU_DESKTOP", "1")
    monkeypatch.setattr(writer, "inflight_books", lambda: ["novel_a"])
    from bot import updater
    monkeypatch.setattr(updater, "desktop_update",
                        lambda: {"updated": True, "from": "5.9.0", "to": "5.9.1"})
    r = client.post("/api/self-update", json={"force": True})
    assert r.status_code == 200
    assert r.json()["need_restart"] is True and r.json()["to"] == "5.9.1"


# ---------- 自更新：更新包路径校验 ----------

def _zip(names_and_bytes: dict) -> bytes:
    buf = io.BytesIO()
    package = {
        "VERSION": "5.9.1",
        "bot/__init__.py": "",
        "bot/paths.py": "",
        **names_and_bytes,
    }
    with zipfile.ZipFile(buf, "w") as z:
        for n, b in package.items():
            z.writestr("rel-1/" + n.removeprefix("rel-1/"), b)
    return buf.getvalue()


def _wire_update(monkeypatch, tmp_path, blob: bytes):
    _desktop_off(monkeypatch)
    monkeypatch.setattr(appmod, "ROOT", str(tmp_path))
    monkeypatch.setattr(appmod, "_UPDATE_SYNC", ["bot", "VERSION"])
    monkeypatch.setattr(appmod.version, "current", lambda: "5.9.0")
    import subprocess as _sp_mod
    monkeypatch.setattr(_sp_mod, "run", lambda *a, **k: types.SimpleNamespace(stdout=""))  # 不取 git 凭据
    calls = []

    def fake_fetch(url, **kw):
        calls.append(url)
        if url.endswith("/releases/latest"):
            return {"tag_name": "v5.9.1"}
        return blob
    monkeypatch.setattr(appmod, "_gh_fetch", fake_fetch)
    return calls


def test_self_update_rejects_zip_slip_before_touching_disk(client, monkeypatch, tmp_path):
    (tmp_path / "bot").mkdir()
    (tmp_path / "bot" / "writer.py").write_text("# old", encoding="utf-8")
    blob = _zip({"rel-1/bot/llm.py": "# new",
                 "rel-1/bot/../../escape.py": "# pwned"})
    _wire_update(monkeypatch, tmp_path, blob)
    r = client.post("/api/self-update", json={"force": True})
    assert r.status_code == 502
    assert "越界" in r.json()["error"]
    # 动盘之前就拒绝：旧文件没被改、没有落盘越界文件、也没做备份
    assert (tmp_path / "bot" / "writer.py").read_text(encoding="utf-8") == "# old"
    assert not (tmp_path / "escape.py").exists()
    assert not (tmp_path / "bot" / "llm.py").exists()
    assert not (tmp_path / "data" / "update_backup").exists()


def test_self_update_rejects_dotdot_via_subdir(client, monkeypatch, tmp_path):
    (tmp_path / "bot").mkdir()
    # zipfile 会原样保留条目名里的 ..；深层目录包装的穿越同样要被 realpath 校验拦下
    _wire_update(monkeypatch, tmp_path,
                 _zip({"rel-1/bot/llm.py": "# new", "rel-1/bot/sub/../../../escape2.py": "x"}))
    r = client.post("/api/self-update", json={"force": True})
    assert r.status_code == 502 and "越界" in r.json()["error"]
    assert not (tmp_path.parent / "escape2.py").exists()


def test_self_update_installs_clean_package(client, monkeypatch, tmp_path):
    (tmp_path / "bot").mkdir()
    (tmp_path / "bot" / "writer.py").write_text("# old", encoding="utf-8")
    _wire_update(monkeypatch, tmp_path,
                 _zip({"rel-1/bot/writer.py": "# new", "rel-1/bot/sub/a.py": "# a", "rel-1/README.md": "x"}))
    r = client.post("/api/self-update", json={"force": True})
    body = r.json()
    assert r.status_code == 200 and body["updated"] is True and body["need_restart"] is True, body
    assert (tmp_path / "bot" / "writer.py").read_text(encoding="utf-8") == "# new"
    assert (tmp_path / "bot" / "sub" / "a.py").read_text(encoding="utf-8") == "# a"
    # 白名单外的条目不落盘；旧版本已备份可回滚
    assert not (tmp_path / "README.md").exists()
    baks = list((tmp_path / "data" / "update_backup").iterdir())
    assert len(baks) == 1 and (baks[0] / "bot" / "writer.py").read_text(encoding="utf-8") == "# old"


def test_self_update_rejects_oversized_package(client, monkeypatch, tmp_path):
    (tmp_path / "bot").mkdir()
    from bot import updater
    monkeypatch.setattr(updater, "MAX_EXTRACT_BYTES", 1024)
    _wire_update(monkeypatch, tmp_path, _zip({"bot/big.py": b"\0" * 1024,
                                              "bot/big2.py": b"\0" * 1}))
    r = client.post("/api/self-update", json={"force": True})
    assert r.status_code == 502 and "体量异常" in r.json()["error"]
    assert not (tmp_path / "bot" / "big.py").exists()
    assert not (tmp_path / "data" / "update_backup").exists()


# ---------- 改名映射表 ----------

@pytest.fixture()
def rename_file(tmp_path, monkeypatch):
    f = tmp_path / "rename_map.json"
    monkeypatch.setattr(writer, "RENAME_MAP_FILE", str(f))
    writer._RENAME_MAP_CACHE.update(mtime=None, map={}, bad="")
    return f


def test_rename_map_corrupt_read_keeps_last_good_map(rename_file):
    rename_file.write_text(json.dumps({"old-a": "new-a"}), encoding="utf-8")
    assert writer.resolve_key("old-a") == "new-a"
    rename_file.write_text("{ this is not json", encoding="utf-8")
    time.sleep(0.01)
    os.utime(rename_file, None)
    # 读失败：仍按上一份好表解析，而不是把全部别名当成不存在
    assert writer.resolve_key("old-a") == "new-a"
    assert writer._RENAME_MAP_CACHE["bad"]


def test_record_rename_never_overwrites_corrupt_file_with_empty_map(rename_file):
    rename_file.write_text('{"old-a": "new-a", "old-b": "new-b"}', encoding="utf-8")
    writer._load_rename_map()
    rename_file.write_text("[[[ broken", encoding="utf-8")
    os.utime(rename_file, None)
    writer._load_rename_map()
    assert writer._RENAME_MAP_CACHE["bad"]

    writer.record_rename("old-c", "new-c")
    kept = [p for p in rename_file.parent.iterdir() if p.name.startswith("rename_map.json.corrupt-")]
    assert len(kept) == 1 and "[[[ broken" in kept[0].read_text(encoding="utf-8")
    # 坏标记已清；新表可正常读回，别名解析恢复
    assert writer._load_rename_map() == {"old-c": "new-c"}
    assert writer.resolve_key("old-c") == "new-c" and writer.resolve_key("old-a") == "old-a"
    assert not writer._RENAME_MAP_CACHE["bad"]


def test_rename_map_missing_is_clean_empty(rename_file):
    assert writer._load_rename_map() == {} and not writer._RENAME_MAP_CACHE["bad"]
    writer.record_rename("a", "b")
    assert writer._load_rename_map() == {"a": "b"}
    assert not writer._RENAME_MAP_CACHE["bad"]


def test_rename_map_non_dict_is_corrupt(rename_file):
    rename_file.write_text("[1, 2]", encoding="utf-8")
    assert writer._load_rename_map() == {} and writer._RENAME_MAP_CACHE["bad"]


# ---------- 在途任务查询 ----------

@pytest.fixture()
def registries(monkeypatch):
    monkeypatch.setattr(writer, "_RUNNING_BOOKS", set())
    monkeypatch.setattr(writer, "_RUNNING_THREADS", {})
    monkeypatch.setattr(writer, "_RW_PROGRESS", {})
    monkeypatch.setattr(writer, "_PARA_RW_PROGRESS", {})
    monkeypatch.setattr(writer, "_PIPELINE_COUNT", {})
    monkeypatch.setattr(writer, "_RENAME_MAP_CACHE", dict(writer._RENAME_MAP_CACHE))


def test_inflight_ignores_dead_thread_registration(registries, monkeypatch):
    monkeypatch.setattr(writer, "_RUNNING_BOOKS", {"stale", "live", "unknown"})
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    gate = threading.Event()
    alive = threading.Thread(target=gate.wait)
    alive.start()
    try:
        monkeypatch.setattr(writer, "_RUNNING_THREADS", {"stale": dead, "live": alive})
        assert writer.inflight_books() == ["live", "unknown"]
    finally:
        gate.set()
        alive.join(timeout=5)


def test_inflight_counts_rewrite_and_pipeline(registries, monkeypatch):
    monkeypatch.setattr(writer, "_RUNNING_BOOKS", set())
    monkeypatch.setattr(writer, "_RW_PROGRESS", {"r1": {"running": True}, "r2": {"running": False}})
    monkeypatch.setattr(writer, "_PARA_RW_PROGRESS", {"p1": {"running": True}})
    monkeypatch.setattr(writer, "_PIPELINE_COUNT", {"n1": 1, "n2": 0})
    assert writer.inflight_books() == ["n1", "p1", "r1"]


# ---------- 更新事务：当前项替换失败也必须恢复 ----------

def test_install_staged_rolls_back_item_whose_replace_failed(tmp_path, monkeypatch):
    from bot import updater
    root, staging, backup = (tmp_path / name for name in ("root", "staging", "backup"))
    (root / "bot").mkdir(parents=True)
    (staging / "bot").mkdir(parents=True)
    (root / "bot" / "writer.py").write_text("old", encoding="utf-8")
    (staging / "bot" / "writer.py").write_text("new", encoding="utf-8")
    real_replace = os.replace

    def fail_install(src, dst):
        if os.fspath(src).startswith(str(staging)):
            raise OSError("simulated replace failure")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_install)
    with pytest.raises(OSError, match="simulated"):
        updater.install_staged(str(staging), str(root), ["bot"], str(backup))
    assert (root / "bot" / "writer.py").read_text(encoding="utf-8") == "old"
    assert not (root / "bot" / "writer.py").read_text(encoding="utf-8") == "new"


def test_extract_rejects_symlink_before_writing(tmp_path):
    from bot import updater
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("rel/bot/ok.py", "ok")
        info = zipfile.ZipInfo("rel/bot/link.py")
        info.create_system = 3
        info.external_attr = 0o120777 << 16
        z.writestr(info, "../../outside")
    with pytest.raises(RuntimeError, match="符号链接"):
        updater.extract_zip_bytes(buf.getvalue(), str(tmp_path), ["bot"])
    assert not (tmp_path / "bot" / "ok.py").exists()


def test_download_stops_at_limit(tmp_path, monkeypatch):
    from bot import updater

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(updater, "MAX_DOWNLOAD_BYTES", 4)
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: Response(b"123456"))
    with pytest.raises(RuntimeError, match="512MB"):
        updater._download("https://example.invalid/update.zip", str(tmp_path / "update.zip"))
    assert (tmp_path / "update.zip").read_bytes() == b""


def test_update_guard_blocks_writes_and_allows_self_update(client, monkeypatch):
    monkeypatch.setattr(appmod, "_UPDATING", True)
    assert client.post("/api/pause", json={"key": "a"}).status_code == 409
    assert client.get("/api/status?key=a").status_code != 409
    lock = threading.Lock()
    lock.acquire()
    monkeypatch.setattr(appmod, "_UPDATE_LOCK", lock)
    try:
        assert client.post("/api/self-update").json()["code"] == "updating"
    finally:
        lock.release()


# ---------- 改名链、幻影历史与锁生命周期 ----------

def test_record_rename_compresses_complete_alias_chain(rename_file):
    writer.record_rename("a", "b")
    writer.record_rename("b", "c")
    writer.record_rename("c", "d")
    assert writer.resolve_key("a") == "d"
    assert writer.resolve_key("b") == "d"
    assert writer.resolve_key("c") == "d"
    assert writer._load_rename_map() == {"a": "d", "b": "d", "c": "d"}


def test_rename_map_io_error_is_not_treated_as_corruption(rename_file, monkeypatch):
    rename_file.write_text('{"a": "b"}', encoding="utf-8")
    writer._RENAME_MAP_CACHE.update(mtime=None, map={}, bad="")
    real_open = open

    def denied(path, *args, **kwargs):
        if os.fspath(path) == str(rename_file):
            raise PermissionError("denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", denied)
    with pytest.raises(PermissionError, match="denied"):
        writer._load_rename_map()


def test_ghost_merge_failure_keeps_source_directory(tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    old, new = projects / "old", projects / "new"
    old.mkdir(parents=True)
    new.mkdir()
    (old / "chat_log.jsonl").write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(writer, "PROJECTS_DIR", str(projects))
    monkeypatch.setattr(writer, "_load_rename_map", lambda: {"old": "new"})
    assert writer.sweep_rename_zombies() == []
    assert old.is_dir()
    assert (old / "chat_log.jsonl").read_text(encoding="utf-8") == "{broken"


def test_ghost_merge_is_deduplicated_and_atomic(tmp_path, monkeypatch):
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    row = {"role": "user", "content": "keep me"}
    (old / "chat_log.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    real_write = safeio.atomic_write_text

    def fail_write(path, text):
        raise OSError("disk full")

    monkeypatch.setattr(writer, "atomic_write_text", fail_write)
    with pytest.raises(OSError, match="disk full"):
        writer._merge_ghost_history(str(old), str(new))
    assert not (new / "chat_log.jsonl").exists()
    monkeypatch.setattr(writer, "atomic_write_text", real_write)
    writer._merge_ghost_history(str(old), str(new))
    writer._merge_ghost_history(str(old), str(new))
    assert (new / "chat_log.jsonl").read_text(encoding="utf-8").count("\n") == 1


def test_release_inflight_does_not_clear_new_owner(registries):
    old, new = threading.Thread(), threading.Thread()
    writer.register_inflight("book", old)
    writer.register_inflight("book", new)
    writer.release_inflight("book", old)
    assert writer._RUNNING_THREADS["book"] is new
    assert "book" in writer.inflight_books()
    writer.release_inflight("book", new)
    assert "book" not in writer.inflight_books()


def test_book_lock_matches_project_lock(registries, tmp_path, monkeypatch):
    seen = []
    real_lock = safeio.path_lock

    def capture(path):
        lock = real_lock(path)
        seen.append(lock)
        return lock

    monkeypatch.setattr(writer, "_project_dir", lambda key: str(tmp_path))
    monkeypatch.setattr(writer, "path_lock", capture)
    with writer._acq_book("book"):
        with writer._acq_book("book"):
            assert seen[0] is seen[1] is real_lock(str(tmp_path))


def test_path_lock_cache_releases_unused_directories(tmp_path):
    st = tmp_path.stat()
    key = (st.st_dev, st.st_ino)
    lock = safeio.path_lock(str(tmp_path))
    assert safeio.path_lock(str(tmp_path)) is lock
    del lock
    gc.collect()
    assert key not in safeio._PATH_LOCKS


# ---------- 剧本恢复与 LLM 追踪 ----------

def test_script_resume_transfers_running_slot_before_return(tmp_path, monkeypatch, registries):
    projects = tmp_path / "projects"
    pdir = projects / "script-1"
    pdir.mkdir(parents=True)
    (pdir / script_writer.F_PLAN).write_text(json.dumps({
        "config": {"form": "film"}, "scriptName": "测试剧本", "scenes": [{"id": 1}],
    }), encoding="utf-8")
    monkeypatch.setattr(script_writer, "PROJECTS_DIR", str(projects))
    entered, release = threading.Event(), threading.Event()
    created = []
    real_thread = threading.Thread

    class CapturedThread(real_thread):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    def blocked_write(*args, **kwargs):
        entered.set()
        release.wait(5)

    monkeypatch.setattr(threading, "Thread", CapturedThread)
    monkeypatch.setattr(script_writer, "write_scenes", blocked_write)
    writer._RUNNING_BOOKS.clear()
    writer._PIPELINE_COUNT.clear()
    writer.mark_pipeline("script-1", True)
    try:
        assert script_writer.resume_project("script-1") is not None
        assert entered.wait(2)
        assert "script-1" in writer.inflight_books()
    finally:
        release.set()
        for thread in created:
            thread.join(timeout=5)
        writer._PIPELINE_COUNT.clear()


def test_recent_calls_reads_only_tail_and_returns_newest_first(tmp_path, monkeypatch):
    trace = tmp_path / "llm_calls.jsonl"
    rows = [{"n": i, "payload": "x" * 1000} for i in range(2000)]
    trace.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    monkeypatch.setattr(llm, "_TRACE_FILE", str(trace))
    assert [r["n"] for r in llm.recent_calls(3)] == [1999, 1998, 1997]
    assert llm._tail_lines(str(trace), 3) == [json.dumps(row) for row in rows[-3:]]


def test_tail_lines_keeps_complete_oversized_line(tmp_path):
    trace = tmp_path / "oversized.jsonl"
    rows = [{"n": 1, "payload": "x" * 100000}, {"n": 2, "payload": "尾行"}]
    trace.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")
    assert [json.loads(x) for x in safeio.tail_lines(str(trace), 1)] == [rows[-1]]
    assert [json.loads(x) for x in safeio.tail_lines(str(trace), 2)] == rows


def test_install_staged_reports_failed_rollback(tmp_path, monkeypatch):
    from bot import updater
    root, staging, backup = (tmp_path / name for name in ("root", "staging", "backup"))
    (root / "a").mkdir(parents=True)
    (staging / "a").mkdir(parents=True)
    (root / "a" / "old.py").write_text("old", encoding="utf-8")
    (staging / "a" / "old.py").write_text("new", encoding="utf-8")
    (root / "bot").mkdir()
    (staging / "bot").mkdir()
    (root / "bot" / "writer.py").write_text("old", encoding="utf-8")
    (staging / "bot" / "writer.py").write_text("new", encoding="utf-8")
    real_replace = os.replace
    real_rmtree = shutil.rmtree
    removals = 0

    def fail_install(src, dst):
        if os.path.basename(os.fspath(src)) == "bot":
            raise OSError("install failed")
        return real_replace(src, dst)

    def fail_rollback_remove(path, *args, **kwargs):
        nonlocal removals
        if os.fspath(path) == str(root / "a"):
            removals += 1
            if removals == 2:
                raise PermissionError("rollback denied")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(os, "replace", fail_install)
    monkeypatch.setattr(shutil, "rmtree", fail_rollback_remove)
    with pytest.raises(updater.UpdateRollbackError) as caught:
        updater.install_staged(str(staging), str(root), ["a", "bot"], str(backup))
    assert caught.value.failures and "rollback denied" in str(caught.value)
    assert (backup / "a" / "old.py").read_text(encoding="utf-8") == "old"
