# -*- coding: utf-8 -*-
# app_sections/03_core_routes.py —— 由 app.py（v5.9.4 拆分，修复审查报告 D-13）切出。
# 本文件不是独立模块：由 app.py 的装配器按序 exec 到 app 模块的全局命名空间，
# 因此分片之间互相引用符号无需 import，tests 的 monkeypatch.setattr(app, ...) 仍然生效。
# 职责：首页路由、/api/chat 聊天入口与模型供应商管理（多供应商绑定/按任务选模型）。

# ---------- 路由 ----------

@app.get("/")
def index(request: Request):
    """默认进入 v2 创作台；旧版保留在 /classic。"""
    if os.path.exists(os.path.join(ROOT, "static", "v2", "index.html")):
        return _serve_ui(os.path.join("v2", "index.html"))
    resp = FileResponse(os.path.join(ROOT, "static", "index.html"))
    resp.set_cookie(security.COOKIE_NAME, security.TOKEN, max_age=7 * 86400,
                    httponly=True, samesite="strict", path="/")
    return resp

def _remember_session_model(sid, provider_id="", model=""):
    provider_id = str(provider_id or "").strip()
    model = str(model or "").strip()
    if not provider_id and not model:
        return
    old = (SESSIONS.get(sid) or {}).get("prov") or {}
    old_provider = str(old.get("_provider_id") or "").strip()
    old_model = str(old.get("_model") or "").strip()
    next_provider = provider_id or old_provider
    next_model = model or ("" if provider_id and provider_id != old_provider else old_model)
    _, checked_model = _provider_and_model_checked(next_provider, next_model)
    s = SESSIONS.setdefault(sid, {"id": sid, "state": "idle", "cfg": None,
                                  "project": None, "titles": None, "busy": False})
    prov = s.setdefault("prov", {})
    prov["_provider_id"] = next_provider
    prov["_model"] = checked_model
    prov["_model_bound"] = True
    _sess_touch(s)
    _sess_prune()


@app.post("/api/chat")
def api_chat(payload: dict):
    sid = payload.get("session_id") or str(uuid.uuid4())
    message = payload.get("message", "")
    if not message:
        return JSONResponse({"session_id": sid, "reply": "说个主题，我帮你写小说。"})
    # 记录本次选择的供应商/模型到 session（供新作品 / 调整 LLM 调用使用）
    try:
        _remember_session_model(sid, payload.get("provider_id"), payload.get("model"))
    except providers.ProviderError as e:
        return JSONResponse({"session_id": sid, "error": str(e)}, status_code=400)
    try:
        # 重试指令
        if message.strip() in ("重试", "retry") and SESSIONS.get(sid, {}).get("state") == "options":
            s = SESSIONS[sid]
            s["state"] = "options"
            r = _do_planning(s)
            return {"session_id": sid, "reply": r, "project": s.get("project")}
        reply = chat(sid, message, str(payload.get("key") or "") or None)
    except providers.ProviderError as e:
        return JSONResponse({"session_id": sid, "error": str(e)}, status_code=400)
    return {"session_id": sid, "reply": reply, "project": SESSIONS[sid].get("project")}

# ---------- 模型供应商管理（多供应商绑定 / 按任务选模型） ----------

def _prov_err(e):
    return JSONResponse({"error": str(e)}, status_code=400)

@app.get("/api/providers")
def api_providers_list():
    try:
        d = providers.list_providers()
        d["key_ok"] = any(p.get("has_key") for p in d.get("providers", []))
        return d
    except providers.ProviderError as e:
        return _prov_err(e)

@app.get("/api/providers/{pid}/models")
def api_provider_models(pid: str):
    try:
        return {"id": pid, "models": providers.get_models(pid)}
    except providers.ProviderError as e:
        return _prov_err(e)

@app.post("/api/providers/{pid}/models")
def api_provider_fetch_models(pid: str):
    """拉 /models 刷新该供应商模型清单；拉不到（None）则保留现有清单。"""
    try:
        got = providers.fetch_models(pid)
        if got:
            providers.update_provider(pid, {"models": got})
            syslog_mod.log_event("provider", "刷新模型清单", {"id": pid, "count": len(got)},
                                 f"从接口刷新供应商「{pid}」模型清单（{len(got)} 个）")
            return {"ok": True, "models": got, "from_api": True}
        return {"ok": False, "models": providers.get_models(pid), "from_api": False,
                "msg": "该供应商未开放 /models，请手动填写模型清单"}
    except providers.ProviderError as e:
        return _prov_err(e)

@app.get("/api/model_options")
def api_model_options():
    """给创作选择器的 供应商->模型 树（只列 active 供应商）。"""
    data = providers.load_data()
    return {"default_provider": data.get("default_provider"),
            "default_image_provider": data.get("default_image_provider") or "",
            "options": providers.active_model_options()}

@app.post("/api/providers")
def api_provider_add(payload: dict):
    try:
        p = providers.add_provider(payload)
        syslog_mod.log_event("provider", "添加供应商",
                             {"id": p.get("id"), "base_url": p.get("base_url"), "models": (p.get("models") or [])[:8]},
                             f"添加供应商「{p.get('name') or p.get('id')}」（{len(p.get('models') or [])} 个模型）")
        return {"ok": True, "provider": p}
    except providers.ProviderError as e:
        return _prov_err(e)

@app.put("/api/providers/{pid}")
def api_provider_update(pid: str, payload: dict):
    try:
        p = providers.update_provider(pid, payload)
        fields = [k for k in payload if k != "api_key"]
        syslog_mod.log_event("provider", "修改供应商",
                             {"id": pid, "fields": fields},
                             f"修改供应商「{p.get('name') or pid}」：{'、'.join(fields) or '无字段变更'}"
                             + ("（密钥已更新）" if payload.get("api_key") else ""))
        return {"ok": True, "provider": p}
    except providers.ProviderError as e:
        return _prov_err(e)

@app.delete("/api/providers/{pid}")
def api_provider_delete(pid: str):
    try:
        r = providers.remove_provider(pid)
        syslog_mod.log_event("provider", "删除供应商", {"id": pid}, f"删除供应商「{pid}」")
        return {"ok": True, **r}
    except providers.ProviderError as e:
        return _prov_err(e)

@app.post("/api/providers/{pid}/default")
def api_provider_set_default(pid: str):
    try:
        r = providers.set_default(pid)
        data = providers.load_data()
        kind = next((p.get("kind") for p in data["providers"] if p.get("id") == pid), "text")
        syslog_mod.log_event("provider", "设为默认", {"id": pid}, f"把「{pid}」设为默认供应商")
        return {"ok": True, "provider_id": r, "kind": kind,
                "default_provider": r if kind == "text" else (data.get("default_provider") or ""),
                "default_image_provider": r if kind == "image" else (data.get("default_image_provider") or "")}
    except providers.ProviderError as e:
        return _prov_err(e)

@app.post("/api/providers/{pid}/active")
def api_provider_set_active(pid: str, payload: dict):
    try:
        p = providers.set_active(pid, payload.get("active", True))
        on = payload.get("active", True)
        syslog_mod.log_event("provider", "启用/停用", {"id": pid, "active": bool(on)},
                             f"{'启用' if on else '停用'}供应商「{p.get('name') or pid}」")
        return {"ok": True, "provider": p}
    except providers.ProviderError as e:
        return _prov_err(e)

@app.post("/api/providers/{pid}/test")
def api_provider_test(pid: str, payload: dict = None):
    try:
        r = providers.test_provider(pid, probe_chat=(payload or {}).get("probe_chat", True))
        syslog_mod.log_event("provider", "测试连接",
                             {"id": pid, "ok": bool(r.get("ok", True)), "detail": str(r.get("detail") or "")[:120]},
                             f"测试供应商「{pid}」连接{'成功' if r.get('ok', True) else '失败'}：{str(r.get('detail') or '')[:80]}")
        return r
    except providers.ProviderError as e:
        return _prov_err(e)

@app.get("/api/projects")
def api_projects():
    return writer.discover_projects()

def _load_base_cfg():
    p = os.path.join(ROOT, "config.json")
    try:
        return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}
    except Exception:
        return {}

def _deep_merge(base, over):
    import copy
    if not isinstance(base, dict) or not isinstance(over, dict):
        return over if over is not None else base
    out = copy.deepcopy(base)
    for k, v in over.items():
        out[k] = _deep_merge(out.get(k, {}), v) if isinstance(out.get(k), dict) and isinstance(v, dict) else v
    return out

def _attach_style_ref(proj, style_id):
    """v0.3.4：把蒸馏风格卡写进该书 style_ref.json，供 _build_ctx 注入 craft。"""
    if not style_id:
        return
    card = distill.get_style(style_id)
    if not card:
        return
    try:
        atomic_write_json(os.path.join(proj.path, "style_ref.json"),
                          {"name": style_id, "style_prompt": card.get("style_prompt", ""),
                           "summary": card.get("summary", "")})
    except Exception:
        pass


def _reference_block(ref_ids, query=""):
    """创作前上传的参考资料 → 带引用标记的注入块（模块缺失/未选时为空串）。"""
    if not ref_ids:
        return ""
    try:
        from bot import references as _refs
        return _refs.context_block(query or "", ref_ids, max_chars=4000)
    except Exception:
        return ""


def _link_references(key, ref_ids):
    """把本次创建使用的参考关联到作品目录；失败不影响创作。"""
    if not key or not ref_ids:
        return
    try:
        from bot import references as _refs
        for rid in ref_ids:
            _refs.link_to_project(key, rid, "facts")
    except Exception:
        pass
