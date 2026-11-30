/* 左侧作品栏：品牌、新建、搜索、按时间分组、状态与进度、底部入口。 */

import { h, icon, fmtWords, groupByRecency, initials, mediumGlyph, statusMeta, debounce, downloadUrl } from '../core/dom.js';
import { store } from '../core/state.js';
import { navigate, openProject } from '../core/router.js';
import { toast, confirmDialog, openModal, popoverMenu } from '../core/ui.js';
import { api, errorText } from '../core/api.js';
import { startJobFeedback, attachJobFeedback, endJobFeedback, workerLabelForMedium } from '../core/jobfeed.js';
/* v5.5.0：新建作品双入口弹窗（按开书流程走 / 直接开聊） */
import { openNewWorkDialog, newworkDialogOpen } from './newwork.js';
import { isEditable } from '../core/hotkeys.js';

let localQuery = '';

/* v5.5.0：快捷键 N → 双入口弹窗。app.js 的全局快捷键（core/hotkeys.js）仍把裸按 N
   直连 ctx.openWizard 且不在本任务可改范围，这里在 window 捕获阶段拦截裸按 N
   （无修饰键、焦点不在输入框——口径与 hotkeys.js 一致），stopPropagation 后
   旧的冒泡监听不再触发；弹窗已开时只吞事件不重复开。 */
let _nwHotkeyReady = false;
let _nwHotkeyCtx = null;
function installNewWorkHotkey(ctx) {
  _nwHotkeyCtx = ctx;
  if (_nwHotkeyReady) return;
  _nwHotkeyReady = true;
  window.addEventListener('keydown', (event) => {
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.key !== 'n' && event.key !== 'N') return;
    if (isEditable(document.activeElement)) return;
    event.preventDefault();
    event.stopPropagation();
    if (newworkDialogOpen()) return;
    openNewWorkDialog(_nwHotkeyCtx, { source: 'hotkey' });
  }, true);
}

function rowMeta(item) {
  const pct = item.total ? Math.round((item.done / item.total) * 100) : 0;
  return { pct, words: item.total_words || 0 };
}

function renderRow(item, ctx, { isActive }) {
  /* 乐观条目：pending=正在规划，failed=创建失败；两类都不隐藏，点开由作品页处理。 */
  const pending = Boolean(item.pending);
  const failed = Boolean(item.failed);
  const meta = failed
    ? { tone: 'danger', label: '创建失败' }
    : pending
      ? { tone: 'warn', label: '规划中' }
      : statusMeta(item.state, item.status_label, item.running);
  const { pct, words } = rowMeta(item);
  const btn = h('button', {
    class: `side-row${isActive ? ' is-active' : ''}${pending ? ' is-pending' : ''}${failed ? ' is-failed' : ''}`,
    type: 'button',
    dataset: { key: item.key },
    'data-tip': `${item.name} · ${meta.label}`,
    'aria-current': isActive ? 'page' : 'false'
  });
  /* v4.2.0：按文体显示单字头像（小/剧/散/诗/词…），一眼识别体裁 */
  btn.append(h('span', { class: 'rail-avatar', 'aria-hidden': 'true',
    text: mediumGlyph(item) || initials(item.name) }));
  const main = h('span', { class: 'side-row-main' });
  const top = h(
    'span',
    { class: 'side-row-top' },
    item.pinned ? h('span', { class: 'side-pin', title: '已置顶', html: icon('pin', 11) }) : null,
    h('span', { class: `dot${meta.tone === 'muted' ? '' : ' dot-' + meta.tone}`, title: meta.label }),
    h('span', { class: 'side-row-name', text: item.name })
  );
  if (failed) {
    top.append(h('span', { class: 'badge', dataset: { tone: 'danger' }, text: '创建失败' }));
  } else if (pending) {
    top.append(h('span', { class: 'badge badge-accent', text: '规划中' }));
  }
  const bottom = h('span', { class: 'side-row-meta' });
  if (pending) {
    /* 乐观条目没有章节进度，不显示 0/0。 */
    bottom.append(h('span', { text: '正在规划' }));
  } else if (failed) {
    bottom.append(h('span', { text: '尚未创建' }));
  } else {
    bottom.append(
      h('span', { text: `${item.done}/${item.total}` }),
      h('span', { class: 'sep' }),
      h('span', { text: fmtWords(words) })
    );
    if (item.state === 'in_progress') {
      bottom.append(
        h('span', { class: 'sep' }),
        h('span', { class: 'mini-progress progress-track', html: `<span style="width:${pct}%"></span>` })
      );
    }
  }
  main.append(top, bottom);
  btn.append(main);

  const actions = h('span', { class: 'side-row-actions' });
  const fav = h('button', {
    class: 'icon-btn icon-btn-sm',
    type: 'button',
    'aria-label': item.favorite ? '取消收藏' : '收藏',
    'aria-pressed': item.favorite ? 'true' : 'false',
    html: icon('star', 13),
    on: {
      click: async (event) => {
        event.stopPropagation();
        try {
          await api.favorite(item.key, !item.favorite);
          ctx.refreshLibrary();
        } catch (err) {
          toast(errorText(err, '收藏失败'), { tone: 'danger' });
        }
      }
    }
  });
  actions.append(fav);
  /* v4.27.2：每行右侧「⋯」更多操作菜单（置顶/续写/归档/彻底删除…） */
  const more = h('button', {
    class: 'icon-btn icon-btn-sm side-row-more',
    type: 'button',
    'aria-label': '更多操作',
    html: icon('more', 13),
    on: {
      click: (event) => {
        event.stopPropagation();
        openRowMenu(event.currentTarget, item, ctx);
      }
    }
  });
  actions.append(more);
  btn.append(actions);

  btn.addEventListener('click', () => {
    openProject(item);
    ctx.closeDrawer();
  });
  return btn;
}

/* v4.27.3：导出弹窗——整书或章节范围 + 格式选择（复用 /api/export 的 frm/to） */
function openExportDialog(item) {
  const done = Number(item.done) || 0;
  /* v4.31.0：导出开放给全部文体；非小说没有章节结构，隐藏「选章」 */
  const isNovel = !item.medium || item.medium === 'novel';
  const fmts = [
    ['docx', 'Word 文档（.docx）'],
    ['md', 'Markdown（.md）'],
    ['epub', 'EPUB 电子书'],
    ['print', '打印版（.html）']
  ];
  let range = 'all';
  const rangeSeg = h('div', { class: 'segmented', role: 'group' },
    h('button', { class: 'seg-btn', type: 'button', 'aria-pressed': 'true', text: '整书导出', dataset: { range: 'all' } }),
    h('button', { class: 'seg-btn', type: 'button', 'aria-pressed': 'false', text: '选择章节', dataset: { range: 'range' } }));
  const rangeBox = h('div', { class: 'exp-range', style: { display: 'none' } },
    h('label', { class: 'exp-field' }, h('span', { text: '从第 ' }),
      h('input', { class: 'input', type: 'number', min: '1', value: '1', dataset: { role: 'frm' } }),
      h('span', { text: ' 章' })),
    h('label', { class: 'exp-field' }, h('span', { text: '到第 ' }),
      h('input', { class: 'input', type: 'number', min: '1', value: String(Math.max(1, done)), dataset: { role: 'to' } }),
      h('span', { text: ' 章' })),
    h('div', { class: 'hint-text', text: `当前已完成 ${done} 章；范围外的章不会导出。` }));
  const strictBox = h('div', { class: 'exp-strict', style: { marginTop: '12px' } },
    h('label', { class: 'exp-fmt', style: { display: 'flex', alignItems: 'flex-start', gap: '8px' } },
      h('input', { type: 'checkbox', dataset: { role: 'strict-high' } }),
      h('span', { text: '强制高分（低于达标线的章节重写到达标后才允许导出）' })),
    h('div', { class: 'hint-text', style: { marginTop: '6px' },
      text: '不勾选时：只修硬伤（半句截断/没写完）即可导出原稿，评分不足只提醒。' }),
    h('label', { class: 'exp-fmt', style: { display: 'flex', alignItems: 'flex-start', gap: '8px', marginTop: '10px' } },
      h('input', { type: 'checkbox', dataset: { role: 'quick-export' } }),
      h('span', { text: '只出内部稿（跳过 v5 投稿质量闸门）' })),
    h('div', { class: 'hint-text', style: { marginTop: '6px' },
      text: 'v5 新项目默认按投稿标准导出：事实源/章卡/结构/终局证据有阻断项时拒绝导出。' }));

  const statusBox = h('div', { class: 'hint-text', style: { marginTop: '10px', lineHeight: '1.7' },
    text: '正在读取交付状态…' });
  const body = h('div', { class: 'exp-form' },
    h('div', { class: 'evo-sub', text: '交付状态' }),
    statusBox,
    h('div', { class: 'evo-sub', text: '范围' }),
    rangeSeg,
    rangeBox,
    h('div', { class: 'evo-sub', text: '格式' }),
    h('div', { class: 'exp-fmts' },
      ...fmts.map(([v, label], i) => h('label', { class: 'exp-fmt' },
        h('input', { type: 'radio', name: 'exp-fmt', value: v, checked: i === 0 ? true : undefined }),
        h('span', { text: label })))));
  if (isNovel) body.append(strictBox);

  if (!isNovel) {
    rangeSeg.style.display = 'none';
    rangeBox.style.display = 'none';
  }
  const modal = openModal({ title: `导出《${item.name}》`, body, size: 'sm' });
  /* v5.1：交付状态前置。失败只提示“状态暂不可用”，不阻断导出。 */
  if (isNovel) {
    Promise.resolve()
      .then(() => api.deliveryStatus(item.key))
      .then((r) => {
        statusBox.textContent = '';
        statusBox.append(h('div', { text: `结论：${r.verdict || '未判定'} · ${r.counts?.block || 0} 项阻断 / ${r.counts?.warn || 0} 项告警` }));
        const bad = (r.checklist || []).filter((x) => !x.ok);
        for (const row of bad.slice(0, 4)) {
          statusBox.append(h('div', { text: `· ${row.item}：${row.value}（${row.detail}）` }));
        }
        if (!bad.length) statusBox.append(h('div', { text: '· 全部交付项通过。' }));
      })
      .catch(() => { statusBox.textContent = '交付状态暂不可用，仍可直接导出（后端会再次校验）。'; });
  }
  body.addEventListener('click', (e) => {
    const seg = e.target.closest('.seg-btn');
    if (seg) {
      for (const b of body.querySelectorAll('.seg-btn')) b.setAttribute('aria-pressed', 'false');
      seg.setAttribute('aria-pressed', 'true');
      range = seg.dataset.range;
      body.querySelector('.exp-range').style.display = range === 'range' ? '' : 'none';
    }
  });
  body.append(h('div', { style: { display: 'flex', justifyContent: 'flex-end', marginTop: '14px' } },
    h('button', { class: 'btn btn-primary', type: 'button', text: '导出下载', on: {
      click: () => {
        const fmt = body.querySelector('input[name="exp-fmt"]:checked')?.value || 'docx';
        let frm = 0, to = 0;
        if (range === 'range') {
          frm = Math.max(1, Number(body.querySelector('[data-role="frm"]').value) || 1);
          to = Math.max(frm, Number(body.querySelector('[data-role="to"]').value) || frm);
        }
        /* v4.31.0：fetch+blob 下载，报错走 toast 而不是把窗口导航到错误页 */
        (async () => {
          try {
            const strictHigh = !!(body.querySelector('[data-role="strict-high"]') || {}).checked;
            const mode = !!(body.querySelector('[data-role="quick-export"]') || {}).checked ? 'quick' : '';
            toast(strictHigh ? '正在检查评分并按「强制高分」导出…' : '正在导出原稿…', { duration: 2200 });
            const r = await api.exportWork(item.key, fmt, { name: item.name, frm: isNovel ? frm : 0, to: isNovel ? to : 0, strictHigh, mode });
            if (!r || !r.cancelled) {
              const where = r && r.saved ? `已保存到 ${r.saved}` : '已开始下载';
              toast(where, { tone: 'success', duration: 3200 });
            }
          } catch (err) {
            toast(errorText(err, '导出失败，请稍后重试'), { tone: 'danger', duration: 4000 });
          } finally {
            modal.close();
          }
        })();
      }
    } })));
}

/* v4.27.2：行级「⋯」更多操作菜单——置顶/续写/暂停/收藏/归档/彻底删除 */
function openRowMenu(anchor, item, ctx) {
  const running = Boolean(item.running);
  const inProgress = ['in_progress', 'paused', 'planning', 'writing'].includes(item.state);
  const items = [];
  if (inProgress && !failed_item(item)) {
    items.push(running
      ? { label: '暂停创作', icon: 'pause', onSelect: async () => {
          try { await api.pause(item.key); toast('已暂停（当前检查点停）', { tone: 'success' }); ctx.refreshLibrary?.(); }
          catch (err) { toast(errorText(err, '暂停失败'), { tone: 'danger' }); }
        } }
      : { label: item.state === 'paused' ? '继续创作' : '续写', icon: 'play', onSelect: async () => {
          /* v4.33.1：先弹「谁在工作」再发请求——作品库/侧栏点继续同样要立刻有反馈 */
          startJobFeedback({ key: item.key, workerLabel: workerLabelForMedium(item.medium),
                             detail: `已收到继续指令，正在启动《${item.name || item.key}》…` });
          try {
            const res = await api.resume(item.key);
            if (res && res.job) attachJobFeedback(item.key, res.job);
            /* v4.32.3：后端明确拒绝时不能报「已开始续写」——这正是作品库里
               点继续看似毫无反应的原因之一。把后端原话如实告诉用户。 */
            if (res && res.ok === false) {
              endJobFeedback(item.key, { ok: false, text: res.msg || '暂时无法继续' });
              toast((res && res.msg) || '暂时无法继续', { tone: 'warn', duration: 5000 });
            } else {
              toast((res && res.msg) || '已开始续写', { tone: 'success' });
            }
            ctx.refreshLibrary?.();
          } catch (err) {
            endJobFeedback(item.key, { ok: false, text: '续写启动失败', error: errorText(err, '续写失败') });
            toast(errorText(err, '续写失败'), { tone: 'danger', duration: 5000 });
          }
        } });
  }
  items.push({ separator: true });
  items.push(item.pinned
    ? { label: '取消置顶', icon: 'pin', onSelect: async () => {
        try { await api.pin(item.key, false); toast('已取消置顶'); ctx.refreshLibrary?.(); }
        catch (err) { toast(errorText(err, '操作失败'), { tone: 'danger' }); }
      } }
    : { label: '置顶', icon: 'pin', onSelect: async () => {
        try { await api.pin(item.key, true); toast('已置顶', { tone: 'success' }); ctx.refreshLibrary?.(); }
        catch (err) { toast(errorText(err, '置顶失败'), { tone: 'danger' }); }
      } });
  items.push(item.favorite
    ? { label: '取消收藏', icon: 'star', onSelect: async () => {
        try { await api.favorite(item.key, false); ctx.refreshLibrary?.(); }
        catch (err) { toast(errorText(err, '操作失败'), { tone: 'danger' }); }
      } }
    : { label: '收藏', icon: 'star', onSelect: async () => {
        try { await api.favorite(item.key, true); toast('已收藏', { tone: 'success' }); ctx.refreshLibrary?.(); }
        catch (err) { toast(errorText(err, '收藏失败'), { tone: 'danger' }); }
      } });
  items.push({ label: '归档', icon: 'archive', sub: '收进归档页，可恢复', onSelect: async () => {
    try { await api.archive(item.key, true); toast('已归档', { tone: 'success' }); ctx.refreshLibrary?.(); }
    catch (err) { toast(errorText(err, '归档失败'), { tone: 'danger' }); }
  } });
  items.push({ label: '导出…', icon: 'download', sub: '整书或选章', onSelect: () => openExportDialog(item) });
  items.push({ separator: true });
  items.push({ label: '彻底删除', icon: 'trash', danger: true, sub: '不可恢复，需二次确认', onSelect: async () => {
    const ok = await confirmDialog({
      title: `彻底删除《${item.name}》？`,
      message: `将删除全部章节与数据，不可恢复。确认请输入作品名：${item.name}`,
      confirmText: '我已了解，彻底删除'
    });
    if (!ok) return;
    try {
      await api.purge(item.key, item.name);
      toast('已彻底删除');
      ctx.refreshLibrary?.();
      if (store.get().currentKey === item.key) navigate('#/library');
    } catch (err) { toast(errorText(err, '删除失败'), { tone: 'danger' }); }
  } });
  popoverMenu(anchor, items, { label: item.name || '作品操作' });
}

function failed_item(item) {
  return Boolean(item.failed) || item.state === 'failed';
}

function bindSearch(input, listEl, ctx) {
  const run = debounce((value) => {
    localQuery = value.trim();
    paintList(listEl, ctx);
  }, 120);
  input.addEventListener('input', () => run(input.value));
}

function paintList(listEl, ctx) {
  const state = store.get();
  const q = localQuery.toLowerCase();
  let items = state.library.items.filter((i) => !i.archived && !i.trashed);
  if (q) {
    items = items.filter(
      (i) =>
        String(i.name || '').toLowerCase().includes(q) ||
        String(i.genre || '').toLowerCase().includes(q) ||
        (i.tags || []).some((t) => String(t).toLowerCase().includes(q))
    );
  }
  listEl.textContent = '';
  if (state.library.loading && !state.library.loaded) {
    for (let i = 0; i < 8; i += 1) {
      listEl.append(
        h(
          'div',
          { class: 'sidebar-skeleton' },
          h('div', { class: 'skeleton skeleton-line', style: { width: `${58 + ((i * 9) % 30)}%` } }),
          h('div', { class: 'skeleton skeleton-line w-40', style: { height: '7px' } })
        )
      );
    }
    return;
  }
  if (!items.length) {
    const empty = h('div', { class: 'empty-state', style: { padding: '28px 8px' } });
    empty.append(
      h('div', { class: 'empty-icon', html: icon('book', 18) }),
      h('h3', { text: q ? '没有匹配的作品' : '还没有作品' }),
      h('p', { text: q ? '换个关键词，或清空搜索。' : '点击上方「新建作品」开始第一本。' })
    );
    if (q) {
      empty.append(
        h('button', {
          class: 'btn btn-sm',
          type: 'button',
          text: '清空搜索',
          on: {
            click: () => {
              localQuery = '';
              const input = document.querySelector('.side-search input');
              if (input) input.value = '';
              paintList(listEl, ctx);
            }
          }
        })
      );
    }
    listEl.append(empty);
    return;
  }

  /* v4.27.2：置顶项在各时间组内排最前（稳定排序，不打乱时间组） */
  items = [...items].sort((a, b) => (b.pinned ? 1 : 0) - (a.pinned ? 1 : 0));
  const groups = groupByRecency(items);
  const currentKey = store.get().route.key;
  for (const group of groups) {
    const section = h('div', { class: 'side-group' });
    section.append(
      h(
        'div',
        { class: 'side-group-label' },
        h('span', { text: group.label }),
        h('span', { class: 'count', text: String(group.items.length) })
      )
    );
    for (const item of group.items) {
      section.append(renderRow(item, ctx, { isActive: item.key === currentKey }));
    }
    listEl.append(section);
  }
}

export function renderSidebar(container, ctx) {
  const state = store.get();
  const focused = document.activeElement;
  const wasSearch = focused && focused.closest && focused.closest('.side-search');
  const selStart = wasSearch ? focused.selectionStart : 0;
  const selEnd = wasSearch ? focused.selectionEnd : 0;

  container.textContent = '';
  const sidebar = h('div', { class: 'sidebar' });

  const brandRow = h('div', { class: 'brand-row' });
  const brand = h(
    'a',
    { class: 'brand', href: '#/welcome', 'aria-label': '一幕·YIMU 神笔创作台首页' },
    h('span', { class: 'brand-mark', html: '<img class="logo-img" src="/v2/assets/logo.png" alt="一幕神笔">' }),
    h(
      'span',
      { class: 'brand-copy' },
      h('span', { class: 'brand-name', text: '一幕·YIMU 神笔' }),
      h('span', { class: 'brand-sub', text: '创作台' })
    )
  );
  brandRow.append(brand);
  const collapseBtn = h('button', {
    class: 'icon-btn icon-btn-sm',
    type: 'button',
    'aria-label': state.ui.sidebarExpanded ? '收起侧栏' : '展开侧栏',
    title: `${state.ui.sidebarExpanded ? '收起' : '展开'}侧栏（Ctrl/⌘ B）`,
    html: icon(state.ui.sidebarExpanded ? 'panel-left' : 'panel-right', 15),
    on: { click: () => ctx.toggleSidebar() }
  });
  brandRow.append(collapseBtn);
  sidebar.append(brandRow);

  const newBtn = h(
    'button',
    { class: 'new-work', type: 'button', 'aria-label': '新建作品，快捷键 N' },
    h('span', { html: icon('plus', 15) }),
    h('span', { class: 'label', text: '新建作品' }),
    h('kbd', { text: 'N' })
  );
  newBtn.addEventListener('click', () => openNewWorkDialog(ctx, { source: 'sidebar' }));
  sidebar.append(newBtn);

  const search = h('div', { class: 'side-search' });
  search.append(
    h('span', { html: icon('search', 14) }),
    h('input', {
      type: 'search',
      placeholder: '搜索作品',
      'aria-label': '搜索作品',
      value: localQuery,
      on: {
        keydown: (event) => {
          if (event.key === 'Escape') {
            event.stopPropagation();
            event.target.value = '';
            localQuery = '';
            paintList(listEl, ctx);
            event.target.blur();
          }
        }
      }
    })
  );
  sidebar.append(search);

  const listEl = h('div', { class: 'side-list', 'aria-label': '作品列表' });
  sidebar.append(listEl);
  paintList(listEl, ctx);

  const foot = h('div', { class: 'side-foot' });
  const footItems = [
    {
      label: '作品库',
      icon: 'library',
      trail: '',
      onClick: () => {
        navigate('/library');
        ctx.closeDrawer();
      }
    },
    {
      label: '技能库',
      icon: 'wand',
      trail: '',
      active: store.get().route.name === 'skills',
      onClick: () => {
        navigate('/skills');
        ctx.closeDrawer();
      }
    },
    {
      label: '技能进化',
      icon: 'sparkles',
      trail: '',
      active: store.get().route.name === 'evolution',
      onClick: () => {
        navigate('/evolution');
        ctx.closeDrawer();
      }
    },
    {
      label: '码字统计',
      icon: 'activity',
      trail: '',
      active: store.get().route.name === 'stats',
      onClick: () => {
        navigate('/stats');
        ctx.closeDrawer();
      }
    },
    {
      label: '提示词',
      icon: 'sliders',
      trail: '',
      active: store.get().route.name === 'prompts',
      onClick: () => {
        navigate('/prompts');
        ctx.closeDrawer();
      }
    },
    {
      label: '设置',
      icon: 'settings',
      trail: '',
      onClick: () => ctx.openSettings()
    },
    /* 版本号：显示当前版本，点击检查 GitHub 最新 release */
    {
      label: '',
      icon: 'tag',
      trail: '',
      custom: true,
      render: () => {
        const row = h('div', {
          class: 'side-foot-version',
          title: '点击检查更新',
          role: 'button',
          tabindex: '0',
          style: { cursor: 'pointer' }
        });
        const verSpan = h('span', { class: 'sfv-label', text: '版本 ' });
        const verNum = h('span', { class: 'sfv-num', text: '…' });
        verSpan.append(verNum);
        row.append(h('span', { html: icon('tag', 14), class: 'sfv-icon' }), verSpan);

        /* 加载本地版本 */
        api.version().then((res) => {
          if (res && res.version) verNum.textContent = 'v' + res.version;
        }).catch(() => { verNum.textContent = 'v?'; });

        /* 点击检查更新 */
        const checkUpdate = async () => {
          if (row.dataset.checking === 'true') return;
          row.dataset.checking = 'true';
          verNum.textContent = '检查中…';
          try {
            const res = await api.checkUpdate();
            if (!res || !res.ok) {
              verNum.textContent = res && res.error ? '⚠' : 'v?';
              toast((res && res.error) || '检查更新失败', { tone: 'danger' });
              return;
            }
            const local = res.local || '?';
            const latest = res.remote || '?';
            if (res.has_update) {
              verNum.textContent = `v${local} → v${latest}`;
              verNum.style.color = 'var(--accent, #4ecb89)';
              row.dataset.update = 'true';
              /* v4.15.17：一键升级——弹窗确认后自动拉取并重启 */
              const doUpgrade = async () => {
                if (row.dataset.upgrading === 'true') return;
                row.dataset.upgrading = 'true';
                verNum.textContent = '升级中…';
                let up = null;
                try {
                  try {
                    up = await api.selfUpdate();
                  } catch (e) {
                    if (!e || e.status !== 409 || !e.payload || e.payload.code !== 'busy') throw e;
                    const go = await confirmDialog({
                      title: '有作品正在创作',
                      message: `${e.message || ''}\n\n仍然升级会中断正在生成的章节，已完成的章节不受影响，重启后可点「继续」接着写。`,
                      confirmText: '仍然升级',
                      cancelText: '稍后再说'
                    });
                    if (!go) { verNum.textContent = `v${local} → v${latest}`; return; }
                    verNum.textContent = '升级中…';
                    up = await api.selfUpdate({ force: true });
                  }
                  if (up && up.updated) {
                    verNum.textContent = `v${up.to}`;
                    try {
                      try {
                        await api.restart();
                      } catch (e) {
                        if (!e || e.status !== 409 || !e.payload || e.payload.code !== 'busy') throw e;
                        const go = await confirmDialog({
                          title: '仍有作品正在创作',
                          message: '更新已下载完成，但重启会中断在途创作。是否仍然重启？',
                          confirmText: '仍然重启',
                          cancelText: '稍后重启'
                        });
                        if (!go) {
                          toast('更新已完成，请在没有创作任务时手动重启服务', { tone: 'warning', duration: 8000 });
                          return;
                        }
                        await api.restart({ force: true });
                      }
                    } catch (e) {
                      toast(`更新已完成，但重启失败：${errorText(e, '请手动重启服务')}`, { tone: 'danger', duration: 8000 });
                      return;
                    }
                    toast(`已更新到 v${up.to}，服务正在重启…`, { tone: 'success', duration: 8000 });
                    setTimeout(async () => {
                      for (let i = 0; i < 12; i++) {
                        try { await fetch('/api/version', { credentials: 'include' }); break; }
                        catch { await new Promise(r => setTimeout(r, 2000)); }
                      }
                      location.reload();
                    }, 4000);
                  } else {
                    verNum.textContent = `v${local}`;
                    toast((up && up.msg) || '已是最新版本', { tone: 'success' });
                  }
                } catch (e) {
                  verNum.textContent = `v${local}`;
                  toast(errorText(e, '升级失败（可重试或手动更新）'), { tone: 'danger', duration: 6000 });
                } finally {
                  row.dataset.upgrading = 'false';
                }
              };
              const ok = await confirmDialog({
                title: `发现新版本 v${latest}`,
                message: `当前版本 v${local}。是否立即升级到 v${latest}？\n\n升级会自动拉取最新代码并重启服务，作品与配置不受影响。`,
                confirmText: '立即升级',
                cancelText: '稍后再说'
              });
              if (ok) doUpgrade();
            } else {
              verNum.textContent = `v${local}`;
              verNum.style.color = '';
              toast('已是最新版本', { tone: 'success' });
            }
          } catch (e) {
            verNum.textContent = '⚠';
            toast('检查更新失败：网络错误', { tone: 'danger' });
          } finally {
            row.dataset.checking = 'false';
          }
        };
        row.addEventListener('click', checkUpdate);
        row.addEventListener('keydown', (e) => {
          if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); checkUpdate(); }
        });
        return row;
      }
    },
    /* 经典版入口默认隐藏，在「设置 → 高级」里打开 */
    ...(store.get().ui.showClassic
      ? [
          {
            label: '经典版',
            icon: 'history',
            trail: '/classic',
            href: '/classic',
            title: '回到旧版单栏界面'
          }
        ]
      : [])
  ];
  for (const item of footItems) {
    if (item.custom && typeof item.render === 'function') {
      const row = item.render();
      if (row) foot.append(row);
      continue;
    }
    const row = item.href
      ? h(
          'a',
          { class: 'foot-row', href: item.href, 'data-tip': `${item.label}${item.trail}`, title: item.title || '' },
          h('span', { html: icon(item.icon, 15) }),
          h('span', { class: 'label', text: item.label }),
          item.trail ? h('span', { class: 'foot-trail', text: item.trail }) : null
        )
      : h(
          'button',
          { class: 'foot-row', type: 'button', 'data-tip': item.label },
          h('span', { html: icon(item.icon, 15) }),
          h('span', { class: 'label', text: item.label }),
          item.trail ? h('span', { class: 'foot-trail', text: item.trail }) : null
        );
    if (!item.href) row.addEventListener('click', item.onClick);
    if (item.active) row.dataset.active = 'true';
    foot.append(row);
  }
  sidebar.append(foot);
  container.append(sidebar);

  const input = search.querySelector('input');
  bindSearch(input, listEl, ctx);
  installNewWorkHotkey(ctx);
  if (wasSearch) {
    requestAnimationFrame(() => {
      input.focus();
      try {
        input.setSelectionRange(selStart, selEnd);
      } catch {
        /* ignore */
      }
    });
  }
}
