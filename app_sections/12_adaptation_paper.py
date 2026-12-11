# -*- coding: utf-8 -*-
# app_sections/12_adaptation_paper.py —— 由 app.py（v5.9.4 拆分，修复审查报告 D-13）切出。
# 本文件不是独立模块：由 app.py 的装配器按序 exec 到 app 模块的全局命名空间，
# 因此分片之间互相引用符号无需 import，tests 的 monkeypatch.setattr(app, ...) 仍然生效。
# 职责：v4.33 小说→短剧改编、v4.6.0 论文流水线、诗词流水线、散文流水线与反 AI 腔检测。

# ---------------------------------------------------------------- 小说 → 短剧改编
_ADAPT_LOCK = threading.Lock()
_ADAPT_RUNNING: set = set()


def _adapt_claim(key) -> bool:
    """进程内防重入：同一部短剧只能有一条改编/续跑线程在写盘。"""
    with _ADAPT_LOCK:
        if key in _ADAPT_RUNNING:
            return False
        _ADAPT_RUNNING.add(key)
        return True


def _adapt_release(key) -> None:
    with _ADAPT_LOCK:
        _ADAPT_RUNNING.discard(key)


def _adapt_busy(key) -> bool:
    with _ADAPT_LOCK:
        return key in _ADAPT_RUNNING


def _adapt_scene_body_path(pdir, sc) -> str:
    no = int(sc.get("no") or 0)
    fn = str(sc.get("fileName") or f"第{no:03d}场.md")
    return os.path.join(pdir, script_writer.F_BODY, fn)


def _adapt_write_scene_list(pdir, name, scenes) -> None:
    """v4.33.0：清单以「集」为单位，并标出每集覆盖的原著章节与实测字数。

    旧版把 1 章当 1「场」，12 行清单却对应每集内部好几个场景，用户看到的
    「只有 12 场」就是这么来的。
    """
    md = [f"# {name} 分集清单\n",
          "> 每行一集；首列沿用「第N场」编号，以兼容剧本工作台的场次解析。\n",
          "| 场次 | 集 | 覆盖原著章节 | 集名 | 字数 | 状态 |",
          "| :--- | :--- | :--- | :--- | :--- | :--- |"]
    for sc in scenes:
        nums = sc.get("chapters") or []
        span = (f"第 {nums[0]}-{nums[-1]} 章" if len(nums) > 1
                else (f"第 {nums[0]} 章" if nums else "—"))
        state = {"completed": "已完成", "failed": "待重跑"}.get(sc.get("status"), "待改编")
        md.append(f"| 第{sc['no']}场 | 第{sc['no']}集 | {span} | "
                  f"{sc.get('title') or sc.get('place') or ''} | "
                  f"{sc.get('wordCount') or 0} | {state} |")
    script_writer._write(os.path.join(pdir, script_writer.F_SCENES), "\n".join(md) + "\n")


def _adapt_archive_body(pdir, sc) -> None:
    """把不合格的旧集正文归档而不是删除（旧版把 42 字残片当成品）。"""
    import shutil
    fp = _adapt_scene_body_path(pdir, sc)
    if not os.path.exists(fp):
        return
    dst_dir = os.path.join(pdir, script_writer.F_BODY, "旧版备份")
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, os.path.basename(fp))
    if os.path.exists(dst):
        dst = dst + "." + str(int(os.path.getmtime(fp))) + ".bak"
    try:
        shutil.move(fp, dst)
    except Exception:
        pass


def _adapt_archive_all_bodies(pdir) -> int:
    """旧版剧本升级：把全部旧集正文归档，避免把「1 章 1 集」的旧稿误当新蓝图成果。"""
    import shutil
    src_dir = os.path.join(pdir, script_writer.F_BODY)
    if not os.path.isdir(src_dir):
        return 0
    dst_dir = os.path.join(src_dir, "旧版备份")
    os.makedirs(dst_dir, exist_ok=True)
    moved = 0
    for fn in sorted(os.listdir(src_dir)):
        if not fn.endswith(".md"):
            continue
        src, dst = os.path.join(src_dir, fn), os.path.join(dst_dir, fn)
        if os.path.exists(dst):
            dst += "." + str(moved) + ".bak"
        try:
            shutil.move(src, dst)
            moved += 1
        except Exception:
            pass
    return moved


def _adapt_backup_plan(pdir) -> None:
    import shutil
    fp = os.path.join(pdir, script_writer.F_PLAN)
    if os.path.exists(fp):
        try:
            shutil.copy2(fp, fp + ".旧版备份.json")
        except Exception:
            pass


def _novel_to_drama_impl(src_key, form, chapters, new_key_base, src_plan,
                         proj=None, resume=False, outline=None, settings=None,
                         only_episodes=None):
    """小说 → 短剧**全书**改编（后台线程）。

    v4.33.0 重做：先按全书章节生成分集蓝图（1~6 章/集），提炼一次创作圣经，
    然后逐集带着「全书设定 + 本集大纲 + 上一集结尾 + 覆盖章节全文」写作；
    每集必须过质量门禁才落盘，残片自动重试、仍不合格归档重跑。
    """
    from datetime import datetime as _dt
    from bot import llm as _llm
    from bot import drama_adapter as da

    cfg = {
        "chapters_per_episode": da.DEFAULT_CHAPTERS_PER_EPISODE,
        "target_episodes": None,
        "min_chars": da.MIN_EPISODE_CHARS,
        "min_headings": da.MIN_SCENE_HEADINGS,
        "min_lines": da.MIN_DIALOGUE_LINES,
        "max_attempts": da.MAX_ATTEMPTS,
        "source_budget": da.SOURCE_BUDGET,
    }
    cfg.update({k: v for k, v in (settings or {}).items() if v is not None})
    limits = {"min_chars": cfg["min_chars"], "min_headings": cfg["min_headings"],
              "min_lines": cfg["min_lines"]}
    name = re.sub(r'[\/:*?"<>|\s]+', "",
                  f"{src_plan.get('novelName') or src_key}·{'漫剧' if form == 'comic_drama' else '短剧'}")[:40]
    pdir = safe_join(script_writer.PROJECTS_DIR, new_key_base, label="项目 key")
    os.makedirs(pdir, exist_ok=True)
    sp = script_writer.ScriptProject(pdir, name)
    if proj is None:
        proj = _get_project(src_key)
    if proj is None:
        sp.log("💥 无法读取原小说项目，改编失败")
        return {"ok": False, "error": "原小说项目不存在"}

    disk_plan = sp.plan()
    legacy = bool(disk_plan) and (disk_plan.get("adaptation") or {}).get("version") != da.ADAPTER_VERSION
    prev = disk_plan if resume else None
    if legacy:
        _adapt_backup_plan(pdir)
        moved = _adapt_archive_all_bodies(pdir)
        sp.log(f"♻️ 检测到旧版改编（只取前 12 章 / 1 章 1 集、含残片）；"
               f"已归档 {moved} 份旧稿与旧计划，按全书重新分集改编")
        prev = None
    name = (prev or {}).get("scriptName") or name
    sp = script_writer.ScriptProject(pdir, name)
    script_writer.llm.book(new_key_base, "planning")

    material = da.collect_material(proj)
    # v4.33.1：准备阶段也要可见——读素材/生成圣经可能 1-2 分钟，不能是黑箱
    livejob.update(new_key_base, phase="prepare",
                   detail=f"已读取 {len(material['summaries'])} 章摘要，正在生成分集蓝图…",
                   total=0, done=0)
    if outline is None:
        outline = da.group_chapters(chapters, cfg["chapters_per_episode"], cfg["target_episodes"])
    if not outline:
        sp.log("💥 没有可分集的章节，改编失败")
        livejob.finish(new_key_base, ok=False, detail="没有可分集的章节")
        return {"ok": False, "error": "没有可分集的章节"}
    form_label = script_writer.FORMS.get(form, {}).get("label", "AI短剧")
    novel_name = str(src_plan.get("novelName") or src_key)
    source_nos = [int(c.get("chapterNumber")) for c in chapters
                  if str(c.get("chapterNumber") or "").isdigit()]
    bound_cfg = ((disk_plan if resume else src_plan) or {}).get("config") or {}
    llm_cfg = {k: bound_cfg[k] for k in ("_provider_id", "_model", "_model_bound")
               if k in bound_cfg}
    sp.log(f"🎬 全书改编《{novel_name}》：{len(source_nos)} 章 → {len(outline)} 集"
           f"（每集约 {cfg['chapters_per_episode']} 章）")

    # 创作圣经只生成一次，之后每集都带同一份人物/世界观，避免逐集独立裸调
    bible_fp = os.path.join(pdir, script_writer.F_BIBLE)
    bible = "" if legacy else da.read_text(bible_fp)
    if not bible.strip():
        livejob.update(new_key_base, phase="bible",
                       detail="正在提炼全书创作圣经（约 1-2 分钟，只需一次）…")
        sp.log("📖 正在提炼全书创作圣经（人物/世界观/全书弧线，约 1-2 分钟）…")
        bible = da.build_bible(_llm, material, novel_name, form_label, log=sp.log, cfg=llm_cfg)
        script_writer._write(bible_fp, bible)
        sp.log("📖 创作圣经已就绪，后续每集都按同一份设定写")
    script_writer._write(os.path.join(pdir, script_writer.F_SEASON),
                         da.outline_brief(outline, material["summaries"]))

    plan_doc = prev or {
        "version": 1, "scriptName": name, "projectPath": pdir, "medium": "script",
        "form": form, "formLabel": form_label,
        "entryPath": "adapt", "targetPages": 30,
        "createdAt": _dt.now().isoformat(), "stages": {"S0": {"done": True}},
        "config": {"form": form, "title": name, **llm_cfg,
                   "idea": f"由小说《{novel_name}》全书改编"},
    }
    plan_doc["adaptedFrom"] = {"key": src_key, "chapters": source_nos,
                               "totalChapters": len(source_nos)}
    plan_doc["adaptation"] = {
        "version": da.ADAPTER_VERSION,
        "chaptersPerEpisode": cfg["chapters_per_episode"],
        "targetEpisodes": cfg["target_episodes"],
        "minChars": cfg["min_chars"],
        "totalEpisodes": len(outline),
        "blueprint": [{"no": ep["no"], "chapters": ep["chapters"]} for ep in outline],
    }
    # v4.33.9：改编保真清单——关键设定/名场面/人物结局/主线承诺，写完全集后逐项验收
    if not (prev or {}).get("adaptation", {}).get("fidelity"):
        try:
            _fid = da.build_fidelity(_llm, material, novel_name, log=sp.log, cfg=llm_cfg)
            plan_doc["adaptation"]["fidelity"] = _fid
            sp.log(f"📜 改编保真清单就绪：{len(_fid)} 项必须保留的要素")
        except Exception as _e:
            sp.log(f"⚠️ 保真清单生成失败（不影响改编）：{_e}")
    # 一开工就把全书集数占位写进计划：工作台立刻是 0/N 而不是 0/0
    by_no = {}
    for sc in (plan_doc.get("scenes") or []):
        try:
            n = int(sc.get("no"))
        except (TypeError, ValueError):
            continue
        by_no[n] = dict(sc)
    for ep in outline:
        n = ep["no"]
        sc = by_no.get(n) or {"no": n, "status": "pending", "wordCount": 0}
        sc.update({"kind": "集", "place": f"第 {n} 集", "chapters": ep["chapters"],
                   "title": ep["title"], "fileName": f"第{n:03d}场.md"})
        ok, why = da.inspect_existing_body(_adapt_scene_body_path(pdir, sc), **limits)
        if not ok and os.path.exists(_adapt_scene_body_path(pdir, sc)):
            _adapt_archive_body(pdir, sc)
            sc.update({"status": "pending", "wordCount": 0, "error": why})
        elif sc.get("status") != "completed":
            sc["status"] = "pending"
        by_no[n] = sc
    plan_doc["scenes"] = [by_no[n] for n in sorted(by_no)]
    plan_doc["totalScenes"] = len(plan_doc["scenes"])
    plan_doc["episodes"] = len(plan_doc["scenes"])
    plan_doc["status"] = "writing"
    plan_doc.setdefault("meta", {})["paused"] = False
    sp.save_plan(plan_doc)
    _adapt_write_scene_list(pdir, name, plan_doc["scenes"])

    ch_by_no = {}
    for c in chapters:
        try:
            ch_by_no[int(c.get("chapterNumber"))] = c
        except (TypeError, ValueError):
            continue
    total_eps = len(outline)
    # 续跑时从「已完成」起算：断点续跑第 8 集不能把进度条从 7/50 打回 0/50
    finished_eps = sum(
        1 for sc in by_no.values()
        if sc.get("status") == "completed"
        and os.path.exists(_adapt_scene_body_path(pdir, sc)))
    # v4.34.0：mark_pipeline 挪进 try——此前它在 try 外，6317 前抛异常时
    # finally 不执行，_PIPELINE_COUNT 永久 ≥1、livejob 行永久 active，
    # 这本书从此钉死在「创作中」，/api/continue 防重入守卫也永远短路。
    try:
        writer.mark_pipeline(new_key_base, True)   # 全程「创作中」，不是只有分镜阶段
        livejob.update(new_key_base, phase="writing", total=total_eps, done=finished_eps,
                       detail=f"全书 {total_eps} 集，已完成 {finished_eps} 集，开始/继续逐集写作…")
        run_outline = ([ep for ep in outline if ep["no"] in set(only_episodes)]
                       if only_episodes is not None else outline)
        for ep in run_outline:
            n = ep["no"]
            sc = by_no.get(n)
            if sc is None:
                continue
            if (sp.plan() or {}).get("meta", {}).get("paused"):
                sp.log("⏸ 收到暂停请求，停在本集之前；剩余集保留待续，点「继续」接着改编")
                break
            fp = _adapt_scene_body_path(pdir, sc)
            ok, _ = da.inspect_existing_body(fp, **limits)
            if sc.get("status") == "completed" and ok:
                continue   # 断点续跑：已合格的集不重复烧 LLM
            rows = [ch_by_no[x] for x in ep["chapters"] if x in ch_by_no]
            source = da.episode_source_text(proj, rows, cfg["source_budget"])
            if not source.strip():
                sp.log(f"⚠️ 第 {n} 集读不到原著章节正文，保留待续")
                sc["status"] = "failed"
                sp.save_plan(plan_doc)
                continue
            beat = da.episode_beat_text(ep, material["summaries"])
            prev_fp = _adapt_scene_body_path(pdir, by_no[n - 1]) if n - 1 in by_no else ""
            prev_tail = da.previous_episode_tail(prev_fp) if prev_fp else ""
            span = (f"{ep['chapters'][0]}-{ep['chapters'][-1]}"
                    if len(ep["chapters"]) > 1 else str(ep["chapters"][0]))
            sp.log(f"🎬 第 {n}/{total_eps} 集（原著第 {span} 章）：剧本化…")
            livejob.update(new_key_base, phase="writing", total=total_eps, done=finished_eps,
                           detail=f"正在写第 {n}/{total_eps} 集（原著第 {span} 章，约 1-2 分钟）…")
            messages = da.build_episode_messages(
                bible=bible, ep=ep, total=len(outline), source=source, beat=beat,
                prev_tail=prev_tail, form_label=form_label, novel_name=novel_name,
                **limits)
            body, why, tries = da.generate_episode(
                _llm, messages, max_attempts=cfg["max_attempts"], cfg=llm_cfg, **limits)
            if body:
                os.makedirs(os.path.dirname(fp), exist_ok=True)
                script_writer._write(fp, body)
                sc.update({"status": "completed", "wordCount": len(body),
                           "attempts": tries, "error": ""})
                sc.pop("rewriting", None)   # v4.33.4：重写完成后清标记，恢复正常防回退
                sp.log(f"✅ 第 {n} 集完成：{len(body)} 字"
                       + (f"（第 {tries} 稿通过）" if tries > 1 else ""))
            else:
                sc.update({"status": "failed", "wordCount": 0, "error": why})
                sp.log(f"⚠️ 第 {n} 集未通过质量门禁：{why}；保留待续，点「继续」重跑")
            plan_doc["scenes"] = [by_no[k] for k in sorted(by_no)]
            sp.save_plan(plan_doc)                       # 每集实时落盘
            _adapt_write_scene_list(pdir, name, plan_doc["scenes"])
            # v4.33.3：原来成败都 +1，进度会比实际高；改成按落盘后的真实状态数
            finished_eps = sum(1 for x in by_no.values()
                               if x.get("status") == "completed")
            livejob.update(new_key_base, done=finished_eps, total=total_eps,
                           detail=f"已完成 {finished_eps}/{total_eps} 集，继续下一集…")

        pending = [sc for sc in by_no.values()
                   if sc.get("status") != "completed"
                   or not os.path.exists(_adapt_scene_body_path(pdir, sc))]
        done = len(by_no) - len(pending)
        if pending:
            plan_doc["status"] = "writing"
            plan_doc.setdefault("meta", {})["storyboard_done"] = False
            sp.save_plan(plan_doc)
            sp.log(f"⏸ 已完成 {done}/{len(by_no)} 集；还有 {len(pending)} 集未完成，点「继续」从断点接着改编")
            livejob.finish(new_key_base, ok=False,
                           detail=f"本轮完成 {done}/{len(by_no)} 集，还有 {len(pending)} 集待写")
            return {"ok": False, "done": done, "pending": len(pending)}

        sp.log(f"✅ 全书 {done} 集改编完成")
        storyboard_ok = False
        # 大书（>24 集）不在后台一次性跑几十次分镜调用，避免流水线卡死；
        # 正文已完成即可交付，分镜可在工作台「分镜」页签逐集生成或点「继续」补跑。
        if len(by_no) <= 24:
            try:
                sb = script_writer.gen_storyboard(new_key_base) or {}
                storyboard_ok = bool(sb.get("ok"))
                if not storyboard_ok:
                    sp.log(f"⚠️ 分镜未完成：{sb.get('error') or '未知原因'}（点「继续」可补跑）")
            except Exception as e:
                sp.log(f"⚠️ 分镜失败：{type(e).__name__}: {e}（点「继续」可补跑）")
        else:
            sp.log("ℹ️ 集数较多，分镜按集在工作台「分镜」页签生成；正文改编已全部完成")
        plan_doc = sp.plan() or plan_doc   # gen_storyboard 可能已写 meta，别覆盖
        plan_doc.setdefault("meta", {})["storyboard_done"] = bool(storyboard_ok)
        plan_doc["status"] = "completed"   # 正文完成即完成，不再被分镜阻塞
        plan_doc["scenes"] = [by_no[k] for k in sorted(by_no)]
        sp.save_plan(plan_doc)
        livejob.finish(new_key_base, ok=True, detail=f"全书 {done} 集改编完成")
        return {"ok": True, "done": done, "pending": 0}
    except Exception as e:
        livejob.finish(new_key_base, ok=False, detail=f"改编中断：{type(e).__name__}",
                       error=str(e)[:300])
        _job_log(new_key_base, f"💥 改编中断：{type(e).__name__}: {e}")
        raise
    finally:
        # 兜底：线程异常退出没走到显式 finish 时，不能让前端永远转圈
        if livejob.is_active(new_key_base):
            livejob.finish(new_key_base, ok=False, detail="改编线程已结束，点「继续」可续跑")
        writer.mark_pipeline(new_key_base, False)


def _storyboard_resume(key) -> None:
    """改编集数已齐、只差分镜时的补跑（用户点「继续」）。"""
    sp = script_writer.get_project(key)
    if sp is None:
        return
    writer.mark_pipeline(key, True)
    try:
        res = script_writer.gen_storyboard(key) or {}
        ok = bool(res.get("ok"))
        p = sp.plan() or {}
        p.setdefault("meta", {})["storyboard_done"] = ok
        p["status"] = "completed" if ok else "writing"
        sp.save_plan(p)
        sp.log("✅ 分镜表已补齐" if ok else f"⚠️ 分镜仍未完成：{res.get('error') or ''}（可再点继续）")
        livejob.finish(key, ok=ok,
                       detail="分镜表已补齐" if ok else f"分镜未完成：{res.get('error') or '可再点继续'}")
    except Exception as e:
        sp.log(f"⚠️ 分镜补跑失败：{type(e).__name__}: {e}")
        livejob.finish(key, ok=False, detail=f"分镜补跑失败：{type(e).__name__}", error=str(e)[:300])
    finally:
        writer.mark_pipeline(key, False)


def _blueprint_to_outline(blueprint: list, src_plan: dict) -> list[dict]:
    """把计划里存的精简蓝图还原成带章名的大纲对象。"""
    titles = {}
    for c in (src_plan.get("chapters") or []):
        try:
            titles[int(c.get("chapterNumber"))] = str(c.get("title") or "")
        except (TypeError, ValueError):
            continue
    out = []
    for ep in blueprint or []:
        try:
            no = int(ep.get("no"))
        except (TypeError, ValueError):
            continue
        nums = []
        for x in ep.get("chapters") or []:
            try:
                nums.append(int(x))
            except (TypeError, ValueError):
                continue
        if not nums:
            continue
        out.append({"no": no, "chapters": nums,
                    "titles": [titles.get(n) or f"第{n}章" for n in nums],
                    "title": titles.get(nums[0]) or f"第{nums[0]}章"})
    return sorted(out, key=lambda x: x["no"])


def _resume_novel_to_drama(key):
    """改编剧本的「继续」唯一入口；不是改编剧本返回 None 交给常规剧本引擎。

    v4.33.0：两种续跑
    * 旧版剧本（无 adaptation.version / 只覆盖前 12 章）：自动升级成全书蓝图，
      归档旧稿后按全书重跑，不再让用户对着「12 场」和 42 字残片点继续；
    * 新版剧本：按「状态 + 磁盘正文 + 质量门禁」对账，只重跑不合格的集，
      原书后来又写完的新章也会追加成新集；集齐了但分镜没生成就只补分镜。
    """
    from bot import drama_adapter as da

    sp = script_writer.get_project(key)
    if sp is None:
        return None
    plan = sp.plan() or {}
    src = plan.get("adaptedFrom") or {}
    src_key = str(src.get("key") or "")
    if not src_key:
        return None
    if _adapt_busy(key) or writer.pipeline_running(key):
        _job_start(key, kind="adapt", detail="改编任务正在后台运行，进度见运行日志…")
        return _job_payload(key, {"ok": True, "msg": "改编任务正在后台运行，进度见工作台实时日志。",
                "running": True, "paused": False, "state": "in_progress"}, started=False)
    src_proj = _get_project(src_key)
    if src_proj is None:
        _job_fail(key, "原小说项目已不存在，无法续跑改编")
        return _job_payload(key, {"ok": False, "msg": "原小说项目已不存在，无法续跑改编",
                "running": False, "paused": False, "state": "writing"}, started=False)
    src_plan = src_proj.plan() or {}
    all_ch = [c for c in (src_plan.get("chapters") or [])
              if c.get("status") == "completed" and _chapter_path(src_proj, c)]
    if not all_ch:
        _job_fail(key, "原书没有已完成的章节，无法续跑改编")
        return _job_payload(key, {"ok": False, "msg": "原书没有已完成的章节，无法续跑改编",
                "running": False, "paused": False, "state": "writing"}, started=False)
    adaptation = plan.get("adaptation") or {}
    legacy = adaptation.get("version") != da.ADAPTER_VERSION
    limits = {"min_chars": int(adaptation.get("minChars") or da.MIN_EPISODE_CHARS),
              "min_headings": da.MIN_SCENE_HEADINGS, "min_lines": da.MIN_DIALOGUE_LINES}
    missing: set = set()
    for sc in (plan.get("scenes") or []):
        if not isinstance(sc, dict):
            continue
        try:
            n = int(sc.get("no") or 0)
        except (TypeError, ValueError):
            continue
        if n <= 0:
            continue
        ok, _why = da.inspect_existing_body(_adapt_scene_body_path(sp.path, sc), **limits)
        if sc.get("status") != "completed" or not ok:
            missing.add(n)

    if legacy:
        outline = da.group_chapters(all_ch, da.DEFAULT_CHAPTERS_PER_EPISODE, None)
        only = None                          # None = 全部集重跑
        msg = (f"检测到旧版改编（{len(plan.get('scenes') or [])} 集，未覆盖全书）。"
               f"已升级为全书 {len(outline)} 集蓝图，旧稿归档后重新改编")
    else:
        outline = _blueprint_to_outline(adaptation.get("blueprint"), src_plan)
        if not outline:
            outline = da.group_chapters(all_ch, da.DEFAULT_CHAPTERS_PER_EPISODE, None)
        covered = {n for ep in outline for n in ep["chapters"]}
        fresh = [c for c in all_ch if int(c.get("chapterNumber") or 0) not in covered]
        if fresh:
            extra = da.group_chapters(fresh, da.DEFAULT_CHAPTERS_PER_EPISODE, None)
            start = max((ep["no"] for ep in outline), default=0)
            for i, ep in enumerate(extra, 1):
                ep["no"] = start + i
                outline.append(ep)
                missing.add(ep["no"])
        only = sorted(missing)
        msg = (f"已从断点续跑改编：{len(only)} 集需要重写/补写" if only
               else "集数已齐，正在补跑分镜头拆解")

    storyboard_done = bool((plan.get("meta") or {}).get("storyboard_done"))
    if not legacy and not only and storyboard_done:
        if plan.get("status") != "completed":
            plan["status"] = "completed"
            sp.save_plan(plan)
        _job_done(key, "改编与分镜都已完成")
        return _job_payload(key, {"ok": True, "msg": "改编与分镜都已完成。", "running": False,
                "paused": False, "state": "completed"}, started=False)
    if not _adapt_claim(key):
        _job_start(key, kind="adapt", detail="改编任务正在后台运行，进度见运行日志…")
        return _job_payload(key, {"ok": True, "msg": "改编任务正在后台运行，进度见工作台实时日志。",
                "running": True, "paused": False, "state": "in_progress"}, started=False)

    # v4.33.1：起线程前就登记 + 写日志。准备素材 / 提炼创作圣经可能要 1-2 分钟，
    # 这段时间界面必须显示「正在准备全书素材」，而不是一片死寂。
    _job_start(key, kind="adapt",
               detail=("正在按全书重建分集蓝图…" if legacy
                       else (f"正在续跑改编：{len(only)} 集待写…" if only else "正在补跑分镜头拆解…")),
               total=(len(outline) if outline else 0),
               done=max(0, (len(outline) - len(only)) if outline and only else 0))

    def _run():
        try:
            if legacy or only:
                plan.setdefault("meta", {})["paused"] = False
                if plan.get("status") == "paused":
                    plan["status"] = "in_progress"
                sp.save_plan(plan)
                _novel_to_drama_impl(src_key, str(plan.get("form") or "short_drama"),
                                     all_ch, key, src_plan, src_proj, resume=True,
                                     outline=outline,
                                     settings={"min_chars": limits["min_chars"]},
                                     only_episodes=only)
            else:
                _storyboard_resume(key)
        except Exception as e:
            sp.log(f"💥 断点续跑失败：{type(e).__name__}: {e}")
            livejob.finish(key, ok=False, detail=f"续跑失败：{type(e).__name__}", error=str(e)[:300])
            print(f"[bg] 小说转短剧断点续跑失败: {e}", flush=True)
        finally:
            _adapt_release(key)
    threading.Thread(target=_run, daemon=True).start()
    return _job_payload(key, {"ok": True, "msg": msg, "running": True, "paused": False,
            "state": "in_progress"}, started=True)


def _adapt_resumer_for_engine(key):
    """v4.33.6：把改编续跑注册进剧本引擎。

    script_writer.resume_project 是「继续 / 极速续写 / 总编辑自动恢复」的共同落点，
    改编剧必须在这里就被接走，否则会掉进 write_scenes 的守卫，只留一行「已拒绝」。
    """
    return _resume_novel_to_drama(key) is not None


script_writer.set_adapt_resumer(_adapt_resumer_for_engine)



@app.get("/api/script/forms")
async def api_script_forms():
    """媒介形式与入口路径选项。"""
    return {"forms": [{"key": k, "label": v["label"], "target": v["target_pages"],
                       "unit": v["unit"]} for k, v in script_writer.FORMS.items()],
            "entryPaths": [{"key": k, "label": v} for k, v in script_writer.ENTRY_PATHS.items()]}


# ---------- v4.6.0：论文流水线 ----------

@app.get("/api/thesis/status")
async def api_thesis_status(key: str):
    proj = thesis_writer.get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return proj.status()


@app.get("/api/thesis/part")
async def api_thesis_part(key: str, part: str = "final"):
    """论文文档：outline/refs/report/final 或 正文章（如 part=ch1）。"""
    proj = thesis_writer.get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    mapping = {"outline": thesis_writer.F_OUTLINE, "refs": thesis_writer.F_REFS,
               "report": thesis_writer.F_REPORT, "final": thesis_writer.F_FINAL}
    if part in mapping:
        fp = os.path.join(proj.path, mapping[part])
        text = open(fp, encoding="utf-8").read() if os.path.exists(fp) else ""
    elif part.startswith("ch") and part[2:].isdigit():
        plan = proj.plan() or {}
        no = int(part[2:])
        ch = next((c for c in (plan.get("outline") or {}).get("chapters") or [] if int(c.get("no") or 0) == no), None)
        if not ch:
            return JSONResponse({"error": "章节不存在"}, status_code=404)
        fp = os.path.join(proj.path, thesis_writer.F_BODY_DIR,
                          f"{no:02d}-{thesis_writer._safe(ch.get('title'))}.md")
        text = open(fp, encoding="utf-8").read() if os.path.exists(fp) else ""
    else:
        return JSONResponse({"error": "未知 part"}, status_code=400)
    return {"key": key, "part": part, "text": text}


# v4.34.0：向导 AI 生成的题材描述——键为 skillkit 归一 key，覆盖 16 词题材表。
# 「悬疑/刑侦」「历史/民国」「现言」「古言/宫斗」等复合词经 _genre_key 归一后命中。
_AI_GENRE_DESCS = {
    "mystery": "悬疑推理，节奏紧凑，层层剥茧",
    "xuanhuan": "玄幻修真，宏大世界观，升级体系",
    "romance": "都市言情，细腻情感，人物羁绊",
    "scifi": "硬科幻设定，未来推演",
    "history": "历史/民国，权谋博弈",
    "urban": "都市生活，职场或情感",
    "wuxia": "武侠江湖，恩怨情仇",
    "horror": "恐怖/灵异，心理惊悚",
    "xianxia": "仙侠修仙，渡劫飞升",
    "military": "军旅战争，热血报国",
    "workplace": "职场行业，商战沉浮",
}


@app.post("/api/ai-generate")
def api_ai_generate(payload: dict):
    """v4.15.1：向导「AI 自动生成」——按体裁+模式+已选参数定制 prompt，随机种子保证每次不同。
    v4.34.0：修复第一步参数失效——①题材归一改走 skillkit._genre_key（此前 8 词旧词表
    精确匹配，16 词题材 13 个退化成「网络」）；②补读前端 style/style_id/genre_key，
    第一步选定的写作风格终于进第二步；③剧本模板补 {genre_desc} 槽位、form_map 与
    script_writer.FORMS 同源（此前有幽灵键 animation、缺 short/stage/opera/comic_drama）；
    ④随机维度块降级为「前提下的发散」，不再以「必须严格围绕」压制题材/基调/风格。"""
    medium = str(payload.get("medium") or "novel")
    field = str(payload.get("field") or "title")   # title 或 idea
    hint = str(payload.get("hint") or "")           # 用户已输入的线索
    # v4.15.1：从 payload 提取已选参数（题材/基调/视角/模式等），喂给 AI 定制生成
    genre = str(payload.get("genre") or "")
    genre_key = str(payload.get("genre_key") or "")
    tone = str(payload.get("tone") or "")
    perspective = str(payload.get("perspective") or "")
    mode = str(payload.get("mode") or "")
    ctype = str(payload.get("ctype") or "")
    ntype = str(payload.get("ntype") or "")
    ktype = str(payload.get("ktype") or "")
    template = str(payload.get("template") or "")
    form = str(payload.get("form") or "")
    # v4.34.0：第一步的写作风格（风格维度覆盖 + 蒸馏风格卡）
    style_obj = payload.get("style") if isinstance(payload.get("style"), dict) else {}
    style_id = str(payload.get("style_id") or "")

    # v4.34.0：题材描述表——键为 skillkit 归一 key（与向导下发 novel_genre_options 同源），
    # 未命中回落用户原文，绝不再退化成「网络」。
    def _genre_desc() -> str:
        g = genre or genre_key
        if not g:
            return ""
        try:
            key = skillkit._genre_key(g)
        except Exception:
            key = ""
        return _AI_GENRE_DESCS.get(key) or f"「{g}」题材"

    # 每个文体专属的生成指令模板（比旧版更细，结合体裁+模式）
    templates = {
        "novel": {
            "gen": "为这部{genre_desc}小说起一个有辨识度的书名，并写一句话故事概念（谁/想要什么/被什么挡住）",
        },
        "script": {
            "gen": "为这部{genre_desc}{form_desc}剧本起一个剧名，并写一句话故事概念（核心冲突 + 视觉钩子）",
            # v4.34.0：与 script_writer.FORMS 同源（电影长片/剧集/短片/舞台剧/戏曲/AI短剧/AI漫剧/自定义）
            "form_map": {k: v.get("label", k) for k, v in script_writer.FORMS.items()},
        },
        "poetry": {
            "gen": "为这首诗词起一个诗题，并写创作方向（意象 + 情感基调 + 韵脚建议）",
        },
        "prose": {
            "gen": "为这篇散文起一个标题，并写写作方向（核心意象 + 文体风格 + 篇幅建议）",
        },
        "thesis": {
            "gen": "为这篇论文起一个研究题目，并写研究方向（研究问题 + 方法 + 预期贡献）",
        },
        "children": {
            "gen": "为这篇{ctype}起一个标题，并写故事概念（主角 + 核心冲突 + 教育意义）",
            "ctype_map": {"fable": "寓言故事", "picture": "绘本故事", "scifi": "儿童科幻", "science": "科学故事", "bedtime": "睡前故事"},
        },
        "news": {
            "gen": "为这篇{ntype}起一个标题，并写核心事件概述（5W1H 精简版）",
            "ntype_map": {"product": "产品发布", "official": "官方公告", "event": "活动通稿", "corporate": "企业动态"},
        },
        "copy": {
            "gen": "为这个{ktype}起一个主题，并写创意方向（钩子 + 卖点 + 受众）",
            "ktype_map": {"voice": "口播稿", "planting": "种草笔记", "promo": "宣传文案", "marketing": "营销长文"},
        },
        "other": {
            "gen": "为这个{template}起一个标题，并写内容概要（核心主题 + 结构方向）",
            "template_map": {"script_kill": "剧本杀", "podcast": "播客脚本", "course": "课程稿", "speech": "演讲稿", "book_review": "拆书稿", "review": "影评"},
        },
    }

    tpl = templates.get(medium, templates["novel"])
    base = tpl["gen"]

    # 替换模板中的占位符
    if medium == "novel":
        base = base.replace("{genre_desc}", _genre_desc() or "网络")
    elif medium == "script":
        # v4.34.0：剧本题材此前被读入但模板无槽位，100% 丢失——现在拼回。
        base = base.replace("{genre_desc}", f"{genre}题材" if genre else "")
        base = base.replace("{form_desc}", tpl["form_map"].get(form, "影视剧本"))
    elif medium == "children":
        base = base.replace("{ctype}", tpl["ctype_map"].get(ctype, "儿童故事"))
    elif medium == "news":
        base = base.replace("{ntype}", tpl["ntype_map"].get(ntype, "新闻稿"))
    elif medium == "copy":
        base = base.replace("{ktype}", tpl["ktype_map"].get(ktype, "文案"))
    elif medium == "other":
        base = base.replace("{template}", tpl["template_map"].get(template, "其他内容"))

    # 已选参数附加到 prompt（不传时 AI 会自由发挥）
    extras = []
    if genre and medium not in ("novel", "script"):
        extras.append(f"题材：{genre}")
    if tone: extras.append(f"基调：{tone}")
    if perspective: extras.append(f"视角：{perspective}")
    if mode: extras.append(f"创作模式：{mode}")
    if style_obj:
        parts = [f"{k}：{v}" for k, v in style_obj.items() if str(v or "").strip()]
        if parts: extras.append("写作风格（必须遵循）：" + "，".join(parts))
    if style_id:
        sp = _style_prompt_of(style_id)
        if sp: extras.append(f"文风技法参考：{sp[:300]}")
    if extras:
        base += "。" + "，".join(extras)

    hint_p = f"\n用户已输入的线索（在此基础上发散，不要照抄）：{hint}" if hint.strip() else ""
    # v4.15.4：结构化随机——每次从维度池抽 2-3 个硬约束，强制输出方向不同。
    # 此前只拼一串数字种子，模型直接忽略 → 每次输出趋同。
    # v4.34.0：措辞从「必须严格围绕以下维度创作」降级为「前提下发散」——
    # 原措辞不含任何用户参数却优先级最高，题材/基调/风格全被它稀释。
    import random
    _DIMS = {
        "主角身份": ["落魄的外卖员", "退休刑警", "天才少女", "中年下岗工人", "海归精英", "乡村教师",
                  "夜班保安", "退役运动员", "小餐馆老板", "刚毕业的大学生", "单亲父亲", "直播主播"],
        "时代背景": ["九十年代小城", "近未来都市", "民国老上海", "当代一线城市", "架空古代王朝",
                  "末世废土", "深海科研站", "边陲小镇"],
        "核心冲突": ["身份错位引发的连环误会", "亲情与利益的撕扯", "一段被掩埋的旧案",
                  "阶层跃迁的代价", "信任崩塌与重建", "理想主义撞上现实规则"],
        "情绪基调": ["冷峻克制", "温暖治愈", "荒诞幽默", "悲怆厚重", "轻快明亮", "悬疑紧张"],
    }
    _picked = random.sample(list(_DIMS.keys()), k=3)
    _rand_block = "；".join(f"{k}可从「{random.choice(_DIMS[k])}」一类取材" for k in _picked)
    _seed = f"随机批次号：{random.randint(100000, 999999)}（同批次内容禁止重复）"

    out = llm.chat_json([{"role": "user", "content":
        f"{base}。{hint_p}\n"
        f"在上述题材、基调与风格的前提下展开创作，另用以下维度保证每次输出各不相同（不得与上述设定冲突）：{_rand_block}。\n{_seed}\n"
        '输出 JSON：{"title":"标题/题目","idea":"一句话概念或方向(50-100字)"}。只输出 JSON。'}],
        stage="planning", temperature=1.0, use_cache=False)
    return {"ok": True, "title": (out or {}).get("title", ""), "idea": (out or {}).get("idea", "")}


@app.post("/api/plan/regen")
def api_plan_regen(payload: dict):
    """v4.12.13：非小说重规划——清规划阶段→重跑（Agent 技能通过 book-skills 注入）。"""
    import threading as _th
    key = str(payload.get("key") or "")
    prefix_map = {"c_": "children_writer", "n_": "news_writer", "k_": "copy_writer",
                  "s_": "script_writer", "p_": "poetry_writer", "e_": "prose_writer",
                  "t_": "thesis_writer"}
    mod_name = prefix_map.get(str(key)[:2])
    if not mod_name:
        return JSONResponse({"error": "不支持的文体"}, status_code=400)
    import importlib
    mod = importlib.import_module(f"bot.{mod_name}")
    proj = mod.get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    # 清规划阶段（保留正文/定稿）
    plan = proj.plan() or {}
    cs = plan.get("chapterStatus") or {}
    planning_codes = {"C1", "N1", "K1", "K2", "T1"}
    for code in planning_codes:
        cs.pop(code, None)
    plan["chapterStatus"] = cs
    plan["status"] = "in_progress"
    proj.save_plan(plan)
    proj.log("🔄 重规划：清规划阶段，重新生成…")
    def _bg():
        writer.mark_pipeline(key, True)
        try:
            mod.resume_project(key)
        except Exception as e:
            print(f"[bg] 重规划失败: {e}", flush=True)
        finally:
            writer.mark_pipeline(key, False)
    _th.Thread(target=_bg, daemon=True).start()
    return {"ok": True, "msg": "重规划已后台启动"}


@app.get("/api/mini/status")
async def api_mini_status(key: str):
    """v4.12.1：children/news/copy 通用状态端点。"""
    for mod in (children_writer, news_writer, copy_writer, other_writer):
        proj = mod.get_project(key)
        if proj:
            return proj.status()
    return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)


@app.get("/api/mini/part")
async def api_mini_part(key: str, part: str = "final"):
    """v4.12.1：children/news/copy/other 通用文档端点。

    v4.33.5：补两个必然 404 的页签——儿童文学的「故事」是 02-故事/ 目录，
    文案的「钩子」是 01-钩子库.md（此前只有字面量、没有映射）。
    这两处以前点开就是「part 不存在」，用户看到的是永远空白。
    """
    for mod in (children_writer, news_writer, copy_writer, other_writer):
        proj = mod.get_project(key)
        if proj:
            # part 可以是 "outline"/"final" 或文件名
            cls = type(proj)
            mapping = {}
            if hasattr(cls, 'F_OUTLINE'):
                mapping["outline"] = cls.F_OUTLINE
            if hasattr(cls, 'FINAL_FILE'):
                mapping["final"] = cls.FINAL_FILE
            if hasattr(cls, 'F_REPORT'):
                mapping["report"] = cls.F_REPORT
            if hasattr(cls, 'F_INTERACTIVE'):
                mapping["interactive"] = cls.F_INTERACTIVE
            if hasattr(cls, 'F_TITLE_TAGS'):
                mapping["titles"] = cls.F_TITLE_TAGS
            if hasattr(cls, 'F_CHECK'):
                mapping["check"] = cls.F_CHECK
            if hasattr(cls, 'F_HOOKS'):
                mapping["hooks"] = cls.F_HOOKS
            # 「故事」页签：把 02-故事/ 下的章节按文件名顺序拼成一份可读正文
            if part == "story" and hasattr(cls, 'BODY_DIR'):
                body_dir = os.path.join(proj.path, cls.BODY_DIR)
                parts = []
                if os.path.isdir(body_dir):
                    for fn in sorted(os.listdir(body_dir)):
                        if fn.endswith(".md"):
                            try:
                                txt = open(os.path.join(body_dir, fn), encoding="utf-8").read()
                            except Exception:
                                continue
                            parts.append(f"## {fn[:-3]}\n\n{txt.strip()}")
                return {"key": key, "part": part, "text": "\n\n".join(parts)}
            fp = None
            known = part in mapping
            if known:
                fp = os.path.join(proj.path, mapping[part])
            elif part.endswith(".md"):
                cand = os.path.join(proj.path, cls.BODY_DIR if hasattr(cls, 'BODY_DIR') else "", part)
                if os.path.exists(cand):
                    fp = cand
                else:
                    alt = os.path.join(proj.path, part)
                    if os.path.exists(alt):
                        fp = alt
            if fp is None and not known:
                # part 键名不存在（且也不是实际存在的 .md 文件）→ 404，与其他文体 part 端点口径一致
                return JSONResponse({"error": "part 不存在"}, status_code=404)
            if fp and os.path.exists(fp):
                return {"key": key, "part": part, "text": open(fp, encoding="utf-8").read()}
            return {"key": key, "part": part, "text": ""}
    return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)


@app.post("/api/thesis/refs-check")
def api_thesis_refs_check(payload: dict):
    """引用核查（确定性）：引注 ↔ 文献表。"""
    key = str(payload.get("key") or "")
    proj = thesis_writer.get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    plan = proj.plan() or {}
    issues = thesis_writer.check_citations(plan, proj.path)
    return {"ok": True, "key": key, "issues": issues,
            "refs": plan.get("refs") or []}


# ---------- v1.0.0：诗词流水线 ----------

@app.get("/api/poetry/projects")
async def api_poetry_projects():
    return {"items": poetry_writer.discover_projects()}


@app.post("/api/poetry/create")
async def api_poetry_create(payload: dict):
    """建诗词项目（与 /api/create + medium=poetry 同一条路径）。"""
    return api_create({**payload, "medium": "poetry"})


@app.get("/api/poetry/status")
async def api_poetry_status(key: str):
    proj = poetry_writer.get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return proj.status()


@app.get("/api/poetry/part")
async def api_poetry_part(key: str, part: str = "final"):
    """读项目部分：note / imagery / draft / check / final"""
    if not poetry_writer.get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return {"key": key, "part": part, "text": poetry_writer.read_part(key, part)}


@app.post("/api/poetry/recheck")
async def api_poetry_recheck(payload: dict):
    """对当前草稿重新做格律校验。"""
    key = payload.get("key")
    if not poetry_writer.get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    try:
        return poetry_writer.recheck(key)
    except Exception as e:
        return JSONResponse({"error": f"校验失败：{e}"}, status_code=500)


@app.get("/api/poetry/forms")
async def api_poetry_forms():
    return {"forms": [{"key": k, "label": v} for k, v in poetry_writer.FORMS.items()]}


# ---------- v1.0.0：散文流水线 + 反 AI 腔检测 ----------

@app.get("/api/prose/projects")
async def api_prose_projects():
    return {"items": prose_writer.discover_projects()}


@app.post("/api/prose/create")
async def api_prose_create(payload: dict):
    """建散文项目（与 /api/create + medium=prose 同一条路径）。"""
    return api_create({**payload, "medium": "prose"})


@app.get("/api/prose/status")
async def api_prose_status(key: str):
    proj = prose_writer.get_project(key)
    if not proj:
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return proj.status()


@app.get("/api/prose/part")
async def api_prose_part(key: str, part: str = "final"):
    """读项目部分：brief / material / draft / slop / final"""
    if not prose_writer.get_project(key):
        return JSONResponse({"error": "项目不存在或未加载，请刷新作品库"}, status_code=404)
    return {"key": key, "part": part, "text": prose_writer.read_part(key, part)}


@app.get("/api/prose/operations")
async def api_prose_operations():
    return {"operations": [{"key": k, "label": v} for k, v in prose_writer.OPERATIONS.items()],
            "genres": [{"key": k, "label": v} for k, v in prose_writer.GENRES.items()]}


@app.post("/api/slop/scan")
async def api_slop_scan(payload: dict):
    """反 AI 腔扫描（纯规则，不调 LLM）。payload: {text}"""
    text = payload.get("text") or ""
    rep = slop_checker.scan(text)
    rep["yaml"] = slop_checker.report_yaml(rep)
    return rep
