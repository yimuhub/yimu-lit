"""v5.9.3 修复收口回归：
1. 自定义技能必须写数据根，不能污染资源根（D-02）；
2. mock 文体清单与真实文体注册表保持 9 种同步（D-04）；
3. mock 演示模式补资料画布接口（D-05）；
4. 空建书 / 空批量操作必须有明确 400（D-11/D-12）；
5. 欢迎语文案与 9 文体一致（D-08）。
"""
import re
from pathlib import Path

from fastapi.testclient import TestClient

import app as appmod
from bot import medium as medium_mod
from bot import skillkit

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "static" / "v2" / "mock" / "fixtures.js"
MOCK_JS = REPO / "static" / "v2" / "mock" / "mock.js"


def client():
    return TestClient(appmod.app)


def test_custom_skill_add_writes_data_root(tmp_path, monkeypatch):
    """YIMU_DATA_DIR 语义下的技能写入必须落 tmp 数据根，不能写仓库 skillkit/custom。"""
    data_root = tmp_path / "data"
    data_root.mkdir(parents=True)
    monkeypatch.setattr(skillkit, "data_path", lambda *parts: str(data_root.joinpath(*parts)))
    monkeypatch.setattr(appmod.syslog_mod, "log_event", lambda *a, **k: None)

    shipped_custom = REPO / "skillkit" / "custom"
    before = set(p.name for p in shipped_custom.glob("*.md")) if shipped_custom.is_dir() else set()
    original_index = skillkit._INDEX

    try:
        skillkit.reload()
        r = client().post("/api/skillkit/add", json={
            "name": "../evil",
            "title": "数据根写入回归",
            "medium": ["novel"],
            "stages": ["P0"],
            "content": "这是足够长的自定义技能正文，用于验证桌面数据根隔离与非法名称安全化。",
        })
        assert r.status_code == 200
        assert r.json()["ok"] is True
        fpath = data_root / "skillkit" / "custom" / "evil.md"
        assert fpath.is_file()
        assert fpath.read_text(encoding="utf-8").startswith("---")
        now = set(p.name for p in shipped_custom.glob("*.md")) if shipped_custom.is_dir() else set()
        assert now == before, "资源根 skillkit/custom 不应被写入"
    finally:
        skillkit._INDEX = original_index
        skillkit._TEXT_CACHE.clear()


def test_mock_mediums_match_real_registry():
    text = FIXTURES.read_text(encoding="utf-8")
    start = text.index("export const mockMediums")
    end = text.index("export const mockUsage", start)
    keys = re.findall(r"^\s{4}key: '([^']+)',$", text[start:end], flags=re.M)
    assert keys == list(medium_mod.MEDIUMS), "演示模式文体清单必须与真实注册表同步"


def test_mock_canvas_graph_endpoint_is_available():
    text = MOCK_JS.read_text(encoding="utf-8")
    assert r"^\/api\/canvas\/graph$" in text
    assert "mockCanvasGraph" in text


def test_empty_create_is_rejected():
    r = client().post("/api/create", json={"idea": "", "title": ""})
    assert r.status_code == 400
    assert "一句话起点" in r.json()["error"]


def test_library_batch_requires_action_and_keys():
    c = client()
    r = c.post("/api/library/batch", json={})
    assert r.status_code == 400
    r2 = c.post("/api/library/batch", json={"action": "archive", "keys": []})
    assert r2.status_code == 400


def test_greeting_mentions_all_nine_mediums():
    r = client().post("/api/chat", json={"session_id": "sid-v593-greet", "message": "你好", "key": ""})
    assert r.status_code == 200
    reply = r.json().get("reply") or ""
    assert "9 种文体" in reply
    for label in ("小说", "剧本", "诗词", "散文", "论文", "儿童文学", "新闻稿", "文案", "其他"):
        assert label in reply
