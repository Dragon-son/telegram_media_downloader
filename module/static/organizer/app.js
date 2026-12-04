/* Telegram Media Downloader — local, dependency-free management client. */
(() => {
  'use strict';

  const API = '/api/organizer';
  const POLL_MS = 8000;
  const RESTART_POLL_MS = 1000;
  const RESTART_TIMEOUT_MS = 120000;
  const PAGE_SIZE = 20;
  const ARCHIVE_SIZE = 24;
  const ARCHIVE_VERIFY_SIZE = 1000;
  const REDACTED = '[已隐藏，保持不变]';
  const $ = id => document.getElementById(id);
  const ICONS = {
    layers: ['M12 3 2 8l10 5 10-5-10-5Z', 'm2 12 10 5 10-5', 'm2 16 10 5 10-5'],
    overview: ['M3 3h7v7H3z', 'M14 3h7v7h-7z', 'M3 14h7v7H3z', 'M14 14h7v7h-7z'],
    radio: ['M12 11h.01', 'M8.5 7.5a5 5 0 0 0 0 7', 'M15.5 7.5a5 5 0 0 1 0 7', 'M5 4a10 10 0 0 0 0 14', 'M19 4a10 10 0 0 1 0 14', 'M12 12v9'],
    download: ['M12 3v12', 'm7 10 5 5 5-5', 'M4 16v5h16v-5'],
    archive: ['M3 4h18v4H3z', 'M5 8v13h14V8', 'M10 12h4'],
    code: ['m8 5-7 7 7 7', 'm16 5 7 7-7 7', 'm14 3-4 18'],
    settings: ['M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8Z', 'm9 3 1-2h4l1 2 2 1 2-1 2 3-1 2v3l1 2-2 3-2-1-2 1-1 2h-4l-1-2-2-1-2 1-2-3 1-2v-3L3 6l2-3 2 1 2-1Z'],
    terminal: ['M3 4h18v16H3z', 'm6 8 4 4-4 4', 'M13 16h5'],
    lock: ['M5 10h14v11H5z', 'M8 10V6a4 4 0 0 1 8 0v4', 'M12 15v2'],
    logout: ['M9 3H3v18h6', 'M9 12h12', 'm17 8 4 4-4 4'],
    menu: ['M3 5h18', 'M3 12h18', 'M3 19h18'],
    refresh: ['M20 7v5h-5', 'M4 17v-5h5', 'M6 7a7 7 0 0 1 12-2l2 2', 'M4 17l2 2a7 7 0 0 0 12-2'],
    plus: ['M12 5v14', 'M5 12h14'],
    close: ['m6 6 12 12', 'M6 18 18 6'],
    search: ['M10.5 3a7.5 7.5 0 1 0 0 15 7.5 7.5 0 0 0 0-15Z', 'm16 16 5 5'],
    pause: ['M8 4v16', 'M16 4v16'],
    play: ['m6 3 15 9-15 9V3Z'],
    check: ['m4 12 5 5L20 6'],
    save: ['M3 3h15l3 3v15H3V3Z', 'M7 3v6h9V3', 'M7 21v-8h10v8'],
    history: ['M3 3v6h6', 'M3 9a9 9 0 1 1 0 6', 'M12 7v5l3 2'],
    scan: ['M8 3H3v5', 'M16 3h5v5', 'M21 16v5h-5', 'M8 21H3v-5', 'M7 9h10', 'M7 13h10', 'M7 17h5'],
    activity: ['M2 12h5l3-9 4 18 3-9h5'],
    info: ['M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20Z', 'M12 11v6', 'M12 7h.01'],
    edit: ['m16 3 5 5-12 12-6 1 1-6L16 3Z', 'm13 6 5 5'],
    trash: ['M3 6h18', 'M9 6V3h6v3', 'M5 6l1 15h12l1-15', 'M10 10v7', 'M14 10v7'],
    file: ['M14 2H4v20h16V8l-6-6Z', 'M14 2v6h6', 'M8 13h8', 'M8 17h5'],
    image: ['M3 3h18v18H3z', 'm3 17 6-6 5 5 3-3 4 4', 'M15 7h.01'],
    warning: ['m12 3 10 18H2L12 3Z', 'M12 9v5', 'M12 17h.01'],
    chevron: ['m9 5 7 7-7 7'],
  };
  const PAGES = {
    overview: ['概览', 'OVERVIEW', '从消息到作品，查看工作空间的实时状态。'],
    channels: ['监听任务', 'SOURCES', '为群组与频道设置下载规则，按需整理或补采历史。'],
    downloads: ['下载队列', 'DOWNLOADS', '查看文件传输与处理进度，失败任务可单独重试。'],
    archives: ['归档作品', 'LIBRARY', '已完整发布的本地作品、作者与元数据。'],
    plugins: ['整理规则与插件设置', 'RULES', '编辑工作规则、管理规则版本，并独立保存插件包设置。'],
    settings: ['项目设置', 'PREFERENCES', '统一管理下载器配置，未修改的值保持不变。'],
    events: ['日志', 'ACTIVITY', '查看服务端实际记录的运行事件与错误。'],
  };
  const MEDIA = [['video', '视频'], ['photo', '照片'], ['document', '文档'], ['audio', '音频'], ['animation', '动画'], ['voice', '语音'], ['video_note', '视频消息'], ['sticker', '贴纸']];
  const JOB_LABELS = { queued: '排队中', running: '运行中', downloading: '下载中', organizing: '整理中', cancelling: '正在取消', cancelled: '已取消', completed: '已完成', skipped: '已跳过', failed: '失败', interrupted: '已中断', unknown: '未知状态' };
  const state = {
    authenticated: false, setup: false, csrf: '', status: null, page: 'overview',
    data: { channels: null, downloads: null, jobs: null, overviewJobs: null, archives: null, plugins: null, events: null },
    errors: {}, pending: {}, serial: {}, jobOffset: 0, jobStatus: '', archiveOffset: 0,
    plugin: null, pluginRequest: 0, pluginBusy: false, settings: null, settingsBusy: false, settingsDirty: false, settingsNeedsRecheck: false, settingsFields: [], restartBusy: false,
    channelId: null, backfillId: null, dialogBaseline: {}, pollTimer: null, refreshInFlight: false,
    packages: null, packageErrors: new Map(), packageRequest: 0, packageLoad: null, sessionEpoch: 0,
    archiveBusy: null, archiveActionBusy: null, archiveDetailKey: null, expandedGroups: new Set(), retryPending: new Set(), cancelPending: new Set(),
    channelPluginOptions: {}, channelSourceRecord: {}, channelOptionsOwner: '', channelSingleDrafts: new Map(),
    channelRules: [], channelRuleDrafts: new Map(), channelRoutingMode: 'single', channelHasMultiDraft: false, channelPreviewEpoch: 0,
    packageSettings: null, packageEditor: null, packageEditorError: '', packageSettingsBusy: false,
    archiveQuery: { q: '', search_field: 'all', sort: 'archived_at', direction: 'desc', source_types: [], source_ids: [], plugin_ids: [], rule_ids: [], plugin_filters: {} },
    archiveOptions: null, archiveOptionsSerial: 0, archiveDebounce: null,
    archiveTasks: [], archiveTaskSerial: 0, archiveCollectionBusy: false,
    archiveTaskWatch: new Map(), archiveTaskCompleting: new Set(), archiveTaskStatusError: '', archiveTaskReadbackError: '',
  };
  const packageAssetLoads = new Map();

  function isObject(value) { return value !== null && typeof value === 'object' && !Array.isArray(value); }
  function own(object, key) { return Object.prototype.hasOwnProperty.call(object, key); }
  function printable(value, fallback = '—') {
    if (value === null || value === undefined || value === '') return fallback;
    return typeof value === 'object' ? JSON.stringify(value) : String(value);
  }
  function assertSafeKeys(value) {
    if (!value || typeof value !== 'object') return value;
    for (const key of Object.keys(value)) {
      if (['__proto__', 'prototype', 'constructor'].includes(key)) throw new Error(`不支持的 JSON 键：${key}`);
      assertSafeKeys(value[key]);
    }
    return value;
  }
  function parseObject(text, label = 'JSON') {
    let value;
    try { value = JSON.parse(text); } catch (error) { throw new Error(`${label} 格式错误：${error.message}`); }
    if (!isObject(value)) throw new Error(`${label} 必须是 JSON 对象，而不是数组或空值。`);
    return assertSafeKeys(value);
  }
  function parseList(value) { return String(value || '').split(/[,，\n]/).map(item => item.trim()).filter(Boolean); }
  function deepEqual(a, b) {
    if (a === b) return true;
    if (Array.isArray(a) && Array.isArray(b)) return a.length === b.length && a.every((v, i) => deepEqual(v, b[i]));
    if (!isObject(a) || !isObject(b)) return false;
    const keys = Object.keys(a);
    return keys.length === Object.keys(b).length && keys.every(key => own(b, key) && deepEqual(a[key], b[key]));
  }
  function getPath(object, path) { return path.split('.').reduce((v, key) => isObject(v) && own(v, key) ? v[key] : undefined, object); }
  function setPath(object, path, value) {
    const keys = path.split('.');
    assertSafeKeys(Object.fromEntries(keys.map(key => [key, null])));
    let target = object;
    keys.slice(0, -1).forEach(key => { if (!isObject(target[key])) target[key] = {}; target = target[key]; });
    target[keys[keys.length - 1]] = value;
  }
  function isSecretPath(path, configured = []) {
    return configured.some(name => path === name || path.startsWith(`${name}.`)) || /password|passwd|pwd|secret|token|api_hash|credential|private_key|access_key|session_string|session_key|authorization|cookie/i.test(path) || path.split('.').some(key => ['key', 'session', 'api_key'].includes(key.toLowerCase()));
  }
  function isMasked(value) {
    return typeof value === 'string' && (/^(\*{3,}|•{3,}|<redacted>|\[REDACTED\]|\*+REDACTED\*+)$/i.test(value) || value === REDACTED);
  }
  function containsHidden(value) {
    if (isMasked(value)) return true;
    if (Array.isArray(value)) return value.some(containsHidden);
    return isObject(value) && Object.values(value).some(containsHidden);
  }
  function redactSettings(value, configured = [], path = '') {
    if (isSecretPath(path, configured) || isMasked(value)) return value === '' || value === null ? '' : REDACTED;
    if (Array.isArray(value)) return value.map((v, i) => redactSettings(v, configured, path ? `${path}.${i}` : String(i)));
    if (!isObject(value)) return value;
    const result = {};
    for (const [key, child] of Object.entries(assertSafeKeys(value))) {
      if (!path && key === 'chat') continue;
      result[key] = redactSettings(child, configured, path ? `${path}.${key}` : key);
    }
    return result;
  }
  function settingsDiff(before, after, configured = [], path = '') {
    assertSafeKeys(after);
    const result = {};
    for (const [key, value] of Object.entries(after)) {
      const fullPath = path ? `${path}.${key}` : key;
      if (!path && (key === 'chat' || key === 'revision')) {
        if (!deepEqual(before[key], value)) throw new Error(`${key} 不能在高级 JSON 中修改。`);
        continue;
      }
      if (isSecretPath(fullPath, configured) || isMasked(before[key])) {
        if (!deepEqual(value, before[key]) && value !== '' && value !== null && !isMasked(value)) throw new Error(`${fullPath} 是敏感字段，请使用密码输入框设置新值。`);
        continue;
      }
      if (isMasked(value)) continue;
      if (containsHidden(before[key]) && !deepEqual(before[key], value) && (Array.isArray(before[key]) || !isObject(value))) throw new Error(`${fullPath} 含隐藏值，不能整体替换或删除。请只修改可见的非敏感子字段。`);
      if (isObject(value)) {
        const nested = settingsDiff(isObject(before[key]) ? before[key] : {}, value, configured, fullPath);
        if (Object.keys(nested).length) result[key] = nested;
      } else if (!deepEqual(before[key], value)) {
        // Arrays containing a redaction cannot safely be replaced atomically.
        if (Array.isArray(value) && JSON.stringify(value).includes(REDACTED)) throw new Error(`${fullPath} 含隐藏值，不能整体替换。请保留该数组。`);
        result[key] = value;
      }
    }
    return result;
  }
  function safePosterURL(value, origin) {
    if (typeof value !== 'string' || !value) return null;
    try {
      const url = new URL(value, origin);
      if (url.origin !== origin || !/^\/api\/organizer\/archives\/[^/]+\/\d+\/poster$/.test(url.pathname)) return null;
      return url.href;
    } catch (_) { return null; }
  }
  function safeTelegramURL(value) {
    if (typeof value !== 'string' || !value || value.length > 4096) return null;
    try {
      const url = new URL(value);
      if (url.protocol !== 'https:' || !['t.me', 'telegram.me'].includes(url.hostname.toLowerCase())
          || url.username || url.password || url.port || !url.pathname.startsWith('/')) return null;
      return url.href;
    } catch (_) { return null; }
  }
  async function decodeResponse(response) {
    let text;
    try { text = await response.text(); } catch (_) { throw new Error('无法读取服务端响应，请重试。'); }
    let body;
    try { body = text ? JSON.parse(text) : {}; } catch (_) {
      const error = new Error(`API 返回了非 JSON 内容（HTTP ${response.status}），请检查管理服务路由。`);
      error.status = response.status;
      throw error;
    }
    if (!isObject(body)) throw new Error('API 响应不符合约定：需要 JSON envelope 对象。');
    if (!response.ok || own(body, 'error')) {
      const error = new Error(printable(body.error || body.message, `请求失败（HTTP ${response.status}）`));
      error.status = response.status;
      throw error;
    }
    return body;
  }
  async function api(path, options = {}) {
    const method = options.method || 'GET';
    const headers = { Accept: 'application/json' };
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 25000);
    if (method !== 'GET') {
      headers['Content-Type'] = 'application/json';
      if (state.csrf) headers['X-CSRF-Token'] = state.csrf;
      else if (!path.startsWith('/auth/')) { clearTimeout(timer); throw new Error('缺少 CSRF 令牌，请刷新页面后重新登录。'); }
    }
    try {
      const response = await fetch(`${API}${path}`, {
        method, headers, credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
        ...(method !== 'GET' ? { body: JSON.stringify(options.body || {}) } : {}),
      });
      const body = await decodeResponse(response);
      if (options.expectedStatus !== undefined && response.status !== options.expectedStatus) throw new Error(`请求返回 HTTP ${response.status}，预期 HTTP ${options.expectedStatus}。`);
      return body;
    } catch (error) {
      if (error.status === 401 && state.authenticated) expireSession();
      if (error.name === 'AbortError' || error instanceof TypeError) {
        const failure = new Error(error.name === 'AbortError' ? '请求超时，服务端可能仍在处理。请刷新记录确认后再重试。' : '无法连接管理 API，请检查网络或管理服务是否可用。');
        failure.retryable = true;
        throw failure;
      }
      throw error;
    } finally { clearTimeout(timer); }
  }

  function validPackageId(value) { return typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(value); }
  function validatePackageDescriptor(value) {
    if (!isObject(value) || !validPackageId(value.id) || typeof value.name !== 'string'
        || value.api_version !== 1 || value.schema_version !== 1 || !isObject(value.assets)
        || !Array.isArray(value.assets.scripts) || !Array.isArray(value.assets.styles)) {
      throw new Error('插件包描述缺少有效 ID、兼容版本或 allowlisted 资源列表。');
    }
    for (const asset of [...value.assets.scripts, ...value.assets.styles]) packageAssetURL(value.id, asset);
    return value;
  }
  function packageAssetURL(id, value) {
    if (typeof value !== 'string' || value.length > 2048) throw new Error('插件包资源 URL 无效。');
    const url = new URL(value, location.origin);
    const prefix = `${API}/plugin-packages/${id}/assets/`;
    const relative = url.pathname.startsWith(prefix) ? url.pathname.slice(prefix.length) : '';
    if (url.origin !== location.origin || !relative || url.search || url.hash || url.username || url.password
        || !/^[A-Za-z0-9][A-Za-z0-9_.-]*(?:\/[A-Za-z0-9][A-Za-z0-9_.-]*)*$/.test(relative)) {
      throw new Error('插件包资源不在同源 allowlist 路径内。');
    }
    return url.href;
  }
  function loadPackageAsset(url, kind) {
    const key = `${kind}:${url}`;
    if (packageAssetLoads.has(key)) return packageAssetLoads.get(key);
    const promise = new Promise((resolve, reject) => {
      const node = document.createElement(kind === 'script' ? 'script' : 'link');
      if (kind === 'script') { node.src = url; node.async = false; }
      else { node.rel = 'stylesheet'; node.href = url; }
      node.onload = () => resolve();
      node.onerror = () => { node.remove(); reject(new Error(`插件包 ${kind === 'script' ? '脚本' : '样式'}加载失败。`)); };
      document.head.append(node);
    }).catch(error => { packageAssetLoads.delete(key); throw error; });
    packageAssetLoads.set(key, promise);
    return promise;
  }
  async function loadPackageUI(descriptor, epoch) {
    const id = descriptor.id;
    try {
      await Promise.all(descriptor.assets.styles.map(url => loadPackageAsset(packageAssetURL(id, url), 'style')));
      for (const source of descriptor.assets.scripts) await loadPackageAsset(packageAssetURL(id, source), 'script');
      if (epoch !== state.sessionEpoch || !state.authenticated) return;
      state.packageErrors.delete(id);
    } catch (error) {
      if (epoch === state.sessionEpoch && state.authenticated) state.packageErrors.set(id, error.message || '插件包资源加载失败。');
    }
  }
  async function loadPackages() {
    if (!state.authenticated) return [];
    if (Array.isArray(state.packages)) return state.packages;
    if (state.packageLoad) return state.packageLoad;
    const request = ++state.packageRequest, epoch = state.sessionEpoch;
    state.packageLoad = (async () => {
      try {
        const response = await api('/plugin-packages');
        if (!Array.isArray(response.packages)) throw new Error('插件包 API 缺少 packages 数组。');
        const descriptors = [], seen = new Set();
        for (const raw of response.packages) {
          try {
            const descriptor = validatePackageDescriptor(raw);
            if (seen.has(descriptor.id)) throw new Error('插件包 ID 重复。');
            seen.add(descriptor.id); descriptors.push(descriptor);
          } catch (error) {
            if (raw && validPackageId(raw.id)) state.packageErrors.set(raw.id, error.message);
          }
        }
        if (request !== state.packageRequest || epoch !== state.sessionEpoch || !state.authenticated) return [];
        state.packages = descriptors;
        await Promise.all(descriptors.map(descriptor => loadPackageUI(descriptor, epoch)));
        return descriptors;
      } catch (error) {
        if (request === state.packageRequest && epoch === state.sessionEpoch && state.authenticated) {
          state.packageErrors.set('*', error.message || '插件包列表读取失败。');
          state.packages = [];
        }
        return [];
      } finally {
        if (request === state.packageRequest) state.packageLoad = null;
      }
    })();
    return state.packageLoad;
  }
  function packageFor(id) { return (state.packages || []).find(item => item.id === id) || null; }
  function rulePackageId(value) {
    const record = isObject(value) ? value : (collection('plugins') || []).find(item => item.id === value) || { id: value };
    if (own(record, 'package_id')) return typeof record.package_id === 'string' ? record.package_id : '';
    return packageFor(record.id)?.id || '';
  }
  function packageForRule(id) { return packageFor(rulePackageId(id)); }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }
  function icon(name) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('class', 'icon');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    for (const d of ICONS[name] || ICONS.file) {
      const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      path.setAttribute('d', d);
      svg.append(path);
    }
    return svg;
  }
  function button(label, iconName, action, className = 'button') {
    const node = el('button', className);
    node.type = 'button';
    if (iconName) node.append(icon(iconName));
    if (label) node.append(el('span', '', label));
    node.addEventListener('click', () => action(node));
    return node;
  }
  function iconButton(label, name, action, extra = '') {
    const node = button('', name, action, `icon-button ${extra}`);
    node.setAttribute('aria-label', label);
    node.title = label;
    return node;
  }
  function setText(id, value) { $(id).textContent = printable(value); }
  function formError(id, message) { const node = $(id); node.textContent = message || ''; node.hidden = !message; }
  function toast(message, danger = false, { transient = false } = {}) {
    const node = el('div', `toast${danger ? ' danger' : ''}`);
    node.setAttribute('role', danger ? 'alert' : 'status');
    node.append(icon(danger ? 'warning' : 'check'), el('span', '', message));
    if (!transient) node.append(iconButton('关闭通知', 'close', () => node.remove()));
    $(transient ? 'task-toasts' : 'toasts').append(node);
    if (!danger || transient) setTimeout(() => node.remove(), 6500);
  }
  async function run(node, work, errorId) {
    if (node && node.disabled) return;
    if (errorId) formError(errorId, '');
    const spinner = el('span', 'spinner button-spinner');
    spinner.setAttribute('aria-hidden', 'true');
    if (node) { node.disabled = true; node.setAttribute('aria-busy', 'true'); node.prepend(spinner); }
    try { return await work(); } catch (error) {
      const message = error.message || String(error);
      if (errorId) {
        formError(errorId, message);
        if ($(errorId).closest('[hidden]')) toast(message, true);
        else $(errorId).scrollIntoView({ block: 'nearest' });
      }
      else toast(message, true);
      return undefined;
    } finally {
      spinner.remove();
      if (node) { node.disabled = false; node.removeAttribute('aria-busy'); }
      if (node && node.id === 'download-toggle') renderDownloadState();
    }
  }
  function loading(target, label = '正在读取实时数据…') {
    const node = el('div', 'loading-state');
    node.setAttribute('role', 'status');
    node.append(el('span', 'spinner'), el('span', '', label));
    target.replaceChildren(node);
  }
  function empty(target, title, description, name = 'archive', action) {
    const node = el('div', 'empty-state');
    node.append(icon(name), el('h3', '', title), el('p', '', description));
    if (action) node.append(action);
    target.replaceChildren(node);
  }
  function badge(label, tone = 'neutral') { return el('span', `badge ${tone}`, label); }
  function jobBadge(value) {
    const tone = ['completed', 'cancelled'].includes(value) ? 'success' : ['failed', 'interrupted'].includes(value) ? 'danger' : ['queued', 'skipped', 'unknown'].includes(value) ? 'neutral' : 'accent';
    return badge(JOB_LABELS[value] || printable(value, '未知状态'), tone);
  }
  function formatTime(value) {
    if (value === undefined || value === null || value === '') return '—';
    const date = new Date(typeof value === 'number' && value < 1e12 ? value * 1000 : value);
    if (Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
  }
  function formatBytes(value) {
    if (value === null || value === undefined || value === '') return '—';
    if (!Number.isFinite(Number(value))) return String(value);
    const bytes = Math.max(0, Number(value));
    if (bytes < 1024) return `${bytes.toFixed(0)} B`;
    const units = ['KiB', 'MiB', 'GiB', 'TiB'];
    const level = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)) - 1, units.length - 1);
    return `${(bytes / (1024 ** (level + 1))).toFixed(1)} ${units[level]}`;
  }
  function formatSpeed(value) { return typeof value === 'number' ? `${formatBytes(value)}/s` : printable(value); }
  function collection(key) { return state.data[key] && state.data[key][key === 'overviewJobs' ? 'jobs' : key]; }
  function resourcePath(key) {
    if (key === 'overviewJobs') return `/jobs?${new URLSearchParams({ status: '', limit: 5, offset: 0 })}`;
    if (key === 'jobs') return `/jobs?${new URLSearchParams({ group_by: 'message', status: state.jobStatus, limit: PAGE_SIZE, offset: state.jobOffset })}`;
    if (key === 'archives') return `/archives?${archiveQueryParams(state.page === 'archives' ? state.archiveQuery : {}, ARCHIVE_SIZE, state.page === 'archives' ? state.archiveOffset : 0)}`;
    return `/${key}`;
  }
  function validateCollection(key, body) {
    if (key === 'overviewJobs') {
      if (body.group_by === 'message') throw new Error('概览需要平铺任务，不能将消息组总数当作任务总数。');
      key = 'jobs';
    }
    if (!Array.isArray(body[key])) throw new Error(`API /${key} 缺少 ${key} 数组，不能显示实际数据。`);
    if (body[key].some(item => !isObject(item))) throw new Error(`API /${key} 数组含无效记录，无法按合同渲染。`);
    if (['channels', 'plugins', 'jobs'].includes(key) && body[key].some(item => item.id === undefined || item.id === null || item.id === '')) throw new Error(`API /${key} 记录缺少稳定 ID。`);
    if (key === 'archives' && body.archives.some(item => typeof item.archive_id !== 'string' || !item.archive_id)) throw new Error('API /archives 记录缺少稳定 archive_id。');
    if (['jobs', 'archives'].includes(key) && (!Number.isInteger(body.total) || body.total < body[key].length)) throw new Error(`API /${key} 的 total 与数据不一致。`);
    const groups = key === 'jobs' && body.group_by === 'message' ? body.jobs : key === 'downloads' && own(body, 'message_groups') ? body.message_groups : null;
    if (groups !== null || key === 'downloads' && own(body, 'message_groups')) {
      if (!Array.isArray(groups) || groups.some(group => !isObject(group) || !group.id || !Array.isArray(group.files) || group.files.some(file => !isObject(file)) || (key === 'jobs' && (!Array.isArray(group.jobs) || group.jobs.some(job => !isObject(job) || !job.id))) || ((key === 'jobs' || key === 'downloads') && own(group, 'cancellable_job_ids') && (!Array.isArray(group.cancellable_job_ids) || group.cancellable_job_ids.some(id => id === null || id === undefined || id === ''))) || ((key === 'jobs' || key === 'downloads') && own(group, 'cancelling_job_ids') && (!Array.isArray(group.cancelling_job_ids) || group.cancelling_job_ids.some(id => id === null || id === undefined || id === ''))))) throw new Error('消息队列分组缺少稳定 ID、文件或真实子任务数组。');
    }
    return body;
  }
  async function loadResource(key, { strict = false } = {}) {
    // A deletion owns archive readback until reconciliation completes. Older
    // in-flight GETs are invalidated when it starts, including manual refreshes.
    if (key === 'archives' && (state.archiveBusy || state.archiveActionBusy)) return null;
    const serial = (state.serial[key] || 0) + 1;
    state.serial[key] = serial;
    state.pending[key] = true;
    if (!state.data[key]) renderResource(key);
    try {
      let body = validateCollection(key, await api(resourcePath(key)));
      if (serial !== state.serial[key]) return null;
      if (key === 'archives' && state.page === 'archives' && state.archiveOffset >= body.total && state.archiveOffset > 0) {
        state.archiveOffset = body.total ? Math.floor((body.total - 1) / ARCHIVE_SIZE) * ARCHIVE_SIZE : 0;
        body = validateCollection(key, await api(resourcePath(key)));
        if (serial !== state.serial[key]) return null;
      }
      state.data[key] = body;
      delete state.errors[key];
      return body;
    } catch (error) {
      if (serial === state.serial[key]) state.errors[key] = error.message;
      if (strict) throw error;
      return null;
    } finally {
      if (serial === state.serial[key]) { state.pending[key] = false; renderResource(key); }
    }
  }
  function resourceReady(key, target) {
    if (state.errors[key]) {
      const node = el('div', 'resource-error');
      node.setAttribute('role', 'alert');
      node.append(el('p', '', `读取失败：${state.errors[key]}`), button('重新读取', 'refresh', node => run(node, () => loadResource(key, { strict: true }))));
      target.replaceChildren(node);
      return false;
    }
    if (!state.data[key]) { loading(target); return false; }
    return true;
  }
  function renderResource(key) {
    if (key === 'channels') renderChannels();
    if (key === 'downloads') renderDownloads();
    if (key === 'jobs') renderJobs();
    if (key === 'archives') renderArchives();
    if (key === 'plugins') renderPlugins();
    if (key === 'events') renderEvents();
    if (state.page === 'overview') renderOverview();
  }
  function definition(target, items) {
    const dl = el('dl');
    for (const [label, value] of items) {
      const row = el('div', 'definition-row');
      row.append(el('dt', '', label));
      const dd = el('dd');
      if (value instanceof Node) dd.append(value); else dd.textContent = printable(value);
      row.append(dd); dl.append(row);
    }
    target.replaceChildren(dl);
  }

  function showAuth(message = '') {
    document.querySelectorAll('dialog[open]').forEach(dialog => dialog.close());
    closeMenu();
    $('boot').hidden = true; $('app').hidden = true; $('auth').hidden = false;
    $('setup-token-field').hidden = !state.setup;
    $('password-confirm-field').hidden = !state.setup;
    $('setup-token').required = state.setup;
    $('auth-password-confirm').required = state.setup;
    $('auth-password').minLength = state.setup ? 12 : 1;
    $('auth-password').autocomplete = state.setup ? 'new-password' : 'current-password';
    setText('auth-kicker', state.setup ? '首次初始化' : '安全访问');
    setText('auth-title', state.setup ? '建立安全的管理入口' : '登录媒体工作台');
    setText('auth-description', state.setup ? '使用本机私有令牌设置管理密码，建议至少 12 位。' : '使用项目配置的管理密码登录。');
    setText('auth-submit', state.setup ? '完成初始化并登录' : '登录');
    formError('auth-error', message);
    stopPoll();
  }
  function expireSession() {
    state.authenticated = false; state.csrf = ''; state.sessionEpoch += 1;
    state.packageRequest += 1; state.packageLoad = null; state.packages = null; state.packageErrors.clear();
    state.archiveOptionsSerial += 1;
    clearTimeout(state.archiveDebounce); state.archiveOptions = null; state.archiveTasks = [];
    resetArchiveTaskTracking();
    document.querySelectorAll('dialog[open]').forEach(dialog => dialog.close());
    showAuth('会话已过期，请重新登录。此标签页的未保存草稿仍保留。');
  }
  async function refreshStatus() {
    const body = await api('/status');
    if (typeof body.authenticated !== 'boolean') throw new Error('API /status 缺少 authenticated，无法确认安全会话。');
    state.status = body;
    const wasAuthenticated = state.authenticated;
    state.authenticated = body.authenticated;
    if (state.authenticated !== wasAuthenticated) {
      state.sessionEpoch += 1; state.packageRequest += 1; state.packageLoad = null;
      state.packages = null; state.packageErrors.clear();
      resetArchiveTaskTracking();
    }
    state.setup = body.setup_required === true;
    if (typeof body.csrf_token === 'string') state.csrf = body.csrf_token;
    if (!state.authenticated) { showAuth(state.settingsNeedsRecheck ? '管理凭据已提交，请用新密码登录。登录后将重新读取设置以确认结果。' : ''); return false; }
    $('global-error').hidden = true;
    renderStatus();
    return true;
  }
  function renderStatus() {
    const runtime = state.status && state.status.runtime || {};
    const offline = runtime.mode === 'offline';
    const connected = runtime.connected === true;
    setText('runtime-label', offline ? '离线模式' : connected ? 'Telegram 已连接' : 'Telegram 未连接');
    setText('runtime-mode', runtime.mode ? `运行模式 · ${runtime.mode}` : '管理服务可用');
    $('runtime-dot').className = `status-dot ${connected && !offline ? 'connected' : 'offline'}`;
    const notice = $('runtime-notice');
    notice.hidden = connected && !offline;
    notice.className = 'notice';
    notice.textContent = offline ? '当前为离线管理模式：可管理配置和脚本，但不会连接 Telegram，监听与历史补采不会实际执行。' : 'Telegram 当前未连接。可以管理规则与配置；监听、下载和补采需等待运行端连接，页面不会将其显示为已监听。';
    renderDownloadState();
    if (state.page === 'overview') renderOverview();
  }
  async function bootstrap() {
    $('boot').hidden = false; $('boot-retry').hidden = true;
    setText('boot-message', '正在确认安全会话…');
    try {
      if (!(await refreshStatus())) return;
      await loadPackages();
      if (state.settingsNeedsRecheck) {
        await loadSettings(); state.settingsNeedsRecheck = false;
        toast('管理会话已恢复，已重新读取脱敏设置，请确认配置。');
      }
      $('auth').hidden = true; $('app').hidden = false; $('boot').hidden = true;
      activatePage(routeFromHash(), false);
      await refreshPage();
    } catch (error) {
      if (state.authenticated) { $('boot').hidden = true; $('app').hidden = false; showGlobalError(error); }
      else { setText('boot-message', error.message); $('boot-retry').hidden = false; }
    } finally { if (state.authenticated) schedulePoll(); }
  }
  function routeFromHash() { const route = location.hash.slice(1); return own(PAGES, route) ? route : 'overview'; }
  function activatePage(page, refresh = true) {
    state.page = own(PAGES, page) ? page : 'overview';
    const [title, kicker, description] = PAGES[state.page];
    document.title = `${title} · 媒体工作台`;
    setText('page-title', title); setText('breadcrumb-current', title); setText('page-kicker', `工作空间 / ${kicker}`); setText('page-description', description);
    document.querySelectorAll('[data-view]').forEach(node => { node.hidden = node.dataset.view !== state.page; });
    document.querySelectorAll('#navigation [data-page]').forEach(node => { if (node.dataset.page === state.page) node.setAttribute('aria-current', 'page'); else node.removeAttribute('aria-current'); });
    $('page-actions').replaceChildren();
    if (['overview', 'channels'].includes(state.page)) $('page-actions').append(button('新增监听任务', 'plus', node => run(node, () => openChannel())));
    if (state.page === 'plugins') $('page-actions').append(button('新增规则', 'plus', () => newPlugin()));
    closeMenu();
    if (refresh && state.authenticated) $('main').focus({ preventScroll: true });
    if (state.page === 'overview') renderOverview();
    if (refresh && state.authenticated) void refreshPage();
  }
  function showGlobalError(error) {
    $('global-error').textContent = `同步失败：${error.message || error}。已显示的数据可能不是最新状态。`;
    $('global-error').hidden = false;
  }
  async function refreshPage({ explicit = false } = {}) {
    if (!state.authenticated || document.hidden) return;
    const page = state.page;
    await loadPackages();
    if (!state.authenticated || state.page !== page) return;
    const resources = { overview: ['channels', 'downloads', 'overviewJobs', 'archives', 'events'], channels: ['channels', 'plugins'], downloads: ['downloads', 'jobs'], archives: ['archives'], plugins: ['plugins'], settings: [], events: ['events'] }[page];
    const work = resources.map(key => loadResource(key));
    if (page === 'archives') work.push(loadArchiveOptions());
    if (page === 'archives' || state.archiveTaskWatch.size) work.push(loadArchiveTasks());
    if (page === 'settings' && !state.settingsBusy && (!state.settings || explicit)) {
      if (!state.settingsDirty || window.confirm('重新读取会丢弃未保存的设置，是否继续？')) work.push(loadSettings());
    }
    await Promise.all(work);
    if (page === 'plugins' && !state.plugin && collection('plugins') && collection('plugins').length) await run(null, () => selectPlugin(collection('plugins')[0].id));
    if (state.authenticated && page === state.page) setText('sync-label', resources.some(key => state.errors[key]) ? '部分同步失败' : `已同步 ${new Date().toLocaleTimeString('zh-CN', { hour12: false })}`);
  }
  function stopPoll() { clearTimeout(state.pollTimer); state.pollTimer = null; }
  function schedulePoll() {
    stopPoll();
    if (!state.authenticated || document.hidden) return;
    state.pollTimer = setTimeout(async () => {
      if (state.refreshInFlight || document.hidden) { schedulePoll(); return; }
      state.refreshInFlight = true;
      try { if (await refreshStatus()) await refreshPage(); } catch (error) { showGlobalError(error); }
      finally { state.refreshInFlight = false; schedulePoll(); }
    }, POLL_MS);
  }
  function syncMenuAccessibility() {
    const mobile = window.matchMedia('(max-width: 720px)').matches;
    const open = mobile && $('sidebar').classList.contains('is-open');
    $('sidebar').inert = mobile && !open;
    $('sidebar').setAttribute('aria-hidden', String(mobile && !open));
    document.querySelector('.workspace').inert = open;
    if (!mobile) { $('sidebar-scrim').hidden = true; $('menu-toggle').setAttribute('aria-expanded', 'false'); }
  }
  function closeMenu() { $('sidebar').classList.remove('is-open'); $('sidebar-scrim').hidden = true; $('menu-toggle').setAttribute('aria-expanded', 'false'); syncMenuAccessibility(); }
  function openMenu() { $('sidebar').classList.add('is-open'); $('sidebar-scrim').hidden = false; $('menu-toggle').setAttribute('aria-expanded', 'true'); syncMenuAccessibility(); const link = $('navigation').querySelector('[aria-current="page"]'); if (link) link.focus(); }

  function renderOverview() {
    const channels = state.errors.channels ? null : collection('channels');
    const jobs = state.errors.overviewJobs ? null : state.data.overviewJobs;
    const archives = state.errors.archives ? null : state.data.archives;
    const downloads = state.errors.downloads ? null : state.data.downloads;
    const stats = [
      ['监听任务', channels ? channels.length : '—', channels ? `${channels.filter(channel => channel.enabled).length} 个已启用 · 实际监听以运行端为准` : '等待来源数据', 'radio'],
      ['处理任务', jobs ? jobs.total : '—', '包含已完成、排队与失败任务', 'layers'],
      ['已归档作品', archives ? (archives.unfiltered_total ?? archives.total) : '—', '仅统计完整发布的作品', 'archive'],
      ['下载速度', downloads ? formatSpeed(downloads.download_speed) : '—', '来自原下载器的实时传输', 'download'],
    ];
    $('overview-stats').replaceChildren(...stats.map(([label, value, note, name]) => {
      const card = el('div', 'stat-card'); const heading = el('div', 'stat-label');
      heading.append(el('span', '', label), icon(name)); card.append(heading, el('div', 'stat-value', value), el('p', 'stat-note', note)); return card;
    }));
    if (resourceReady('overviewJobs', $('overview-jobs'))) {
      const rows = collection('overviewJobs');
      if (!rows.length) empty($('overview-jobs'), '还没有处理任务', '新消息或手动历史补采入队后，会在这里显示进度。', 'layers');
      else $('overview-jobs').replaceChildren(...rows.slice(0, 5).map(job => jobRow(job, true)));
    }
    const runtime = state.status && state.status.runtime || {};
    definition($('overview-runtime'), [
      ['Telegram', badge(runtime.connected === true && runtime.mode !== 'offline' ? '已连接' : '未连接', runtime.connected === true && runtime.mode !== 'offline' ? 'success' : 'warning')],
      ['运行模式', runtime.mode], ['下载状态', downloadStateLabel()],
      ['监听状态', runtime.listening === true ? '运行端报告正在监听' : runtime.listening === false ? '未监听' : '由运行端报告'],
      ['运行说明', runtime.message || runtime.reason || runtime.error || '—'],
    ]);
    if (resourceReady('events', $('overview-events'))) {
      const events = collection('events');
      if (!events.length) empty($('overview-events'), '暂无运行动态', '服务端尚未记录事件。', 'activity');
      else $('overview-events').replaceChildren(...events.slice(0, 4).map(eventRow));
    }
  }

  function channelTitle(channel) { return printable(channel.title || channel.chat_title || channel.chat_id, '未命名来源'); }
  function renderChannels() {
    const target = $('channels-list');
    if (!resourceReady('channels', target)) return;
    const channels = collection('channels');
    setText('nav-channel-count', channels.length);
    const query = $('channel-search').value.trim().toLocaleLowerCase();
    const filtered = channels.filter(item => `${channelTitle(item)} ${printable(item.chat_id, '')} ${printable(item.id, '')}`.toLocaleLowerCase().includes(query));
    setText('channel-summary', query ? `显示 ${filtered.length} / ${channels.length} 个任务` : `${channels.length} 个任务`);
    if (!filtered.length) { empty(target, query ? '没有匹配的监听任务' : '添加第一个消息来源', query ? '试试其他名称、群组 ID 或链接。' : '支持群组和频道；整理插件可选，默认保留普通下载。', 'radio', !query ? button('新增监听任务', 'plus', node => run(node, () => openChannel())) : null); return; }
    target.replaceChildren(...filtered.map(channel => {
      const card = el('article', 'task-card'); const main = el('div'); const heading = el('div', 'task-card-title');
      const symbol = el('span', 'source-icon'); symbol.append(icon('radio'));
      heading.append(symbol, el('h3', '', channelTitle(channel)), badge(channel.enabled ? '已启用' : '已停用', channel.enabled ? 'success' : 'neutral'));
      const meta = el('div', 'task-meta');
      const plugin = (collection('plugins') || []).find(item => item.id === channel.organizer);
      meta.append(el('span', 'mono', printable(channel.chat_id)), el('span', '', channel.listen ? '监听已配置' : '不监听新消息'), el('span', '', channel.organizer ? `整理：${plugin ? plugin.name : channel.organizer}` : '不整理 · 普通下载'));
      main.append(heading, meta);
      const details = [];
      if (channel.routing_mode === 'first_match') details.push(`首命中：${(channel.organizer_rules || []).map(rule => `${rule.plugin_id}${rule.enabled ? '' : '（停用）'}`).join(' → ')}；未匹配不下载`);
      else if (channel.organizer) details.push(Array.isArray(channel.authors) && channel.authors.length ? `作者：${channel.authors.join('、')}` : '白名单：不限已识别作者；作者要求由规则决定');
      if (channel.output_dir) details.push(`目录：${channel.output_dir}`);
      if (Array.isArray(channel.media_types) && channel.media_types.length) details.push(`媒体：${channel.media_types.join(' / ')}`);
      if (details.length) main.append(el('p', 'task-detail', details.join(' · ')));
      const actions = el('div', 'task-actions');
      actions.append(button(channel.enabled ? '停用' : '启用', channel.enabled ? 'pause' : 'play', node => run(node, () => updateChannelFlag(channel, 'enabled', !channel.enabled)), 'button small'), button(channel.listen ? '关闭监听' : '启用监听', 'radio', node => run(node, () => updateChannelFlag(channel, 'listen', !channel.listen)), 'button small'), button('历史补采', 'history', () => openBackfill(channel), 'button small'), iconButton('编辑任务', 'edit', node => run(node, () => openChannel(channel))), iconButton('删除任务', 'trash', node => run(node, () => deleteChannel(channel))));
      card.append(main, actions); return card;
    }));
  }
  function fillPluginSelect(selected = '') {
    const select = $('channel-plugin');
    const options = [new Option('不整理 · 普通下载', '')];
    for (const plugin of collection('plugins') || []) options.push(new Option(`${plugin.name || plugin.id} · 规则版本 v${plugin.version}`, plugin.id));
    if (selected && !options.some(option => option.value === selected)) options.push(new Option(`${selected}（当前插件未在列表中）`, selected));
    select.replaceChildren(...options); select.value = selected; syncChannelPlugin();
  }
  function channelFields(pluginId) {
    const descriptor = packageForRule(pluginId);
    return descriptor && Array.isArray(descriptor.channel_fields) ? descriptor.channel_fields : [];
  }
  function renderChannelPluginFields(pluginId, channel = {}, target = $('channel-plugin-fields'), idPrefix = 'channel-plugin-field') {
    target.replaceChildren();
    const fields = channelFields(pluginId);
    const packageError = state.packageErrors.get(rulePackageId(pluginId));
    if (!fields.length) {
      target.hidden = true;
      if (pluginId && packageError) {
        target.hidden = false;
        target.append(el('p', 'field-help full-span', `此插件包界面不可用：${packageError}。其余任务字段仍可编辑。`));
      }
      return;
    }
    target.hidden = false;
    for (const [index, field] of fields.entries()) {
      if (!isObject(field) || typeof field.key !== 'string' || !/^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(field.key)
          || ['__proto__', 'prototype', 'constructor'].includes(field.key) || typeof field.label !== 'string') continue;
      const fieldType = field.type;
      if (!['select', 'text', 'number', 'checkbox', 'textarea'].includes(fieldType)) continue;
      const wrapper = el('div', 'field full-span');
      const id = `${idPrefix}-${index}`;
      const label = el('label', '', field.label); label.htmlFor = id;
      const savedOptions = isObject(channel.plugin_options) ? channel.plugin_options : {};
      let value = own(savedOptions, field.key) ? savedOptions[field.key] : undefined;
      if (value === undefined && typeof field.legacy_key === 'string' && own(channel, field.legacy_key)) value = channel[field.legacy_key];
      if (value === undefined) value = field.default;
      let input;
      if (fieldType === 'select') {
        input = el('select');
        const choices = Array.isArray(field.options) ? field.options : [];
        for (const option of choices) {
          if (!isObject(option) || !['string', 'number'].includes(typeof option.value) || typeof option.label !== 'string') continue;
          input.append(new Option(option.label, String(option.value)));
        }
        if (value !== undefined && value !== null && !choices.some(option => isObject(option) && String(option.value) === String(value))) {
          input.append(new Option(`${String(value)}（当前值）`, String(value)));
        }
        if (value !== undefined && value !== null) input.value = String(value);
      } else if (fieldType === 'textarea') {
        input = el('textarea'); input.rows = 3; input.value = value === undefined || value === null ? '' : String(value);
      } else {
        input = el('input');
        if (fieldType === 'checkbox') { input.type = 'checkbox'; input.checked = value === true; }
        else { input.type = fieldType; input.value = value === undefined || value === null ? '' : String(value); }
      }
      input.id = id; input.dataset.channelFieldKey = field.key;
      if (fieldType === 'checkbox') label.append(input);
      wrapper.append(label, ...(fieldType === 'checkbox' ? [] : [input]));
      if (typeof field.help === 'string' && field.help) wrapper.append(el('p', 'field-help', field.help));
      target.append(wrapper);
    }
  }
  function syncChannelPlugin() {
    const active = !!$('channel-plugin').value;
    $('channel-authors').disabled = !active;
    const pluginId = $('channel-plugin').value;
    if (state.channelOptionsOwner !== pluginId) {
      const previous = state.channelOptionsOwner;
      state.channelSingleDrafts.set(previous, { plugin_options: channelPluginOptions(previous), authors: $('channel-authors').value });
      const draft = state.channelSingleDrafts.get(pluginId);
      state.channelPluginOptions = draft ? { ...draft.plugin_options } : {};
      state.channelSourceRecord = {};
      $('channel-authors').value = draft ? draft.authors : '';
      state.channelOptionsOwner = pluginId;
    }
    renderChannelPluginFields(pluginId, { ...state.channelSourceRecord, plugin_options: state.channelPluginOptions });
    const descriptor = packageForRule(pluginId);
    setText('channel-plugin-help', active ? descriptor && descriptor.author_help || '先检查完整媒体组；作者白名单留空不限制已识别作者，作者是否必需由规则决定。' : '不整理时沿用原下载逻辑，作者白名单不参与过滤。');
  }
  function channelPluginOptions(pluginId = $('channel-plugin').value, target = $('channel-plugin-fields'), baseline = state.channelPluginOptions) {
    const result = isObject(baseline) ? { ...baseline } : {};
    for (const field of channelFields(pluginId)) {
      if (!isObject(field) || typeof field.key !== 'string') continue;
      const input = [...target.querySelectorAll('[data-channel-field-key]')]
        .find(node => node.dataset.channelFieldKey === field.key);
      if (!input) continue;
      if (field.type === 'checkbox') result[field.key] = input.checked;
      else if (field.type === 'number') {
        if (input.value === '') { result[field.key] = ''; continue; }
        const value = Number(input.value);
        if (!Number.isFinite(value)) throw new Error(`${field.label || field.key} 必须是有效数字。`);
        result[field.key] = value;
      } else result[field.key] = input.value;
    }
    return result;
  }
  function channelRoutingAction(action) {
    try { action(); formError('channel-error', ''); }
    catch (error) { formError('channel-error', error.message); $('channel-error').focus(); }
    state.channelPreviewEpoch++; setText('channel-route-result', '');
  }
  function collectChannelRules() {
    for (const card of $('channel-rules').querySelectorAll('[data-route-card]')) {
      const rule = state.channelRules.find(item => item.id === card.dataset.routeCard);
      if (!rule) continue;
      rule.enabled = card.querySelector('[data-route-enabled]').checked;
      rule.authors = parseList(card.querySelector('[data-route-authors]').value);
      rule.plugin_options = channelPluginOptions(rule.plugin_id, card.querySelector('[data-route-fields]'), rule.plugin_options);
      state.channelRuleDrafts.set(rule.plugin_id, { authors: [...rule.authors], plugin_options: { ...rule.plugin_options } });
    }
  }
  function renderChannelRules(focusId = null, focusAction = null) {
    const cards = state.channelRules.map((rule, index) => {
      const card = el('article', 'routing-rule'); card.dataset.routeCard = rule.id;
      const heading = el('div', 'routing-rule-heading'); heading.append(el('h4', '', `优先级 ${index + 1}`));
      const controls = el('div', 'routing-rule-actions');
      for (const [direction, label, disabled] of [['up', '上移', index === 0], ['down', '下移', index === state.channelRules.length - 1]]) {
        const move = button(label, null, () => channelRoutingAction(() => {
          collectChannelRules(); const next = index + (direction === 'up' ? -1 : 1);
          [state.channelRules[index], state.channelRules[next]] = [state.channelRules[next], state.channelRules[index]];
          renderChannelRules(rule.id, direction);
        }), 'button small');
        move.dataset.routeMove = direction; move.disabled = disabled; move.setAttribute('aria-label', `${label}规则 ${rule.plugin_id}`); controls.append(move);
      }
      const remove = button('移除', 'trash', () => channelRoutingAction(() => {
        collectChannelRules(); state.channelRules = state.channelRules.filter(item => item.id !== rule.id); renderChannelRules();
      }), 'button small'); remove.dataset.routeRemove = ''; controls.append(remove); heading.append(controls);
      const fields = el('div', 'form-grid'); const selectorField = el('div', 'field full-span');
      const label = el('label', '', '整理规则'); const selector = el('select'); selector.id = `route-${rule.id}-plugin`; label.htmlFor = selector.id; selector.dataset.routePlugin = '';
      const plugins = collection('plugins') || [];
      for (const plugin of plugins) {
        const option = new Option(`${plugin.name || plugin.id} · v${plugin.version}${plugin.supports_match ? '' : '（无 match）'}`, plugin.id);
        option.disabled = state.channelRules.some(other => other.id !== rule.id && other.plugin_id === plugin.id); selector.append(option);
      }
      if (!plugins.some(plugin => plugin.id === rule.plugin_id)) selector.append(new Option(`${rule.plugin_id}（当前规则不可用）`, rule.plugin_id));
      selector.value = rule.plugin_id;
      selector.addEventListener('change', () => channelRoutingAction(() => {
        const selected = selector.value; collectChannelRules();
        if (state.channelRules.some(other => other.id !== rule.id && other.plugin_id === selected)) throw new Error('同一规则不能重复添加。');
        const draft = state.channelRuleDrafts.get(selected);
        rule.plugin_id = selected; rule.authors = draft ? [...draft.authors] : []; rule.plugin_options = draft ? { ...draft.plugin_options } : {};
        renderChannelRules(rule.id, 'plugin');
      }));
      selectorField.append(label, selector); fields.append(selectorField);
      const enabledLabel = el('label', 'check-label'); const enabled = el('input'); enabled.type = 'checkbox'; enabled.checked = rule.enabled; enabled.dataset.routeEnabled = ''; enabledLabel.append(enabled, el('span', '', '启用此规则')); fields.append(enabledLabel);
      const authorField = el('div', 'field full-span'); const authorLabel = el('label', '', '此规则的作者白名单');
      const authorInput = el('textarea'); authorInput.rows = 2; authorInput.id = `route-${rule.id}-authors`; authorInput.dataset.routeAuthors = ''; authorInput.value = rule.authors.join('\n'); authorLabel.htmlFor = authorInput.id;
      const descriptor = packageForRule(rule.plugin_id);
      const help = el('p', 'field-help', descriptor && descriptor.author_help || '留空不限制已识别作者；是否必须识别作者由规则决定。只匹配作者行，不使用发送者或任意标签。');
      help.id = `route-${rule.id}-help`; authorInput.setAttribute('aria-describedby', help.id); authorField.append(authorLabel, authorInput, help); fields.append(authorField);
      const options = el('div', 'form-grid full-span'); options.dataset.routeFields = '';
      renderChannelPluginFields(rule.plugin_id, rule, options, `route-${rule.id}-field`); fields.append(options);
      const plugin = plugins.find(item => item.id === rule.plugin_id);
      if (!plugin || plugin.supports_match !== true) fields.append(el('p', 'form-error full-span', '这条规则没有可用的显式 match；启用后不能保存为多规则分流。'));
      card.append(heading, fields); return card;
    });
    $('channel-rules').replaceChildren(...cards);
    $('channel-add-rule').disabled = state.channelRules.length >= 8 || !(collection('plugins') || []).some(plugin => !state.channelRules.some(rule => rule.plugin_id === plugin.id));
    if (focusId) {
      const card = cards.find(item => item.dataset.routeCard === focusId);
      const target = card && (focusAction === 'plugin' ? card.querySelector('[data-route-plugin]') : card.querySelector(`[data-route-move="${focusAction}"]`));
      if (target && !target.disabled) target.focus(); else if (card) card.querySelector('[data-route-plugin]').focus();
    }
  }
  function addChannelRule() {
    collectChannelRules(); if (state.channelRules.length >= 8) throw new Error('最多添加 8 条规则。');
    const plugin = (collection('plugins') || []).find(item => item.supports_match === true && !state.channelRules.some(rule => rule.plugin_id === item.id))
      || (collection('plugins') || []).find(item => !state.channelRules.some(rule => rule.plugin_id === item.id));
    if (!plugin) throw new Error('没有可添加的规则；同一规则不能重复使用。');
    const draft = state.channelRuleDrafts.get(plugin.id);
    const randomId = Array.from(window.crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2, '0')).join('');
    const rule = { id: `route_${randomId}`, plugin_id: plugin.id, enabled: true,
      authors: draft ? [...draft.authors] : [], plugin_options: draft ? { ...draft.plugin_options } : {} };
    state.channelRules.push(rule); renderChannelRules(rule.id, 'plugin');
  }
  function syncChannelRouting(capture = true) {
    if (capture && state.channelRoutingMode === 'first_match') collectChannelRules();
    if (capture && state.channelRoutingMode === 'single' && $('channel-plugin').value) state.channelPluginOptions = channelPluginOptions();
    const multiple = $('channel-routing-mode').value === 'first_match';
    if (multiple && !state.channelHasMultiDraft && $('channel-plugin').value && state.channelRoutingMode === 'single') {
      const plugin = $('channel-plugin').value;
      const original = (state.channelSourceRecord.organizer_rules || []).find(rule => rule.plugin_id === plugin);
      state.channelRules = [{ id: original && original.id || `legacy-${plugin}`, plugin_id: plugin, enabled: true, authors: parseList($('channel-authors').value), plugin_options: channelPluginOptions() }];
    }
    if (multiple) state.channelHasMultiDraft = true;
    state.channelRoutingMode = multiple ? 'first_match' : 'single';
    $('channel-ordered-rules').hidden = !multiple; $('channel-single-plugin').hidden = multiple; $('channel-single-authors').hidden = multiple;
    if (multiple) { $('channel-plugin-fields').hidden = true; renderChannelRules(); }
    else syncChannelPlugin();
  }
  function validateChannelRouting(payload) {
    if (payload.routing_mode !== 'first_match') return;
    if (!payload.organizer_rules.length || payload.organizer_rules.length > 8) throw new Error('多规则分流需要选择 1–8 条规则；未匹配不会普通下载。');
    if (new Set(payload.organizer_rules.map(rule => rule.plugin_id)).size !== payload.organizer_rules.length) throw new Error('同一规则不能重复添加。');
    for (const rule of payload.organizer_rules) if (rule.enabled && !(collection('plugins') || []).some(plugin => plugin.id === rule.plugin_id && plugin.supports_match === true)) throw new Error(`规则 ${rule.plugin_id} 不支持 match，请先升级规则或停用该项。`);
  }
  async function previewChannelRouting() {
    const channel = channelPayload(); validateChannelRouting(channel);
    let media;
    try { media = JSON.parse($('channel-preview-media').value || '[]'); } catch (_error) { throw new Error('媒体元数据必须是 JSON 数组。'); }
    if (!Array.isArray(media) || media.length > 100) throw new Error('预览媒体必须是最多 100 项的 JSON 数组。');
    const epoch = ++state.channelPreviewEpoch; setText('channel-route-result', '正在检查已保存规则…');
    let result;
    try { result = await api('/routing/preview', { method: 'POST', body: { channel, message: { chat_id: channel.chat_id || 'preview', message_id: 'preview', caption: $('channel-preview-caption').value, media } } }); }
    catch (error) {
      if (epoch !== state.channelPreviewEpoch || !$('channel-dialog').open) return;
      setText('channel-route-result', '预览失败，未能作出路由决定。'); throw error;
    }
    if (epoch !== state.channelPreviewEpoch || !$('channel-dialog').open) return;
    if (!['matched', 'unmatched', 'rejected', 'filtered'].includes(result.status)) throw new Error('服务端返回了未知路由状态。');
    const lines = [`状态：${result.status} · ${result.reason || ''}`];
    if (result.plugin_id) lines.push(`规则：${result.plugin_id} · v${result.plugin_version || '?'}`);
    if (result.metadata && result.metadata.author) lines.push(`作者：${result.metadata.author}`);
    for (const item of result.trace || []) lines.push(`${item.plugin_id || item.rule_id || ''} → ${item.status}：${item.reason || ''}`);
    setText('channel-route-result', lines.join('\n'));
  }
  function channelPayload() {
    const multiple = $('channel-routing-mode').value === 'first_match';
    if (multiple) collectChannelRules();
    const organizer = multiple ? state.channelRules[0] && state.channelRules[0].plugin_id || '' : $('channel-plugin').value;
    const pluginOptions = multiple ? state.channelRules[0] && state.channelRules[0].plugin_options || {} : organizer ? channelPluginOptions() : {};
    const authors = multiple ? state.channelRules[0] && state.channelRules[0].authors || [] : parseList($('channel-authors').value);
    const original = (state.channelSourceRecord.organizer_rules || []).find(rule => rule.plugin_id === organizer);
    const selectedRules = multiple ? state.channelRules.map(rule => ({ ...rule, authors: [...rule.authors], plugin_options: { ...rule.plugin_options } }))
      : organizer ? [{ id: original && original.id || `legacy-${organizer}`, plugin_id: organizer, enabled: true, authors, plugin_options: pluginOptions }] : [];
    return { chat_id: $('channel-chat').value.trim(), title: $('channel-title').value.trim(), enabled: $('channel-enabled').checked, listen: $('channel-listen').checked,
      routing_mode: multiple ? 'first_match' : 'single', organizer_rules: selectedRules, organizer, ...(organizer ? { plugin_options: pluginOptions } : {}), authors,
      output_dir: $('channel-output').value.trim(), download_filter: $('channel-filter').value, media_types: [...$('channel-media').querySelectorAll('input:checked')].map(node => node.value) };
  }
  async function openChannel(channel = null) {
    await loadPackages();
    if (!state.data.plugins || state.errors.plugins) await loadResource('plugins', { strict: true });
    if (!state.authenticated) throw new Error('会话已失效，请重新登录。');
    state.channelId = channel ? String(channel.id) : null;
    setText('channel-dialog-title', channel ? '编辑监听任务' : '新增监听任务');
    $('channel-chat').value = channel ? printable(channel.chat_id, '') : '';
    $('channel-title').value = channel ? printable(channel.title, '') : '';
    $('channel-enabled').checked = channel ? !!channel.enabled : true;
    $('channel-listen').checked = channel ? !!channel.listen : true;
    $('channel-authors').value = channel && Array.isArray(channel.authors) ? channel.authors.join('\n') : '';
    $('channel-output').value = channel ? printable(channel.output_dir, '') : '';
    $('channel-filter').value = channel ? printable(channel.download_filter, '') : '';
    const types = channel && Array.isArray(channel.media_types) ? channel.media_types : [];
    const available = [...MEDIA, ...types.filter(value => !MEDIA.some(([key]) => key === value)).map(value => [value, value])];
    $('channel-media').replaceChildren(...available.map(([key, label]) => {
      const node = el('label', 'check-label'); const checkbox = el('input'); checkbox.type = 'checkbox'; checkbox.value = key; checkbox.checked = types.includes(key); node.append(checkbox, el('span', '', label)); return node;
    }));
    state.channelPluginOptions = isObject(channel && channel.plugin_options) ? { ...channel.plugin_options } : {};
    state.channelSourceRecord = channel || {};
    state.channelOptionsOwner = channel && channel.organizer || '';
    state.channelSingleDrafts = new Map(); state.channelRuleDrafts = new Map(); state.channelPreviewEpoch++;
    state.channelRules = channel && Array.isArray(channel.organizer_rules) ? channel.organizer_rules.map(rule => ({ id: rule.id, plugin_id: rule.plugin_id, enabled: rule.enabled !== false, authors: [...(rule.authors || [])], plugin_options: { ...(rule.plugin_options || {}) } })) : [];
    $('channel-routing-mode').value = channel && channel.routing_mode === 'first_match' ? 'first_match' : 'single';
    state.channelRoutingMode = $('channel-routing-mode').value;
    state.channelHasMultiDraft = state.channelRoutingMode === 'first_match';
    fillPluginSelect(channel && channel.organizer || '');
    syncChannelPlugin();
    syncChannelRouting(false);
    $('channel-preview-caption').value = ''; $('channel-preview-media').value = '[]'; setText('channel-route-result', '');
    formError('channel-error', ''); state.dialogBaseline['channel-dialog'] = JSON.stringify(channelPayload());
    $('channel-dialog').showModal();
  }
  async function verifyChannel(id, expected) {
    const body = await loadResource('channels', { strict: true });
    const channel = body.channels.find(item => String(item.id) === String(id));
    if (!channel) throw new Error('保存请求已返回，但重新读取时未找到该稳定任务 ID。请刷新确认。');
    for (const [key, value] of Object.entries(expected)) {
      if (['enabled', 'listen', 'organizer'].includes(key) && !deepEqual(channel[key] || (key === 'organizer' ? '' : false), value)) throw new Error(`任务字段 ${key} 的读回值不一致，请刷新确认。`);
      if (key === 'plugin_options' && !deepEqual(channel.plugin_options || {}, value)) throw new Error('任务字段 plugin_options 的读回值不一致，请刷新确认。');
      if (['routing_mode', 'organizer_rules'].includes(key) && !deepEqual(channel[key], value)) throw new Error(`任务字段 ${key} 的读回值不一致，请刷新确认。`);
    }
    return channel;
  }
  async function updateChannelFlag(channel, key, value) {
    await api(`/channels/${encodeURIComponent(channel.id)}`, { method: 'PUT', body: { [key]: value } });
    await verifyChannel(channel.id, { [key]: value });
    toast(key === 'listen' ? value ? '监听规则已启用；实际连接状态以运行端为准。' : '已关闭新消息监听。' : value ? '任务已启用。' : '任务已停用。');
  }
  async function saveChannel() {
    const payload = channelPayload();
    validateChannelRouting(payload);
    if (!payload.chat_id) throw new Error('请填写群组 / 频道 ID 或链接。');
    const id = state.channelId;
    const result = await api(id ? `/channels/${encodeURIComponent(id)}` : '/channels', { method: id ? 'PUT' : 'POST', body: payload });
    const record = isObject(result.channel) ? result.channel : result;
    let saved;
    if (id || record.id !== undefined) saved = await verifyChannel(id || record.id, payload);
    else {
      const body = await loadResource('channels', { strict: true });
      saved = body.channels.find(item => String(item.chat_id) === payload.chat_id);
      if (!saved) throw new Error('创建请求已返回，但来源列表中未找到该任务，请刷新确认。');
    }
    state.dialogBaseline['channel-dialog'] = JSON.stringify(channelPayload());
    $('channel-dialog').close(); toast(`已保存「${channelTitle(saved)}」。新任务不会自动扫描历史。`);
  }
  async function deleteChannel(channel) {
    if (!window.confirm(`删除「${channelTitle(channel)}」的监听配置？\n已下载文件与归档作品不会被删除。`)) return;
    await api(`/channels/${encodeURIComponent(channel.id)}`, { method: 'DELETE' });
    const body = await loadResource('channels', { strict: true });
    if (body.channels.some(item => String(item.id) === String(channel.id))) throw new Error('删除请求已返回，但列表仍包含此任务，请刷新确认。');
    toast('已删除监听配置，保留已下载文件。');
  }
  function backfillSnapshot() { return ['backfill-start', 'backfill-end', 'backfill-date-start', 'backfill-date-end', 'backfill-limit'].map(id => $(id).value).join('|'); }
  function openBackfill(channel) {
    state.backfillId = String(channel.id); $('backfill-form').reset();
    setText('backfill-channel', channelTitle(channel)); formError('backfill-error', '');
    state.dialogBaseline['backfill-dialog'] = backfillSnapshot(); $('backfill-dialog').showModal();
  }
  function optionalInteger(value, label) {
    if (!value) return undefined;
    const number = Number(value);
    if (!Number.isSafeInteger(number) || number < 1) throw new Error(`${label} 必须是大于 0 的安全整数。`);
    return number;
  }
  async function saveBackfill() {
    const body = {};
    const start = optionalInteger($('backfill-start').value, '起始消息 ID');
    const end = optionalInteger($('backfill-end').value, '结束消息 ID');
    if (start !== undefined) body.start_id = start;
    if (end !== undefined) body.end_id = end;
    if (start !== undefined && end !== undefined && start > end) throw new Error('起始消息 ID 不能大于结束消息 ID。');
    if ($('backfill-date-start').value) body.date_start = new Date(`${$('backfill-date-start').value}T00:00:00`).toISOString();
    if ($('backfill-date-end').value) body.date_end = new Date(`${$('backfill-date-end').value}T23:59:59.999`).toISOString();
    if (body.date_start && body.date_end && body.date_start > body.date_end) throw new Error('起始日期不能晚于结束日期。');
    if (!Object.keys(body).length) throw new Error('至少填写一项消息 ID 或日期边界。');
    body.limit = optionalInteger($('backfill-limit').value, '采集上限');
    if (!body.limit || body.limit > 10000) throw new Error('采集上限需在 1–10000 之间。');
    const result = await api(`/channels/${encodeURIComponent(state.backfillId)}/backfill`, { method: 'POST', body });
    state.jobOffset = 0; state.jobStatus = ''; $('job-status').value = '';
    const jobs = await loadResource('jobs', { strict: true });
    const record = result.job || result;
    const id = record.id || record.job_id;
    if (!jobs || id !== undefined && !jobs.jobs.some(item => (jobs.group_by === 'message' ? item.jobs : [item]).some(child => String(child.id || child.job_id) === String(id)))) throw new Error(`补采已返回任务 ${id}，但当前队列未读到它。请刷新队列确认，不要重复提交。`);
    if (id === undefined) throw new Error('补采接口未返回持久化任务 ID，无法确认提交结果。请检查队列。');
    $('backfill-dialog').close(); toast(`补采任务已入队 · ${id}。离线模式下不会执行。`);
  }

  function currentDownloadState() { return state.data.downloads && (state.data.downloads.state || state.data.downloads.download_state) || state.status && state.status.download_state; }
  function downloadStateLabel() {
    const value = currentDownloadState();
    return ({ pause: '已暂停', continue: '允许下载', offline: '离线 · 不执行下载', disconnected: '连接已断开', unknown: '运行端状态未知' })[value] || printable(value, '未报告');
  }
  function renderDownloadState() {
    const value = currentDownloadState();
    setText('download-state-label', downloadStateLabel());
    const node = $('download-toggle');
    node.disabled = !['pause', 'continue'].includes(value);
    node.replaceChildren(icon(value === 'pause' ? 'play' : 'pause'), el('span', '', value === 'pause' ? '继续下载' : value === 'continue' ? '暂停下载' : value === 'offline' ? '离线不可控制' : value === 'disconnected' ? '等待运行端连接' : '状态未报告'));
  }
  function knownNumber(value) { return typeof value === 'number' && Number.isFinite(value) && value >= 0; }
  function queueProgress(value, label, className = '') {
    const progress = el('div', `progress ${className}`);
    const bar = el('progress'); bar.max = 100;
    const text = knownNumber(value) ? `${Math.min(100, value).toFixed(1)}%` : '未知';
    if (knownNumber(value)) bar.value = Math.min(100, value);
    bar.setAttribute('aria-label', `${label} ${text}`);
    progress.append(bar, el('span', '', `${label} ${text}`)); return progress;
  }
  function byteSummary(item) {
    return `${knownNumber(item.downloaded) ? formatBytes(item.downloaded) : '未知'} / ${knownNumber(item.total_size) ? formatBytes(item.total_size) : '未知'} · ${knownNumber(item.download_speed) ? formatSpeed(item.download_speed) : '速度未知'}`;
  }
  function queueFileRow(item) {
    const row = el('div', 'data-row queue-file'); row.dataset.fileId = printable(item.id, '');
    const main = el('div', 'row-main');
    const title = item.filename || `媒体 ${printable(item.message_id, '身份未知')}`;
    main.append(el('span', 'row-title', title), el('p', 'row-subtitle', `消息 ID ${printable(item.message_id, '未知')} · ${byteSummary(item)}`), queueProgress(item.download_progress, '下载进度'));
    const end = el('div', 'row-end');
    end.append(jobBadge(item.status || 'unknown'), iconButton('查看文件传输详情', 'info', () => showDetail('文件传输', title, item)));
    row.append(main, end); return row;
  }
  function messageGroupTitle(group) {
    const source = group.chat_title ? `频道「${group.chat_title}」` : group.chat_id !== null && group.chat_id !== undefined ? `频道 ${group.chat_id}` : '来源未知';
    const message = group.message_id !== null && group.message_id !== undefined ? `消息 ID ${group.message_id}` : group.media_group_id ? '消息主 ID 未知' : '独立批次';
    return `${source} · ${message}`;
  }
  function messageGroupRow(group, kind) {
    const row = el('article', 'message-group'); row.dataset.groupId = String(group.id);
    const head = el('div', 'group-heading'); const main = el('div', 'row-main');
    const key = `${kind}:${group.id}`; const expanded = state.expandedGroups.has(key);
    const body = el('div', 'group-body'); body.id = `queue-${kind}-${encodeURIComponent(group.id)}`; body.hidden = !expanded;
    const toggle = button(messageGroupTitle(group), 'chevron', node => {
      const open = node.getAttribute('aria-expanded') !== 'true';
      if (open) state.expandedGroups.add(key); else state.expandedGroups.delete(key);
      node.setAttribute('aria-expanded', String(open)); body.hidden = !open;
    }, 'group-toggle');
    toggle.setAttribute('aria-expanded', String(expanded)); toggle.setAttribute('aria-controls', body.id);
    main.append(toggle);
    const meta = [`${group.files.length} 个文件`];
    if (group.chat_id !== null && group.chat_id !== undefined) meta.push(`频道 ID ${group.chat_id}`);
    if (group.media_group_id) meta.push(`媒体组 ${group.media_group_id}`);
    if (Array.isArray(group.message_ids) && group.message_ids.length > 1) meta.push(`成员消息 ID ${group.message_ids.join('、')}`);
    if (kind === 'jobs') meta.push(`${group.jobs.length} 个处理任务`);
    main.append(el('p', 'row-subtitle', meta.join(' · ')), el('p', 'row-subtitle', byteSummary(group)), queueProgress(group.download_progress, '下载进度', 'group-download-progress'));
    if (kind === 'jobs') {
      if (knownNumber(group.progress)) main.append(queueProgress(group.progress, '任务流程进度'));
      if (group.step) main.append(el('p', 'row-subtitle', `当前步骤：${group.step}（流程进度不代表下载字节）`));
      const errors = new Map();
      for (const entry of [...(Array.isArray(group.errors) ? group.errors : []), ...group.jobs.filter(job => job.error || job.failure_reason).map(job => ({ job_id: job.id, error: job.error || job.failure_reason }))]) {
        if (!isObject(entry) || !entry.error) continue;
        errors.set(`${entry.job_id}:${printable(entry.error)}`, entry);
      }
      for (const entry of errors.values()) main.append(el('p', 'error-reason', `任务 ${printable(entry.job_id)}：${printable(entry.error)}`));
    }
    const end = el('div', 'row-end');
    end.append(jobBadge(group.status || 'unknown'));
    if (kind === 'downloads') {
      const cancelControls = compactCancelControls(group);
      if (cancelControls) end.append(cancelControls);
    }
    end.append(iconButton('查看消息组详情', 'info', () => showDetail('消息队列', messageGroupTitle(group), group)));
    head.append(main, end); row.append(head);
    if (group.files.length) body.append(el('h3', 'group-section-title', '逐文件下载进度'), ...group.files.map(queueFileRow));
    else body.append(el('p', 'group-empty', '未报告文件清单；不会用任务流程进度推算下载进度。'));
    if (kind === 'jobs') {
      const cancellableIds = own(group, 'cancellable_job_ids') ? new Set(group.cancellable_job_ids.map(id => String(id))) : null;
      const cancellingIds = own(group, 'cancelling_job_ids') ? new Set(group.cancelling_job_ids.map(id => String(id))) : null;
      body.append(el('h3', 'group-section-title', '真实子任务 · 可分别查看详情、取消与重试'), ...group.jobs.map(job => jobRow(job, false, { cancellableIds, cancellingIds })));
    }
    row.append(body); return row;
  }
  function renderDownloads() {
    renderDownloadState();
    const target = $('downloads-list');
    if (!resourceReady('downloads', target)) { setText('download-speed', '—'); setText('download-count', '—'); return; }
    const body = state.data.downloads;
    if (Array.isArray(body.message_groups)) {
      setText('download-speed', formatSpeed(body.download_speed));
      setText('download-count', `${body.message_groups.length} 组 · ${body.message_groups.reduce((count, group) => count + group.files.length, 0)} 个文件`);
      if (!body.message_groups.length) empty(target, '当前没有消息下载', '新任务开始后，这里按频道与消息展示实际文件进度。', 'download');
      else target.replaceChildren(...body.message_groups.map(group => messageGroupRow(group, 'downloads')));
      return;
    }
    setText('download-speed', formatSpeed(body.download_speed)); setText('download-count', `${body.downloads.length} 个文件`);
    if (!body.downloads.length) { empty(target, '当前没有文件传输', '新任务开始下载后，这里会显示实际文件进度。', 'download'); return; }
    target.replaceChildren(...body.downloads.map(item => {
      const row = el('div', 'data-row'); const symbol = el('span', 'row-symbol'); symbol.append(icon('download'));
      const main = el('div', 'row-main'); main.append(el('span', 'row-title', item.filename || item.file_name || item.name || `媒体 ${printable(item.id)}`));
      main.append(el('p', 'row-subtitle', [item.chat_title || item.chat || item.chat_id, item.total_size !== undefined ? formatBytes(item.total_size) : null, item.download_speed !== undefined ? formatSpeed(item.download_speed) : null].filter(v => v !== undefined && v !== null && v !== '').join(' · ')));
      const raw = item.download_progress !== undefined ? item.download_progress : item.progress;
      const percent = typeof raw === 'number' || typeof raw === 'string' && raw.trim() !== '' ? Number(String(raw).replace('%', '')) : NaN;
      if (Number.isFinite(percent)) {
        const progress = el('div', 'progress'); const bar = el('progress'); bar.max = 100; bar.value = Math.max(0, Math.min(100, percent)); bar.setAttribute('aria-label', `下载进度 ${percent.toFixed(1)}%`);
        progress.append(bar, el('span', '', `${percent.toFixed(1)}%`)); main.append(progress);
      }
      row.append(symbol, main, iconButton('查看文件传输详情', 'info', () => showDetail('文件传输', item.filename || item.file_name || '下载记录', item))); return row;
    }));
  }
  function jobId(job) { const id = job && (job.id !== undefined && job.id !== null ? job.id : job.job_id); return id === undefined || id === null || id === '' ? null : String(id); }
  function jobCancelContext(job, id) {
    const source = job.chat_title || job.source_title || job.channel_title || job.chat_id;
    const message = job.message_id !== undefined && job.message_id !== null ? `消息 ${job.message_id}` : '';
    return [source ? `来源 ${source}` : '', message].filter(Boolean).join(' · ') || '来源与消息上下文未报告';
  }
  function jobContextRecord(original, actual) {
    const merged = { ...(original || {}) };
    for (const [key, value] of Object.entries(actual || {})) if (value !== null && value !== undefined && value !== '') merged[key] = value;
    return merged;
  }
  function compactCancelControls(group) {
    if (!Array.isArray(group.cancellable_job_ids) && !Array.isArray(group.cancelling_job_ids)) return null;
    const cancellableIds = new Set((group.cancellable_job_ids || []).map(id => String(id)));
    const cancellingIds = new Set((group.cancelling_job_ids || []).map(id => String(id)));
    const controls = el('span', 'job-actions');
    for (const id of new Set([...cancellableIds, ...cancellingIds])) {
      const cancelling = cancellingIds.has(id);
      const pending = state.cancelPending.has(id);
      const node = button(pending ? '正在取消…' : cancelling ? '正在取消' : '取消任务', 'close', actionNode => run(actionNode, () => cancelJob({ id, chat_title: group.chat_title, chat_id: group.chat_id, message_id: group.message_id })), 'button small danger');
      node.dataset.jobId = id; node.setAttribute('aria-label', `${pending ? '正在取消' : cancelling ? '正在取消' : '取消任务'} ${id}`);
      node.disabled = pending || cancelling || !cancellableIds.has(id);
      if (cancelling) node.title = '取消请求已接受，等待服务端完成；不可重复提交。';
      if (pending || cancelling) { const spinner = el('span', 'spinner button-spinner'); spinner.setAttribute('aria-hidden', 'true'); node.prepend(spinner); node.setAttribute('aria-busy', 'true'); }
      controls.append(node);
    }
    return controls.children.length ? controls : null;
  }
  function jobRow(job, compact = false, { cancellableIds = null, cancellingIds = null } = {}) {
    const id = jobId(job);
    const status = id && cancellingIds && cancellingIds.has(id) ? 'cancelling' : job.status;
    const row = el('div', 'data-row'); const symbol = el('span', 'row-symbol'); symbol.append(icon(status === 'completed' ? 'check' : 'file'));
    const main = el('div', 'row-main');
    const title = job.title || job.chat_title || job.source_title || job.channel_title || `${job.kind === 'backfill' || job.type === 'backfill' ? '历史补采' : '消息处理'} · ${printable(job.id || job.job_id)}`;
    main.append(el('span', 'row-title', title), el('p', 'row-subtitle', [!compact ? `任务 ${printable(id)}` : '', job.chat_id ? `来源 ${job.chat_id}` : '', job.message_id ? `消息 ${job.message_id}` : '', formatTime(job.updated_at || job.created_at || job.time)].filter(Boolean).join(' · ')));
    const reason = job.error || job.failure_reason || job.reason;
    if (reason) main.append(el('p', ['failed', 'interrupted'].includes(status) ? 'error-reason' : 'row-subtitle', printable(reason)));
    if (!compact && typeof job.progress === 'number' && Number.isFinite(job.progress)) {
      const progress = el('div', 'progress');
      const bar = el('progress'); bar.max = 100; bar.value = Math.max(0, Math.min(100, job.progress));
      bar.setAttribute('aria-label', `任务进度 ${job.progress.toFixed(1)}%`);
      progress.append(bar, el('span', '', `${job.progress.toFixed(1)}%`)); main.append(progress);
    }
    if (!compact && job.step) main.append(el('p', 'row-subtitle', job.step === 'waiting_connection' ? '等待 Telegram 连接' : `当前步骤：${job.step}`));
    const end = el('div', 'row-end'); end.append(jobBadge(status));
    if (!compact && ['failed', 'interrupted'].includes(status)) {
      const retry = button('重试', 'refresh', node => run(node, () => retryJob(job)), 'button small');
      retry.disabled = state.retryPending.has(id); end.append(retry);
    }
    if (!compact && id) {
      const listedAsCancellable = cancellableIds === null || cancellableIds.has(id);
      const cancellable = ['queued', 'running', 'downloading'].includes(status) && listedAsCancellable;
      const organizing = status === 'organizing';
      const cancelling = status === 'cancelling';
      if (cancellable || organizing || cancelling || state.cancelPending.has(id)) {
        const actions = el('span', 'job-actions');
        const label = state.cancelPending.has(id) ? '正在取消…' : cancelling ? '正在取消' : organizing ? '不可取消' : '取消任务';
        const cancel = button(label, 'close', node => run(node, () => cancelJob(job)), 'button small danger');
        cancel.dataset.jobId = id; cancel.setAttribute('aria-label', `${label} ${id}`);
        const disabled = state.cancelPending.has(id) || organizing || cancelling || !cancellable;
        cancel.disabled = disabled;
        if (organizing) cancel.title = '整理发布进行中，为保证原子发布不可取消。';
        if (cancelling) cancel.title = '取消请求已接受，等待服务端完成；不可重复提交。';
        if (state.cancelPending.has(id) || cancelling) { const spinner = el('span', 'spinner button-spinner'); spinner.setAttribute('aria-hidden', 'true'); cancel.prepend(spinner); cancel.setAttribute('aria-busy', 'true'); }
        actions.append(cancel);
        if (organizing) actions.append(el('span', 'field-help', '整理发布进行中，为保证原子发布不可取消。'));
        end.append(actions);
      }
    }
    end.append(iconButton('查看任务详情', 'chevron', () => showDetail('处理任务', title, job)));
    row.append(symbol, main, end); return row;
  }
  function exactJob(body, id, action) {
    const actual = body && body.job !== undefined ? body.job : body;
    const actualId = jobId(actual);
    if (!isObject(actual) || actualId !== id) throw new Error(`${action}返回了错误的任务 ID，期望 ${id}，未确认目标任务。`);
    if (typeof actual.status !== 'string' || !actual.status) throw new Error(`${action}未返回任务 ${id} 的有效状态，未确认结果。`);
    return actual;
  }
  async function readExactJob(id) { return exactJob(await api(`/jobs/${encodeURIComponent(id)}`), id, '任务读回'); }
  async function reconcileCancelView() {
    const results = await Promise.allSettled([loadResource('jobs', { strict: true }), loadResource('downloads', { strict: true })]);
    const failed = results.find(result => result.status === 'rejected');
    if (failed) throw failed.reason;
  }
  async function cancelJob(job) {
    const id = jobId(job);
    if (!id || state.cancelPending.has(id)) return;
    // Lock by stable ID before the exact read; polling replaces the DOM.
    state.cancelPending.add(id); state.serial.jobs = (state.serial.jobs || 0) + 1; renderJobs();
    try {
      let latest;
      try { latest = await readExactJob(id); }
      catch (error) {
        try { await reconcileCancelView(); } catch (reconcileError) { error = new Error(`${error.message}；刷新队列核对也失败：${reconcileError.message}`); }
        throw error;
      }
      const status = latest.status;
      if (!['queued', 'running', 'downloading'].includes(status)) {
        if (status === 'organizing') throw new Error(`任务 ${id} 当前为整理中：为保证原子发布不可取消。`);
        if (status === 'cancelling') throw new Error(`任务 ${id} 的取消请求已接受，正在等待完成。`);
        throw new Error(`任务 ${id} 当前为${JOB_LABELS[status] || printable(status)}，不可取消。`);
      }
      const context = jobCancelContext(jobContextRecord(job, latest), id);
      if (!window.confirm(`取消任务 ${id}？\n\n${context}\n\n仅取消这一项真实处理任务，不会删除文件、缓存或 Telegram 消息。`)) return;
      let requestError = null;
      try {
        const response = await api(`/jobs/${encodeURIComponent(id)}/cancel`, { method: 'POST' });
        const accepted = exactJob(response, id, '取消请求');
        if (!['cancelling', 'cancelled'].includes(accepted.status)) throw new Error(`取消请求返回了未接受的状态 ${printable(accepted.status)}，未确认取消。`);
      } catch (error) { requestError = error; }
      try { latest = await readExactJob(id); }
      catch (error) {
        try { await reconcileCancelView(); } catch (reconcileError) { error = new Error(`${error.message}；刷新队列核对也失败：${reconcileError.message}`); }
        throw new Error(`${requestError ? `取消请求失败：${requestError.message}；` : ''}任务 ${id} 取消结果未确认：精确读回失败：${error.message}`);
      }
      if (requestError) {
        await reconcileCancelView();
        throw new Error(`取消请求失败：${requestError.message}；已重新读取任务 ${id}，当前状态为${JOB_LABELS[latest.status] || latest.status}，未将请求视为成功。`);
      }
      if (!['cancelling', 'cancelled'].includes(latest.status)) {
        await reconcileCancelView();
        throw new Error(`取消请求已返回，但任务 ${id} 精确读回状态为${JOB_LABELS[latest.status] || latest.status}，未确认取消。`);
      }
      await reconcileCancelView();
      if (latest.status === 'cancelled') toast(`任务 ${id} 已取消。`);
      else toast(`已接受任务 ${id} 的取消请求，等待服务端完成。`);
    } finally {
      state.cancelPending.delete(id);
      renderJobs(); renderDownloads();
    }
  }
  function renderJobs() {
    const target = $('jobs-list');
    if (!resourceReady('jobs', target)) { $('jobs-pagination').replaceChildren(); return; }
    const body = state.data.jobs;
    if (!body.jobs.length) empty(target, '此范围内没有任务', '尝试其他状态筛选，或为来源创建一次历史补采。', 'layers');
    else target.replaceChildren(...body.jobs.map(job => body.group_by === 'message' ? messageGroupRow(job, 'jobs') : jobRow(job)));
    renderPagination($('jobs-pagination'), body.total, state.jobOffset, body.jobs.length, PAGE_SIZE, offset => { state.jobOffset = offset; void loadResource('jobs'); }, body.group_by === 'message' ? '组消息 / 独立批次' : '条');
  }
  function renderPagination(target, total, offset, count, size, change, unit = '条') {
    target.replaceChildren();
    target.append(el('span', '', `共 ${total} ${unit}${count ? ` · 当前 ${offset + 1}–${offset + count}` : ''}`));
    const previous = button('上一页', null, () => change(Math.max(0, offset - size)), 'button small'); previous.disabled = offset === 0;
    const next = button('下一页', null, () => change(offset + size), 'button small'); next.disabled = offset + count >= total || count === 0;
    target.append(previous, next);
  }
  async function retryJob(job) {
    const id = job.id || job.job_id;
    const key = String(id);
    if (state.retryPending.has(key)) return;
    state.retryPending.add(key);
    try {
      await api(`/jobs/${encodeURIComponent(id)}/retry`, { method: 'POST' });
      // The implemented detail route avoids losing older jobs outside a list page.
      const verification = await api(`/jobs/${encodeURIComponent(id)}`);
      const actual = verification.job || verification;
      if (String(actual.id || actual.job_id) !== String(id) || !actual.status) throw new Error('重试请求已返回，但未能读回该任务 ID，请刷新队列。');
      if (actual.status === 'failed' || actual.status === 'interrupted') throw new Error(`任务重试后状态仍为${JOB_LABELS[actual.status]}：${printable(actual.error || actual.reason, '请查看详情')}`);
      await loadResource('jobs', { strict: true }); toast(`已重新提交任务 ${id}。`);
    } finally { state.retryPending.delete(key); renderJobs(); }
  }
  function archiveProviderId(item) {
    return typeof item.plugin_id === 'string' && /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(item.plugin_id)
      ? item.plugin_id : null;
  }
  function archiveCardContext() {
    const ui = Object.freeze({
      el, button, icon, text: printable,
      safePosterURL: value => safePosterURL(value, location.origin),
      safeTelegramURL,
      parseObject,
      definition: items => { const target = el('div'); definition(target, items); return target; },
    });
    const actions = Object.freeze({
      openDetail: archiveDetail,
      deleteControls: archiveDeleteControls,
      actionButton: (item, action, label, iconName) => {
        const node = button('', iconName, buttonNode => run(buttonNode, () => performArchiveAction(item, action, {})), 'icon-button archive-plugin-action');
        node.setAttribute('aria-label', label); node.title = label;
        node.disabled = !!state.archiveActionBusy || !!state.archiveBusy || !!state.errors.archives;
        return node;
      },
      performArchiveAction,
    });
    return { ui, actions };
  }
  function archiveProviderFallback(item, pluginId, detail = false) {
    const label = pluginId || '未知插件';
    const message = state.packageErrors.get(label) || `「${label}」没有可用的归档界面；归档记录仍保留。`;
    if (detail) {
      setText('detail-kicker', `归档插件 · ${label}`);
      setText('detail-title', '归档记录');
      $('detail-body').replaceChildren(
        el('p', 'field-help', message), archiveDeleteControls(item),
        el('pre', 'detail-data', JSON.stringify(item, null, 2)),
      );
      return;
    }
    const card = el('article', 'archive-provider-fallback');
    card.append(el('h3', '', `归档记录 · ${printable(item.archive_id)}`), el('p', 'field-help', message), archiveDeleteControls(item));
    return card;
  }
  function renderArchiveCard(item) {
    const pluginId = archiveProviderId(item);
    if (!pluginId || state.packageErrors.has(pluginId)) return archiveProviderFallback(item, pluginId);
    const renderer = window.OrganizerArchiveCardPlugins?.get(pluginId);
    if (!renderer) return archiveProviderFallback(item, pluginId);
    try {
      const node = renderer.renderCard(item, archiveCardContext());
      if (!(node instanceof Node) || node.nodeType !== 1) throw new Error('Archive renderer must return one element');
      return node;
    } catch (_) { return archiveProviderFallback(item, pluginId); }
  }
  function archiveQueryParams(query = {}, limit = ARCHIVE_SIZE, offset = 0) {
    const params = new URLSearchParams({ limit, offset });
    for (const key of ['q', 'search_field', 'sort', 'direction']) if (query[key]) params.set(key, query[key]);
    for (const key of ['source_types', 'source_ids', 'plugin_ids', 'rule_ids']) for (const value of query[key] || []) params.append(key, value);
    if (Object.keys(query.plugin_filters || {}).length) params.set('plugin_filters', JSON.stringify(query.plugin_filters));
    return params;
  }
  function archiveHasConditions() {
    const query = state.archiveQuery;
    return !!query.q.trim() || ['source_types', 'source_ids', 'plugin_ids', 'rule_ids'].some(key => query[key].length) || Object.keys(query.plugin_filters).length > 0;
  }
  function changeArchiveQuery(debounce = false) {
    clearTimeout(state.archiveDebounce);
    state.archiveOffset = 0;
    state.serial.archives = (state.serial.archives || 0) + 1;
    state.data.archives = null; state.pending.archives = true; delete state.errors.archives;
    renderArchiveConditionChips(); renderArchives();
    state.archiveDebounce = setTimeout(() => { if (state.authenticated && state.page === 'archives') void loadResource('archives'); }, debounce ? 250 : 0);
  }
  function archiveOptionLabel(spec) { return spec.plugin_name ? `${spec.plugin_name} · ${spec.label}` : spec.label; }
  async function loadArchiveOptions() {
    const serial = ++state.archiveOptionsSerial, epoch = state.sessionEpoch;
    try {
      const body = await api('/archive-options');
      for (const key of ['source_types', 'sources', 'plugins', 'rules', 'search_fields', 'sorts', 'filters', 'actions']) {
        if (!Array.isArray(body[key]) || body[key].some(value => !isObject(value) || typeof value.id !== 'string' || typeof value.label !== 'string')) throw new Error('归档查询选项格式无效');
      }
      if (serial !== state.archiveOptionsSerial || epoch !== state.sessionEpoch) return;
      const changed = !deepEqual(state.archiveOptions, body);
      state.archiveOptions = body;
      if (changed) renderArchiveQueryControls();
      const warnings = (body.unavailable || []).map(item => `${item.plugin_id}：${item.message}`);
      setText('archive-options-error', warnings.join('；')); $('archive-options-error').hidden = warnings.length === 0;
    } catch (error) {
      if (serial !== state.archiveOptionsSerial || epoch !== state.sessionEpoch) return;
      setText('archive-options-error', `插件/筛选选项读取失败：${error.message}；基础搜索与排序仍可使用，可通过页面刷新重试。`);
      $('archive-options-error').hidden = false;
    }
  }
  function renderArchiveQueryControls() {
    const caps = state.archiveOptions;
    for (const [id, key, list] of [['archive-search-field', 'search_field', caps?.search_fields], ['archive-sort', 'sort', caps?.sorts]]) {
      if (list) {
        $(id).replaceChildren(...list.map(spec => { const node = el('option', '', archiveOptionLabel(spec)); node.value = spec.id; return node; }));
        if (![...$(id).options].some(node => node.value === state.archiveQuery[key])) {
          const missing = el('option', '', `不可用：${state.archiveQuery[key]}（可重置）`); missing.value = state.archiveQuery[key]; $(id).append(missing);
        }
      }
      $(id).value = state.archiveQuery[key];
    }
    $('archive-direction').value = state.archiveQuery.direction;
    const groups = [];
    if (caps) {
      for (const [key, label, rows] of [['source_types', '来源类型', caps.source_types], ['source_ids', '具体来源', caps.sources], ['plugin_ids', '归档插件包', caps.plugins], ['rule_ids', '归档规则', caps.rules]]) {
        const group = el('fieldset', 'archive-filter-group'); group.append(el('legend', '', label));
        const choices = el('div', 'archive-filter-choices');
        for (const row of rows) {
          const line = el('label', 'archive-filter-choice'), input = el('input'); input.type = 'checkbox'; input.value = row.id; input.dataset.filter = key;
          input.checked = state.archiveQuery[key].includes(row.id);
          input.addEventListener('change', () => {
            state.archiveQuery[key] = input.checked ? [...state.archiveQuery[key], row.id] : state.archiveQuery[key].filter(value => value !== row.id);
            changeArchiveQuery();
          });
          const owner = row.plugin_id && caps.plugins.find(value => value.id === row.plugin_id);
          line.append(input, el('span', '', `${owner ? `${owner.label} / ` : ''}${row.label}${key === 'source_ids' || key === 'rule_ids' ? ` (${row.id})` : ''}`)); choices.append(line);
        }
        if (!rows.length) choices.append(el('p', 'field-help', '暂无本地选项'));
        group.append(choices); groups.push(group);
      }
      for (const spec of caps.filters) {
        const group = el('fieldset', 'archive-filter-group'); group.append(el('legend', '', archiveOptionLabel(spec)));
        const current = state.archiveQuery.plugin_filters[spec.id];
        const setValue = value => { if (value === undefined) delete state.archiveQuery.plugin_filters[spec.id]; else state.archiveQuery.plugin_filters[spec.id] = value; changeArchiveQuery(); };
        if (spec.type === 'number') {
          const inputs = {};
          for (const [key, title] of [['min', '最小值'], ['max', '最大值']]) {
            const label = el('label', 'archive-query-field', title), input = el('input'); input.type = 'number'; input.step = 'any'; input.dataset.pluginFilter = spec.id; input.dataset.bound = key;
            input.value = current?.[key] ?? ''; inputs[key] = input; label.append(input); group.append(label);
            input.addEventListener('change', () => {
              const value = {}; for (const bound of ['min', 'max']) if (inputs[bound].value !== '') value[bound] = Number(inputs[bound].value);
              setValue(Object.keys(value).length ? value : undefined);
            });
          }
        } else if (spec.type === 'select') {
          for (const choice of spec.options || []) {
            const label = el('label', 'archive-filter-choice'), input = el('input'); input.type = 'checkbox'; input.value = choice.value; input.dataset.pluginFilter = spec.id; input.checked = (current || []).includes(choice.value);
            input.addEventListener('change', () => { const old = state.archiveQuery.plugin_filters[spec.id] || []; const value = input.checked ? [...old, choice.value] : old.filter(x => x !== choice.value); setValue(value.length ? value : undefined); });
            label.append(input, el('span', '', choice.label)); group.append(label);
          }
        } else {
          const label = el('label', 'archive-query-field', spec.type === 'boolean' ? '是否匹配' : '包含文字');
          const input = el(spec.type === 'boolean' ? 'select' : 'input'); input.dataset.pluginFilter = spec.id;
          if (spec.type === 'boolean') for (const [value, title] of [['', '不限'], ['true', '是'], ['false', '否']]) { const option = el('option', '', title); option.value = value; input.append(option); }
          else { input.type = 'text'; input.maxLength = 512; }
          input.value = current === undefined ? '' : String(current);
          input.addEventListener('change', () => setValue(input.value === '' ? undefined : spec.type === 'boolean' ? input.value === 'true' : input.value));
          label.append(input); group.append(label);
        }
        groups.push(group);
      }
    }
    $('archive-filters').replaceChildren(...groups);
    renderArchiveConditionChips(); renderArchiveFunctions();
  }
  function renderArchiveConditionChips() {
    const chips = [], query = state.archiveQuery, caps = state.archiveOptions;
    const add = (label, remove) => { const node = button(`${label} ×`, null, () => { remove(); renderArchiveQueryControls(); changeArchiveQuery(); }, 'button small archive-condition-chip'); node.setAttribute('aria-label', `移除条件：${label}`); chips.push(node); };
    if (query.q.trim()) add(`搜索：${query.q}`, () => { query.q = ''; $('archive-search').value = ''; });
    for (const [key, list] of [['source_types', caps?.source_types], ['source_ids', caps?.sources], ['plugin_ids', caps?.plugins], ['rule_ids', caps?.rules]]) for (const value of query[key]) add((list || []).find(row => row.id === value)?.label || value, () => { query[key] = query[key].filter(item => item !== value); });
    for (const [key, value] of Object.entries(query.plugin_filters)) add(`${caps?.filters.find(spec => spec.id === key)?.label || key}：${JSON.stringify(value)}`, () => { delete query.plugin_filters[key]; });
    $('archive-condition-chips').replaceChildren(...chips);
  }
  function archiveTaskActive(task) { return ['queued', 'running', 'waiting_rate_limit'].includes(task.status); }
  function resetArchiveTaskTracking() {
    state.archiveTaskSerial += 1; state.serial.archives = (state.serial.archives || 0) + 1;
    state.archiveTasks = []; state.archiveTaskWatch.clear(); state.archiveTaskCompleting.clear(); state.archiveCollectionBusy = false;
    state.archiveTaskStatusError = ''; state.archiveTaskReadbackError = ''; $('task-toasts').replaceChildren();
  }
  function watchArchiveTask(task) {
    const expected = state.archiveTaskWatch.get(task.id);
    const identity = { plugin_id: task.plugin_id, action: task.action, scope: task.scope, total: task.total };
    if (expected && Object.keys(identity).some(key => expected[key] !== identity[key])) throw new Error('插件任务身份或范围已变化，结果未确认');
    state.archiveTaskWatch.set(task.id, identity);
  }
  function validateArchiveTask(task, identifier) {
    if (!isObject(task) || !/^[0-9a-f]{32}$/.test(task.id) || (identifier && task.id !== identifier) || !validPackageId(task.plugin_id) || typeof task.action !== 'string'
        || task.scope !== 'plugin_all' || !['queued', 'running', 'waiting_rate_limit', 'completed', 'partial', 'failed', 'cancelled', 'interrupted'].includes(task.status)
        || ['total', 'processed', 'succeeded', 'failed', 'unavailable'].some(key => !Number.isInteger(task[key]) || task[key] < 0)
        || task.processed > task.total || task.succeeded + task.failed + task.unavailable !== task.processed) throw new Error('插件任务读回身份或进度不一致，结果未确认');
    return task;
  }
  function renderArchiveFunctions() {
    const menu = $('archive-function-menu'), actions = state.archiveOptions?.actions || [];
    menu.replaceChildren();
    for (const spec of actions) {
      const node = button(archiveOptionLabel(spec), 'refresh', node => run(node, () => startArchiveCollectionAction(spec)), 'button archive-collection-action');
      node.dataset.action = spec.id; node.title = spec.description || '';
      node.disabled = state.archiveCollectionBusy || state.archiveTaskWatch.size > 0 || state.archiveTasks.some(archiveTaskActive) || !!state.archiveBusy || !!state.archiveActionBusy;
      menu.append(node);
    }
    if (!actions.length) menu.append(el('p', 'field-help', '当前没有可用的插件功能'));
  }
  async function notifyFinishedArchiveTasks(tasks) {
    const finished = tasks.filter(task => !archiveTaskActive(task) && state.archiveTaskWatch.has(task.id) && !state.archiveTaskCompleting.has(task.id));
    if (!finished.length || state.archiveBusy || state.archiveActionBusy) return;
    const epoch = state.sessionEpoch;
    finished.forEach(task => state.archiveTaskCompleting.add(task.id));
    try {
      const body = await loadResource('archives', { strict: true });
      if (!body || epoch !== state.sessionEpoch) return;
      for (const task of finished) {
        if (!state.archiveTaskWatch.has(task.id)) continue;
        const spec = state.archiveOptions?.actions.find(spec => spec.id === `${task.plugin_id}:${task.action}`);
        const title = spec ? archiveOptionLabel(spec) : `${task.plugin_id} · ${task.action}`;
        const success = task.status === 'completed' && task.processed === task.total && task.succeeded === task.total;
        const label = { completed: success ? '已完成' : '处理结束，部分结果未确认', partial: '部分完成', failed: '失败', cancelled: '已取消', interrupted: '已中断' }[task.status];
        toast(`${title}：${label} · 成功 ${task.succeeded} / 失败 ${task.failed} / 不可用 ${task.unavailable}（共 ${task.total} 件）`, !success, { transient: true });
        state.archiveTaskWatch.delete(task.id);
      }
      state.archiveTaskReadbackError = '';
    } catch (error) {
      if (epoch !== state.sessionEpoch) return;
      const message = `插件任务已结束，但归档列表读回失败：${error.message}；结果未确认，将在后台重试。`;
      if (state.archiveTaskReadbackError !== message) toast(message, true, { transient: true });
      state.archiveTaskReadbackError = message;
    } finally {
      finished.forEach(task => state.archiveTaskCompleting.delete(task.id));
      if (epoch === state.sessionEpoch) renderArchiveFunctions();
    }
  }
  async function loadArchiveTasks() {
    const serial = ++state.archiveTaskSerial, epoch = state.sessionEpoch;
    try {
      const body = await api('/archive-actions');
      if (!Array.isArray(body.tasks)) throw new Error('插件任务列表格式无效');
      const tasks = body.tasks.map(task => validateArchiveTask(task));
      const ids = new Set(tasks.map(task => task.id));
      if (ids.size !== tasks.length) throw new Error('插件任务列表包含重复身份，结果未确认');
      const missing = [...state.archiveTaskWatch.keys()].filter(id => !ids.has(id));
      tasks.push(...await Promise.all(missing.map(async id => validateArchiveTask((await api(`/archive-actions/${id}`)).task, id))));
      if (serial !== state.archiveTaskSerial || epoch !== state.sessionEpoch) return;
      tasks.filter(task => archiveTaskActive(task) || state.archiveTaskWatch.has(task.id)).forEach(watchArchiveTask);
      state.archiveTasks = tasks; state.archiveTaskStatusError = ''; renderArchiveFunctions();
      await notifyFinishedArchiveTasks(tasks);
    } catch (error) {
      if (serial !== state.archiveTaskSerial || epoch !== state.sessionEpoch) return;
      const message = `插件任务状态读取失败：${error.message}；无法确认任务是否完成，将在后台重试。`;
      if (state.archiveTaskStatusError !== message) toast(message, true, { transient: true });
      state.archiveTaskStatusError = message;
    }
  }
  async function startArchiveCollectionAction(spec) {
    if (state.archiveCollectionBusy || state.archiveBusy || state.archiveActionBusy) return;
    state.archiveCollectionBusy = true; renderArchiveFunctions();
    let identifier = null;
    const epoch = state.sessionEpoch;
    try {
      const preview = await api(`/archive-actions/preview?${new URLSearchParams({ plugin_id: spec.plugin_id, action: spec.local_id })}`);
      if (preview.plugin_id !== spec.plugin_id || preview.action !== spec.local_id || preview.scope !== 'plugin_all' || !Number.isInteger(preview.total) || preview.total < 0 || !/^[0-9a-f]{64}$/.test(preview.expected_revision)) throw new Error('插件操作范围预览无效');
      const description = typeof spec.description === 'string' ? spec.description.trim() : '';
      if (!window.confirm(`${archiveOptionLabel(spec)}？\n\n${description ? `${description}\n\n` : ''}范围：该插件全部 ${preview.total} 件归档作品，包含其关联规则，不受当前筛选或分页限制。\n不会重新下载媒体或重新整理作品。`)) return;
      const bytes = new Uint8Array(16); crypto.getRandomValues(bytes); identifier = [...bytes].map(value => value.toString(16).padStart(2, '0')).join('');
      await api(`/plugin-packages/${encodeURIComponent(spec.plugin_id)}/archive-actions/${encodeURIComponent(spec.local_id)}`, { method: 'POST', body: { scope: 'plugin_all', confirm: true, expected_revision: preview.expected_revision, request_id: identifier }, expectedStatus: 202 });
      if (epoch !== state.sessionEpoch) return;
      watchArchiveTask({ id: identifier, plugin_id: spec.plugin_id, action: spec.local_id, scope: preview.scope, total: preview.total });
      const task = validateArchiveTask((await api(`/archive-actions/${identifier}`)).task, identifier);
      if (task.plugin_id !== spec.plugin_id || task.action !== spec.local_id || task.total !== preview.total) throw new Error('插件任务范围读回不一致');
      if (epoch !== state.sessionEpoch) return;
      state.archiveTaskSerial += 1;
      watchArchiveTask(task);
      state.archiveTasks = [task, ...state.archiveTasks.filter(old => old.id !== task.id)]; renderArchiveFunctions();
      $('archive-functions').open = false;
      await notifyFinishedArchiveTasks([task]);
    } catch (error) {
      if (epoch !== state.sessionEpoch) return;
      await loadArchiveTasks();
      if (epoch === state.sessionEpoch) toast(`${error.message}${identifier ? `；任务 ID ${identifier}，提交结果未确认，请勿重复提交，后台将继续核对任务状态。` : ''}`, true, { transient: true });
    } finally { if (epoch === state.sessionEpoch) { state.archiveCollectionBusy = false; renderArchiveFunctions(); } }
  }
  function renderArchives() {
    const blocked = !!state.archiveBusy || !!state.archiveActionBusy;
    document.querySelectorAll('.archive-query-panel input, .archive-query-panel select, #archive-reset, .archive-condition-chip').forEach(node => { node.disabled = blocked; });
    renderArchiveFunctions();
    const target = $('archives-list');
    if (!resourceReady('archives', target)) { $('archives-pagination').replaceChildren(); return; }
    const body = state.data.archives;
    const items = body.archives;
    const active = archiveHasConditions();
    setText('archive-summary', `共 ${body.total} 部作品${active ? '符合查询' : ''}${Number.isInteger(body.unfiltered_total) ? ` / 全部 ${body.unfiltered_total} 部` : ''}${state.pending.archives ? ' · 正在查询…' : ''}`);
    if (!items.length) empty(target, active ? '没有匹配的作品' : '作品库还是空的', active ? '已查询全部归档，请移除部分条件或重置查询。' : '启用整理插件后，完整发布的作品将出现在这里；普通下载文件不会被当作归档作品。', 'archive');
    else target.replaceChildren(...items.map(renderArchiveCard));
    renderPagination($('archives-pagination'), body.total, state.archiveOffset, body.archives.length, ARCHIVE_SIZE, offset => { state.archiveOffset = offset; void loadResource('archives'); });
    if (state.archiveBusy || state.archiveActionBusy) $('archives-pagination').querySelectorAll('button').forEach(node => { node.disabled = true; });
  }
  function archiveKey(item) { return item && typeof item.archive_id === 'string' && item.archive_id ? item.archive_id : null; }
  function archiveDeleteReason(item) {
    if (item.deletable !== true) return printable(item.deletion_reason, '兼容记录：作品文件夹不存在或路径不安全，不可删除。');
    if (typeof item.deletion_revision !== 'string' || !/^[0-9a-f]{64}$/.test(item.deletion_revision)) return '缺少有效删除版本令牌（revision），请重新读取；仍缺少时不可安全删除。';
    if (!archiveKey(item)) return '缺少稳定归档 ID，不可安全删除。';
    return '';
  }
  function archiveDeleteControls(item) {
    const actions = el('div', 'archive-delete-controls');
    const reason = archiveDeleteReason(item);
    const node = button(state.archiveBusy === archiveKey(item) ? '正在删除并核对…' : '删除记录及本地整理文件', 'trash', node => run(node, () => deleteArchive(item)), 'button small danger archive-delete');
    node.disabled = !!reason || !!state.archiveBusy || !!state.archiveActionBusy || !!state.errors.archives;
    if (state.archiveBusy === archiveKey(item)) node.setAttribute('aria-busy', 'true');
    if (reason) node.title = reason;
    actions.append(node);
    if (reason) actions.append(el('p', 'field-help', reason));
    return actions;
  }
  async function readAllArchiveRows() {
    const identities = new Set(), records = []; let total = null;
    for (let offset = 0; total === null || offset < total; offset += ARCHIVE_VERIFY_SIZE) {
      const body = validateCollection('archives', await api(`/archives?${new URLSearchParams({ limit: ARCHIVE_VERIFY_SIZE, offset })}`));
      if ((total !== null && body.total !== total) || body.archives.length !== Math.min(ARCHIVE_VERIFY_SIZE, Math.max(0, body.total - offset))) throw new Error('归档 total / 分页在核对期间发生变化，请重新读取确认；不能确认删除结果。');
      total = body.total;
      for (const item of body.archives) {
        const key = archiveKey(item);
        if (!key) throw new Error('归档记录缺少稳定 archive_id，不能安全读回。');
        if (identities.has(key)) throw new Error('归档分页出现重复记录，列表可能正在变化，不能确认删除结果。请重新读取核对。');
        identities.add(key); records.push(item);
      }
    }
    return { records, total: total || 0 };
  }
  async function updateArchiveSnapshot(records, total) {
    // Identity reconciliation is unfiltered; the visible list re-runs the active query.
    let body = validateCollection('archives', await api(`/archives?${archiveQueryParams(state.archiveQuery, ARCHIVE_SIZE, state.archiveOffset)}`));
    if (state.archiveOffset >= body.total && state.archiveOffset > 0) {
      state.archiveOffset = body.total ? Math.floor((body.total - 1) / ARCHIVE_SIZE) * ARCHIVE_SIZE : 0;
      body = validateCollection('archives', await api(`/archives?${archiveQueryParams(state.archiveQuery, ARCHIVE_SIZE, state.archiveOffset)}`));
    }
    state.data.archives = body;
    delete state.errors.archives;
  }
  async function reconcileArchiveDeletion(selected) {
    // Read every page: absence on just the old page is not proof of deletion
    // when concurrent additions or removals shift the pagination boundary.
    const snapshot = await readAllArchiveRows();
    const present = snapshot.records.some(item => archiveKey(item) === archiveKey(selected));
    await updateArchiveSnapshot(snapshot.records, snapshot.total);
    return { present, records: snapshot.records };
  }
  async function deleteArchive(item) {
    if (state.archiveBusy || state.archiveActionBusy) return;
    const reason = archiveDeleteReason(item);
    if (reason) throw new Error(reason);
    const latest = (collection('archives') || []).find(entry => archiveKey(entry) === archiveKey(item));
    if (state.errors.archives || !latest || latest.deletion_revision !== item.deletion_revision || archiveDeleteReason(latest)) throw new Error('作品记录已变化或未能重新核实，请刷新作品列表后再删除。');
    if (!window.confirm(`删除记录及本地整理文件？\n\n归档 ID：${printable(item.archive_id)}\n目录：${printable(item.directory)}\n\n仅删除这一项作品的归档记录及其本地整理文件，不可撤销。\n不会删除同消息的其他作品、原下载缓存或 Telegram 消息。`)) return;
    state.archiveBusy = archiveKey(item);
    state.serial.archives = (state.serial.archives || 0) + 1; state.pending.archives = false;
    renderArchives();
    if ($('detail-dialog').open && state.archiveDetailKey === archiveKey(item)) archiveDetail(item);
    let requestError = null, verification = null;
    try {
      try {
        await api(`/archive-items/${encodeURIComponent(item.archive_id)}`, { method: 'DELETE', body: { delete_files: true, expected_revision: item.deletion_revision } });
      } catch (error) { requestError = error; }
      try { verification = await reconcileArchiveDeletion(item); }
      catch (error) {
        state.errors.archives = error.message;
        throw new Error(`${requestError ? `${requestError.message}；` : ''}删除结果未确认，刷新核对失败：${error.message} 不要重复提交。`);
      }
      if (!verification.present && $('detail-dialog').open && state.archiveDetailKey === archiveKey(item)) { $('detail-dialog').close(); state.archiveDetailKey = null; }
      if (requestError) throw new Error(`${requestError.message}；已刷新核对：${verification.present ? '列表仍包含所选作品。' : '所选作品已不在归档列表中，请核对本地目录，不要重复提交。'}`);
      if (verification.present) throw new Error('删除请求已返回，但刷新核对后所选作品仍在归档列表中；未确认删除，请检查后再操作。');
      toast(`归档记录 ${printable(item.archive_id)} 已删除，并通过完整列表读回确认。`);
    } finally {
      state.archiveBusy = null; renderArchives();
      if ($('detail-dialog').open && state.archiveDetailKey) {
        const detailItem = verification && verification.records.find(entry => archiveKey(entry) === state.archiveDetailKey);
        if (detailItem) archiveDetail(detailItem);
        else $('detail-body').replaceChildren(el('p', 'error-reason', '删除结果尚未确认，请关闭详情并重新读取归档列表。'));
      }
      if (state.page === 'overview') renderOverview();
    }
  }
  function showDetail(kicker, title, value) {
    state.archiveDetailKey = null;
    setText('detail-kicker', kicker); setText('detail-title', printable(title));
    const pre = el('pre', 'detail-data', JSON.stringify(value, null, 2)); $('detail-body').replaceChildren(pre); $('detail-dialog').showModal();
  }
  async function performArchiveAction(item, action, body = {}) {
    const key = archiveKey(item);
    if (!key) throw new Error('所选作品缺少稳定 archive_id，无法执行插件操作。');
    if (!/^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(action) || !isObject(body)) throw new Error('插件归档操作参数无效。');
    if (state.archiveActionBusy || state.archiveBusy) return;
    state.archiveActionBusy = key;
    state.serial.archives = (state.serial.archives || 0) + 1; state.pending.archives = false;
    renderArchives();
    try {
      const response = await api(`/archive-items/${encodeURIComponent(key)}/actions/${encodeURIComponent(action)}`, { method: 'POST', body });
      const returned = response.entry || response.archive_entry || response.archive || response.archive_item || response;
      if (!isObject(returned) || archiveKey(returned) !== key) throw new Error('插件操作已返回，但作品 ID 不一致，未确认结果。');
      const snapshot = await readAllArchiveRows();
      const latest = snapshot.records.find(entry => archiveKey(entry) === key);
      if (!latest) throw new Error('插件操作已返回，但完整归档列表未读到目标作品。');
      await updateArchiveSnapshot(snapshot.records, snapshot.total);
      if (!deepEqual(returned, latest)) throw new Error('插件操作返回值与归档列表读回不一致，未确认结果。');
      if ($('detail-dialog').open && state.archiveDetailKey === key) archiveDetail(latest);
      toast('动作结果已读回确认。');
      return latest;
    } finally {
      state.archiveActionBusy = null;
      if (state.page === 'archives') renderArchives();
    }
  }
  function archiveDetail(item) {
    state.archiveDetailKey = archiveKey(item);
    const pluginId = archiveProviderId(item);
    const renderer = window.OrganizerArchiveCardPlugins?.get(pluginId);
    let view = null;
    if (state.packageErrors.has(pluginId)) view = null;
    try { if (renderer && !state.packageErrors.has(pluginId)) view = renderer.renderDetail(item, archiveCardContext()); } catch (_) { view = null; }
    if (!view || typeof view.kicker !== 'string' || !Array.isArray(view.nodes)
        || view.nodes.some(node => !(node instanceof Node) || node.nodeType !== 1)) {
      archiveProviderFallback(item, pluginId, true);
    } else {
      setText('detail-kicker', view.kicker);
      setText('detail-title', printable(view.title, '归档记录'));
      $('detail-body').replaceChildren(...view.nodes);
    }
    if (!$('detail-dialog').open) $('detail-dialog').showModal();
  }

  function renderPlugins() {
    const target = $('plugins-list');
    if (!resourceReady('plugins', target)) return;
    const plugins = collection('plugins');
    if (!plugins.length) { empty(target, '暂无整理规则', '新增工作规则后，可在监听任务中选择；此操作不会安装完整插件包。', 'code'); return; }
    target.replaceChildren(...plugins.map(plugin => {
      const node = button('', null, buttonNode => run(buttonNode, () => selectPlugin(plugin.id), 'plugin-error'), 'plugin-choice');
      node.disabled = state.pluginBusy;
      node.setAttribute('aria-pressed', String(!!state.plugin && !state.plugin.isNew && String(state.plugin.record.id) === String(plugin.id)));
      const copy = el('span', 'plugin-choice-copy'); copy.append(el('strong', '', plugin.name || plugin.id), el('small', 'mono', `${packageForRule(plugin.id)?.name || '未关联插件'} · ${plugin.filename || plugin.id} · 规则版本 v${plugin.version}`)); node.append(icon('code'), copy); return node;
    }));
  }
  function pluginSnapshot() { return { id: $('plugin-id').value.trim(), package_id: $('plugin-package-id').value, name: $('plugin-name').value.trim(), filename: $('plugin-filename').value.trim(), code: $('plugin-code').value }; }
  function pluginDirty() { return !!state.plugin && (!deepEqual(pluginSnapshot(), state.plugin.base) || !!state.packageEditor?.isDirty?.()); }
  function updatePluginDirty() {
    const dirty = pluginDirty();
    $('plugin-dirty').hidden = !dirty; $('plugin-nav-dirty').hidden = !dirty;
    if (state.plugin) setText('plugin-editor-title', state.plugin.isNew ? '新增工作规则' : state.plugin.record.name || '工作规则');
  }
  function confirmPluginLoss(message = '切换规则会丢弃未保存的脚本、名称、文件名或插件包设置，是否继续？') { return !pluginDirty() || window.confirm(message); }
  function pluginRecord(body, expectedId) {
    const record = isObject(body.plugin) ? body.plugin : body;
    if (!isObject(record) || typeof record.code !== 'string' || record.id === undefined || record.version === undefined) throw new Error('插件 API 缺少 id / code / version，无法安全更新编辑器。');
    if (expectedId !== undefined && String(record.id) !== String(expectedId)) throw new Error('插件读回的稳定 ID 不一致，已停止更新编辑器。');
    return record;
  }
  function validatePackageSettings(body, expectedId) {
    if (!isObject(body) || body.plugin_id !== expectedId || !isObject(body.options) || !own(body, 'revision')) throw new Error('插件包设置 API 缺少匹配的 plugin_id / options / revision。');
    assertSafeKeys(body.options);
    return body;
  }
  function packageEditorFor(id) { return window.OrganizerPackageEditorPlugins?.get(id) || null; }
  function renderPackageEditor() {
    const target = $('plugin-package-editor');
    target.replaceChildren(); state.packageEditor = null;
    if (!state.plugin || state.plugin.isNew) { target.hidden = true; return; }
    const owner = rulePackageId(state.plugin.record);
    const descriptor = packageFor(owner), editor = packageEditorFor(owner);
    if (!descriptor || !editor || state.packageErrors.has(descriptor.id)) { target.hidden = true; return; }
    target.hidden = false;
    if (!state.packageSettings) {
      target.append(el('p', 'form-error', state.packageEditorError || '无法读取包默认参数；为避免覆盖未知修订版本，包编辑器已停用。'));
      return;
    }
    state.packageEditor = editor.renderEditor({
      container: target, packageInfo: descriptor, settings: state.packageSettings,
      ui: Object.freeze({ el, button, parseObject }),
      error: state.packageEditorError,
      onChange: updatePluginDirty,
      onSave: savePackageSettings,
    });
  }
  async function readPackageSettings(id) {
    await loadPackages();
    const editor = packageEditorFor(id), descriptor = packageFor(id);
    if (!editor || !descriptor) return { value: null, error: '' };
    try { return { value: validatePackageSettings(await api(`/plugin-packages/${encodeURIComponent(id)}/settings`), id), error: '' }; }
    catch (error) { return { value: null, error: error.message || '无法读取插件包设置。' }; }
  }
  async function savePackageSettings(options) {
    if (state.packageSettingsBusy) throw new Error('插件包设置正在保存，请稍后重试。');
    if (!state.plugin || state.plugin.isNew || !state.packageSettings) throw new Error('未能读取当前插件包设置与修订版本，不能安全保存。');
    const ruleId = state.plugin.record.id, id = rulePackageId(state.plugin.record), epoch = state.sessionEpoch;
    assertSafeKeys(options);
    state.packageSettingsBusy = true;
    try {
      const result = validatePackageSettings(await api(`/plugin-packages/${encodeURIComponent(id)}/settings`, {
        method: 'PUT', body: { options, revision: state.packageSettings.revision },
      }), id);
      const readback = validatePackageSettings(await api(`/plugin-packages/${encodeURIComponent(id)}/settings`), id);
      if (epoch !== state.sessionEpoch || !state.authenticated || !state.plugin || state.plugin.record.id !== ruleId || rulePackageId(state.plugin.record) !== id) throw new Error('保存期间会话或所选插件已变化。');
      if (!deepEqual(result.options, options) || !deepEqual(readback.options, options) || !deepEqual(result.options, readback.options)
          || !deepEqual(result.revision, readback.revision)) throw new Error('插件包设置已提交，但读回值或修订版本不一致；草稿已保留。');
      state.packageSettings = readback; state.packageEditorError = '';
      return readback;
    } finally { state.packageSettingsBusy = false; updatePluginDirty(); }
  }
  function applyPlugin(record, { isNew = false, preserve = {}, preservePackageEditor = false } = {}) {
    const owner = rulePackageId(record);
    const selector = $('plugin-package-id');
    const choices = [new Option('未关联插件（通用规则）', ''), ...(state.packages || []).map(item => new Option(item.name || item.id, item.id))];
    if (owner && !choices.some(item => item.value === owner)) choices.push(new Option(`${owner}（插件包不可用）`, owner));
    selector.replaceChildren(...choices); selector.disabled = !isNew && !!owner;
    state.plugin = { record, isNew, base: { id: String(record.id || ''), package_id: owner, name: record.name || '', filename: record.filename || '', code: record.code || '' } };
    const values = { ...state.plugin.base, ...preserve };
    for (const [key, value] of Object.entries(values)) $(`plugin-${key.replace("_", "-")}`).value = value;
    $('plugin-id').readOnly = !isNew;
    $('plugin-name').required = isNew;
    $('plugin-filename').required = isNew;
    $('plugin-empty').hidden = true; $('plugin-editor').hidden = false;
    $('plugin-rename').disabled = state.pluginBusy || isNew; $('plugin-rollback').disabled = state.pluginBusy || isNew; $('plugin-preview').disabled = state.pluginBusy || isNew;
    setText('plugin-save', isNew ? '创建规则' : '保存脚本');
    setText('plugin-version-label', isNew ? '规则尚未创建 · 创建后固定稳定 ID' : `稳定 ID：${record.id} · 当前规则版本 v${record.version}`);
    $('plugin-rollback-version').value = '';
    const versions = record.versions || record.version_history || record.history;
    setText('plugin-version-history', Array.isArray(versions) ? `已知规则历史版本：${versions.map(v => typeof v === 'object' ? v.version : v).join('、')}` : '输入已有规则历史版本号。不存在的版本会由服务端明确返回错误。');
    if (!preservePackageEditor) renderPackageEditor();
    updatePluginDirty(); renderPlugins();
  }
  async function selectPlugin(id) {
    if (state.pluginBusy || state.packageSettingsBusy) throw new Error('插件正在保存，请稍后再切换。');
    if (state.plugin && !state.plugin.isNew && String(state.plugin.record.id) === String(id)) return;
    if (!confirmPluginLoss()) return;
    await loadPackages();
    const before = state.plugin ? pluginSnapshot() : null;
    const serial = ++state.pluginRequest;
    const record = pluginRecord(await api(`/plugins/${encodeURIComponent(id)}`), id);
    const settingsResult = await readPackageSettings(rulePackageId(record));
    if (serial !== state.pluginRequest) return;
    if (!state.authenticated) return;
    if (before && !deepEqual(before, pluginSnapshot()) && !window.confirm('读取规则期间编辑内容发生了变化。仍要切换并放弃这些修改吗？')) return;
    state.packageSettings = settingsResult.value; state.packageEditorError = settingsResult.error;
    applyPlugin(record); formError('plugin-error', ''); $('plugin-validation').hidden = true; $('preview-result').hidden = true;
  }
  function newPlugin() {
    if (state.pluginBusy || state.packageSettingsBusy) { toast('规则或包设置正在保存，请稍后再新建。', true); return; }
    if (!confirmPluginLoss('新建规则会丢弃当前未保存的修改，是否继续？')) return;
    state.pluginRequest += 1;
    state.packageSettings = null; state.packageEditorError = '';
    applyPlugin({ id: '', name: '', filename: '', code: '', version: null }, { isNew: true });
    formError('plugin-error', ''); $('plugin-validation').hidden = true; $('preview-result').hidden = true; $('plugin-id').focus();
  }
  function lockPlugin(locked) {
    state.pluginBusy = locked;
    $('plugin-fields').disabled = locked;
    for (const id of ['plugin-new', 'plugin-save', 'plugin-discard', 'plugin-validate']) $(id).disabled = locked;
    for (const id of ['plugin-rename', 'plugin-rollback', 'plugin-preview']) $(id).disabled = locked || !state.plugin || state.plugin.isNew;
    renderPlugins();
  }
  async function savePlugin() {
    if (state.pluginBusy) throw new Error('另一项插件写入尚未完成。');
    if (!state.plugin) throw new Error('请先选择或新增规则。');
    const draft = pluginSnapshot();
    const create = state.plugin.isNew;
    if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(draft.id)) throw new Error('稳定 ID 需以字母或数字开头，限 64 位，可包含点、下划线或连字符。');
    if (!draft.code.trim()) throw new Error('规则脚本不能为空。');
    if (create && (!draft.name || !draft.filename)) throw new Error('创建规则时，名称和文件名不能为空。');
    if (create && !/^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.py$/.test(draft.filename)) throw new Error('文件名需以字母或数字开头，仅使用字母、数字、点、下划线或连字符，并以 .py 结尾。');
    const expectedVersion = state.plugin.record.version;
    lockPlugin(true);
    try {
      const assignmentChanged = draft.package_id !== state.plugin.base.package_id;
      const body = create ? { id: draft.id, name: draft.name, filename: draft.filename, code: draft.code } : { code: draft.code, expected_version: expectedVersion };
      if ((create && draft.package_id) || assignmentChanged) body.package_id = draft.package_id || null;
      await api(create ? '/plugins' : `/plugins/${encodeURIComponent(draft.id)}`, { method: create ? 'POST' : 'PUT', body });
      const record = pluginRecord(await api(`/plugins/${encodeURIComponent(draft.id)}`), draft.id);
      if (record.code !== draft.code || rulePackageId(record) !== draft.package_id) throw new Error('保存请求已返回，但读回脚本或所属插件与本次内容不同。草稿已保留，请检查版本冲突。');
      if (create || assignmentChanged) {
        const settings = await readPackageSettings(rulePackageId(record));
        state.packageSettings = settings.value; state.packageEditorError = settings.error;
      }
      applyPlugin(record, { preserve: create ? {} : { name: draft.name, filename: draft.filename }, preservePackageEditor: !create && !assignmentChanged });
      await loadResource('plugins', { strict: true });
      toast(pluginDirty() ? `脚本已保存为规则版本 v${record.version}；名称或文件名尚未应用时，请使用「应用重命名」；包设置需独立保存。` : `规则脚本已保存 · 规则版本 v${record.version}。`);
    } finally { lockPlugin(false); }
  }
  async function renamePlugin() {
    if (state.pluginBusy) throw new Error('另一项插件写入尚未完成。');
    if (!state.plugin || state.plugin.isNew) throw new Error('请先创建规则。');
    const draft = pluginSnapshot(); const id = state.plugin.record.id;
    if (!draft.name || !/^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.py$/.test(draft.filename)) throw new Error('请填写名称和安全的 ASCII .py 文件名。');
    lockPlugin(true);
    try {
      await api(`/plugins/${encodeURIComponent(id)}/rename`, { method: 'POST', body: { name: draft.name, filename: draft.filename } });
      const record = pluginRecord(await api(`/plugins/${encodeURIComponent(id)}`), id);
      if (record.name !== draft.name || record.filename !== draft.filename) throw new Error('重命名后的读回值不一致，请刷新确认；当前脚本草稿仍保留。');
      applyPlugin(record, { preserve: { code: draft.code, package_id: draft.package_id }, preservePackageEditor: true });
      await loadResource('plugins', { strict: true });
      toast(pluginDirty() ? '已应用重命名，稳定 ID 不变；脚本或包设置的未保存内容仍保留，请分别保存。' : '已应用重命名，稳定 ID 不变。');
    } finally { lockPlugin(false); }
  }
  async function discardPlugin() {
    if (state.pluginBusy) throw new Error('插件正在写入，暂时不能放弃修改。');
    if (!state.plugin || !confirmPluginLoss('确定放弃未保存的脚本、名称、文件名和插件包设置？')) return;
    if (state.plugin.isNew) { state.plugin = null; $('plugin-editor').hidden = true; $('plugin-empty').hidden = false; updatePluginDirty(); renderPlugins(); return; }
    const id = state.plugin.record.id;
    const record = pluginRecord(await api(`/plugins/${encodeURIComponent(id)}`), id);
    const settingsResult = await readPackageSettings(rulePackageId(record));
    state.packageSettings = settingsResult.value; state.packageEditorError = settingsResult.error;
    applyPlugin(record); formError('plugin-error', ''); toast('已重新读取保存的规则版本和插件包设置。');
  }
  async function validatePlugin() {
    const code = $('plugin-code').value;
    if (!code.trim()) throw new Error('请先输入脚本。');
    const body = await api('/plugins/validate', { method: 'POST', body: { code } });
    if (typeof body.valid !== 'boolean' || !Array.isArray(body.errors)) throw new Error('校验 API 缺少 valid / errors，无法判断结果。');
    const target = $('plugin-validation'); target.hidden = false; target.className = `result-box ${body.valid ? 'success' : 'danger'}`;
    target.replaceChildren(el('strong', '', body.valid ? '脚本校验通过' : '脚本校验未通过'));
    if (body.errors.length) target.append(el('pre', '', body.errors.join('\n')));
    target.append(el('p', 'field-help', '校验仅检查当前脚本，不会保存或执行脚本，也不写入作品；输出计划需先保存规则再预览。'));
  }
  async function rollbackPlugin() {
    if (state.pluginBusy) throw new Error('另一项插件写入尚未完成。');
    if (!state.plugin || state.plugin.isNew) throw new Error('请先选择已保存的规则。');
    const version = optionalInteger($('plugin-rollback-version').value, '规则历史版本');
    if (!version) throw new Error('请输入要回退的规则历史版本号。');
    if (!confirmPluginLoss('规则版本回退将替换未保存的编辑内容，是否继续？')) return;
    if (!window.confirm(`读取历史规则版本 v${version} 并生成新的规则版本？\n当前排队任务仍按各自固定的规则版本执行，不会自动重跑历史消息。`)) return;
    const id = state.plugin.record.id;
    lockPlugin(true);
    try {
      await api(`/plugins/${encodeURIComponent(id)}/rollback`, { method: 'POST', body: { version } });
      const record = pluginRecord(await api(`/plugins/${encodeURIComponent(id)}`), id);
      applyPlugin(record); await loadResource('plugins', { strict: true }); $('preview-result').hidden = true; toast(`已从历史规则版本 v${version} 生成新的规则版本 v${record.version}。`);
    } finally { lockPlugin(false); }
  }
  async function previewPlugin() {
    if (!state.plugin || state.plugin.isNew) throw new Error('请先创建并保存规则，再预览实际文案。');
    const source = parseObject($('preview-message').value || '{}', '来源字段');
    let media;
    try { media = JSON.parse($('preview-media').value || '[]'); } catch (error) { throw new Error(`媒体清单格式错误：${error.message}`); }
    if (!Array.isArray(media) || media.some(item => !isObject(item) || item.id === undefined || !item.type)) throw new Error('媒体清单需为数组，每项至少提供实际 id 与 type。');
    assertSafeKeys(media);
    const caption = $('preview-caption').value;
    if (!caption.trim()) throw new Error('请粘贴实际 caption 文案。');
    const body = { ...source, caption, media };
    if ($('plugin-code').value !== state.plugin.base.code) body.code = $('plugin-code').value;
    const result = await api(`/plugins/${encodeURIComponent(state.plugin.record.id)}/preview`, { method: 'POST', body });
    if (!isObject(result.metadata) || !Array.isArray(result.items)) throw new Error('预览 API 缺少 metadata / items，不能构造输出计划。');
    const target = $('preview-result'); target.hidden = false;
    const metadata = el('dl', 'preview-metadata');
    for (const [label, key] of [['标题', 'title'], ['作者（文案解析）', 'author'], ['简介', 'plot']]) metadata.append(el('dt', '', label), el('dd', '', printable(result.metadata[key], '未解析到')));
    target.replaceChildren(el('h3', '', '文案解析结果'), metadata, el('h3', '', `输出计划 · ${result.items.length} 项`));
    for (const item of result.items) {
      const node = el('div', 'plan-item'); node.append(el('strong', '', printable(item.title)), el('p', '', `作者：${printable(item.author)} · 视频：${printable(item.video_id)} · 封面：${printable(item.poster_id)}`));
      if (item.directory) node.append(el('p', 'mono', item.directory));
      node.append(el('pre', '', JSON.stringify(item, null, 2))); target.append(node);
    }
    if (!result.items.length) target.append(el('p', 'field-help', '此文案没有可用的输出项。请检查实际媒体与规则要求。'));
    target.append(el('p', 'field-help', `规则 ${printable(result.plugin_id)} · 规则版本 ${printable(result.plugin_version)}${own(body, 'code') ? ' · 含未保存脚本（预览接口不支持，请先保存）' : ''}。仅预览，未写入文件。`));
  }

  // Paths mirror existing application configuration; absent values are never
  // written merely because the control rendered an empty field.
  const SETTINGS_SCHEMA = [
    ['下载与存储', '原下载器常用参数，监听来源在任务页面单独管理。', [
      ['save_path', '下载保存目录', 'text'], ['max_download_task', '最大并行下载任务', 'integer'],
      ['max_concurrent_transmissions', '并行传输数', 'integer'], ['start_timeout', '启动超时（秒）', 'integer'],
      ['file_path_prefix', '目录层级字段', 'list', '逗号分隔，例如 chat_title、media_datetime、media_type。'],
      ['file_name_prefix', '文件名前缀字段', 'list', '沿用原配置支持的字段顺序，逗号分隔。'],
      ['file_name_prefix_split', '文件名前缀分隔符', 'text'], ['date_format', '目录日期格式', 'text'],
      ['media_types', '默认媒体类型', 'media'], ['file_formats', '媒体扩展名规则（JSON 对象）', 'json'],
      ['hide_file_name', '隐藏文件名', 'boolean'], ['drop_no_audio_video', '跳过无音轨视频', 'boolean'], ['enable_download_txt', '下载文本内容', 'boolean'],
    ]],
    ['连接与管理', 'API ID 为正整数；敏感凭据永不回显，新值留空保留原值。', [
      ['api_id', 'Telegram API ID', 'integer'], ['api_hash', 'Telegram API Hash', 'password'], ['bot_token', 'Bot Token', 'password'], ['web_login_secret', '网页管理密码', 'password'],
      ['web_host', '管理服务监听地址', 'text'], ['web_port', '管理服务端口', 'integer'],
      ['language', '项目语言', 'text', '沿用原项目语言代码，例如 EN / ZH。'], ['log_level', '日志级别', 'select', '', ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']],
      ['allowed_user_ids', '允许的 Bot 用户 ID', 'ids', '逗号或换行分隔。'], ['debug_web', 'Web 调试模式', 'boolean'], ['restart_program', '允许程序自动重启', 'boolean'],
    ]],
    ['网络代理', '字段保留原项目 proxy 结构，修改后通常需要重启。', [
      ['proxy.enabled', '启用代理', 'boolean'], ['proxy.scheme', '代理协议', 'text'], ['proxy.hostname', '代理主机', 'text'], ['proxy.port', '代理端口', 'integer'], ['proxy.username', '代理用户名', 'text'], ['proxy.password', '代理密码', 'password'],
    ]],
    ['上传与转存', '沿用原项目上传适配器及配置，不在网页内启动外部程序。', [
      ['upload_drive.enable_upload_file', '启用云盘上传', 'boolean'], ['upload_drive.upload_adapter', '上传适配器', 'text'], ['upload_drive.rclone_path', 'rclone 可执行文件路径', 'text'], ['upload_drive.remote_dir', '云盘目标目录', 'text'], ['upload_drive.before_upload_file_zip', '上传前打包', 'boolean'], ['upload_drive.after_upload_file_delete', '上传后删除本地文件', 'boolean'], ['after_upload_telegram_delete', '转存 Telegram 后删除本地文件', 'boolean'],
    ]],
  ];
  function settingDisplay(value, type) {
    if (type === 'password') return '';
    if (type === 'boolean') return value === true;
    if (type === 'media') return Array.isArray(value) ? value : [];
    if (['list', 'ids'].includes(type)) return Array.isArray(value) ? value.join(', ') : printable(value, '');
    if (type === 'json') return value === undefined ? '' : JSON.stringify(value, null, 2);
    return printable(value, '');
  }
  function discoverSecrets(value, configured, prefix = '') {
    const result = [];
    if (!isObject(value)) return result;
    for (const [key, child] of Object.entries(value)) {
      const path = prefix ? `${prefix}.${key}` : key;
      if (isSecretPath(path, configured) || isMasked(child)) result.push(path);
      else if (isObject(child)) result.push(...discoverSecrets(child, configured, path));
    }
    return result;
  }
  function settingsField(definition, settings, configured) {
    const [path, label, suppliedType, help = '', options = []] = definition;
    const secret = suppliedType === 'password' || isSecretPath(path, configured) || isMasked(getPath(settings, path));
    const type = secret ? 'password' : suppliedType;
    const wrapper = el('div', `field${['json', 'media', 'ids'].includes(type) ? ' full-span' : ''}`);
    const labelNode = el('label', '', label);
    const id = `setting-${state.settingsFields.length}`;
    labelNode.htmlFor = id;
    let input;
    if (type === 'boolean') {
      labelNode.className = 'check-label'; input = el('input'); input.type = 'checkbox'; labelNode.prepend(input); wrapper.append(labelNode);
    } else if (type === 'media') {
      input = el('div', 'checkbox-grid'); input.id = id; input.setAttribute('role', 'group'); input.setAttribute('aria-label', label);
      const values = settingDisplay(getPath(settings, path), type);
      const types = [...MEDIA, ...values.filter(value => !MEDIA.some(([key]) => key === value)).map(value => [value, value])];
      for (const [key, name] of types) { const node = el('label', 'check-label'); const checkbox = el('input'); checkbox.type = 'checkbox'; checkbox.value = key; checkbox.checked = values.includes(key); node.append(checkbox, el('span', '', name)); input.append(node); }
      wrapper.append(labelNode, input);
    } else {
      input = el(type === 'json' || type === 'ids' ? 'textarea' : type === 'select' ? 'select' : 'input');
      if (input.tagName === 'INPUT') input.type = type === 'integer' ? 'number' : type === 'password' ? 'password' : 'text';
      if (type === 'integer') { input.step = '1'; input.min = path === 'api_id' || path.includes('port') ? '1' : '0'; }
      if (type === 'password') { input.autocomplete = 'new-password'; input.placeholder = configured.includes(path) || getPath(settings, path) ? '已配置 · 留空保持不变' : '未配置 · 可选填新值'; }
      if (type === 'json') { input.rows = 5; input.className = 'mono'; input.spellcheck = false; }
      if (type === 'ids') input.rows = 2;
      if (type === 'select') {
        const value = settingDisplay(getPath(settings, path), type);
        input.append(new Option('未配置', ''), ...options.map(option => new Option(option, option)));
        if (value && !options.includes(value)) input.append(new Option(value, value));
      }
      wrapper.append(labelNode, input);
    }
    input.id = id;
    if (type === 'boolean') input.checked = settingDisplay(getPath(settings, path), type);
    else if (type !== 'media') input.value = settingDisplay(getPath(settings, path), type);
    const note = [help, state.settings.restartFields.includes(path) ? '此项修改后需重启。' : ''].filter(Boolean).join(' ');
    if (note || secret) {
      const text = el('p', 'field-help', secret ? `${note ? `${note} ` : ''}仅填写新值；留空不清空、不发送已隐藏的值。` : note);
      text.id = `${id}-help`; input.setAttribute('aria-describedby', text.id); wrapper.append(text);
    }
    const field = { path, label, type, input };
    field.initial = fieldValue(field);
    state.settingsFields.push(field);
    return wrapper;
  }
  function fieldValue(field) {
    if (field.type === 'boolean') return field.input.checked;
    if (field.type === 'media') return [...field.input.querySelectorAll('input:checked')].map(node => node.value);
    return field.input.value;
  }
  function updateSettingsDirty() {
    state.settingsDirty = !!state.settings && ($('settings-json').value !== state.settings.initialJSON || state.settingsFields.some(field => !deepEqual(fieldValue(field), field.initial)));
    $('settings-nav-dirty').hidden = !state.settingsDirty;
    setText('settings-dirty-label', state.settingsDirty ? '有未保存的设置' : '没有未保存的修改');
    document.querySelector('.settings-save-bar').classList.toggle('has-changes', state.settingsDirty);
  }
  async function loadSettings() {
    const alreadyLocked = state.settingsBusy;
    lockSettings(true);
    if (!state.settings) loading($('settings-loading'), '正在读取脱敏配置…');
    try {
      const body = await api('/settings');
      if (!isObject(body.settings) || !Array.isArray(body.configured_secrets)) throw new Error('设置 API 缺少 settings / configured_secrets，无法安全处理隐藏值。');
      const configured = body.configured_secrets.filter(name => typeof name === 'string');
      const settings = redactSettings(assertSafeKeys(body.settings), configured);
      const initialJSON = JSON.stringify(settings, null, 2);
      state.settings = { values: settings, configured, revision: body.revision, restartFields: Array.isArray(body.restart_required_fields) ? body.restart_required_fields : [], initialJSON };
      state.settingsFields = [];
      const known = new Set(SETTINGS_SCHEMA.flatMap(([, , definitions]) => definitions.map(([path]) => path)));
      const dynamicSecrets = [...new Set([...configured, ...discoverSecrets(settings, configured)])].filter(path => !known.has(path) && !path.split('.').some(part => /^\d+$/.test(part)) && !isObject(getPath(settings, path)) && !Array.isArray(getPath(settings, path)));
      const schema = [...SETTINGS_SCHEMA];
      if (dynamicSecrets.length) schema.push(['其他敏感配置', '来自服务端已有的脱敏字段。', dynamicSecrets.map(path => [path, path, 'password'])]);
      $('settings-fields').replaceChildren(...schema.map(([title, description, definitions]) => {
        const section = el('section', 'panel settings-section'); const heading = el('div', 'panel-heading'); const text = el('div'); text.append(el('h2', '', title), el('p', '', description)); heading.append(text);
        const grid = el('div', 'form-grid'); grid.append(...definitions.map(definition => settingsField(definition, settings, configured))); section.append(heading, grid); return section;
      }));
      $('settings-json').value = initialJSON; $('settings-form').hidden = false; $('settings-loading').replaceChildren(); formError('settings-error', ''); updateSettingsDirty();
      return body;
    } catch (error) {
      const target = $('settings-loading'); target.replaceChildren(el('div', 'resource-error', `设置读取失败：${error.message}`));
      throw error;
    } finally { if (!alreadyLocked) lockSettings(false); }
  }
  function lockSettings(locked) {
    state.settingsBusy = locked;
    $('settings-form').querySelectorAll('input, select, textarea, button').forEach(node => { node.disabled = locked; });
  }
  function apiIdInteger(value) {
    const validType = typeof value === 'number' || typeof value === 'string' && /^[0-9]+$/.test(value);
    const number = validType ? Number(value) : NaN;
    if (!Number.isSafeInteger(number) || number < 1) throw new Error('Telegram API ID 必须是大于 0 的安全整数。');
    return number;
  }
  function parseSettingField(field) {
    const value = fieldValue(field);
    if (field.path === 'api_id') {
      if (value === '' || isMasked(value)) return undefined;
      return apiIdInteger(value);
    }
    if (field.type === 'boolean' || field.type === 'media') return value;
    if (field.type === 'password') return value || undefined;
    if (field.type === 'integer') {
      if (value === '') throw new Error(`${field.label} 不能为空；若不修改，请恢复原值。`);
      const number = Number(value);
      if (!Number.isSafeInteger(number) || number < 0) throw new Error(`${field.label} 必须是非负整数。`);
      return number;
    }
    if (field.type === 'json') return parseObject(value || '{}', field.label);
    if (field.type === 'list') return parseList(value);
    if (field.type === 'ids') return parseList(value).map(id => { const number = Number(id); if (!Number.isSafeInteger(number)) throw new Error(`${field.label} 需要有效整数 ID。`); return number; });
    return value;
  }
  async function saveSettings() {
    if (state.settingsBusy) throw new Error('配置仍在读取或写入，请稍后再试。');
    if (!state.settings) throw new Error('设置尚未加载。');
    const advanced = parseObject($('settings-json').value, '高级配置');
    const configured = state.settings.configured;
    const patch = settingsDiff(state.settings.values, advanced, configured);
    for (const field of state.settingsFields) {
      if (deepEqual(fieldValue(field), field.initial)) continue;
      const value = parseSettingField(field);
      if (value !== undefined) setPath(patch, field.path, value);
    }
    if (own(patch, 'api_id')) patch.api_id = apiIdInteger(patch.api_id);
    if (!Object.keys(patch).length) { toast('没有需要保存的配置变化。'); return; }
    const body = { ...patch };
    if (state.settings.revision !== undefined && state.settings.revision !== null) body.revision = state.settings.revision;
    lockSettings(true);
    try {
    const response = await api('/settings', { method: 'PUT', body });
    // Exact target readback also refreshes the revision and clears secret inputs.
    let verification;
    try { verification = await api('/settings'); }
    catch (error) {
      if (error.status === 401 && own(patch, 'web_login_secret')) {
        state.settingsNeedsRecheck = true;
        state.settingsFields.filter(field => field.type === 'password').forEach(field => { field.input.value = ''; });
        showAuth('管理凭据已提交，当前会话已失效。请用新密码登录，登录后将重新读取设置以确认结果。');
        return;
      }
      throw error;
    }
    if (!isObject(verification.settings)) throw new Error('配置保存后读回失败。未清除本地草稿，请刷新确认。');
    function verify(expected, actual, prefix = '') {
      for (const [key, value] of Object.entries(expected)) {
        const path = prefix ? `${prefix}.${key}` : key;
        if (isSecretPath(path, configured) || state.settingsFields.some(field => field.type === 'password' && field.path === path)) continue;
        if (isObject(value)) verify(value, isObject(actual && actual[key]) ? actual[key] : {}, path);
        else if (!deepEqual(value, actual && actual[key])) throw new Error(`配置 ${path} 的保存值与读回值不同，草稿已保留，请检查。`);
      }
    }
    verify(patch, verification.settings);
    await loadSettings();
    const fields = Array.isArray(response.restart_required) ? response.restart_required : [];
    const restart = fields.length ? `以下设置需重启程序后生效：${fields.join('、')}。` : response.restart_required === true ? '部分设置需重启程序后生效。' : '配置已保存。运行端未列出额外的重启项；连接类配置通常在下次启动时生效。';
    $('settings-restart').textContent = restart; $('settings-restart').hidden = false;
    toast(fields.length || response.restart_required === true ? '设置已保存，部分配置需要重启。' : '设置已保存并重新读取确认。');
    } finally { lockSettings(false); }
  }

  function setRestartStatus(message, tone = '') {
    const node = $('settings-restart-instance-status');
    node.textContent = message || '';
    node.hidden = !message;
    node.className = tone === 'danger' ? 'field-help error-reason' : 'field-help';
  }
  async function waitForNewProcess(oldProcessInstanceId) {
    const deadline = Date.now() + RESTART_TIMEOUT_MS;
    while (Date.now() < deadline) {
      let reachable = false;
      try {
        if (!(await refreshStatus())) return false;
        reachable = true;
      } catch (error) {
        if (!state.authenticated) return false;
        // Brief connection failures and proxy errors are expected during exec.
        // Retry reads only; never resend the mutating restart request.
        if (!error.retryable && ![502, 503, 504].includes(error.status)) throw error;
      }
      if (reachable) {
        const latest = state.status;
        if (!latest || typeof latest.process_instance_id !== 'string' || !latest.process_instance_id) throw new Error('状态接口缺少程序启动标识，无法确认重启结果。');
        if (typeof latest.restarting !== 'boolean') throw new Error('状态接口缺少 restarting 状态，无法确认重启结果。');
        if (latest.process_instance_id !== oldProcessInstanceId && latest.restarting === false) return true;
      }
      const remaining = deadline - Date.now();
      if (remaining <= 0) break;
      await new Promise(resolve => window.setTimeout(resolve, Math.min(RESTART_POLL_MS, remaining)));
    }
    return false;
  }
  async function restartProgram() {
    if (state.restartBusy) return;
    if (state.settingsBusy) {
      setRestartStatus('设置正在读取或保存，请完成后再重启程序。', 'danger');
      return;
    }
    if (state.settingsDirty) {
      setRestartStatus('检测到未保存的设置，请先保存设置，再重启程序。', 'danger');
      toast('请先保存设置，再重启程序。', true);
      return;
    }
    if (!state.settings) {
      setRestartStatus('设置尚未读取，请重新读取设置后再重试。', 'danger');
      toast('设置尚未读取，未提交重启请求。', true);
      return;
    }
    if (!state.authenticated) return;
    if (!window.confirm('重启当前 Python 程序并应用已保存的设置？\n\n网页管理与正在进行的下载可能短暂中断。若监听地址或端口已修改，请在重启后使用新的地址访问。')) return;

    state.restartBusy = true;
    lockSettings(true);
    try {
      setRestartStatus('正在提交程序重启请求…');
      const accepted = await api('/restart', { method: 'POST', body: {}, expectedStatus: 202 });
      if (accepted.restarting !== true || typeof accepted.already_requested !== 'boolean' || typeof accepted.process_instance_id !== 'string' || !accepted.process_instance_id) {
        throw new Error('重启接口未返回有效的请求确认，未开始等待启动结果。');
      }
      setRestartStatus('重启请求已接受；正在等待新程序启动，网页与下载可能短暂中断…');
      const started = await waitForNewProcess(accepted.process_instance_id);
      if (!state.authenticated) return;
      if (!started) throw new Error('等待新程序启动超时。');
      $('settings-restart').hidden = true;
      setRestartStatus('已确认新程序启动。如监听地址或端口已变更，请从新的地址访问。');
      toast('程序已重启，并已确认新程序启动。');
    } catch (error) {
      if (!state.authenticated) return;
      const detail = error.status === 503 ? '服务端当前不支持程序内重启。' : error.message || '请求失败。';
      const message = `未能确认新程序已启动，未标记为成功。${detail}请手动刷新；若监听地址或端口已变更，请访问新的地址或端口。`;
      setRestartStatus(message, 'danger');
      throw new Error(message);
    } finally { state.restartBusy = false; lockSettings(false); }
  }

  function eventRow(event) {
    const row = el('div', 'log-row'); const level = String(event.level || 'INFO').toUpperCase();
    row.append(el('time', 'log-time', formatTime(event.time)), badge(level, ['ERROR', 'CRITICAL'].includes(level) ? 'danger' : ['WARNING', 'WARN'].includes(level) ? 'warning' : 'neutral'), el('p', 'log-message', printable(event.message, '（空事件）'))); return row;
  }
  function renderEvents() {
    const target = $('events-list');
    if (!resourceReady('events', target)) return;
    const query = $('event-search').value.trim().toLocaleLowerCase(); const level = $('event-level').value;
    const events = collection('events').filter(event => (!level || (String(event.level).toUpperCase() === 'WARN' ? 'WARNING' : String(event.level).toUpperCase()) === level) && printable(event.message, '').toLocaleLowerCase().includes(query));
    setText('event-count', `${events.length} / ${collection('events').length} 条`);
    if (!events.length) empty(target, '暂无匹配的运行日志', '服务端记录的新事件会自动出现在这里。', 'terminal');
    else target.replaceChildren(...events.map(eventRow));
  }
  function hasDirtyDrafts() { return pluginDirty() || state.settingsDirty; }
  function canCloseDialog(id) {
    if (id === 'channel-dialog') return state.dialogBaseline[id] === JSON.stringify(channelPayload()) || window.confirm('关闭会丢弃未保存的任务修改，是否继续？');
    if (id === 'backfill-dialog') return state.dialogBaseline[id] === backfillSnapshot() || window.confirm('关闭会丢弃尚未提交的补采范围，是否继续？');
    return true;
  }
  function initialize() {
    document.querySelectorAll('[data-icon]').forEach(node => node.append(icon(node.dataset.icon)));
    $('boot-retry').addEventListener('click', () => void bootstrap());
    $('auth-form').addEventListener('submit', event => { event.preventDefault(); void run($('auth-submit'), async () => {
      const password = $('auth-password').value;
      if (state.setup && password !== $('auth-password-confirm').value) throw new Error('两次输入的密码不一致。');
      if (state.setup && password.length < 12) throw new Error('初始化管理密码至少需要 12 位。');
      await api(state.setup ? '/auth/setup' : '/auth/login', { method: 'POST', body: state.setup ? { setup_token: $('setup-token').value, password } : { password } });
      $('auth-form').reset();
      await bootstrap();
    }, 'auth-error'); });
    $('logout').addEventListener('click', () => void run($('logout'), async () => {
      if (hasDirtyDrafts() && !window.confirm('当前有未保存的修改。退出后不会保存这些内容，是否继续？')) return;
      await api('/auth/logout', { method: 'POST' });
      const result = await api('/status');
      if (result.authenticated !== false) throw new Error('无法确认会话已退出，请刷新页面。');
      state.authenticated = false; state.csrf = result.csrf_token || ''; state.setup = result.setup_required === true;
      state.sessionEpoch += 1; state.packageRequest += 1; state.packageLoad = null;
      resetArchiveTaskTracking();
      state.packages = null; state.packageErrors.clear(); state.packageSettings = null; state.packageEditor = null;
      state.channelPluginOptions = {}; state.channelSourceRecord = {}; state.channelOptionsOwner = '';
      // Explicit logout discards drafts and private cached data. Expiry does not.
      state.plugin = null; state.settings = null; state.settingsFields = []; state.settingsDirty = false; state.settingsNeedsRecheck = false;
      for (const key of Object.keys(state.data)) state.data[key] = null;
      state.errors = {};
      $('plugin-form').reset(); $('preview-form').reset(); $('settings-fields').replaceChildren(); $('settings-json').value = '';
      $('plugin-package-editor').replaceChildren(); $('plugin-package-editor').hidden = true;
      $('preview-result').replaceChildren(); $('preview-result').hidden = true; $('settings-restart').hidden = true;
      $('plugin-editor').hidden = true; $('plugin-empty').hidden = false; $('settings-form').hidden = true;
      updatePluginDirty(); $('settings-nav-dirty').hidden = true; showAuth(); toast('已退出管理会话。');
    }));
    window.addEventListener('hashchange', () => activatePage(routeFromHash()));
    $('menu-toggle').addEventListener('click', () => $('sidebar').classList.contains('is-open') ? closeMenu() : openMenu());
    $('sidebar-scrim').addEventListener('click', closeMenu);
    window.addEventListener('resize', syncMenuAccessibility);
    syncMenuAccessibility();
    $('sidebar').addEventListener('keydown', event => {
      if (event.key !== 'Tab' || !$('sidebar').classList.contains('is-open')) return;
      const nodes = [...$('sidebar').querySelectorAll('a[href], button:not(:disabled)')];
      if (event.shiftKey && document.activeElement === nodes[0]) { event.preventDefault(); nodes[nodes.length - 1].focus(); }
      else if (!event.shiftKey && document.activeElement === nodes[nodes.length - 1]) { event.preventDefault(); nodes[0].focus(); }
    });
    document.addEventListener('keydown', event => { if (event.key === 'Escape' && $('sidebar').classList.contains('is-open')) { closeMenu(); $('menu-toggle').focus(); } });
    $('refresh').addEventListener('click', () => void run($('refresh'), async () => { if (await refreshStatus()) await refreshPage({ explicit: true }); }));
    document.addEventListener('visibilitychange', () => {
      stopPoll();
      if (!document.hidden && state.authenticated) void (async () => { try { if (await refreshStatus()) await refreshPage(); } catch (error) { showGlobalError(error); } finally { schedulePoll(); } })();
    });
    window.addEventListener('beforeunload', event => {
      if (hasDirtyDrafts() || $('channel-dialog').open && state.dialogBaseline['channel-dialog'] !== JSON.stringify(channelPayload()) || $('backfill-dialog').open && state.dialogBaseline['backfill-dialog'] !== backfillSnapshot()) { event.preventDefault(); event.returnValue = ''; }
    });
    document.querySelectorAll('[data-close]').forEach(node => node.addEventListener('click', () => { const id = node.dataset.close; if (canCloseDialog(id)) $(id).close(); }));
    document.querySelectorAll('dialog').forEach(dialog => dialog.addEventListener('cancel', event => { if (!canCloseDialog(dialog.id)) event.preventDefault(); }));
    $('channel-search').addEventListener('input', renderChannels);
    $('channel-plugin').addEventListener('change', syncChannelPlugin);
    $('channel-routing-mode').addEventListener('change', () => channelRoutingAction(() => syncChannelRouting()));
    $('channel-add-rule').addEventListener('click', () => channelRoutingAction(addChannelRule));
    $('channel-route-preview').addEventListener('click', () => { void run($('channel-route-preview'), previewChannelRouting, 'channel-error'); });
    $('channel-form').addEventListener('input', () => { state.channelPreviewEpoch++; setText('channel-route-result', ''); });
    $('channel-form').addEventListener('submit', event => { event.preventDefault(); void run($('channel-submit'), saveChannel, 'channel-error'); });
    $('backfill-form').addEventListener('submit', event => { event.preventDefault(); void run($('backfill-submit'), saveBackfill, 'backfill-error'); });
    $('job-status').addEventListener('change', () => { state.jobStatus = $('job-status').value; state.jobOffset = 0; void loadResource('jobs'); });
    $('download-toggle').addEventListener('click', () => void run($('download-toggle'), async () => {
      const current = currentDownloadState();
      if (!['pause', 'continue'].includes(current)) throw new Error('服务端未提供可识别的下载状态。');
      const next = current === 'pause' ? 'continue' : 'pause';
      await api('/downloads/state', { method: 'POST', body: { state: next } });
      await loadResource('downloads', { strict: true }); await refreshStatus();
      if (currentDownloadState() !== next) throw new Error('下载开关的读回状态不一致，请刷新确认。');
      toast(next === 'pause' ? '已暂停下载。' : '已允许继续下载。');
    }));
    $('archive-search').addEventListener('input', () => { state.archiveQuery.q = $('archive-search').value; changeArchiveQuery(true); });
    for (const [id, key] of [['archive-search-field', 'search_field'], ['archive-sort', 'sort'], ['archive-direction', 'direction']]) $(id).addEventListener('change', () => { state.archiveQuery[key] = $(id).value; changeArchiveQuery(); });
    $('archive-reset').addEventListener('click', () => {
      state.archiveQuery = { q: '', search_field: 'all', sort: 'archived_at', direction: 'desc', source_types: [], source_ids: [], plugin_ids: [], rule_ids: [], plugin_filters: {} };
      $('archive-search').value = ''; renderArchiveQueryControls(); changeArchiveQuery();
    });
    $('plugin-new').addEventListener('click', newPlugin);
    $('plugin-form').addEventListener('input', () => { updatePluginDirty(); $('plugin-validation').hidden = true; $('preview-result').hidden = true; });
    $('plugin-form').addEventListener('submit', event => { event.preventDefault(); void run($('plugin-save'), savePlugin, 'plugin-error'); });
    $('plugin-rename').addEventListener('click', () => void run($('plugin-rename'), renamePlugin, 'plugin-error'));
    $('plugin-discard').addEventListener('click', () => void run($('plugin-discard'), discardPlugin, 'plugin-error'));
    $('plugin-validate').addEventListener('click', () => void run($('plugin-validate'), validatePlugin, 'plugin-error'));
    $('plugin-rollback').addEventListener('click', () => void run($('plugin-rollback'), rollbackPlugin, 'plugin-error'));
    $('preview-form').addEventListener('submit', event => { event.preventDefault(); void run($('plugin-preview'), previewPlugin, 'preview-error'); });
    $('preview-form').addEventListener('input', () => { $('preview-result').hidden = true; });
    $('plugin-code').addEventListener('keydown', event => {
      if (event.key === 'Tab' && !event.shiftKey) { event.preventDefault(); const input = event.currentTarget; const start = input.selectionStart; const end = input.selectionEnd; input.setRangeText('    ', start, end, 'end'); updatePluginDirty(); }
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') { event.preventDefault(); $('plugin-form').requestSubmit(); }
    });
    $('settings-form').addEventListener('input', updateSettingsDirty);
    $('settings-form').addEventListener('change', updateSettingsDirty);
    $('settings-form').addEventListener('submit', event => { event.preventDefault(); void run($('settings-save'), saveSettings, 'settings-error'); });
    $('settings-reload').addEventListener('click', () => void run($('settings-reload'), async () => { if (!state.settingsDirty || window.confirm('重新读取会丢弃未保存的设置，是否继续？')) await loadSettings(); }, 'settings-error'));
    $('settings-restart-instance').addEventListener('click', () => void run($('settings-restart-instance'), restartProgram));
    $('event-search').addEventListener('input', renderEvents); $('event-level').addEventListener('change', renderEvents);
    void bootstrap();
  }

  // Test-only CommonJS entry; the served page neither exports nor seeds data.
  if (typeof module === 'object' && module.exports) {
    module.exports = { API, REDACTED, parseObject, parseList, deepEqual, getPath, setPath, isSecretPath, isMasked, redactSettings, settingsDiff, safePosterURL, decodeResponse, validateCollection, optionalInteger, formatBytes, formatSpeed };
    return;
  }
  initialize();
})();
