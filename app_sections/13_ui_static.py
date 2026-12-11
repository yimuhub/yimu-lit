# -*- coding: utf-8 -*-
# app_sections/13_ui_static.py —— 由 app.py（v5.9.4 拆分，修复审查报告 D-13）切出。
# 本文件不是独立模块：由 app.py 的装配器按序 exec 到 app 模块的全局命名空间，
# 因此分片之间互相引用符号无需 import，tests 的 monkeypatch.setattr(app, ...) 仍然生效。
# 职责：v2.0 界面与接口：静态资源、/v2 挂载、POST /api/export 兼容、v2api 注册。

# ---------------------------------------------------------------- v2.0 界面与接口
# 默认 `/` 进入 v2；旧版保留在 `/classic`。静态资源由挂载提供。
# 新内核模块全部在 bot/v2api.py 内延迟导入，缺失时返回 501，旧功能不受影响。
def _serve_ui(filename: str):
    resp = FileResponse(os.path.join(ROOT, "static", filename))
    resp.set_cookie(security.COOKIE_NAME, security.TOKEN, max_age=7 * 86400,
                    httponly=True, samesite="strict", path="/")
    return resp


@app.get("/classic")
def classic(request: Request):
    return _serve_ui("index.html")


@app.get("/v2")
def v2_root():
    return RedirectResponse("/v2/", status_code=307)


@app.get("/v2/")
def v2_index():
    path = os.path.join(ROOT, "static", "v2", "index.html")
    if not os.path.exists(path):
        return JSONResponse({"error": "v2 界面尚未构建，请先使用 /classic"},
                            status_code=404)
    # v4.12.16：注入当前 VERSION 到 ?v= 参数（此前硬编码 290，版本错位）
    html = open(path, encoding="utf-8").read()
    ver = version.current()
    html = re.sub(r'\?v=\d+', f'?v={ver}', html)
    return Response(html, media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "no-store"})


_V2_DIR = os.path.join(ROOT, "static", "v2")

# v2.9.0：热更新缓存击穿。浏览器对 ES module 的启发式缓存会在升级后长期复用旧模块
# （界面与后端版本错位，E2E 实测踩坑）。做法：JS 由本路由代为伺服，把所有相对
# import 重写为带当前 VERSION 查询参数——版本一升级，整张模块图的 URL 全部变化，
# 天然全量击穿；同时响应带 no-cache，模块图内永远走协商校验。
_V2_JS_IMPORT_RE = re.compile(
    r"(from\s+['\"]|\bimport\(\s*['\"])(\.{1,2}/[^'\"]+?\.js)(['\"])")

@app.get("/v2/js/{file_path:path}")
def v2_js_versioned(file_path: str):
    if not file_path or ".." in file_path or file_path.startswith("/"):
        return JSONResponse({"error": "not found"}, status_code=404)
    fp = os.path.join(_V2_DIR, "js", file_path)
    if not os.path.isfile(fp):
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        txt = open(fp, encoding="utf-8").read()
    except OSError:
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        ver = open(os.path.join(ROOT, "VERSION"), encoding="utf-8").read().strip() or "dev"
    except OSError:
        ver = "dev"
    txt = _V2_JS_IMPORT_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}?v={ver}{m.group(3)}", txt)
    return Response(txt, media_type="text/javascript; charset=utf-8",
                    headers={"Cache-Control": "no-cache"})

if os.path.isdir(_V2_DIR):
    app.mount("/v2", StaticFiles(directory=_V2_DIR), name="v2-static")


@app.post("/api/export")
def api_export_post(payload: dict):
    """兼容 v2 前端的 POST 调用；实际导出仍复用 GET /api/export。"""
    return api_export(str(payload.get("key") or ""),
                      str(payload.get("format") or payload.get("fmt") or "docx"),
                      int(payload.get("frm") or 0), int(payload.get("to") or 0),
                      int(payload.get("force") or 0), int(payload.get("strict_high") or 0),
                      str(payload.get("mode") or ""))


from bot.v2api import register_v2_routes  # noqa: E402  (需在 _get_project/chat 定义后注册)

register_v2_routes(app, _get_project, chat,
                   session_project=lambda sid: (SESSIONS.get(sid) or {}).get("project"),
                   remember_session_model=_remember_session_model)
