/* 后端适配层：统一 fetch、中文错误、401 通知、404/501 优雅降级，以及 ?mock=1 演示模式。
   约定：所有接口返回 JSON；错误优先读取 {error} 或 {detail}。 */

/* v4.21.1：mock 模式粘性化——?mock=1 首次进入后写入 sessionStorage，
   中途意外整页导航（丢 search 参数）也不会静默穿透到真实后端写真实数据。 */
export const IS_MOCK =
  typeof location !== 'undefined' &&
  (() => {
    try {
      if (new URLSearchParams(location.search).get('mock') === '1') {
        sessionStorage.setItem('shenbi_mock', '1');
        return true;
      }
      return sessionStorage.getItem('shenbi_mock') === '1';
    } catch {
      return false;
    }
  })();

/* mock 演示数据（fixtures 体积不小）只在 ?mock=1 时按需加载；模块级缓存
   promise 保证并发请求下也只 import 一次。 */
let mockPromise = null;
function loadMock() {
  if (!mockPromise) mockPromise = import('../../mock/mock.js');
  return mockPromise;
}

export class ApiError extends Error {
  constructor(message, { status = 0, code = '', payload = null } = {}) {
    super(message || '请求失败');
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.payload = payload;
  }

  get isAbort() {
    return this.code === 'aborted';
  }

  get isMissing() {
    return this.status === 404 || this.status === 405 || this.status === 501;
  }
}

function fieldMessage(payload, status) {
  if (payload && typeof payload === 'object') {
    if (typeof payload.error === 'string' && payload.error.trim()) return payload.error.trim();
    if (typeof payload.detail === 'string' && payload.detail.trim()) return payload.detail.trim();
    if (Array.isArray(payload.detail) && payload.detail.length) {
      const first = payload.detail[0];
      if (first && typeof first.msg === 'string') return first.msg;
    }
  }
  if (status === 401) return '登录状态已失效，请从 http://127.0.0.1 重新打开创作台';
  if (status === 403) return '没有权限执行这个操作';
  if (status === 404) return '接口或资源不存在（后端可能还是旧版本）';
  if (status === 413) return '内容或文件超过大小限制';
  if (status === 429) return '请求太频繁，请稍后再试';
  if (status >= 500) return '服务端处理失败，请查看后台日志后重试';
  return `请求失败（HTTP ${status}）`;
}

export function notifyUnauthorized() {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent('shenbi:unauthorized'));
}

function queryString(query) {
  if (!query) return '';
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === '') continue;
    params.set(key, String(value));
  }
  const s = params.toString();
  return s ? `?${s}` : '';
}

function joinUrl(path, query) {
  return `${path}${queryString(query)}`;
}

/* v4.32.0：桌面模式检测——桌面客户端导出走原生「存储」对话框（webview 不支持
   <a download>，blob 方案会导航到文件内容页）；网页端走 blob 浏览器下载。 */
let _desktopFlag = null;
async function isDesktop() {
  if (_desktopFlag === null) {
    try {
      const v = await request('/api/version', { timeout: 6000 });
      _desktopFlag = Boolean(v && v.desktop);
    } catch {
      _desktopFlag = false;
    }
  }
  return _desktopFlag;
}

/* v4.31.0：blob 触发浏览器下载 */
function triggerBlobDownload(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename || 'export';
  a.rel = 'noopener';
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 4000);
}

export async function request(path, opts = {}) {
  if (IS_MOCK) {
    const mock = await loadMock();
    try {
      return await mock.mockRequest(path, opts);
    } catch (err) {
      if (err instanceof ApiError) throw err;
      throw new ApiError(err && err.message ? err.message : '演示数据请求失败', {
        status: (err && err.status) || 0,
        code: (err && err.code) || 'mock'
      });
    }
  }

  const {
    method = 'GET',
    query,
    body,
    form,
    signal,
    timeout = 45000,
    headers = {}
  } = opts;

  const ctrl = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    ctrl.abort();
  }, timeout);
  const forwardAbort = () => ctrl.abort();
  if (signal) {
    if (signal.aborted) ctrl.abort();
    else signal.addEventListener('abort', forwardAbort, { once: true });
  }

  try {
    const init = {
      method,
      credentials: 'same-origin',
      headers: { Accept: 'application/json', ...headers },
      signal: ctrl.signal
    };
    if (form) {
      init.body = form;
    } else if (body !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }

    const res = await fetch(joinUrl(path, query), init);
    const ct = res.headers.get('content-type') || '';
    let payload = null;
    if (ct.includes('application/json')) {
      payload = await res.json().catch(() => null);
    } else if (res.status !== 204) {
      payload = await res.text().catch(() => '');
    }

    if (!res.ok) {
      const err = new ApiError(fieldMessage(payload, res.status), {
        status: res.status,
        payload
      });
      if (res.status === 401) notifyUnauthorized();
      throw err;
    }
    if (payload && typeof payload === 'object' && payload.ok === false && payload.error) {
      throw new ApiError(fieldMessage(payload, 200), { status: res.status, payload });
    }
    return payload;
  } catch (err) {
    if (err instanceof ApiError) throw err;
    if (err && err.name === 'AbortError') {
      if (signal && signal.aborted) throw new ApiError('已取消', { code: 'aborted' });
      throw new ApiError(
        timedOut ? '请求超时，服务可能正在生成内容，请稍后重试' : '请求已取消',
        { code: timedOut ? 'timeout' : 'aborted' }
      );
    }
    throw new ApiError('无法连接本地服务：请确认一幕·YIMU 神笔正在运行，并从 http://127.0.0.1 打开', {
      code: 'network'
    });
  } finally {
    clearTimeout(timer);
    if (signal) signal.removeEventListener('abort', forwardAbort);
  }
}

/* 新接口缺失（404/501）时返回兜底值，让界面优雅降级而不是报错。 */
export async function optional(promise, fallback = null) {
  try {
    return await promise;
  } catch (err) {
    if (err instanceof ApiError && err.isMissing) return fallback;
    throw err;
  }
}

function jsonBody(payload = {}) {
  return { method: 'POST', body: payload };
}

/* 通用 SSE 客户端：主对话与剧本副驾共用同一套帧解析。 */
export async function streamSSE(path, payload, { onEvent, signal } = {}) {
  if (signal && signal.aborted) throw new ApiError('已取消', { code: 'aborted' });

  let res;
  try {
    res = await fetch(path, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
      body: JSON.stringify(payload),
      signal
    });
  } catch (err) {
    if (err && err.name === 'AbortError') throw new ApiError('已取消', { code: 'aborted' });
    throw new ApiError('无法连接流式接口，请确认服务正在运行', { code: 'network' });
  }

  if (!res.ok) {
    let payloadData = null;
    try {
      payloadData = await res.json();
    } catch {
      payloadData = null;
    }
    if (res.status === 401) notifyUnauthorized();
    const code = res.status === 404 || res.status === 501 ? 'stream_unavailable' : 'stream_error';
    throw new ApiError(fieldMessage(payloadData, res.status), { status: res.status, code, payload: payloadData });
  }

  if (!res.body || !res.body.getReader) {
    throw new ApiError('当前浏览器不支持流式输出，请升级浏览器', { code: 'stream_unsupported' });
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let final = null;

  const emitFrame = (frame) => {
    const lines = frame.split(/\r?\n/);
    let event = 'message';
    const dataLines = [];
    for (const line of lines) {
      if (line.startsWith('event:')) event = line.slice(6).trim();
      else if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart());
    }
    if (!dataLines.length) return;
    const raw = dataLines.join('\n');
    let data = raw;
    try {
      data = JSON.parse(raw);
    } catch {
      /* 纯文本 delta */
    }
    if (onEvent) onEvent(event, data);
    if (event === 'done') final = data;
  };

  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let idx = buffer.indexOf('\n\n');
      while (idx >= 0) {
        const frame = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        if (frame.trim()) emitFrame(frame);
        idx = buffer.indexOf('\n\n');
      }
    }
    buffer += decoder.decode();
    if (buffer.trim()) emitFrame(buffer);
    return final;
  } catch (err) {
    if (err && err.name === 'AbortError') throw new ApiError('已取消', { code: 'aborted' });
    throw new ApiError('流式连接中断，请重试', { code: 'stream_broken' });
  } finally {
    try {
      reader.releaseLock();
    } catch {
      /* ignore */
    }
  }
}

function enc(value) {
  return encodeURIComponent(String(value == null ? '' : value));
}

/* v4.41.0：导出修复闭环。启动补写/重写后轮询后台进度，任务结束自动重试导出，
   避免作者陷入「导出→重写→再导出还是同一批问题」的循环。 */
async function waitBackgroundRewrite(key, timeoutMs = 15 * 60 * 1000) {
  const started = Date.now();
  let sawRunning = false;
  while (Date.now() - started < timeoutMs) {
    let p = null;
    try {
      p = await api.rewriteParallelProgress(key);
    } catch {
      return null;
    }
    const running = !!(p && (p.rw_running || p.running));
    if (running) sawRunning = true;
    else if (sawRunning) return p;
    else if (Date.now() - started > 6000) return p;
    await new Promise((resolve) => setTimeout(resolve, 2500));
  }
  return null;
}

/* v4.35.0：导出被闸门拦下时的恢复弹窗。
   v4.41.4 新交付口径：
   · 默认导出 = 原稿，只要求「硬伤」（N03 半句截断/没写完）修完；评分不足只提醒；
   · 只有作者勾选「强制高分」时，评分不足才会拦下，弹窗给「重写到达标 / 直接导原稿」；
   · 「强制导出原稿」任何时候都有，不会被死锁。
   返回 'force' | 'plain' | 'finish' | 'rewrite' | ''（取消）。 */
async function offerExportRecovery(info = {}, key = '', { strictHigh = false } = {}) {
  const [{ openModal }, { h }] = await Promise.all([import('./ui.js'), import('./dom.js')]);
  return new Promise((resolve) => {
    let done = false;
    const blocked = info.code === 'not_ready';
    const fq = info.final_quality != null ? info.final_quality : '?';
    const pl = info.pass_line != null ? info.pass_line : 80;
    const below = info.below || 0;
    const findings = Array.isArray(info.findings) ? info.findings : [];
    const hasTruncated = blocked && findings.some((f) => f.code === 'N03');
    const hasOther = blocked && findings.some((f) => f.code !== 'N03');

    const settle = (value) => {
      if (done) return;
      done = true;
      resolve(value);
      modal.close();
    };

    const body = h('div', { class: 'confirm-body' });
    if (blocked) {
      body.append(h('div', {
        text: `本书有 ${findings.length || info.blocking || 0} 项硬伤，交付前需要修完整。`
      }));
      body.append(h('div', {
        class: 'warn-note',
        text: '硬伤指：写到一半没有下文、停在半句、场景没写完。系统只补结尾，不整章重写（省 token，也不改坏全文）。'
      }));
      if (info.repaired) {
        body.append(h('div', {
          style: { marginTop: '8px', fontSize: '12.5px', opacity: '0.85' },
          text: `本次导出已自动清理 ${info.repaired} 章标签/章题回显/章节号引用/排版残留，不用再重写这些章。`
        }));
      }
      if (findings.length) {
        const wrap = h('div', { style: { marginTop: '10px', maxHeight: '240px', overflow: 'auto' } });
        const list = h('ul', { style: { margin: '0', paddingLeft: '18px', lineHeight: '1.7', fontSize: '13px' } });
        findings.slice(0, 12).forEach((f) => {
          list.append(h('li', {
            text: `${f.location || ''} · ${f.name || ''}${f.detail ? '：' + f.detail : ''}`
          }));
        });
        wrap.append(list);
        body.append(wrap);
      }
    } else {
      body.append(h('div', {
        text: `已勾选「强制高分」：本书最终质量 ${fq} 分，低于达标线 ${pl} 分${below ? `（${below} 章未达标）` : ''}。`
      }));
      body.append(h('div', {
        class: 'warn-note',
        text: '重写到达标线：只改低于线下的章，改完自动重试导出。直接导原稿：取消强制高分，随时可以导出，导出后仍会显示低分提醒。'
      }));
      if (info.repaired) {
        body.append(h('div', {
          style: { marginTop: '8px', fontSize: '12.5px', opacity: '0.85' },
          text: `本次导出已自动清理 ${info.repaired} 章格式残留。`
        }));
      }
    }

    /* v4.36.0：先摆标尺，再谈问题。 */
    if (info.form_label || info.benchmark) {
      const yard = h('div', { style: { marginTop: '10px', fontSize: '12.5px', opacity: '0.85' } });
      if (info.form_label) {
        yard.append(h('div', { text: `验收口径：${info.form_label}（连载看每章留人与否，出版看整本是否立住）` }));
      }
      if (info.benchmark) {
        yard.append(h('div', { text: info.benchmark }));
      }
      body.append(yard);
    }

    const footer = h(
      'div',
      { style: { display: 'flex', gap: '8px', width: '100%', justifyContent: 'flex-end', flexWrap: 'wrap' } },
      h('button', { class: 'btn', type: 'button', text: '取消', on: { click: () => settle('') } }),
      ...(hasTruncated ? [h('button', {
        class: 'btn btn-primary',
        type: 'button',
        text: '补全截断章节并重试',
        on: { click: () => settle('finish') }
      })] : []),
      ...((!blocked || hasOther) ? [h('button', {
        class: 'btn',
        type: 'button',
        text: blocked ? '重写其他问题章节' : '重写到达标线',
        on: { click: () => settle('rewrite') }
      })] : []),
      h('button', {
        class: 'btn' + (hasTruncated ? '' : ' btn-primary'),
        type: 'button',
        text: blocked ? '强制导出原稿' : '取消强制高分，直接导原稿',
        dataset: { autofocus: '' },
        on: { click: () => settle('force') }
      })
    );

    const modal = openModal({
      title: blocked ? '有硬伤未修完' : '强制高分：尚未达标',
      body,
      footer,
      size: 'md',
      onClose: () => {
        if (!done) {
          done = true;
          resolve('');
        }
      }
    });
  });
}

export const api = {
  capabilities: () => request('/api/capabilities', { timeout: 8000 }),
  status: (key) => request('/api/status', { query: { key } }),
  pause: (key) => request('/api/pause', jsonBody({ key })),
  resume: (key) => request('/api/resume', jsonBody({ key })),
  /* v4.24.12：未完成章节直接用极速模式续写。mode='express' 切极速并开写，
     mode='standard' 只把开关切回标准（不启动写作）。 */
  expressWrite: (key, mode = 'express') => request('/api/express-write', jsonBody({ key, mode })),
  bookLive: (key) => request('/api/book-live', { query: { key }, timeout: 12000 }),

  library: (params = {}) => request('/api/library', { query: params }),
  /* 冷启动只有 key：用它解析作品属于哪种文体，再决定渲染哪套工作台。 */
  project: (key) => request(`/api/library/${enc(key)}`),
  favorite: (key, on) => request(`/api/library/${enc(key)}/favorite`, jsonBody({ on: Boolean(on) })),
  pin: (key, on) => request(`/api/library/${enc(key)}/pin`, jsonBody({ on: Boolean(on) })),
  /* 归档 = 收进作品库「归档」页；回收站 = 可恢复删除；purge 需作品名确认，不可逆。 */
  archive: (key, on) => request(`/api/library/${enc(key)}/archive`, jsonBody({ on: Boolean(on) })),
  trash: (key) => request(`/api/library/${enc(key)}/trash`, jsonBody({})),
  restore: (key) => request(`/api/library/${enc(key)}/restore`, jsonBody({})),
  purge: (key, confirm) => request(`/api/library/${enc(key)}/purge`, { method: 'DELETE', query: { confirm } }),
  rename: (key, name) => request(`/api/library/${enc(key)}/rename`, jsonBody({ name })),
  batch: (keys, action) => request('/api/library/batch', jsonBody({ keys, action })),

  chat: (payload) => request('/api/chat', { method: 'POST', body: payload, timeout: 180000 }),

  /* ---- 剧本/诗词/散文工作台（v2 原生渲染）----
     三套引擎各有接口面：剧本按文档名分路由，诗词/散文用 part 参数。 */
  scriptStatus: (key) => request('/api/script/status', { query: { key } }),
  scriptDoc: (tab, key) => request(`/api/script/${tab}`, { query: { key } }),
  /* 整剧预览：一次取回全部场次（未写的场 text 为空串）。
     mediumbench.js 一直在调 api.scriptPreview，但 api.js 里从来没定义过——
     和 onboarding 同一类问题：懒加载视图里的调用没人核对，点了就 TypeError。 */
  scriptPreview: (key) => request('/api/script/preview', { query: { key }, timeout: 60000 }),
  scriptWrite: (key, sceneNo = 0) => request('/api/script/write', jsonBody(sceneNo ? { key, sceneNo } : { key })),
  /* 单场正文与整本预览：预览一次取回全部场次（未写完的场 text 为空串）。 */
  scriptScene: (key, no) => request('/api/script/scene', { query: { key, no } }),
  scriptRevise: (key) => request('/api/script/revise', jsonBody({ key })),
  /* 世界观一致性体检 + 按设定重写违规场次（先落快照）。 */
  scriptCheck: (key) => request('/api/script/check', { ...jsonBody({ key }), timeout: 180000 }),
  scriptAudit: (key) => request('/api/script/audit', { ...jsonBody({ key }), timeout: 120000 }),
  scriptAuditGet: (key) => request('/api/script/audit', { query: { key } }),
  scriptStoryboard: (key) => request('/api/script/storyboard', { query: { key } }),
  thesisStatus: (key) => request('/api/thesis/status', { query: { key } }),
  thesisPart: (key, part) => request('/api/thesis/part', { query: { key, part } }),
  miniStatus: (key) => request('/api/mini/status', { query: { key } }),
  miniPart: (key, part) => request('/api/mini/part', { query: { key, part } }),
  aiGenerate: (payload) => request('/api/ai-generate', jsonBody(payload)),
  regenPlan: (payload) => request('/api/plan/regen', { ...jsonBody(payload), timeout: 30000 }),
  scriptStoryboardRun: (key, sceneNo) => request('/api/script/storyboard', { ...jsonBody({ key, sceneNo }), timeout: 20000 }),
  novelToDrama: (payload) => request('/api/novel-to-drama', { ...jsonBody(payload), timeout: 30000 }),
  scriptRewriteScenes: (key, sceneNos, instruction = '') =>
    request('/api/script/rewrite-scenes', { ...jsonBody({ key, sceneNos, instruction, force: true }), timeout: 600000 }),
  /* 通用副驾（剧本/诗词/散文）：讨论或定向改写；改写只回 diff，应用走 assistApply。 */
  assistStream: (payload, opts) => streamSSE('/api/assist/stream', payload, opts),
  assistApply: (payload) => request('/api/assist/apply', { ...jsonBody(payload), timeout: 60000 }),
  assistRestore: (payload) => request('/api/assist/restore', { ...jsonBody(payload), timeout: 60000 }),
  /* 对话历史 + 改稿记录（作品目录 .assist/ 留档） */
  assistHistory: (key, medium) => request('/api/assist/history', { query: { key, medium } }),

  /* 对话副驾：讨论或定向改写；改写只回 diff，应用走 assistApply。 */

  poetryStatus: (key) => request('/api/poetry/status', { query: { key } }),
  poetryPart: (key, part) => request('/api/poetry/part', { query: { key, part } }),
  poetryRecheck: (key) => request('/api/poetry/recheck', { ...jsonBody({ key }), timeout: 180000 }),

  proseStatus: (key) => request('/api/prose/status', { query: { key } }),
  prosePart: (key, part) => request('/api/prose/part', { query: { key, part } }),

  create: (payload) => request('/api/create', { method: 'POST', body: payload, timeout: 30000 }),
  /* v2.3 书名改名与候选：set 返回改名后的新 key；generate 同步调 LLM（10-40 秒）。 */
  title: {
    set: (key, title) => request('/api/title/set', { ...jsonBody({ key, title }), timeout: 60000 }),
    generate: (key, n = 3) => request('/api/title/generate', { ...jsonBody({ key, n }), timeout: 120000 }),
    candidates: (key) => request('/api/title/candidates', { query: { key } })
  },
  /* 全书一致性体检：同步返回 {ok, issues[str], at, scope}。 */
  audit: (key, scope = 'book') => request('/api/audit', { ...jsonBody({ key, scope }), timeout: 120000 }),

  settings: () => request('/api/settings'),
  saveSettings: (payload) => request('/api/settings', jsonBody(payload)),
  pennames: () => request('/api/pennames'),
  pennamesSave: (payload) => request('/api/pennames/save', jsonBody(payload)),
  pennamesDelete: (payload) => request('/api/pennames/delete', jsonBody(payload)),
  usage: (key = '') => request('/api/usage', { query: { key } }),

  providers: () => request('/api/providers'),
  addProvider: (payload) => request('/api/providers', jsonBody(payload)),
  updateProvider: (id, payload) => request(`/api/providers/${enc(id)}`, { method: 'PUT', body: payload }),
  removeProvider: (id) => request(`/api/providers/${enc(id)}`, { method: 'DELETE' }),
  setDefaultProvider: (id) => request(`/api/providers/${enc(id)}/default`, jsonBody({})),
  setProviderActive: (id, active) => request(`/api/providers/${enc(id)}/active`, jsonBody({ active })),
  testProvider: (id) => request(`/api/providers/${enc(id)}/test`, { ...jsonBody({ probe_chat: false }), timeout: 30000 }),
  modelOptions: () => request('/api/model_options'),

  mediums: () => request('/api/mediums'),
  /* 向导词表：题材/基调/视角/卖点/风格预设 + 平台 + 引擎词表。
     后端 /api/onboarding 一直存在；v4.21.1 清「死 API」时把它从客户端删了，
     而唯一调用方 views/wizard.js 是 `await import()` 懒加载的，静态扫描扫不到，
     于是被判成无用——新建作品弹窗当场 TypeError、正文全空（v4.23.1 修回）。
     结论：**懒加载模块里的调用，不能只靠首屏闭包扫描来判死**。 */
  onboarding: () => request('/api/onboarding'),
  learn: () => request('/api/learn'),
  styles: () => request('/api/styles'),
  distill: (payload) => request('/api/distill', { ...jsonBody(payload), timeout: 180000 }),

  plan: (key) => request('/api/plan', { query: { key }, timeout: 60000 }),
  planMulti: (payload) => request('/api/plan/multi', { ...jsonBody(payload), timeout: 600000 }),
  applyPlan: (key, proposalId, allowPast = false) =>
    request('/api/plan/apply', { ...jsonBody({ key, proposal_id: proposalId, allow_past: allowPast }), timeout: 60000 }),
  rejectPlan: (key, proposalId, note = '') =>
    request('/api/plan/reject', jsonBody({ key, proposal_id: proposalId, note })),

  state: (key, q = '') => request('/api/state', { query: { key, q }, timeout: 30000 }),

  references: (key) => request('/api/references', { query: { key } }),
  addRefText: (payload) => request('/api/references/text', { ...jsonBody(payload), timeout: 120000 }),
  addRefUrl: (payload) => request('/api/references/url', { ...jsonBody(payload), timeout: 120000 }),
  uploadRef: (form) => request('/api/references/upload', { method: 'POST', form, timeout: 180000 }),
  patchRef: (id, payload) => request(`/api/references/${enc(id)}`, { method: 'PATCH', body: payload }),
  deleteRef: (id) => request(`/api/references/${enc(id)}`, { method: 'DELETE' }),
  analyzeRef: (id) => request(`/api/references/${enc(id)}/analyze`, { ...jsonBody({}), timeout: 180000 }),
  searchRefs: (key, q, k = 6) => request('/api/references/search', { query: { key, q, k } }),

  feedback: (payload) => request('/api/feedback', jsonBody(payload)),
  feedbackList: (params = {}) => request('/api/feedback', { query: params }),
  skillsEvolution: (status = '') => request('/api/skills/evolution', { query: { status } }),
  /* v4.27.0：「越写越强」成长仪表（跨书逐章评分聚合） */
  skillGrowth: () => request('/api/skills/evolution/growth', { timeout: 30000 }),
  proposeSkill: (payload) => request('/api/skills/evolution/propose', { ...jsonBody(payload), timeout: 180000 }),
  evaluateSkill: (payload) => request('/api/skills/evolution/evaluate', { ...jsonBody(payload), timeout: 300000 }),
  promoteSkill: (id, force = false) =>
    request('/api/skills/evolution/promote', jsonBody({ id, force, approver: 'user' })),
  rejectSkill: (id, note = '') => request('/api/skills/evolution/reject', jsonBody({ id, note })),
  rollbackSkill: (name, version) => request('/api/skills/evolution/rollback', jsonBody({ name, version })),
  toggleSkill: (payload) => request('/api/skills/evolution/toggle', jsonBody(payload)),
  fixConsistency: (issueId, key) => request('/api/fix-consistency', jsonBody({ id: issueId, key })),
  fixConsistencyAll: (key) => request('/api/fix-consistency-all', jsonBody({ key })),
  fetchModels: (payload) => request('/api/providers/fetch-models', jsonBody(payload)),
  diagnostics: () => request('/api/diagnostics'),
  syslog: (params = {}) => request('/api/syslog', { query: params }),
  syslogClear: () => request('/api/syslog/clear', jsonBody({})),
  chatNote: (key, text, note) => request('/api/chat/note', jsonBody({ key, text, note })),
  chapterTokens: (key, no) => request('/api/chapter-tokens', { query: { key, no } }),
  consistencyAuditRun: (key) => request('/api/consistency-audit/run', { ...jsonBody({ key }), timeout: 30000 }),
  consistencyAudit: (key) => request('/api/consistency-audit', { query: { key } }),
  rewriteChapter: (key, no) => request('/api/rewrite', { ...jsonBody({ key, chapters: [no] }), timeout: 30000 }),
  expressToggle: (key, on) => request('/api/express-toggle', jsonBody({ key, on })),
  bookAgents: (key) => request('/api/book-agents', { query: { key } }),
  setBookAgents: (payload) => request('/api/book-agents', jsonBody(payload)),
  selfUpdate: (opts = {}) => request('/api/self-update', { ...jsonBody(opts && opts.force ? { force: true } : {}), timeout: 180000 }),
  restart: (opts = {}) => request('/api/restart', { ...jsonBody(opts && opts.force ? { force: true } : {}), timeout: 30000 }),
  branchBook: (key, chapter) => request('/api/branch', { ...jsonBody({ key, chapter }), timeout: 60000 }),
  chapterNamesBackfill: (key) => request('/api/chapter-names/backfill', { ...jsonBody({ key }), timeout: 20000 }),
  bookSkills: (key) => request('/api/book-skills', { query: { key } }),
  setBookSkills: (payload) => request('/api/book-skills', jsonBody(payload)),
  chatHistory: (key) => request(`/api/chat/history?key=${encodeURIComponent(key)}`),
  addAgent: (data) => request('/api/agents/add', jsonBody(data)),
  scoreBook: (key, force) => request('/api/score', { ...jsonBody({ key, force: !!force }), timeout: 120000 }),
  scoreProgress: (key) => request('/api/score/progress', { query: { key } }),
  rewriteParallel: (payload) => request('/api/rewrite-parallel', jsonBody(payload)),
  rewriteParallelProgress: (key) => request('/api/rewrite-parallel/progress', { query: { key } }),
  exportFinish: (payload) => request('/api/export/finish', jsonBody(payload)),
  chapterScores: (key) => request('/api/chapter-scores', { query: { key } }),

  /* 技能库（#/skills）：树、单文件、统计、本书命中与注入预览 */
  skillkitTree: (medium = '') => request('/api/skills/tree', { query: { medium } }),
  skillkitFile: (relpath) => request('/api/skills/file', { query: { path: relpath } }),
  skillkitStats: () => request('/api/skillkit/stats'),
  skillsApplicable: (key) => request('/api/skills/applicable', { query: { key } }),
  skillkitAdd: (payload) => request('/api/skillkit/add', { ...jsonBody(payload), timeout: 60000 }),
  skillkitDelete: (name) => request(`/api/skillkit/custom/${enc(name)}`, { method: 'DELETE' }),

  /* 多 Agent：岗位×模型×技能绑定 + 单书并行创作 */
  agents: () => request('/api/agents'),
  agentsSet: (payload) => request('/api/agents-set', jsonBody(payload)),
  agentsMaxGlobal: (n) => request('/api/agents-maxglobal', jsonBody({ n })),
  agentsSkills: (payload) => request('/api/agents-skills', jsonBody(payload)),
  /* v4.20：岗位启停（writer 不可停用）与删除自定义岗位 */
  agentsToggle: (payload) => request('/api/agents-toggle', jsonBody(payload)),
  agentsRemove: (name) => request('/api/agents/remove', jsonBody({ name })),
  /* v4.20：全局默认模型（default_provider + 其 default_model） */
  globalModelSet: (payload) => request('/api/global-model', jsonBody(payload)),
  parallelWrite: (payload) => request('/api/parallel-write', { ...jsonBody(payload), timeout: 60000 }),
  parallelLog: (key) => request('/api/parallel-log', { query: { key } }),
  jobs: (key = '') => request('/api/jobs', { query: { key } }),

  chapter: (key, n) => request('/api/chapter', { query: { key, n } }),
  saveChapter: (key, n, text, mode) => request('/api/chapter', { method: 'PUT', body: { key, n, text, mode }, timeout: 60000 }),
  chapterVersions: (key, n) => request('/api/chapter/versions', { query: { key, n } }),
  chapterDiff: (key, n, id) => request('/api/chapter/diff', { query: { key, n, id } }),
  restoreChapter: (key, n, id) => request('/api/chapter/restore', { ...jsonBody({ key, n, id }), timeout: 60000 }),

  /* v5.1：导出前只读交付清单——用户在弹窗里先看到“能不能交、差在哪”，
     不用点了导出才知道 409。 */
  deliveryStatus: (key) => request('/api/delivery-status', { query: { key }, timeout: 15000 }),

  exportUrl(key, fmt = 'docx', frm = 0, to = 0, force = 0, strictHigh = false, mode = '') {
    /* v4.27.3：frm/to 章节范围（0=不限），侧栏「导出」弹窗选章用
       v4.35.0：force=1 是「未放行也导出」的显式通道，由恢复弹窗触发
       v4.41.4：strict_high=1 = 作者勾选「强制高分」，须达达标线才导出 */
    return joinUrl('/api/export', {
      key, fmt,
      ...(frm || to ? { frm, to } : {}),
      ...(force ? { force: 1 } : {}),
      ...(strictHigh ? { strict_high: 1 } : {}),
      ...(mode ? { mode } : {})
    });
  },

  /* v4.31.0：安全下载——fetch + blob，服务端报错时抛 ApiError 走 toast；
     此前 <a href> 直跳下载地址，出错时整个窗口被导航到裸 JSON 错误页且无法返回
     （桌面版 webview 不支持 download 属性，必现）。 */
  async download(path, fallbackName = 'export') {
    if (IS_MOCK) {
      const blob = new Blob(['（演示模式）导出内容'], { type: 'text/plain;charset=utf-8' });
      triggerBlobDownload(blob, fallbackName);
      return;
    }
    const res = await fetch(joinUrl(path), { credentials: 'same-origin' });
    if (!res.ok) {
      let payload = null;
      try { payload = await res.json(); } catch { /* 非 JSON 错误体 */ }
      throw new ApiError(fieldMessage(payload, res.status), { status: res.status, payload });
    }
    const blob = await res.blob();
    const cd = res.headers.get('content-disposition') || '';
    let name = fallbackName;
    const star = cd.match(/filename\*=UTF-8''([^;]+)/i);
    if (star) { try { name = decodeURIComponent(star[1]); } catch { /* 保持回退名 */ } }
    else {
      const plain = cd.match(/filename="([^"]+)"/i);
      if (plain && plain[1]) name = plain[1];
    }
    triggerBlobDownload(blob, name);
  },

  /* v4.32.2：全系统「向外导出」的唯一入口。
     桌面端：POST /api/save → 服务端弹原生「存储」对话框选位置并写盘；
     网页端：执行调用方给的 fallback（fetch + blob 浏览器下载）。
     铁律：webview 里绝不把文件内容交给 blob / <a download> / window.open——
     那会导航到一个没有返回键的内容页（诊断包就是这样把用户困住的）。
     返回 { saved } | { cancelled } | fallback 的返回值（网页端）。 */
  async saveAny(kind, payload = {}, { fallback = null } = {}) {
    const inWebview = typeof window !== 'undefined' && window.pywebview !== undefined;
    if (inWebview || (await isDesktop())) {
      try {
        const r = await request('/api/save', {
          method: 'POST', body: { kind, ...payload }, timeout: 300000
        });
        if (r && r.saved) return r;   // v4.41.4：保留 warnings，导出后提示低分/硬伤情况
        if (r && r.cancelled) return { cancelled: true };
        if (inWebview && r && r.desktop === false) {
          throw new ApiError('桌面客户端未启用原生保存：请重启应用或更新到 v4.32.2 及以上', { status: 0, code: 'need_update' });
        }
      } catch (err) {
        // 旧服务端（v4.32.0/4.32.1）没有 /api/save → 404。作品导出还有
        // /api/export/save 可回落（同样弹原生对话框）；其余类型没有旧端点，
        // 在 webview 里只能提示升级，绝不降级成 blob（降级 = 又困在内容页）。
        if (kind === 'export' && err && err.status === 404) {
          const r0 = await request('/api/export/save', {
            method: 'POST', body: payload, timeout: 300000
          });
          if (r0 && r0.saved) return { saved: r0.saved };
          if (r0 && r0.cancelled) return { cancelled: true };
        }
        if (inWebview && (!err || err.status === 404 || err.code === 'need_update')) {
          throw new ApiError('当前桌面客户端版本较旧：请更新到 v4.32.2 及以上，导出即可弹出「存储」对话框选择保存位置', { status: 0, code: 'need_update' });
        }
        throw err;
      }
    }
    if (typeof fallback === 'function') return await fallback();
    return undefined;
  },

  /* v4.32.0 作品导出；v4.32.2 起统一委托 saveAny，行为不变。
     v4.35.0：被交付闸门/放行门禁拦下时不再直接抛错，而是弹「强制导出 /
     重写低评分章节」——四端（作品库右键、章节工作台、侧栏、剧本台）的导出
     调用点因此全部自动获得出口，不必各写一遍。 */
  async exportWork(key, fmt, { name = '', frm = 0, to = 0, force = false, strictHigh = false, mode = '', retried = false } = {}) {
    const payload = { key, fmt, frm, to, ...(force ? { force: 1 } : {}), ...(strictHigh ? { strict_high: 1 } : {}), ...(mode ? { mode } : {}) };
    try {
      const res = await this.saveAny('export', payload, {
        fallback: () => this.download(this.exportUrl(key, fmt, frm, to, force, strictHigh, mode),
                                      name ? `${name}.${fmt}` : 'export')
      });
      /* v4.41.4：默认导出原稿——评分不足只提醒，不阻断。 */
      if (res && Array.isArray(res.warnings) && res.warnings.length) {
        const { toast } = await import('./ui.js');
        toast(res.warnings.join(' '), { tone: 'warn', duration: 7000 });
      }
      return res;
    } catch (err) {
      const info = err && err.payload;
      const code = info && info.code;
      const blocked = code === 'not_ready';
      const recoverable = code === 'not_released' || code === 'not_ready';
      if (force || !recoverable) throw err;

      const choice = await offerExportRecovery(info, key, { strictHigh });
      if (choice === 'force') return this.exportWork(key, fmt, { name, frm, to, force: true, strictHigh: false, mode });
      if (choice === 'plain') return this.exportWork(key, fmt, { name, frm, to, force: true, strictHigh: false, mode });
      if (choice === 'finish' || choice === 'rewrite') {
        const { toast } = await import('./ui.js');
        const findings = Array.isArray(info.findings) ? info.findings : [];
        const _pick = (f) => {
          if (choice === 'finish') return f.code === 'N03';
          /* 硬伤分支：N03 只补结尾，交给 finish；这里只重写「其他问题章节」，
             绝不把截断章再整章重写一遍（那正是旧版反复失败的原因）。 */
          if (blocked) return f.code !== 'N03';
          return true;
        };
        const wanted = [...new Set(findings
          .filter(_pick)
          .map((f) => {
            const m = String(f.location || '').match(/第\s*(\d+)\s*章/);
            return m ? Number(m[1]) : null;
          })
          .filter((n) => Number.isFinite(n)))];
        if (blocked && choice === 'rewrite' && !wanted.length) {
          const { toast } = await import('./ui.js');
          toast('这些章都是半句截断，请点「补全截断章节并重试」——只补结尾，不整章重写。',
                { tone: 'warn', duration: 5600 });
          return { cancelled: true };
        }
        let r = null;
        try {
          r = choice === 'finish'
            ? await api.exportFinish({ key, chapters: wanted })
            : await api.rewriteParallel({
              key,
              ...(wanted.length ? { chapters: wanted } : {}),
              ...(info.pass_line ? { target: info.pass_line } : {})
            });
          toast((r && r.msg) || (choice === 'finish' ? '已开始补全截断章节' : '已开始重写相关问题章节'),
                { tone: 'success', duration: 5200 });
        } catch (err2) {
          toast((err2 && err2.message) || '启动修复失败，请稍后重试', { tone: 'danger', duration: 4600 });
          return { cancelled: true };
        }
        if (!retried) {
          const done = await waitBackgroundRewrite(key);
          if (done) {
            toast('修复任务已完成，正在重新检查并导出…', { tone: 'success', duration: 4200 });
            /* v4.41.4：强制高分路径重试时仍按「必须达标」检查；硬伤路径照常导原稿 */
            return this.exportWork(key, fmt, { name, frm, to, strictHigh, retried: true });
          }
          toast('修复仍在后台进行；完成后再次点导出即可，已修好的章节不会重复报错。',
                { tone: 'info', duration: 6000 });
        }
        return { cancelled: true };
      }
      /* 取消：调用方按 cancelled 静默，不再叠一层「导出失败」的红字 */
      return { cancelled: true };
    }
  },

  /* 版本与更新检查 */
  version: () => request('/api/version'),
  checkUpdate: () => request('/api/check-update', { timeout: 12000 }),

  /* 聊天 SSE：mock 模式模拟分段输出；真实模式走通用 streamSSE。 */
  async streamChat(payload, { onEvent, signal } = {}) {
    if (IS_MOCK) {
      const mock = await loadMock();
      try {
        return await mock.mockChatStream(payload, { onEvent, signal });
      } catch (err) {
        if (err && err.code === 'aborted') throw new ApiError('已取消', { code: 'aborted' });
        throw new ApiError((err && err.message) || '演示流式输出失败', { code: 'mock' });
      }
    }
    return streamSSE('/api/chat/stream', payload, { onEvent, signal });
  }
};

export function errorText(err, fallback = '操作失败，请稍后重试') {
  if (!err) return fallback;
  if (err instanceof ApiError) return err.message || fallback;
  if (typeof err === 'string') return err;
  return err.message || fallback;
}
