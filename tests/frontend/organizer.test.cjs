'use strict';
// Run: node --test tests/frontend/organizer.test.cjs
// DOM checks require jsdom: NODE_PATH=<scratch jsdom>/node_modules node --test ...
// API fixtures exist only in this test file, never in the served application.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const root = path.resolve(__dirname, '../..');
const script = fs.readFileSync(path.join(root, 'module/static/organizer/app.js'), 'utf8');
const archiveRegistryScript = fs.readFileSync(path.join(root, 'module/static/organizer/archive-card-registry.js'), 'utf8');
const embyArchiveCardScript = fs.readFileSync(path.join(root, 'plugins/emby/archive-card/archive-card.js'), 'utf8');
const embyPackageEditorScript = fs.readFileSync(path.join(root, 'plugins/emby/editor/editor.js'), 'utf8');
const html = fs.readFileSync(path.join(root, 'module/templates/organizer.html'), 'utf8');
const css = fs.readFileSync(path.join(root, 'module/static/organizer/style.css'), 'utf8');
const embyArchiveCardCss = fs.readFileSync(path.join(root, 'plugins/emby/archive-card/archive-card.css'), 'utf8');
const core = require(path.join(root, 'module/static/organizer/app.js'));
const { JSDOM } = require('jsdom');
const domTest = (name, fn) => test(name, fn);

test('local assets, seven real routes, tokens and no HTML injection sinks', () => {
  assert.match(html, /lang="zh-CN"/);
  assert.match(html, /name="viewport"/);
  for (const page of ['overview', 'channels', 'downloads', 'archives', 'plugins', 'settings', 'events']) assert.match(html, new RegExp(`data-view="${page}"`));
  assert.doesNotMatch(html, /(?:src|href)="https?:\/\//);
  assert.doesNotMatch(css, /@import|https?:\/\//);
  assert.doesNotMatch(script, /\.innerHTML\s*=|insertAdjacentHTML|document\.write\s*\(/);
  assert.match(script, /credentials: 'same-origin'/);
  assert.match(script, /X-CSRF-Token/);
  assert.match(script, /visibilitychange/);
  assert.match(html, /archive-card-registry\.js/);
  assert.doesNotMatch(html, /plugins\/emby|Emby 评级/);
  assert.doesNotMatch(script, /RATINGS|channel-rating|plugins\/emby|reaction_counts|reaction_counts_checked_at|Emby/);
  assert.match(html, /重启程序并应用设置/);
  assert.match(html, /只重启当前 Python 程序/);
  assert.doesNotMatch(html, /Compose 配置启用了容器自动重启|手动重启隔离实例/);
  assert.match(css, /var\(--border\)/);
  assert.doesNotMatch(html, /archive-action-progress/);
  assert.doesNotMatch(css, /\.archive-action-(?:progress|task)\b/);
  assert.match(html, /id="task-toasts" class="toasts task-toasts"/);
  assert.match(css, /\.task-toasts\s*\{[^}]*top:[^}]*bottom:\s*auto/s);
  assert.doesNotMatch(css, /\.archive-card\s*\{|\.archive-reaction-row/);
  assert.match(embyArchiveCardCss, /\.emby-archive-card/);
  assert.match(embyArchiveCardCss, /\.emby-archive-reaction-row/);
  assert.match(embyArchiveCardCss, /\.emby-archive-reaction-refresh/);
  assert.match(embyArchiveCardScript, /registry\.register\('emby'/);
  assert.match(embyPackageEditorScript, /保存包设置/);
  assert.doesNotMatch(embyArchiveCardScript, /\.innerHTML\s*=|insertAdjacentHTML|document\.write\s*\(/);
  assert.doesNotMatch(css, /#333\b/i);
  assert.match(css, /:focus-visible/);
  assert.match(css, /prefers-reduced-motion/);
  assert.match(css, /@media \(max-width: 720px\)/);
});

test('semantic text colors meet AA and form boundaries have non-text contrast', () => {
  const colors = Object.fromEntries([...css.matchAll(/(--[\w-]+): (#[0-9a-f]{6});/gi)].map(match => [match[1], match[2]]));
  const luminance = hex => {
    const channels = [1, 3, 5].map(start => parseInt(hex.slice(start, start + 2), 16) / 255).map(value => value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4);
    return channels[0] * .2126 + channels[1] * .7152 + channels[2] * .0722;
  };
  const contrast = (a, b) => { const values = [luminance(colors[a]), luminance(colors[b])].sort((x, y) => x - y); return (values[1] + .05) / (values[0] + .05); };
  for (const [foreground, background] of [['--text', '--background'], ['--muted', '--surface'], ['--subtle', '--surface-raised'], ['--accent', '--accent-dim'], ['--warning', '--warning-dim'], ['--danger', '--danger-dim'], ['--success', '--success-dim'], ['--accent-ink', '--accent-solid']]) assert.ok(contrast(foreground, background) >= 4.5, `${foreground} on ${background}`);
  assert.ok(contrast('--border-strong', '--field') >= 3);
  assert.ok(contrast('--border-strong', '--surface') >= 3);
});

test('all literal ID references resolve and template IDs are unique', () => {
  const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]);
  assert.equal(ids.length, new Set(ids).size);
  const referenced = [...script.matchAll(/\$\('([^']+)'\)/g)].map(match => match[1]);
  for (const id of new Set(referenced)) assert.ok(ids.includes(id), `missing #${id}`);
});

test('advanced settings preserve unknown fields and never send hidden secrets', () => {
  const baseline = core.redactSettings({ save_path: '/old', proxy: { password: '********', hostname: 'old' }, custom: { untouched: 7 }, web_login_secret: '********' }, ['proxy.password', 'web_login_secret']);
  assert.equal(baseline.proxy.password, core.REDACTED);
  const edited = JSON.parse(JSON.stringify(baseline));
  edited.save_path = '/new'; edited.proxy.hostname = 'new'; edited.custom.added = true;
  assert.deepEqual(core.settingsDiff(baseline, edited, ['proxy.password', 'web_login_secret']), { save_path: '/new', proxy: { hostname: 'new' }, custom: { added: true } });
  delete edited.custom.untouched;
  assert.equal(core.settingsDiff(baseline, edited).custom.untouched, undefined);
  edited.proxy.password = 'not-allowed-in-json';
  assert.throws(() => core.settingsDiff(baseline, edited), /密码输入框/);
  assert.throws(() => core.settingsDiff({}, { new_credential: 'unsafe' }), /密码输入框/);
  assert.throws(() => core.settingsDiff({}, { chat: [] }), /不能在高级/);
  assert.deepEqual(core.settingsDiff({ secret: core.REDACTED }, { secret: '' }), {});
  assert.deepEqual(core.settingsDiff({ entries: [{ token: core.REDACTED, name: 'a' }] }, { entries: [{ token: core.REDACTED, name: 'a' }] }), {});
  assert.throws(() => core.settingsDiff({ custom: { secret: core.REDACTED, visible: 1 } }, { custom: 'replace-parent' }), /含隐藏值/);
  assert.throws(() => core.settingsDiff({ entries: [{ token: core.REDACTED }] }, { entries: [] }), /含隐藏值/);
  assert.deepEqual(core.settingsDiff({ custom: { secret: core.REDACTED, visible: 1 } }, { custom: { visible: 2 } }), { custom: { visible: 2 } });
});

test('JSON object parsing and nested patch construction reject prototype pollution', () => {
  assert.throws(() => core.parseObject('[]'), /对象/);
  assert.throws(() => core.parseObject('{"__proto__":{"polluted":1}}'), /不支持/);
  assert.throws(() => core.parseObject('{"a":{"constructor":{}}}'), /不支持/);
  const target = {};
  assert.throws(() => core.setPath(target, '__proto__.polluted', 1), /不支持/);
  core.setPath(target, 'proxy.password', 'new-value');
  assert.deepEqual(target, { proxy: { password: 'new-value' } });
  assert.equal({}.polluted, undefined);
});

test('only same-origin validated archive poster URLs are allowed', () => {
  const origin = 'https://fixture.invalid';
  assert.equal(core.safePosterURL('/api/organizer/archives/abc/0/poster', origin), `${origin}/api/organizer/archives/abc/0/poster`);
  for (const url of ['javascript:alert(1)', 'https://evil.invalid/api/organizer/archives/abc/0/poster', '/etc/passwd', '/api/organizer/archives/../0/poster', '/api/organizer/archives/a/zero/poster']) assert.equal(core.safePosterURL(url, origin), null);
});

test('API envelopes/errors/totals are checked rather than fabricated', async () => {
  assert.deepEqual(await core.decodeResponse(new Response('{"channels":[]}')), { channels: [] });
  await assert.rejects(() => core.decodeResponse(new Response('<html>login</html>', { status: 200 })), /非 JSON/);
  await assert.rejects(() => core.decodeResponse(new Response('[]')), /envelope/);
  await assert.rejects(() => core.decodeResponse(new Response('{"error":"version conflict"}', { status: 409 })), /version conflict/);
  assert.throws(() => core.validateCollection('jobs', { jobs: [{ id: 'x' }], total: 0 }), /total/);
  assert.throws(() => core.validateCollection('archives', { archives: [], total: '0' }), /total/);
  assert.throws(() => core.validateCollection('channels', {}), /数组/);
  assert.throws(() => core.validateCollection('channels', { channels: [null] }), /无效记录/);
  assert.throws(() => core.validateCollection('plugins', { plugins: [{}] }), /稳定 ID/);
});

test('backfill integers, author lists, sizes and speed formatting', () => {
  assert.deepEqual(core.parseList('作者甲\n作者乙，作者丙, 作者丁'), ['作者甲', '作者乙', '作者丙', '作者丁']);
  assert.equal(core.optionalInteger('', 'ID'), undefined);
  assert.equal(core.optionalInteger('13', 'ID'), 13);
  for (const value of ['0', '-2', '1.5', '9007199254740999']) assert.throws(() => core.optionalInteger(value, 'ID'), /安全整数/);
  assert.equal(core.formatBytes(1048576), '1.0 MiB');
  assert.equal(core.formatSpeed(0), '0 B/s');
  assert.equal(core.formatSpeed('8 MiB/s'), '8 MiB/s');
});

function merge(target, patch) {
  for (const [key, value] of Object.entries(patch)) {
    if (key === 'revision') continue;
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      if (!target[key] || typeof target[key] !== 'object') target[key] = {};
      merge(target[key], value);
    } else target[key] = value;
  }
}
function fixture({ authenticated = true, setup = false, hash = '#overview', offline = false, archivePlugin = 'emby', archiveSchema = 1, registerArchiveProvider = null, packageDescriptors = null, packageApiFailure = false, missingAsset = false, deferPackages = false } = {}) {
  const dom = new JSDOM(html, { url: `https://fixture.invalid/${hash}`, runScripts: 'outside-only', pretendToBeVisual: true });
  const win = dom.window;
  const embyManifest = JSON.parse(fs.readFileSync(path.join(root, 'plugins/emby/manifest.json'), 'utf8'));
  embyManifest.assets.scripts = embyManifest.assets.scripts.map(asset => `/api/organizer/plugin-packages/emby/assets/${asset}`);
  embyManifest.assets.styles = embyManifest.assets.styles.map(asset => `/api/organizer/plugin-packages/emby/assets/${asset}`);
  const defaultPackages = [embyManifest];
  if (archivePlugin && archivePlugin !== 'emby') defaultPackages.push({ id: archivePlugin, name: archivePlugin, api_version: 1, schema_version: 1, assets: { scripts: [], styles: [] }, channel_fields: [] });
  const packages = packageDescriptors || defaultPackages;
  const archiveId = `arc_${'a'.repeat(64)}`;
  const archive = {
    archive_id: archiveId, job_id: 'job-stable', index: 0, plugin_id: archivePlugin, plugin_version: 3,
    plugin_data: { schema_version: archiveSchema, card: { kind: 'emby', title: '<svg onload=alert(1)>标题', author: '<b>作者</b>', plot: '简介\\n第二行' }, compatibility: { title: '<svg onload=alert(1)>标题', author: '<b>作者</b>', plot: '简介\\n第二行', poster_url: 'https://evil.invalid/poster.jpg' }, view_label: '插件数据卡片名', layout: { kind: 'wide' } },
    title: '兼容标题', author: '兼容作者', plot: '兼容简介', directory: '/fixture/library/work', poster_url: 'https://evil.invalid/poster.jpg',
    source_chat_title: '测试来源', source_chat_id: -100123456, source_message_id: 42, source_message_url: 'https://t.me/source_channel/42',
    reaction_counts: [{ emoji: '👍', count: 4 }], reaction_counts_checked_at: '2026-12-02T05:00:00+00:00',
    deletable: true, deletion_revision: 'd'.repeat(64), deletion_reason: '', plugin_actions_supported: true,
  };
  const assetSources = new Map([
    ['/api/organizer/plugin-packages/emby/assets/archive-card/archive-card.js', embyArchiveCardScript],
    ['/api/organizer/plugin-packages/emby/assets/editor/editor.js', embyPackageEditorScript],
  ]);
  const defaultOptionValues = JSON.parse(fs.readFileSync(path.join(root, 'plugins/emby/defaults/options.json'), 'utf8'));
  const calls = [], polls = new Map(), errors = [], confirmMessages = [];
  let fakeTimer = 100000, hidden = false;
  const realSetTimeout = win.setTimeout.bind(win), realClearTimeout = win.clearTimeout.bind(win);
  win.setTimeout = (fn, ms, ...args) => ms === 8000 ? (polls.set(++fakeTimer, fn), fakeTimer) : ms === 1000 ? realSetTimeout(fn, 0, ...args) : realSetTimeout(fn, ms, ...args);
  win.clearTimeout = id => polls.has(id) ? polls.delete(id) : realClearTimeout(id);
  Object.defineProperty(win.document, 'hidden', { get: () => hidden });
  win.HTMLElement.prototype.scrollIntoView = function () {};
  win.HTMLDialogElement.prototype.showModal = function () { this.setAttribute('open', ''); };
  win.HTMLDialogElement.prototype.close = function () { this.removeAttribute('open'); };
  win.confirm = message => { confirmMessages.push(String(message)); return true; };
  win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  win.addEventListener('error', event => errors.push(event.error || event.message));
  const plugin = { id: 'emby', name: '测试规则', filename: 'emby.py', code: 'def parse(message, options):\n    return {}\n', version: 1, history: [{ version: 1 }] };
  const server = {
    authenticated, setup, csrf: 'fixture-csrf', offline, downloadsState: 'continue', processInstanceId: 'process-1', restarting: false, restartRequested: false, restartRequests: 0,
    channels: [{ id: 'channel-stable', chat_id: -100123456, title: '<img src=x onerror=alert(1)>来源', enabled: true, listen: true, organizer: '', authors: [], output_dir: '', download_filter: '', media_types: [] }],
    plugins: [plugin, ...packages.filter(descriptor => descriptor.id !== 'emby').map(descriptor => ({ id: descriptor.id, name: descriptor.name, filename: `${descriptor.id}.py`, version: 1 }))], jobs: [{ id: 'job-stable', title: '<script>bad()</script>任务', status: 'failed', kind: 'message', error: '磁盘不可写', progress: 25, step: 'organizing', updated_at: '2026-01-01T00:00:00Z' }],
    events: [{ time: '2026-01-01T00:00:00Z', level: 'INFO', message: '<img src=x onerror=alert(1)>事件' }],
    archives: [archive],
    packageDescriptors: packages,
    packageSettings: { emby: { options: { ...defaultOptionValues }, revision: 'package-rev-1' } },
    settings: { api_id: 12345, api_hash: '********', save_path: '/fixture/downloads', max_download_task: 3, proxy: { enabled: true, hostname: 'localhost', password: '********' }, media_types: ['video', 'photo'], custom: { unknown: 5, nested_token: '********' } }, revision: 'rev-1',
    overrides: new Map(), jobGroups: null, messageGroups: null, downloads: [], cancelResponses: new Map(),
  };
  let releasePackageGate;
  const packageGate = new Promise(resolve => { releasePackageGate = resolve; });
  if (packageApiFailure) server.overrides.set('GET /plugin-packages', async () => new Response('{"error":"package catalog unavailable"}', { status: 503 }));
  if (deferPackages) server.overrides.set('GET /plugin-packages', async () => {
    await packageGate;
    return new Response(JSON.stringify({ packages: server.packageDescriptors }), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
  if (missingAsset) {
    const descriptor = server.packageDescriptors.find(item => item.id === 'emby');
    descriptor.assets.scripts[0] = '/api/organizer/plugin-packages/emby/assets/archive-card/missing.js';
  }
  const runtime = () => ({ connected: !server.offline, mode: server.offline ? 'offline' : 'telegram', listening: !server.offline });
  const settingsBody = () => ({ settings: server.settings, configured_secrets: ['api_hash', 'proxy.password', 'custom.nested_token'], revision: server.revision, restart_required_fields: ['api_hash', 'proxy', 'max_download_task'] });
  win.fetch = async (url, options = {}) => {
    const address = new URL(url, win.location.origin), endpoint = address.pathname.replace('/api/organizer', '');
    const method = options.method || 'GET';
    const body = options.body ? JSON.parse(options.body) : null;
    const call = { endpoint, method, body, options, query: Object.fromEntries(address.searchParams) }; calls.push(call);
    if (server.overrides.has(`${method} ${endpoint}`)) return server.overrides.get(`${method} ${endpoint}`)(call);
    let data, responseStatus = 200;
    if (endpoint === '/status') data = { authenticated: server.authenticated, setup_required: server.setup, csrf_token: server.csrf, runtime: runtime(), stats: {}, download_state: server.offline ? 'offline' : server.downloadsState, process_instance_id: server.processInstanceId, restarting: server.restarting };
    else if (endpoint === '/plugin-packages' && method === 'GET') data = { packages: server.packageDescriptors };
    else if (/^\/plugin-packages\/[^/]+\/settings$/.test(endpoint)) {
      const id = endpoint.split('/')[2], current = server.packageSettings[id];
      if (!current) return new Response(JSON.stringify({ error: 'package settings not found' }), { status: 404, headers: { 'Content-Type': 'application/json' } });
      if (method === 'PUT') {
        if (body.revision !== current.revision) return new Response(JSON.stringify({ error: 'version conflict' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
        current.options = body.options; current.revision = `package-rev-${Number(current.revision.split('-').at(-1)) + 1}`;
      }
      data = { plugin_id: id, options: current.options, revision: current.revision };
    }
    else if (endpoint === '/auth/login' || endpoint === '/auth/setup') { server.authenticated = true; server.setup = false; data = { authenticated: true }; }
    else if (endpoint === '/auth/logout') { server.authenticated = false; data = { authenticated: false }; }
    else if (endpoint === '/restart' && method === 'POST') {
      const alreadyRequested = server.restartRequested;
      server.restartRequested = true; server.restartRequests += 1; server.restarting = true;
      data = { restarting: true, already_requested: alreadyRequested, process_instance_id: server.processInstanceId };
      responseStatus = 202;
    }
    else if (endpoint === '/channels' && method === 'GET') data = { channels: server.channels };
    else if (endpoint === '/channels' && method === 'POST') { const channel = { ...body, id: 'new-stable' }; server.channels.push(channel); data = { channel }; }
    else if (/^\/channels\/[^/]+\/backfill$/.test(endpoint)) { const job = { id: 'backfill-stable', status: 'queued', kind: 'backfill' }; server.jobs.unshift(job); data = { job }; }
    else if (/^\/channels\/[^/]+$/.test(endpoint)) {
      const id = endpoint.split('/')[2], channel = server.channels.find(item => item.id === id);
      if (method === 'DELETE') { server.channels = server.channels.filter(item => item.id !== id); data = { deleted: true }; }
      else { Object.assign(channel, body); data = { channel }; }
    }
    else if (endpoint === '/plugins' && method === 'GET') data = { plugins: server.plugins.map(({ code, ...entry }) => entry) };
    else if (endpoint === '/plugins' && method === 'POST') { const entry = { ...body, version: 1 }; server.plugins.push(entry); data = { plugin: entry }; }
    else if (endpoint === '/plugins/validate') data = { valid: true, errors: [] };
    else if (/^\/plugins\/[^/]+\/preview$/.test(endpoint)) data = { metadata: { title: '<img src=x onerror=1>解析标题', author: '<b>解析作者</b>', plot: '简介\n保留换行' }, items: [{ title: '作品 第一部', author: '作者', video_id: 'actual-video', poster_id: 'actual-photo', directory: '作者/作品 第一部', files: [] }], plugin_id: 'emby', plugin_version: 1 };
    else if (/^\/plugins\/[^/]+/.test(endpoint)) {
      const id = endpoint.split('/')[2], entry = server.plugins.find(item => item.id === id);
      if (endpoint.endsWith('/rename')) { entry.name = body.name; entry.filename = body.filename; entry.version++; }
      else if (endpoint.endsWith('/rollback')) { entry.code = 'restored saved code'; entry.version++; }
      else if (method === 'PUT') { entry.code = body.code; entry.version++; }
      data = { plugin: entry };
    }
    else if (endpoint === '/downloads') data = { downloads: server.downloads, ...(server.messageGroups === null ? {} : { message_groups: server.messageGroups }), download_speed: 0, download_state: server.offline ? 'offline' : server.downloadsState };
    else if (endpoint === '/downloads/state') { server.downloadsState = body.state; data = { state: body.state, applied: true }; }
    else if (endpoint === '/jobs') {
      const grouped = address.searchParams.get('group_by') === 'message' && server.jobGroups !== null;
      const jobs = (grouped ? server.jobGroups : server.jobs).filter(item => !address.searchParams.get('status') || (grouped ? item.jobs.some(child => child.status === address.searchParams.get('status')) : item.status === address.searchParams.get('status')));
      const offset = Number(address.searchParams.get('offset') || 0), limit = Number(address.searchParams.get('limit') || 100);
      data = { jobs: jobs.slice(offset, offset + limit), total: jobs.length, offset, limit, ...(grouped ? { group_by: 'message' } : {}) };
    }
    else if (/\/jobs\/[^/]+\/retry$/.test(endpoint)) { server.jobs.find(item => item.id === endpoint.split('/')[2]).status = 'queued'; data = { retried: true }; }
    else if (/\/jobs\/[^/]+\/cancel$/.test(endpoint)) {
      const id = endpoint.split('/')[2], job = server.jobs.find(item => item.id === id);
      if (!job) return new Response(JSON.stringify({ error: 'not found' }), { status: 404, headers: { 'Content-Type': 'application/json' } });
      const response = server.cancelResponses.get(id) || { status: 'cancelling' };
      if (response.status === 'cancelled') job.status = 'cancelled'; else if (response.status === 'cancelling') job.status = 'cancelling';
      data = { job: { ...job, ...response, id } };
    }
    else if (/^\/jobs\/[^/]+$/.test(endpoint) && method === 'GET') data = { job: server.jobs.find(item => item.id === endpoint.split('/')[2]) };
    else if (endpoint === '/archives') {
      const offset = Number(address.searchParams.get('offset') || 0), limit = Number(address.searchParams.get('limit') || 24);
      const q = (address.searchParams.get('q') || '').toLocaleLowerCase();
      const rows = server.archives.filter(item => !q || `${item.plugin_id} ${server.packageDescriptors.find(value => value.id === item.plugin_id)?.name || ''} ${item.rule_id || ''} ${item.rule_name || ''} ${JSON.stringify(item.plugin_data)} ${item.title || ''}`.toLocaleLowerCase().includes(q));
      data = { archives: rows.slice(offset, offset + limit), total: rows.length, unfiltered_total: server.archives.length };
    }
    else if (endpoint === '/archive-options') data = { source_types: [], sources: [], plugins: [], rules: [], search_fields: [{ id: 'all', label: '全部可搜索信息' }], sorts: [{ id: 'archived_at', label: '归档时间' }, { id: 'media_size', label: '媒体文件总大小' }], filters: [], actions: [], unavailable: [] };
    else if (endpoint === '/archive-actions') data = { tasks: [] };
    else if (/^\/archive-items\/[^/]+\/actions\/[A-Za-z][A-Za-z0-9_-]*$/.test(endpoint) && method === 'POST') {
      const [, , archiveKey, , action] = endpoint.split('/');
      const item = server.archives.find(value => value.archive_id === archiveKey);
      if (!item) return new Response(JSON.stringify({ error: 'not found' }), { status: 404, headers: { 'Content-Type': 'application/json' } });
      if (action === 'refresh_reactions') item.reaction_counts = [{ emoji: '👍', count: 5 }];
      data = { archive: { ...item }, archive_entry: { ...item }, reaction_counts: item.reaction_counts };
    }
    else if (/^\/archive-items\/[^/]+$/.test(endpoint) && method === 'DELETE') {
      const id = endpoint.split('/')[2];
      server.archives = server.archives.filter(item => item.archive_id !== id);
      data = { deleted: true, archive_id: id };
    }
    else if (endpoint === '/events') data = { events: server.events };
    else if (endpoint === '/settings') {
      if (method === 'PUT') { merge(server.settings, body); server.revision = 'rev-2'; }
      data = { ...settingsBody(), ...(method === 'PUT' ? { restart_required: ['max_download_task'] } : {}) };
    }
    else throw new Error(`unhandled fixture ${method} ${endpoint}`);
    return new Response(JSON.stringify(data), { status: responseStatus, headers: { 'Content-Type': 'application/json' } });
  };
  const originalHeadAppend = win.document.head.append.bind(win.document.head);
  win.document.head.append = (...nodes) => {
    originalHeadAppend(...nodes);
    for (const node of nodes) {
      if (node.tagName !== 'SCRIPT' && !(node.tagName === 'LINK' && node.rel === 'stylesheet')) continue;
      Promise.resolve().then(() => {
        const pathname = new URL(node.src || node.href, win.location.origin).pathname;
        if (node.tagName === 'SCRIPT') {
          const source = assetSources.get(pathname);
          if (!source) { node.dispatchEvent(new win.Event('error')); return; }
          try { win.eval(source); node.dispatchEvent(new win.Event('load')); }
          catch (error) { errors.push(error); node.dispatchEvent(new win.Event('error')); }
        } else if (pathname.endsWith('/archive-card/archive-card.css')) {
          node.dispatchEvent(new win.Event('load'));
        } else node.dispatchEvent(new win.Event('error'));
      });
    }
  };
  win.eval(archiveRegistryScript);
  if (registerArchiveProvider) registerArchiveProvider(win);
  win.eval(script);
  const byId = id => win.document.getElementById(id);
  const input = (id, value) => { const node = byId(id); node.value = value; node.dispatchEvent(new win.Event('input', { bubbles: true })); };
  const submit = id => byId(id).dispatchEvent(new win.Event('submit', { bubbles: true, cancelable: true }));
  const route = async name => { win.location.hash = name; await waitFor(() => byId(`page-${name}`).hidden === false); await tick(); };
  const poll = async () => { const entry = [...polls.entries()][0]; assert.ok(entry, 'poll scheduled'); polls.delete(entry[0]); await entry[1](); await tick(); };
  const visibility = value => { hidden = value; win.document.dispatchEvent(new win.Event('visibilitychange')); };
  return { dom, win, server, calls, polls, errors, confirmMessages, byId, input, submit, route, poll, visibility, releasePackages: releasePackageGate };
}
async function tick() { await new Promise(resolve => setTimeout(resolve, 15)); }
async function waitFor(predicate) {
  const until = Date.now() + 3000;
  while (!predicate()) { if (Date.now() > until) throw new Error('等待 DOM 状态超时'); await tick(); }
}

domTest('unauthenticated setup uses private token, CSRF and rechecks real status', async () => {
  const f = fixture({ authenticated: false, setup: true });
  try {
    await waitFor(() => !f.byId('auth').hidden);
    assert.deepEqual(f.calls.map(call => call.endpoint), ['/status']);
    assert.equal(f.byId('setup-token').type, 'password');
    assert.equal(f.byId('app').hidden, true);
    f.input('setup-token', 'private-test-token'); f.input('auth-password', 'test-only-long-password'); f.input('auth-password-confirm', 'test-only-long-password'); f.submit('auth-form');
    await waitFor(() => !f.byId('app').hidden && f.byId('overview-stats').children.length === 4);
    const call = f.calls.find(item => item.endpoint === '/auth/setup');
    assert.deepEqual(call.body, { setup_token: 'private-test-token', password: 'test-only-long-password' });
    assert.equal(call.options.headers['X-CSRF-Token'], 'fixture-csrf');
    assert.equal(call.options.credentials, 'same-origin');
    assert.ok(f.calls.filter(call => call.endpoint === '/status').length >= 2);
    assert.equal(f.byId('setup-token').value, '');
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('actual list values render as inert text, poster sources are restricted, offline is honest', async () => {
  const f = fixture({ offline: true });
  try {
    await waitFor(() => f.byId('overview-jobs').textContent.includes('磁盘不可写'));
    assert.match(f.byId('runtime-notice').textContent, /不会连接 Telegram/);
    assert.equal(f.byId('download-toggle').disabled, true);
    await f.route('channels'); await waitFor(() => f.byId('channels-list').textContent.includes('来源'));
    assert.equal(f.byId('channels-list').querySelector('img'), null);
    assert.match(f.byId('channels-list').textContent, /<img src=x/);
    await f.route('archives');
    assert.equal(f.byId('archives-list').querySelector('img'), null);
    assert.equal(f.byId('archives-list').querySelector('svg[onload]'), null);
    assert.match(f.byId('archives-list').textContent, /<svg onload/);
    await f.route('events');
    assert.equal(f.byId('events-list').querySelector('img'), null);
    assert.match(f.byId('events-list').textContent, /<img src=x/);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('Emby owns archive card and detail rendering while shared actions remain injected', async () => {
  const f = fixture({ hash: '#archives' });
  try {
    await waitFor(() => f.byId('archives-list').querySelector('.emby-archive-card'));
    const card = f.byId('archives-list').querySelector('.emby-archive-card');
    assert.equal(card.dataset.archiveProvider, 'emby');
    assert.equal(card.querySelector('.archive-reaction-values').textContent, '👍 4');
    const refresh = card.querySelector('[aria-label="刷新反应并更新 NFO 评分"]');
    assert.ok(refresh);
    assert.equal(refresh.title, '刷新反应并更新 NFO 评分');
    assert.ok(refresh.parentElement.classList.contains('emby-archive-reaction-row'));
    assert.equal(refresh.parentElement.nextElementSibling.classList.contains('archive-delete-controls'), true);
    assert.equal(card.querySelector('img'), null, 'untrusted poster URL must not render');
    refresh.click();
    await waitFor(() => f.server.archives[0].reaction_counts[0].count === 5);
    await waitFor(() => f.byId('archives-list').querySelector('.archive-reaction-values').textContent === '👍 5');
    assert.ok(f.calls.some(item => item.endpoint === `/archive-items/${f.server.archives[0].archive_id}/actions/refresh_reactions`));
    const detailButton = [...card.querySelectorAll('button')].find(node => node.textContent.includes('作品详情'));
    detailButton.click();
    await waitFor(() => f.byId('detail-dialog').open);
    assert.match(f.byId('detail-kicker').textContent, /Emby/);
    assert.match(f.byId('detail-body').textContent, /来源频道\/群组/);
    assert.match(f.byId('detail-body').textContent, /整理规则版本/);
    assert.equal(f.byId('detail-body').querySelector('a').href, 'https://t.me/source_channel/42');
    assert.equal(f.byId('detail-body').querySelector('svg[onload]'), null);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('a different archive provider can render its own structure and metadata', async () => {
  const f = fixture({
    hash: '#archives', archivePlugin: 'custom-view',
    registerArchiveProvider(win) {
      win.OrganizerArchiveCardPlugins.register('custom-view', {
        renderCard(item, { ui, actions }) {
          const card = ui.el('section', 'custom-provider-card');
          card.append(
            ui.el('h2', '', item.plugin_data.view_label),
            ui.el('p', '', item.directory),
            ui.button('打开自定义详情', null, () => actions.openDetail(item)),
            actions.deleteControls(item),
          );
          return card;
        },
        renderDetail(item, { ui, actions }) {
          return { kicker: '自定义视图', title: item.plugin_data.view_label,
            nodes: [ui.el('p', '', item.plugin_data.layout.kind), actions.deleteControls(item)] };
        },
      });
    },
  });
  try {
    await waitFor(() => f.byId('archives-list').querySelector('.custom-provider-card'));
    assert.match(f.byId('archives-list').textContent, /插件数据卡片名/);
    assert.match(f.byId('archives-list').textContent, /fixture\/library\/work/);
    f.byId('archives-list').querySelector('.custom-provider-card button').click();
    await waitFor(() => f.byId('detail-dialog').open);
    assert.equal(f.byId('detail-kicker').textContent, '自定义视图');
    assert.match(f.byId('detail-body').textContent, /wide/);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('an Emby renderer fails closed on an unsupported saved card schema', async () => {
  const f = fixture({ hash: '#archives', archiveSchema: 99 });
  try {
    await waitFor(() => f.byId('archives-list').querySelector('.archive-provider-fallback'));
    assert.equal(f.byId('archives-list').querySelector('.emby-archive-card'), null);
    assert.match(f.byId('archives-list').textContent, /归档界面/);
    assert.ok(f.byId('archives-list').querySelector('.archive-delete'));
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('a second package adds channel fields and an archive renderer without host schema changes', async () => {
  const notes = { id: 'notes', name: 'Notes', api_version: 1, schema_version: 1, assets: { scripts: [], styles: [] }, channel_fields: [
    { key: 'collection', type: 'text', label: 'Collection label', default: 'unfiled' },
  ] };
  const f = fixture({ hash: '#channels', archivePlugin: 'notes', packageDescriptors: [notes], registerArchiveProvider(win) {
    win.OrganizerArchiveCardPlugins.register('notes', {
      renderCard(item, { ui, actions }) { const card = ui.el('article', 'notes-card'); card.append(ui.el('h3', '', item.plugin_data.view_label), actions.deleteControls(item)); return card; },
      renderDetail(item, { ui }) { return { kicker: 'Notes', title: item.plugin_data.view_label, nodes: [ui.el('p', '', item.plugin_data.layout.kind)] }; },
      searchText(item) { return item.plugin_data.view_label; },
    });
  } });
  try {
    await waitFor(() => f.byId('channels-list').querySelector('.task-card'));
    f.byId('page-actions').querySelector('button').click();
    await waitFor(() => f.byId('channel-dialog').open);
    f.byId('channel-plugin').value = 'notes';
    f.byId('channel-plugin').dispatchEvent(new f.win.Event('change', { bubbles: true }));
    assert.equal(f.byId('channel-plugin-fields').querySelector('label').textContent, 'Collection label');
    assert.equal(f.byId('channel-plugin-field-0').value, 'unfiled');
    f.input('channel-chat', '-100777');
    f.byId('channel-plugin-field-0').value = 'documentaries';
    f.submit('channel-form');
    await waitFor(() => !f.byId('channel-dialog').open);
    const created = f.calls.find(item => item.method === 'POST' && item.endpoint === '/channels');
    assert.equal(created.body.organizer, 'notes');
    assert.deepEqual(created.body.plugin_options, { collection: 'documentaries' });
    await f.route('archives');
    await waitFor(() => f.byId('archives-list').querySelector('.notes-card'));
    assert.match(f.byId('archives-list').textContent, /插件数据卡片名/);
    f.input('archive-search', '插件数据卡片名');
    await waitFor(() => f.byId('archives-list').querySelector('.notes-card'));
    assert.ok(f.byId('archives-list').querySelector('.notes-card'));
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('package editor displays actual defaults and revision-guards settings through readback', async () => {
  const f = fixture({ hash: '#plugins' });
  try {
    await waitFor(() => !f.byId('plugin-package-editor').hidden && f.byId('plugin-package-editor').querySelector('textarea'));
    const editor = f.byId('plugin-package-editor');
    assert.match(editor.textContent, /Emby 包默认参数/);
    assert.deepEqual(JSON.parse(editor.querySelector('textarea').value), { rating: '' });
    editor.querySelector('textarea').value = JSON.stringify({ rating: 'TV-PG' });
    editor.querySelector('textarea').dispatchEvent(new f.win.Event('input', { bubbles: true }));
    assert.equal(f.byId('plugin-dirty').hidden, false);
    editor.querySelector('button').click();
    await waitFor(() => f.server.packageSettings.emby.options.rating === 'TV-PG' && f.server.packageSettings.emby.revision === 'package-rev-2');
    await waitFor(() => f.calls.filter(item => item.endpoint === '/plugin-packages/emby/settings' && item.method === 'GET').length >= 2);
    assert.deepEqual(JSON.parse(editor.querySelector('textarea').value), { rating: 'TV-PG' });
    assert.ok(f.calls.some(item => item.endpoint === '/plugin-packages/emby/settings' && item.method === 'PUT' && item.body.revision === 'package-rev-1'));
    assert.ok(f.calls.filter(item => item.endpoint === '/plugin-packages/emby/settings' && item.method === 'GET').length >= 2);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('package failures and missing assets degrade only owned cards; initial bootstrap waits for UI assets', async () => {
  const failed = fixture({ hash: '#archives', packageApiFailure: true });
  try {
    await waitFor(() => failed.byId('archives-list').querySelector('.archive-provider-fallback'));
    assert.match(failed.byId('archives-list').textContent, /没有可用的归档界面/);
    assert.deepEqual(failed.errors, []);
  } finally { failed.dom.window.close(); }
  const asset = fixture({ hash: '#archives', missingAsset: true });
  try {
    await waitFor(() => asset.byId('archives-list').querySelector('.archive-provider-fallback'));
    assert.match(asset.byId('archives-list').textContent, /脚本加载失败/);
    assert.deepEqual(asset.errors, []);
  } finally { asset.dom.window.close(); }
  const loading = fixture({ hash: '#archives', deferPackages: true });
  try {
    await waitFor(() => loading.calls.some(item => item.endpoint === '/plugin-packages'));
    await tick();
    assert.equal(loading.byId('boot').hidden, false);
    assert.equal(loading.byId('app').hidden, true);
    loading.releasePackages();
    await waitFor(() => loading.byId('archives-list').querySelector('.emby-archive-card'));
    assert.equal(loading.byId('boot').hidden, true);
  } finally { loading.dom.window.close(); }
});

domTest('unknown package and missing package descriptors render a safe non-provider fallback', async () => {
  const f = fixture({ hash: '#archives', archivePlugin: 'missing', packageDescriptors: [] });
  try {
    await waitFor(() => f.byId('archives-list').querySelector('.archive-provider-fallback'));
    assert.match(f.byId('archives-list').textContent, /missing/);
    assert.equal(f.byId('archives-list').querySelector('img'), null);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('generic archive deletion uses stable ID, reads back the complete list and does not claim success on races', async () => {
  const f = fixture({ hash: '#archives' });
  try {
    await waitFor(() => f.byId('archives-list').querySelector('.emby-archive-card'));
    f.byId('archives-list').querySelector('.archive-delete').click();
    await waitFor(() => f.server.archives.length === 0);
    await waitFor(() => f.byId('archives-list').textContent.includes('作品库还是空的'));
    assert.ok(f.calls.some(item => item.endpoint === `/archive-items/${f.server.archives[0]?.archive_id || `arc_${'a'.repeat(64)}`}` && item.method === 'DELETE'));
    assert.ok(f.calls.some(item => item.endpoint === '/archives' && item.query.limit === '1000'));
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('task create defaults to ordinary downloads, CRUD flags and bounded backfill have API actions', async () => {
  const f = fixture({ hash: '#channels' });
  try {
    await waitFor(() => f.byId('channels-list').querySelector('.task-card'));
    f.byId('page-actions').querySelector('button').click();
    await waitFor(() => f.byId('channel-dialog').open);
    assert.equal(f.byId('channel-plugin').value, '');
    assert.equal(f.byId('channel-plugin-fields').hidden, true);
    assert.equal(f.byId('channel-authors').disabled, true);
    f.input('channel-chat', '-100567890'); f.input('channel-title', '新来源'); f.input('channel-output', '/fixture/out'); f.submit('channel-form');
    await waitFor(() => !f.byId('channel-dialog').open);
    const created = f.calls.find(item => item.method === 'POST' && item.endpoint === '/channels');
    assert.equal(created.body.organizer, '');
    assert.equal(Object.hasOwn(created.body, 'rating'), false);
    assert.deepEqual(created.body.authors, []);
    assert.equal(created.body.download_filter, '');
    assert.ok(!f.calls.some(item => item.endpoint.endsWith('/backfill')));
    const firstCard = f.byId('channels-list').querySelector('.task-card');
    firstCard.querySelector('button').click();
    await waitFor(() => f.server.channels[0].enabled === false);
    await waitFor(() => f.byId('channels-list').querySelector('.task-card').textContent.includes('已停用'));
    f.byId('channels-list').querySelector('.task-card').querySelector('button').click();
    await waitFor(() => f.server.channels[0].enabled === true); await tick();
    const backfillButton = [...f.byId('channels-list').querySelectorAll('.task-card button')].find(node => node.textContent.includes('历史补采'));
    backfillButton.click(); f.input('backfill-start', '20'); f.input('backfill-end', '40'); f.input('backfill-limit', '100'); f.submit('backfill-form');
    await waitFor(() => !f.byId('backfill-dialog').open);
    const backfill = f.calls.find(item => item.endpoint.endsWith('/backfill'));
    assert.deepEqual(backfill.body, { start_id: 20, end_id: 40, limit: 100 });
    assert.ok(f.calls.some(item => item.endpoint === '/jobs' && item.method === 'GET'));
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('Emby rating is enabled only for organizer tasks and is saved/read back', async () => {
  const f = fixture({ hash: '#channels' });
  try {
    await waitFor(() => f.byId('channels-list').querySelector('.task-card'));
    f.byId('page-actions').querySelector('button').click();
    await waitFor(() => f.byId('channel-dialog').open);
    f.input('channel-chat', '-100567891');
    f.byId('channel-plugin').value = 'emby';
    f.byId('channel-plugin').dispatchEvent(new f.win.Event('change', { bubbles: true }));
    const rating = f.byId('channel-plugin-field-0');
    assert.ok(rating);
    assert.equal(rating.disabled, false);
    rating.value = 'TV-PG';
    f.submit('channel-form');
    await waitFor(() => !f.byId('channel-dialog').open);
    const created = f.calls.find(item => item.method === 'POST' && item.endpoint === '/channels');
    assert.equal(created.body.organizer, 'emby');
    assert.deepEqual(created.body.plugin_options, { rating: 'TV-PG' });
    assert.equal(f.server.channels.at(-1).plugin_options.rating, 'TV-PG');
    const edit = () => [...f.byId('channels-list').querySelectorAll('.task-card')].at(-1).querySelector('[aria-label="编辑任务"]').click();
    edit();
    await waitFor(() => f.byId('channel-dialog').open);
    assert.equal(f.byId('channel-plugin-field-0').value, 'TV-PG');
    assert.equal(f.byId('channel-plugin-field-0').disabled, false);
    f.byId('channel-plugin-field-0').value = 'NC-17';
    f.submit('channel-form');
    await waitFor(() => !f.byId('channel-dialog').open);
    const edited = f.calls.find(item => item.method === 'PUT' && item.endpoint === '/channels/new-stable');
    assert.deepEqual(edited.body.plugin_options, { rating: 'NC-17' });
    assert.ok(f.calls.slice(f.calls.indexOf(edited) + 1).some(item => item.endpoint === '/channels' && item.method === 'GET'));
    edit();
    await waitFor(() => f.byId('channel-dialog').open);
    assert.equal(f.byId('channel-plugin-field-0').value, 'NC-17');
    f.byId('channel-plugin-field-0').value = '';
    f.submit('channel-form');
    await waitFor(() => !f.byId('channel-dialog').open);
    assert.equal(f.server.channels.at(-1).plugin_options.rating, '');
    edit();
    await waitFor(() => f.byId('channel-dialog').open);
    assert.equal(f.byId('channel-plugin-field-0').value, '');
    f.byId('channel-plugin-field-0').value = 'TV-14';
    f.byId('channel-plugin').value = '';
    f.byId('channel-plugin').dispatchEvent(new f.win.Event('change', { bubbles: true }));
    assert.equal(f.byId('channel-plugin-fields').hidden, true);
    f.submit('channel-form');
    await waitFor(() => !f.byId('channel-dialog').open);
    const ordinary = f.calls.filter(item => item.method === 'PUT' && item.endpoint === '/channels/new-stable').at(-1);
    assert.equal(ordinary.body.organizer, '');
    assert.equal(Object.hasOwn(ordinary.body, 'plugin_options'), false);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('rating readback mismatch keeps the editor open and reports the actual field', async () => {
  const f = fixture({ hash: '#channels' });
  f.server.channels[0].organizer = 'emby';
  f.server.channels[0].plugin_options = { rating: 'TV-MA' };
  try {
    await waitFor(() => f.byId('channels-list').querySelector('.task-card'));
    f.byId('channels-list').querySelector('[aria-label="编辑任务"]').click();
    await waitFor(() => f.byId('channel-dialog').open);
    assert.equal(f.byId('channel-plugin-field-0').value, 'TV-MA');
    f.byId('channel-plugin-field-0').value = 'PG';
    f.server.overrides.set('GET /channels', () => new Response(JSON.stringify({
      channels: f.server.channels.map(channel => ({ ...channel, plugin_options: { rating: 'G' } })),
    }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    f.submit('channel-form');
    await waitFor(() => !f.byId('channel-error').hidden);
    assert.match(f.byId('channel-error').textContent, /plugin_options.*读回值不一致/);
    assert.equal(f.byId('channel-dialog').open, true);
    assert.equal(f.byId('channel-plugin-field-0').value, 'PG');
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('backfill rejects limit-only, reversed ranges and oversized limits without an API write', async () => {
  const f = fixture({ hash: '#channels' });
  try {
    await waitFor(() => f.byId('channels-list').querySelector('.task-card'));
    [...f.byId('channels-list').querySelectorAll('button')].find(node => node.textContent.includes('历史补采')).click();
    f.input('backfill-limit', '10'); f.submit('backfill-form'); await tick();
    assert.match(f.byId('backfill-error').textContent, /至少填写/);
    f.input('backfill-start', '20'); f.input('backfill-end', '10'); f.submit('backfill-form'); await tick();
    assert.match(f.byId('backfill-error').textContent, /不能大于/);
    f.input('backfill-start', ''); f.input('backfill-end', '');
    f.input('backfill-date-start', '2026-01-02'); f.input('backfill-date-end', '2026-01-01'); f.submit('backfill-form'); await tick();
    assert.match(f.byId('backfill-error').textContent, /不能晚于/);
    f.input('backfill-date-end', '2026-01-03'); f.input('backfill-limit', '10001'); f.submit('backfill-form'); await tick();
    assert.match(f.byId('backfill-error').textContent, /10000/);
    assert.equal(f.calls.filter(call => call.endpoint.endsWith('/backfill')).length, 0);
    assert.equal(f.byId('backfill-dialog').open, true);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('backfill date-only boundaries submit full ISO instants and the maximum bounded limit', async () => {
  const f = fixture({ hash: '#channels' });
  try {
    await waitFor(() => f.byId('channels-list').querySelector('.task-card'));
    [...f.byId('channels-list').querySelectorAll('button')].find(node => node.textContent.includes('历史补采')).click();
    f.input('backfill-date-start', '2026-01-01'); f.input('backfill-date-end', '2026-01-01'); f.input('backfill-limit', '10000'); f.submit('backfill-form');
    await waitFor(() => !f.byId('backfill-dialog').open);
    const call = f.calls.find(call => call.endpoint.endsWith('/backfill'));
    assert.deepEqual(call.body, { date_start: new f.win.Date('2026-01-01T00:00:00').toISOString(), date_end: new f.win.Date('2026-01-01T23:59:59.999').toISOString(), limit: 10000 });
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('plugin save and rename are separate, keep stable ID and preserve dirty code through polling', async () => {
  const f = fixture({ hash: '#plugins' });
  try {
    await waitFor(() => f.byId('plugin-code').value.includes('def parse'));
    const draft = `${f.byId('plugin-code').value}\n# unsaved draft`;
    f.input('plugin-code', draft); f.input('plugin-name', '重命名后的规则'); f.input('plugin-filename', 'renamed.py');
    assert.equal(f.byId('plugin-dirty').hidden, false);
    const getCount = () => f.calls.filter(item => item.endpoint === '/plugins/emby' && item.method === 'GET').length;
    const beforePoll = getCount(); await f.poll();
    assert.equal(f.byId('plugin-code').value, draft);
    assert.equal(getCount(), beforePoll);
    f.byId('plugin-rename').click();
    await waitFor(() => f.server.plugins[0].name === '重命名后的规则' && f.byId('plugin-rename').disabled === false);
    assert.equal(f.byId('plugin-id').value, 'emby');
    assert.equal(f.byId('plugin-code').value, draft);
    assert.equal(f.byId('plugin-dirty').hidden, false);
    const rename = f.calls.find(item => item.endpoint === '/plugins/emby/rename');
    assert.deepEqual(rename.body, { name: '重命名后的规则', filename: 'renamed.py' });
    assert.ok(!f.calls.some(item => item.method === 'PUT' && item.endpoint === '/plugins/emby'));
    f.submit('plugin-form');
    await waitFor(() => f.byId('plugin-dirty').hidden && f.byId('plugin-save').disabled === false);
    const save = f.calls.find(item => item.method === 'PUT' && item.endpoint === '/plugins/emby');
    assert.deepEqual(save.body, { code: draft, expected_version: 2 });
    assert.equal(f.server.plugins[0].id, 'emby');
    assert.equal(f.server.plugins[0].filename, 'renamed.py');
    f.input('plugin-code', `${draft}\n# retain`); f.win.confirm = () => false; f.byId('plugin-new').click();
    assert.equal(f.byId('plugin-id').value, 'emby');
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('preview metadata precedes the output plan and remains text-only; unsaved preview errors are explicit', async () => {
  const f = fixture({ hash: '#plugins' });
  try {
    await waitFor(() => f.byId('plugin-code').value.includes('def parse'));
    f.input('preview-caption', '实际标题\n社区作者：#实际作者\n真实简介');
    f.input('preview-media', '[{"id":"actual-video","type":"video"},{"id":"actual-photo","type":"photo"}]'); f.submit('preview-form');
    await waitFor(() => !f.byId('preview-result').hidden);
    const text = f.byId('preview-result').textContent;
    assert.ok(text.indexOf('文案解析结果') < text.indexOf('输出计划'));
    assert.match(text, /<img src=x/);
    assert.equal(f.byId('preview-result').querySelector('img'), null);
    f.input('plugin-code', `${f.byId('plugin-code').value}\n# draft`);
    f.server.overrides.set('POST /plugins/emby/preview', async () => new Response('{"error":"未保存脚本预览不支持，请先保存"}', { status: 400 }));
    f.submit('preview-form'); await waitFor(() => !f.byId('preview-error').hidden);
    assert.match(f.byId('preview-error').textContent, /不支持/);
    const last = f.calls.filter(call => call.endpoint.endsWith('/preview')).at(-1);
    assert.match(last.body.code, /# draft/);
    assert.equal(f.byId('plugin-dirty').hidden, false);
  } finally { f.dom.window.close(); }
});

domTest('settings send a revision-guarded patch, preserve nested redactions and retain drafts on poll', async () => {
  const f = fixture({ hash: '#settings' });
  try {
    await waitFor(() => !f.byId('settings-form').hidden);
    const fieldFor = text => [...f.win.document.querySelectorAll('#settings-fields .field')].find(node => node.querySelector('label')?.textContent === text).querySelector('input,textarea,select');
    assert.equal(fieldFor('Telegram API Hash').type, 'password'); assert.equal(fieldFor('Telegram API Hash').value, '');
    assert.equal(fieldFor('代理密码').value, '');
    assert.equal(fieldFor('custom.nested_token').type, 'password');
    const advanced = JSON.parse(f.byId('settings-json').value); advanced.custom.unknown = 9;
    f.input('settings-json', JSON.stringify(advanced, null, 2));
    const parallel = fieldFor('最大并行下载任务'); parallel.value = '6'; parallel.dispatchEvent(new f.win.Event('input', { bubbles: true }));
    const before = f.byId('settings-json').value; await f.poll();
    assert.equal(f.byId('settings-json').value, before);
    f.submit('settings-form');
    await waitFor(() => f.byId('settings-dirty-label').textContent === '没有未保存的修改' && !f.byId('settings-save').disabled);
    const save = f.calls.find(call => call.endpoint === '/settings' && call.method === 'PUT');
    assert.deepEqual(save.body, { custom: { unknown: 9 }, max_download_task: 6, revision: 'rev-1' });
    assert.equal(f.server.settings.proxy.password, '********');
    assert.equal(f.server.settings.custom.nested_token, '********');
    assert.match(f.byId('settings-restart').textContent, /重启/);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('api_id is a numeric setting, submits an integer and never serializes secret masks', async () => {
  const f = fixture({ hash: '#settings' });
  try {
    await waitFor(() => !f.byId('settings-form').hidden);
    const field = [...f.win.document.querySelectorAll('#settings-fields .field')].find(node => node.querySelector('label')?.textContent === 'Telegram API ID').querySelector('input');
    assert.equal(field.type, 'number'); assert.equal(field.step, '1'); assert.equal(field.min, '1');
    assert.equal(field.value, '12345');
    field.value = '67890'; field.dispatchEvent(new f.win.Event('input', { bubbles: true }));
    f.submit('settings-form');
    await waitFor(() => f.calls.some(call => call.endpoint === '/settings' && call.method === 'PUT') && !f.byId('settings-save').disabled);
    const call = f.calls.find(call => call.endpoint === '/settings' && call.method === 'PUT');
    assert.deepEqual(call.body, { api_id: 67890, revision: 'rev-1' });
    assert.equal(typeof f.server.settings.api_id, 'number');
    assert.equal(f.byId('settings-error').hidden, true);
    for (const password of f.byId('settings-fields').querySelectorAll('input[type="password"]')) assert.equal(password.value, '');
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('blank, absent and masked api_id preserve existing values during unrelated settings edits', async () => {
  for (const value of [12345, undefined, '********']) {
    const f = fixture({ hash: '#settings' });
    try {
      if (value === undefined) delete f.server.settings.api_id; else f.server.settings.api_id = value;
      await waitFor(() => !f.byId('settings-form').hidden);
      const fieldFor = text => [...f.win.document.querySelectorAll('#settings-fields .field')].find(node => node.querySelector('label')?.textContent === text).querySelector('input');
      const apiId = fieldFor('Telegram API ID');
      assert.equal(apiId.type, value === '********' ? 'password' : 'number');
      if (value === '********') assert.equal(apiId.value, '');
      apiId.value = ''; apiId.dispatchEvent(new f.win.Event('input', { bubbles: true }));
      const parallel = fieldFor('最大并行下载任务'); parallel.value = '5'; parallel.dispatchEvent(new f.win.Event('input', { bubbles: true }));
      f.submit('settings-form'); await tick();
      assert.equal(f.byId('settings-error').hidden, true);
      const call = f.calls.find(call => call.endpoint === '/settings' && call.method === 'PUT');
      assert.ok(call, 'unrelated setting should still save');
      assert.deepEqual(call.body, { max_download_task: 5, revision: 'rev-1' });
      assert.equal(f.server.settings.api_id, value);
      assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  }
});

domTest('invalid api_id values are rejected before settings API writes', async () => {
  const f = fixture({ hash: '#settings' });
  try {
    await waitFor(() => !f.byId('settings-form').hidden);
    const field = [...f.win.document.querySelectorAll('#settings-fields .field')].find(node => node.querySelector('label')?.textContent === 'Telegram API ID').querySelector('input');
    for (const value of ['0', '-1', '1.5', '9007199254740993']) {
      field.value = value; field.dispatchEvent(new f.win.Event('input', { bubbles: true }));
      f.submit('settings-form'); await tick();
      assert.equal(f.calls.filter(call => call.endpoint === '/settings' && call.method === 'PUT').length, 0);
      assert.match(f.byId('settings-error').textContent, /安全整数/);
    }
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('advanced api_id patches normalize decimal strings and reject invalid JSON types before writes', async () => {
  for (const value of [true, 1.5, '1.5', '1e3', null, '67890']) {
    const f = fixture({ hash: '#settings' });
    try {
      await waitFor(() => !f.byId('settings-form').hidden);
      const advanced = JSON.parse(f.byId('settings-json').value); advanced.api_id = value;
      f.input('settings-json', JSON.stringify(advanced)); f.submit('settings-form'); await tick();
      const writes = f.calls.filter(call => call.endpoint === '/settings' && call.method === 'PUT');
      if (value === '67890') {
        assert.equal(writes.length, 1);
        assert.deepEqual(writes[0].body, { api_id: 67890, revision: 'rev-1' });
        assert.equal(f.byId('settings-error').hidden, true);
      } else {
        assert.equal(writes.length, 0);
        assert.match(f.byId('settings-error').textContent, /安全整数/);
      }
      assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  }
});

domTest('polling pauses when hidden and resumes only on visibility; API failures stay visible', async () => {
  const f = fixture();
  try {
    await waitFor(() => f.polls.size > 0);
    f.visibility(true); assert.equal(f.polls.size, 0);
    const before = f.calls.length; await tick(); assert.equal(f.calls.length, before);
    f.visibility(false); await waitFor(() => f.polls.size > 0); assert.ok(f.calls.length > before);
    f.server.overrides.set('GET /channels', async () => new Response('{"error":"无法读取来源"}', { status: 503 }));
    await f.route('channels'); await waitFor(() => f.byId('channels-list').textContent.includes('读取失败'));
    assert.match(f.byId('channels-list').textContent, /无法读取来源/);
    assert.equal(f.byId('channels-list').querySelector('.task-card'), null);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('plugin create, validation and rollback use real action endpoints with unchanged stable IDs', async () => {
  const f = fixture({ hash: '#plugins' });
  try {
    await waitFor(() => f.byId('plugin-code').value.includes('def parse'));
    f.byId('plugin-new').click();
    f.input('plugin-id', 'custom.rule'); f.input('plugin-name', '新规则'); f.input('plugin-filename', 'custom_rule.py');
    f.input('plugin-code', 'def parse(message, options):\n    return {}\n');
    f.byId('plugin-validate').click(); await waitFor(() => !f.byId('plugin-validation').hidden);
    assert.match(f.byId('plugin-validation').textContent, /通过/);
    f.submit('plugin-form');
    await waitFor(() => f.byId('plugin-id').readOnly && !f.byId('plugin-save').disabled);
    assert.equal(f.server.plugins.at(-1).id, 'custom.rule');
    assert.equal(f.byId('plugin-id').value, 'custom.rule');
    f.input('plugin-rollback-version', '1'); f.byId('plugin-rollback').click();
    await waitFor(() => f.byId('plugin-code').value === 'restored saved code');
    assert.equal(f.byId('plugin-id').value, 'custom.rule');
    assert.equal(f.byId('plugin-dirty').hidden, true);
    assert.ok(f.calls.some(call => call.endpoint === '/plugins/custom.rule/rollback' && call.body.version === 1));
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('queue retry and download pause read back their exact targets', async () => {
  const f = fixture({ hash: '#downloads' });
  try {
    await waitFor(() => f.byId('jobs-list').textContent.includes('磁盘不可写'));
    assert.equal(f.byId('jobs-list').querySelector('progress').value, 25);
    [...f.byId('jobs-list').querySelectorAll('button')].find(node => node.textContent.includes('重试')).click();
    await waitFor(() => f.byId('jobs-list').textContent.includes('排队中'));
    assert.ok(f.calls.some(call => call.endpoint === '/jobs/job-stable' && call.method === 'GET'));
    f.byId('download-toggle').click();
    await waitFor(() => f.byId('download-state-label').textContent === '已暂停' && !f.byId('download-toggle').disabled);
    assert.deepEqual(f.calls.find(call => call.endpoint === '/downloads/state').body, { state: 'pause' });
    assert.ok(f.calls.filter(call => call.endpoint === '/downloads' && call.method === 'GET').length >= 2);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('task editing binds caption authors and plugin IDs while preserving the task ID', async () => {
  const f = fixture({ hash: '#channels' });
  try {
    await waitFor(() => f.byId('channels-list').querySelector('[aria-label="编辑任务"]'));
    f.byId('channels-list').querySelector('[aria-label="编辑任务"]').click();
    await waitFor(() => f.byId('channel-dialog').open);
    f.byId('channel-plugin').value = 'emby'; f.byId('channel-plugin').dispatchEvent(new f.win.Event('change', { bubbles: true }));
    assert.equal(f.byId('channel-authors').disabled, false);
    f.input('channel-authors', 'caption作者甲\ncaption作者乙'); f.input('channel-filter', 'file_size > 1MB');
    f.byId('channel-media').querySelector('input[value="video"]').checked = true;
    f.submit('channel-form'); await waitFor(() => !f.byId('channel-dialog').open);
    const write = f.calls.find(call => call.endpoint === '/channels/channel-stable' && call.method === 'PUT');
    assert.equal(write.body.organizer, 'emby'); assert.deepEqual(write.body.authors, ['caption作者甲', 'caption作者乙']);
    assert.deepEqual(write.body.media_types, ['video']); assert.equal(write.body.download_filter, 'file_size > 1MB');
    assert.equal(f.server.channels[0].id, 'channel-stable');
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('password fields submit only explicit new values and remain locked until readback completes', async () => {
  const f = fixture({ hash: '#settings' });
  try {
    await waitFor(() => !f.byId('settings-form').hidden);
    const wrapper = [...f.win.document.querySelectorAll('#settings-fields .field')].find(node => node.querySelector('label')?.textContent === '代理密码');
    const password = wrapper.querySelector('input'); password.value = 'fixture-new-password'; password.dispatchEvent(new f.win.Event('input', { bubbles: true }));
    let release;
    f.server.overrides.set('PUT /settings', async () => {
      await new Promise(resolve => { release = resolve; });
      f.server.settings.proxy.password = '********'; f.server.revision = 'rev-2';
      return new Response(JSON.stringify({ settings: f.server.settings, revision: 'rev-2', restart_required: ['proxy'] }));
    });
    f.submit('settings-form'); await waitFor(() => !!release);
    assert.equal(password.disabled, true); assert.equal(f.byId('settings-json').disabled, true);
    release(); await waitFor(() => !f.byId('settings-save').disabled);
    const save = f.calls.find(call => call.endpoint === '/settings' && call.method === 'PUT');
    assert.deepEqual(save.body, { proxy: { password: 'fixture-new-password' }, revision: 'rev-1' });
    assert.equal(f.byId('settings-fields').querySelector('input[type="password"]').value, '');
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('changing the admin password explains session invalidation and rereads after login', async () => {
  const f = fixture({ hash: '#settings' });
  try {
    await waitFor(() => !f.byId('settings-form').hidden);
    const password = [...f.win.document.querySelectorAll('#settings-fields .field')].find(node => node.querySelector('label')?.textContent === '网页管理密码').querySelector('input');
    password.value = 'fixture-new-admin-password'; password.dispatchEvent(new f.win.Event('input', { bubbles: true }));
    f.server.overrides.set('PUT /settings', async () => {
      f.server.authenticated = false;
      f.server.settings.web_login_secret = '********'; f.server.revision = 'rev-2';
      return new Response(JSON.stringify({ settings: f.server.settings, restart_required: ['web_login_secret'] }));
    });
    f.server.overrides.set('GET /settings', async () => f.server.authenticated ? new Response(JSON.stringify({ settings: f.server.settings, configured_secrets: ['api_hash', 'proxy.password', 'web_login_secret'], revision: f.server.revision, restart_required_fields: ['proxy'] })) : new Response('{"error":"请先登录"}', { status: 401 }));
    f.submit('settings-form'); await waitFor(() => !f.byId('auth').hidden);
    assert.match(f.byId('auth-error').textContent, /新密码登录/);
    assert.equal(password.value, '');
    f.input('auth-password', 'fixture-new-admin-password'); f.submit('auth-form');
    await waitFor(() => !f.byId('app').hidden && f.byId('settings-dirty-label').textContent === '没有未保存的修改');
    assert.ok(f.calls.filter(call => call.endpoint === '/settings' && call.method === 'GET').length >= 3);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('program restart blocks unsaved settings and tells the user to save first', async () => {
  const f = fixture({ hash: '#settings' });
  try {
    await waitFor(() => !f.byId('settings-form').hidden);
    const advanced = JSON.parse(f.byId('settings-json').value); advanced.save_path = '/fixture/unsaved';
    f.input('settings-json', JSON.stringify(advanced));
    assert.match(f.byId('settings-dirty-label').textContent, /未保存/);
    f.byId('settings-restart-instance').click(); await tick();
    assert.match(f.byId('settings-restart-instance-status').textContent, /先保存设置/);
    assert.equal(f.confirmMessages.length, 0);
    assert.equal(f.server.restartRequests, 0);
    assert.equal(f.calls.some(call => call.endpoint === '/restart'), false);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('program restart confirmation cancel does not send a request', async () => {
  const f = fixture({ hash: '#settings' });
  try {
    await waitFor(() => !f.byId('settings-form').hidden);
    f.win.confirm = message => { f.confirmMessages.push(String(message)); return false; };
    f.byId('settings-restart-instance').click(); await tick();
    assert.equal(f.confirmMessages.length, 1);
    assert.match(f.confirmMessages[0], /Python 程序/);
    assert.doesNotMatch(f.confirmMessages[0], /容器|Compose/);
    assert.equal(f.calls.some(call => call.endpoint === '/restart'), false);
    assert.equal(f.byId('settings-restart-instance-status').hidden, true);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('program restart waits for a changed process ID and restarting=false, not old 200 status', async () => {
  const f = fixture({ hash: '#settings' });
  let releaseSecondStatus;
  try {
    await waitFor(() => !f.byId('settings-form').hidden);
    let polls = 0;
    f.server.overrides.set('GET /status', async () => {
      polls += 1;
      if (polls === 2) await new Promise(resolve => { releaseSecondStatus = resolve; });
      const processInstanceId = polls <= 2 ? 'process-1' : 'process-2';
      const restarting = polls === 3;
      f.server.processInstanceId = processInstanceId; f.server.restarting = restarting;
      return new Response(JSON.stringify({ authenticated: true, setup_required: false, csrf_token: 'fixture-csrf', runtime: { connected: true, mode: 'telegram', listening: true }, stats: {}, download_state: 'continue', process_instance_id: processInstanceId, restarting }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    f.byId('settings-restart-instance').click();
    await waitFor(() => polls === 2 && !!releaseSecondStatus);
    assert.match(f.byId('settings-restart-instance-status').textContent, /等待新程序启动/);
    assert.doesNotMatch(f.byId('settings-restart-instance-status').textContent, /已确认新程序启动/);
    assert.equal(f.byId('settings-restart-instance').disabled, true);
    releaseSecondStatus();
    await waitFor(() => f.byId('settings-restart-instance-status').textContent.includes('已确认新程序启动'));
    const request = f.calls.find(call => call.endpoint === '/restart' && call.method === 'POST');
    assert.deepEqual(request.body, {});
    assert.equal(request.options.headers['X-CSRF-Token'], 'fixture-csrf');
    assert.equal(request.options.headers['Content-Type'], 'application/json');
    assert.equal(request.options.credentials, 'same-origin');
    assert.equal(f.server.restartRequests, 1);
    assert.equal(polls, 4);
    assert.match(f.byId('settings-restart-instance-status').textContent, /监听地址或端口/);
    assert.equal(f.byId('settings-restart-instance').disabled, false);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('program restart survives the expected connection gap and proxy errors without resubmitting', async () => {
  const f = fixture({ hash: '#settings' });
  try {
    await waitFor(() => !f.byId('settings-form').hidden);
    let polls = 0;
    f.server.overrides.set('GET /status', async () => {
      polls += 1;
      if (polls === 1) throw new f.win.TypeError('fixture connection reset during exec');
      if (polls === 2) return new Response('<html>upstream restarting</html>', { status: 502 });
      return new Response(JSON.stringify({ authenticated: true, setup_required: false, csrf_token: 'fixture-csrf', runtime: { connected: true, mode: 'telegram', listening: true }, stats: {}, download_state: 'continue', process_instance_id: 'process-2', restarting: false }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    f.byId('settings-restart-instance').click();
    await waitFor(() => f.byId('settings-restart-instance-status').textContent.includes('已确认新程序启动'));
    assert.equal(polls, 3);
    assert.equal(f.server.restartRequests, 1);
    assert.doesNotMatch(f.byId('toasts').textContent, /未能确认/);
    assert.equal(f.byId('settings-save').disabled, false);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('program restart ignores duplicate clicks while its request is in flight', async () => {
  const f = fixture({ hash: '#settings' });
  let releasePost;
  try {
    await waitFor(() => !f.byId('settings-form').hidden);
    f.server.overrides.set('POST /restart', async () => {
      f.server.restartRequests += 1;
      await new Promise(resolve => { releasePost = resolve; });
      return new Response(JSON.stringify({ restarting: true, already_requested: false, process_instance_id: 'process-1' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
    });
    f.server.overrides.set('GET /status', async () => new Response(JSON.stringify({ authenticated: true, setup_required: false, csrf_token: 'fixture-csrf', runtime: { connected: true, mode: 'telegram', listening: true }, stats: {}, download_state: 'continue', process_instance_id: 'process-2', restarting: false }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
    f.byId('settings-restart-instance').click();
    await waitFor(() => !!releasePost);
    const button = f.byId('settings-restart-instance');
    assert.equal(button.disabled, true);
    button.dispatchEvent(new f.win.MouseEvent('click', { bubbles: true }));
    await tick();
    assert.equal(f.calls.filter(call => call.endpoint === '/restart' && call.method === 'POST').length, 1);
    releasePost();
    await waitFor(() => f.byId('settings-restart-instance-status').textContent.includes('已确认新程序启动'));
    assert.equal(f.server.restartRequests, 1);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('program restart HTTP errors stay uncertain and give refresh/address guidance', async () => {
  const f = fixture({ hash: '#settings' });
  try {
    await waitFor(() => !f.byId('settings-form').hidden);
    f.server.overrides.set('POST /restart', async () => new Response('{"error":"unsupported"}', { status: 503, headers: { 'Content-Type': 'application/json' } }));
    f.byId('settings-restart-instance').click();
    await waitFor(() => f.byId('settings-restart-instance-status').textContent.includes('未能确认新程序已启动'));
    const status = f.byId('settings-restart-instance-status').textContent;
    assert.match(status, /不支持程序内重启/);
    assert.match(status, /手动刷新/);
    assert.match(status, /监听地址或端口/);
    assert.doesNotMatch(status, /已确认新程序启动/);
    assert.equal(f.calls.filter(call => call.endpoint === '/status').length, 1);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('program restart timeout never reports success when the old process keeps returning 200', async () => {
  const f = fixture({ hash: '#settings' });
  try {
    await waitFor(() => !f.byId('settings-form').hidden);
    let statusReads = 0, now = 0;
    f.win.Date.now = () => { now += 60000; return now; };
    f.server.overrides.set('GET /status', async () => {
      statusReads += 1;
      return new Response(JSON.stringify({ authenticated: true, setup_required: false, csrf_token: 'fixture-csrf', runtime: { connected: true, mode: 'telegram', listening: true }, stats: {}, download_state: 'continue', process_instance_id: 'process-1', restarting: false }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    f.byId('settings-restart-instance').click();
    await waitFor(() => f.byId('settings-restart-instance-status').textContent.includes('未能确认新程序已启动'));
    const status = f.byId('settings-restart-instance-status').textContent;
    assert.match(status, /超时/);
    assert.match(status, /手动刷新/);
    assert.match(status, /监听地址或端口/);
    assert.doesNotMatch(status, /已确认新程序启动/);
    assert.equal(statusReads, 1);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('expired session during restart returns to login without showing server error details', async () => {
  const f = fixture({ hash: '#settings' });
  try {
    await waitFor(() => !f.byId('settings-form').hidden);
    f.server.overrides.set('GET /status', async () => new Response('{"error":"fixture-private-session-detail"}', { status: 401, headers: { 'Content-Type': 'application/json' } }));
    f.byId('settings-restart-instance').click();
    await waitFor(() => !f.byId('auth').hidden);
    assert.match(f.byId('auth-error').textContent, /会话已过期/);
    assert.doesNotMatch(f.byId('toasts').textContent, /fixture-private-session-detail/);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('mobile navigation is keyboard-contained and removes offscreen links from focus', async () => {
  const f = fixture();
  try {
    await waitFor(() => !f.byId('app').hidden);
    f.win.matchMedia = () => ({ matches: true }); f.win.dispatchEvent(new f.win.Event('resize'));
    assert.equal(f.byId('sidebar').inert, true);
    f.byId('menu-toggle').click();
    assert.equal(f.byId('sidebar').inert, false);
    assert.equal(f.win.document.querySelector('.workspace').inert, true);
    assert.equal(f.byId('menu-toggle').getAttribute('aria-expanded'), 'true');
    f.win.document.dispatchEvent(new f.win.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    assert.equal(f.byId('sidebar').inert, true);
    assert.equal(f.win.document.querySelector('.workspace').inert, false);
    assert.equal(f.win.document.activeElement, f.byId('menu-toggle'));
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

require('./archive-queues.cjs')({ domTest, assert, fixture, tick, waitFor });
require('./job-cancel.cjs')({ domTest, assert, fixture, tick, waitFor });
require('./archive-query.cjs')({ domTest, assert, fixture, tick, waitFor });

// Copy regressions use the real template, app and package registry via fixture().
// This second package is synthetic and has no package-specific host implementation.
function rulesSettingsFixture() {
  const descriptor = { id: 'notes', name: '笔记包', api_version: 1, schema_version: 1,
    assets: { scripts: [], styles: [] }, channel_fields: [], default_options: { collection: 'unfiled' } };
  const f = fixture({ hash: '#plugins', packageDescriptors: [descriptor], registerArchiveProvider(win) {
    win.OrganizerPackageEditorPlugins.register('notes', {
      renderEditor({ container, packageInfo, settings, ui, onSave, onChange }) {
        let baseline = JSON.stringify(settings.options);
        const input = ui.el('textarea', 'fixture-package-options');
        input.value = JSON.stringify(settings.options);
        const label = ui.el('label', 'field-label', '笔记包 options'); label.append(input);
        const status = ui.el('p', 'field-help'); status.hidden = true;
        const save = ui.button('保存包设置', null, async node => {
          node.disabled = true;
          try {
            const result = await onSave(ui.parseObject(input.value, '包设置'));
            baseline = JSON.stringify(result.options); input.value = baseline;
            status.textContent = `已读回包设置修订 ${result.revision}`; status.hidden = false;
          } catch (error) {
            status.textContent = error.message; status.hidden = false;
          } finally { node.disabled = false; onChange(); }
        });
        container.replaceChildren(ui.el('h3', '', `${packageInfo.name} 编辑扩展`), label, status, save);
        input.addEventListener('input', onChange);
        return { isDirty: () => input.value !== baseline,
          setDisabled(disabled) { input.disabled = disabled; save.disabled = disabled; },
          setError(message) { status.textContent = message; status.hidden = !message; } };
      },
    });
  } });
  f.server.plugins = [{ id: 'notes', name: '笔记规则', filename: 'notes.py', version: 7,
    code: 'def parse(message, options):\n    return {"metadata": {}}\n\ndef plan(message, parsed, options):\n    return {"items": []}\n',
    history: [{ version: 1 }, { version: 7 }] }];
  f.server.packageSettings.notes = { options: { collection: 'unfiled' }, revision: 'package-rev-1' };
  f.server.jobs = [{ id: 'fixed-rule-job', kind: 'message', status: 'queued', plugin_id: 'notes', plugin_version: 1,
    snapshot: { organizer: 'notes', plugin_options: { collection: 'frozen' } } }];
  return f;
}

function editPackageOptions(f, options) {
  const input = f.byId('plugin-package-editor').querySelector('textarea');
  input.value = JSON.stringify(options);
  input.dispatchEvent(new f.win.Event('input', { bubbles: true }));
  return input;
}

domTest('rules/settings copy unifies navigation, heading, document title and accessible page name', async () => {
  const f = rulesSettingsFixture();
  try {
    await waitFor(() => f.byId('plugin-code').value.includes('def parse'));
    const name = '整理规则与插件设置';
    const navigation = f.win.document.querySelector('#navigation [data-page="plugins"]');
    assert.equal(navigation.querySelectorAll('span')[1].textContent, name);
    assert.equal(navigation.getAttribute('href'), '#plugins');
    assert.equal(navigation.getAttribute('aria-current'), 'page');
    assert.equal(f.byId('page-title').textContent, name);
    assert.equal(f.byId('breadcrumb-current').textContent, name);
    assert.equal(f.win.document.title, `${name} · 媒体工作台`);
    assert.equal(f.byId('page-plugins').getAttribute('aria-label'), name);
    assert.match(f.byId('page-description').textContent, /工作规则.*规则版本.*插件包设置/);
    assert.equal(f.byId('page-actions').querySelector('button').textContent, '新增规则');
    assert.equal(f.byId('plugin-new').getAttribute('aria-label'), '新增规则');
    assert.equal(f.byId('plugin-new').title, '新增规则');
    assert.deepEqual([...f.win.document.querySelectorAll('[data-view]')].map(node => node.dataset.view),
      ['overview', 'channels', 'downloads', 'archives', 'plugins', 'settings', 'events']);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('rules/settings copy distinguishes new work rules from installing complete packages', async () => {
  const f = fixture({ hash: '#plugins', packageDescriptors: [] });
  f.server.plugins = [];
  try {
    await waitFor(() => f.byId('plugins-list').textContent.includes('暂无'));
    assert.match(f.byId('plugins-list').textContent, /暂无整理规则/);
    assert.match(f.byId('page-plugins').querySelector('.notice').textContent, /新增规则.*工作脚本.*不会安装完整插件包/);
    f.byId('plugin-new').click();
    assert.equal(f.byId('plugin-editor-title').textContent, '新增工作规则');
    assert.equal(f.byId('plugin-save').textContent, '创建规则');
    assert.match(f.byId('plugin-version-label').textContent, /规则尚未创建.*稳定 ID/);
    assert.equal(f.byId('plugin-package-editor').hidden, true);
    assert.equal(f.byId('plugin-preview').disabled, true);
    assert.equal(f.byId('plugin-rename').disabled, true);
    assert.equal(f.byId('plugin-rollback').disabled, true);
    assert.equal(f.win.document.activeElement, f.byId('plugin-id'));
    assert.equal(f.byId('plugin-id').getAttribute('pattern'), '[A-Za-z0-9][A-Za-z0-9_.\\-]{0,63}');
    assert.equal(f.byId('plugin-id').maxLength, 64);
    assert.equal(f.byId('plugin-name').maxLength, 120);
    for (const id of ['plugin-id', 'plugin-name', 'plugin-filename', 'plugin-code']) {
      assert.equal(f.byId(id).required, true);
      assert.ok(f.win.document.querySelector(`label[for="${id}"]`));
    }
    assert.equal(f.byId('plugin-rollback-version').min, '1');
    assert.equal(f.byId('plugin-rollback-version').step, '1');
    assert.equal(f.calls.some(call => call.method !== 'GET'), false);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('rules/settings copy explains parse/plan and keeps script, rename and package writes independent', async () => {
  const f = rulesSettingsFixture();
  try {
    await waitFor(() => f.byId('plugin-package-editor').querySelector('textarea'));
    assert.match(f.byId('plugin-form').textContent, /parse.*解析消息.*plan.*输出计划/);
    assert.match(f.byId('plugin-form').textContent, /名称\/文件名.*应用重命名.*保存脚本.*插件包参数.*独立保存/);
    const fixedJobs = JSON.stringify(f.server.jobs);
    const draft = `${f.byId('plugin-code').value}\n# public unsaved draft`;
    f.input('plugin-code', draft); f.input('plugin-name', '更名草稿'); f.input('plugin-filename', 'renamed_notes.py');
    const packageInput = editPackageOptions(f, { collection: 'separate-draft' });
    f.submit('plugin-form');
    await waitFor(() => f.server.plugins[0].version === 8 && !f.byId('plugin-save').disabled);
    const scriptWrite = f.calls.find(call => call.method === 'PUT' && call.endpoint === '/plugins/notes');
    assert.deepEqual(scriptWrite.body, { code: draft, expected_version: 7 });
    assert.equal(f.byId('plugin-name').value, '更名草稿');
    assert.equal(f.byId('plugin-filename').value, 'renamed_notes.py');
    assert.equal(f.server.plugins[0].name, '笔记规则');
    assert.equal(f.byId('plugin-package-editor').querySelector('textarea'), packageInput);
    assert.deepEqual(JSON.parse(packageInput.value), { collection: 'separate-draft' });
    assert.deepEqual(f.server.packageSettings.notes.options, { collection: 'unfiled' });
    assert.equal(f.calls.some(call => call.method === 'PUT' && call.endpoint.includes('/plugin-packages/')), false);
    assert.match(f.byId('toasts').textContent, /脚本已保存为规则版本 v8.*名称或文件名尚未应用/);
    f.byId('plugin-rename').click();
    await waitFor(() => f.server.plugins[0].version === 9 && !f.byId('plugin-rename').disabled);
    assert.deepEqual(f.calls.find(call => call.endpoint === '/plugins/notes/rename').body,
      { name: '更名草稿', filename: 'renamed_notes.py' });
    assert.equal(f.byId('plugin-code').value, draft);
    assert.equal(f.byId('plugin-package-editor').querySelector('textarea'), packageInput);
    assert.deepEqual(JSON.parse(packageInput.value), { collection: 'separate-draft' });
    const beforePackageSave = f.calls.length;
    f.byId('plugin-package-editor').querySelector('button').click();
    await waitFor(() => f.server.packageSettings.notes.revision === 'package-rev-2' && f.byId('plugin-dirty').hidden);
    assert.deepEqual(f.calls.find(call => call.method === 'PUT' && call.endpoint === '/plugin-packages/notes/settings').body,
      { options: { collection: 'separate-draft' }, revision: 'package-rev-1' });
    assert.equal(f.calls.slice(beforePackageSave).some(call => call.method !== 'GET' && call.endpoint.startsWith('/plugins/')), false);
    assert.equal(f.server.plugins[0].version, 9);
    assert.equal(f.server.plugins[0].code, draft);
    assert.equal(JSON.stringify(f.server.jobs), fixedJobs);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('rules/settings copy labels v7 as rule history and rollback creates a new rule version without rerunning jobs', async () => {
  const f = rulesSettingsFixture();
  try {
    await waitFor(() => f.byId('plugin-code').value.includes('def parse'));
    assert.match(f.byId('plugin-version-label').textContent, /当前规则版本 v7/);
    assert.match(f.byId('plugins-list').querySelector('small').textContent, /规则版本 v7/);
    assert.match(f.byId('plugin-version-history').textContent, /已知规则历史版本：1、7/);
    const section = f.byId('plugin-rollback-version').closest('.editor-section');
    assert.equal(section.querySelector('h3').textContent, '规则版本与回退');
    assert.match(section.textContent, /规则版本.*不是插件包发行版本/);
    assert.match(section.textContent, /生成新的规则版本.*已排队任务.*固定.*不会自动重跑历史消息/);
    assert.equal(f.byId('plugin-rollback').textContent, '回退规则版本');
    const fixedJobs = JSON.stringify(f.server.jobs);
    const before = f.calls.length;
    f.input('plugin-rollback-version', '1'); f.byId('plugin-rollback').click();
    await waitFor(() => f.server.plugins[0].version === 8 && !f.byId('plugin-rollback').disabled);
    assert.equal(f.byId('plugin-id').value, 'notes');
    assert.equal(f.byId('plugin-code').value, 'restored saved code');
    assert.match(f.confirmMessages.at(-1), /读取历史规则版本 v1.*生成新的规则版本/s);
    assert.match(f.confirmMessages.at(-1), /排队任务.*固定的规则版本.*不会自动重跑历史消息/);
    assert.match(f.byId('plugin-version-label').textContent, /当前规则版本 v8/);
    assert.match(f.byId('toasts').textContent, /历史规则版本 v1.*新的规则版本 v8/);
    const writes = f.calls.slice(before).filter(call => call.method !== 'GET');
    assert.equal(writes.length, 1);
    assert.equal(writes[0].endpoint, '/plugins/notes/rollback');
    assert.deepEqual(writes[0].body, { version: 1 });
    assert.equal(JSON.stringify(f.server.jobs), fixedJobs);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('rules/settings copy keeps validation on drafts but preview on saved rules and preserves unsupported-code errors', async () => {
  const f = rulesSettingsFixture();
  try {
    await waitFor(() => f.byId('plugin-code').value.includes('def parse'));
    const section = f.byId('preview-form').closest('.editor-section');
    assert.match(section.textContent, /预览使用已保存规则.*不下载、不落盘/);
    assert.match(section.textContent, /未保存脚本.*先校验并保存.*预览接口不支持未保存代码/);
    assert.doesNotMatch(section.textContent, /后端不支持时|未保存脚本随请求提交/);
    f.server.overrides.set('POST /plugins/notes/preview', call => Object.hasOwn(call.body, 'code')
      ? new Response('{"error":"未保存脚本预览不支持，请先保存"}', { status: 400 })
      : new Response(JSON.stringify({ metadata: { title: '公开预览样例', author: '', plot: '' }, items: [],
        plugin_id: f.server.plugins[0].id, plugin_version: f.server.plugins[0].version })));
    f.input('preview-caption', '公开预览样例');
    f.input('preview-media', '[{"id":"public-video","type":"video"}]');
    f.submit('preview-form');
    await waitFor(() => !f.byId('preview-result').hidden);
    const savedPreview = f.calls.find(call => call.endpoint === '/plugins/notes/preview');
    assert.deepEqual(savedPreview.body, { caption: '公开预览样例', media: [{ id: 'public-video', type: 'video' }] });
    assert.match(f.byId('preview-result').textContent, /规则 notes.*规则版本 7.*未写入文件/);
    const draft = `${f.byId('plugin-code').value}\n# validation draft`;
    f.input('plugin-code', draft); f.byId('plugin-validate').click();
    await waitFor(() => !f.byId('plugin-validation').hidden);
    assert.deepEqual(f.calls.find(call => call.endpoint === '/plugins/validate').body, { code: draft });
    assert.match(f.byId('plugin-validation').textContent, /不会保存或执行脚本/);
    assert.equal(f.server.plugins[0].version, 7);
    f.submit('preview-form');
    await waitFor(() => !f.byId('preview-error').hidden);
    assert.match(f.byId('preview-error').textContent, /未保存脚本预览不支持/);
    assert.equal(f.byId('preview-result').hidden, true);
    assert.equal(f.byId('plugin-dirty').hidden, false);
    assert.equal(f.calls.filter(call => call.endpoint === '/plugins/notes/preview').at(-1).body.code, draft);
    assert.equal(f.calls.some(call => call.method === 'PUT' && call.endpoint === '/plugins/notes'), false);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('rules/settings copy retains generic package extensions and independent revision-guarded settings readback', async () => {
  const f = rulesSettingsFixture();
  try {
    await waitFor(() => f.byId('plugin-package-editor').querySelector('textarea'));
    const editor = f.byId('plugin-package-editor');
    const section = editor.parentElement;
    assert.equal(section.querySelector('h3').textContent, '插件包设置');
    assert.match(section.textContent, /编辑扩展由已加载的插件包提供/);
    assert.match(section.textContent, /包默认参数.*已保存覆盖值.*独立保存.*不会改写工作脚本或已排队任务/);
    assert.match(editor.textContent, /笔记包 编辑扩展/);
    const savedRule = JSON.stringify(f.server.plugins[0]), fixedJobs = JSON.stringify(f.server.jobs);
    const codeDraft = `${f.byId('plugin-code').value}\n# keep rule draft`;
    f.input('plugin-code', codeDraft); f.input('plugin-name', '仍未应用的名称');
    editPackageOptions(f, { collection: 'package-only' });
    const before = f.calls.length;
    editor.querySelector('button').click();
    await waitFor(() => f.server.packageSettings.notes.revision === 'package-rev-2' && !editor.querySelector('button').disabled);
    assert.deepEqual(JSON.parse(editor.querySelector('textarea').value), { collection: 'package-only' });
    const writes = f.calls.slice(before).filter(call => call.method !== 'GET');
    assert.equal(writes.length, 1);
    assert.equal(writes[0].endpoint, '/plugin-packages/notes/settings');
    assert.deepEqual(writes[0].body, { options: { collection: 'package-only' }, revision: 'package-rev-1' });
    assert.ok(f.calls.slice(f.calls.indexOf(writes[0]) + 1).some(call => call.method === 'GET' && call.endpoint === '/plugin-packages/notes/settings'));
    assert.equal(f.byId('plugin-code').value, codeDraft);
    assert.equal(f.byId('plugin-name').value, '仍未应用的名称');
    assert.equal(f.byId('plugin-dirty').hidden, false);
    assert.equal(JSON.stringify(f.server.plugins[0]), savedRule);
    assert.equal(JSON.stringify(f.server.jobs), fixedJobs);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

// Append-only routing regressions; all original case bodies remain unchanged.
async function routingFixture() {
  const descriptors = ['a', 'b'].map(id => ({ id, name: id.toUpperCase(), api_version: 1, schema_version: 1,
    assets: { scripts: [], styles: [] }, channel_fields: [{ key: 'prefix', type: 'text', label: 'Output prefix', default: '' }] }));
  const f = fixture({ hash: '#channels', packageDescriptors: descriptors });
  for (const plugin of f.server.plugins) plugin.supports_match = true;
  await waitFor(() => f.byId('channels-list').querySelector('.task-card'));
  f.byId('page-actions').querySelector('button').click();
  await waitFor(() => f.byId('channel-dialog').open);
  return f;
}
function changeRouting(f, node, value) { node.value = value; node.dispatchEvent(new f.win.Event('change', { bubbles: true })); }
function routeCards(f) { return [...f.byId('channel-rules').querySelectorAll('[data-route-card]')]; }

domTest('ordered cards retain stable IDs, author/options drafts, disabled flags and keyboard order across mode switches', async () => {
  const f = await routingFixture();
  try {
    assert.ok(f.byId('channel-routing-mode'));
    changeRouting(f, f.byId('channel-routing-mode'), 'first_match'); f.byId('channel-add-rule').click();
    changeRouting(f, routeCards(f)[0].querySelector('[data-route-plugin]'), 'a');
    let a = routeCards(f)[0];
    a.querySelector('[data-route-authors]').value = 'Alice'; a.querySelector('[data-channel-field-key="prefix"]').value = 'A draft';
    const firstId = a.dataset.routeCard;
    f.byId('channel-add-rule').click();
    changeRouting(f, routeCards(f)[1].querySelector('[data-route-plugin]'), 'b');
    let b = routeCards(f)[1];
    b.querySelector('[data-route-authors]').value = 'Bob'; b.querySelector('[data-channel-field-key="prefix"]').value = 'B draft';
    b.querySelector('[data-route-enabled]').checked = false;
    const secondId = b.dataset.routeCard;
    assert.equal(a.querySelector('[data-route-move="up"]').disabled, true);
    assert.ok(b.querySelector('[data-route-move="up"]').getAttribute('aria-label'));
    b.querySelector('[data-route-move="up"]').click();
    changeRouting(f, f.byId('channel-routing-mode'), 'single'); changeRouting(f, f.byId('channel-routing-mode'), 'first_match');
    const cards = routeCards(f);
    assert.equal(cards[0].dataset.routeCard, secondId); assert.equal(cards[1].dataset.routeCard, firstId);
    assert.equal(cards[0].querySelector('[data-route-authors]').value, 'Bob');
    assert.equal(cards[0].querySelector('[data-channel-field-key="prefix"]').value, 'B draft');
    assert.equal(cards[0].querySelector('[data-route-enabled]').checked, false);
    f.input('channel-chat', '-100321'); f.submit('channel-form');
    await waitFor(() => !f.byId('channel-dialog').open);
    const write = f.calls.find(c => c.endpoint === '/channels' && c.method === 'POST');
    assert.equal(write.body.routing_mode, 'first_match');
    assert.deepEqual(write.body.organizer_rules.map(r => [r.id, r.plugin_id, r.authors, r.plugin_options, r.enabled]),
      [[secondId, 'b', ['Bob'], { prefix: 'B draft' }, false], [firstId, 'a', ['Alice'], { prefix: 'A draft' }, true]]);
    assert.equal(write.body.organizer, 'b'); assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

for (const status of ['matched', 'unmatched', 'rejected', 'filtered']) domTest(`routing preview ${status} is draft-only, CSRF-protected and displays precise decisions`, async () => {
  const f = await routingFixture();
  try {
    changeRouting(f, f.byId('channel-routing-mode'), 'first_match'); f.byId('channel-add-rule').click();
    changeRouting(f, routeCards(f)[0].querySelector('[data-route-plugin]'), 'a');
    f.input('channel-chat', '-100321'); f.input('channel-preview-caption', 'synthetic author');
    f.input('channel-preview-media', '[{"id":"10","type":"video"}]');
    f.server.overrides.set('POST /routing/preview', () => new Response(JSON.stringify({ status, reason: 'specific decision',
      plugin_id: 'a', plugin_version: 2, metadata: { author: '<b>Alice</b>' }, trace: [{ plugin_id: 'a', status, reason: 'specific decision' }] }), { status: 200 }));
    f.byId('channel-route-preview').click();
    await waitFor(() => f.byId('channel-route-result').textContent.includes('specific decision'));
    const call = f.calls.find(c => c.endpoint === '/routing/preview');
    assert.equal(call.options.headers['X-CSRF-Token'], 'fixture-csrf');
    assert.equal(call.body.channel.routing_mode, 'first_match'); assert.equal(call.body.message.caption, 'synthetic author');
    assert.equal(Object.hasOwn(call.body, 'code'), false); assert.equal(f.byId('channel-route-result').querySelector('b'), null);
    assert.equal(f.calls.filter(c => c.method !== 'GET' && c.endpoint !== '/routing/preview').length, 0);
    assert.match(f.byId('channel-route-result').textContent, new RegExp(status)); assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('routing preview errors remain errors and retain unsaved drafts', async () => {
  const f = await routingFixture();
  try {
    changeRouting(f, f.byId('channel-routing-mode'), 'first_match'); f.byId('channel-add-rule').click();
    const original = routeCards(f)[0].dataset.routeCard; routeCards(f)[0].querySelector('[data-route-authors]').value = 'unsaved author';
    f.server.overrides.set('POST /routing/preview', () => new Response('{"error":"worker timeout"}', { status: 503 }));
    f.byId('channel-route-preview').click(); await waitFor(() => !f.byId('channel-error').hidden);
    assert.match(f.byId('channel-error').textContent, /worker timeout/); assert.doesNotMatch(f.byId('channel-route-result').textContent, /unmatched/);
    assert.equal(routeCards(f)[0].dataset.routeCard, original); assert.equal(routeCards(f)[0].querySelector('[data-route-authors]').value, 'unsaved author');
    assert.equal(f.byId('channel-route-preview').disabled, false);
  } finally { f.dom.window.close(); }
});

domTest('empty routing cannot save and rule removal has no implicit ordinary-download fallback', async () => {
  const f = await routingFixture();
  try {
    changeRouting(f, f.byId('channel-routing-mode'), 'first_match'); f.input('channel-chat', '-100321'); f.submit('channel-form');
    await waitFor(() => !f.byId('channel-error').hidden); assert.match(f.byId('channel-error').textContent, /规则/);
    assert.equal(f.calls.some(c => c.method === 'POST' && c.endpoint === '/channels'), false);
    f.byId('channel-add-rule').click(); routeCards(f)[0].querySelector('[data-route-remove]').click();
    assert.equal(routeCards(f).length, 0); assert.equal(f.byId('channel-routing-mode').value, 'first_match');
    assert.match(f.byId('channel-rules-help').textContent, /全部|未匹配/);
  } finally { f.dom.window.close(); }
});

// Append-only rule-to-package regressions: no original case is replaced.
function addBoundRule(f, id = 'catalog-rule', owner = 'emby') {
  const record = { id, package_id: owner, name: '番号规则', filename: `${id}.py`, code: 'saved rule code', version: 2, history: [{ version: 1 }, { version: 2 }] };
  f.server.plugins.push(record); return record;
}
function pickRule(f, id) {
  const button = [...f.byId('plugins-list').querySelectorAll('button')].find(node => node.textContent.includes(`${id}.py`));
  assert.ok(button); button.click();
}

domTest('new rule explicitly belongs to a package without overwriting its existing rule', async () => {
  const f = fixture({ hash: '#plugins' });
  try {
    await waitFor(() => f.byId('plugins-list').querySelector('button'));
    const original = JSON.stringify(f.server.plugins[0]);
    f.byId('plugin-new').click();
    f.input('plugin-id', 'new-catalog'); f.input('plugin-name', '番号规则');
    f.input('plugin-filename', 'new_catalog.py'); f.input('plugin-code', 'synthetic rule code');
    f.input('plugin-package-id', 'emby'); f.submit('plugin-form');
    await waitFor(() => f.byId('plugin-id').readOnly);
    const call = f.calls.find(call => call.method === 'POST' && call.endpoint === '/plugins');
    assert.equal(call.body.package_id, 'emby');
    assert.equal(f.byId('plugin-package-id').value, 'emby');
    assert.equal(f.byId('plugin-package-id').disabled, true);
    assert.equal(JSON.stringify(f.server.plugins[0]), original);
    assert.equal(f.calls.some(call => call.method === 'PUT' && call.endpoint === '/plugins/emby'), false);
    assert.ok(f.calls.some(call => call.method === 'GET' && call.endpoint === '/plugin-packages/emby/settings'));
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('existing unbound rule attaches owner with version guard, readback and preserved rename drafts', async () => {
  const f = fixture({ hash: '#plugins' }); const record = addBoundRule(f, 'catalog-rule', null);
  f.server.overrides.set('PUT /plugins/catalog-rule', ({ body }) => {
    assert.equal(body.expected_version, 2);
    Object.assign(record, { code: body.code, package_id: body.package_id, version: 3 });
    return new Response(JSON.stringify({ plugin: record }), { status: 200 });
  });
  try {
    await waitFor(() => f.byId('plugins-list').textContent.includes('catalog-rule.py'));
    pickRule(f, 'catalog-rule'); await waitFor(() => f.byId('plugin-id').value === 'catalog-rule');
    assert.equal(f.byId('plugin-package-id').disabled, false);
    f.input('plugin-package-id', 'emby'); f.input('plugin-code', 'updated rule code');
    f.input('plugin-name', '尚未应用的名称'); f.submit('plugin-form');
    await waitFor(() => f.byId('plugin-version-label').textContent.includes('v3'));
    assert.equal(f.byId('plugin-id').value, 'catalog-rule');
    assert.equal(f.byId('plugin-package-id').value, 'emby');
    assert.equal(f.byId('plugin-package-id').disabled, true);
    assert.equal(f.byId('plugin-name').value, '尚未应用的名称');
    assert.equal(f.byId('plugin-dirty').hidden, false);
    assert.equal(f.byId('plugin-package-editor').hidden, false);
    assert.equal(f.calls.some(call => call.endpoint === '/plugin-packages/catalog-rule/settings'), false);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('binding readback mismatch remains an error and retains the unsaved owner and code', async () => {
  const f = fixture({ hash: '#plugins' }); addBoundRule(f, 'catalog-rule', null);
  try {
    await waitFor(() => f.byId('plugins-list').textContent.includes('catalog-rule.py'));
    pickRule(f, 'catalog-rule'); await waitFor(() => f.byId('plugin-id').value === 'catalog-rule');
    f.input('plugin-package-id', 'emby'); f.input('plugin-code', 'retained draft'); f.submit('plugin-form');
    await waitFor(() => !f.byId('plugin-error').hidden);
    assert.match(f.byId('plugin-error').textContent, /所属插件|读回/);
    assert.equal(f.byId('plugin-package-id').value, 'emby');
    assert.equal(f.byId('plugin-code').value, 'retained draft');
    assert.equal(f.byId('plugin-package-id').disabled, false);
    assert.equal(f.byId('plugin-dirty').hidden, false);
  } finally { f.dom.window.close(); }
});

domTest('a bound custom rule uses package-owned settings and channel fields rather than its rule ID', async () => {
  const f = fixture({ hash: '#plugins' }); addBoundRule(f);
  try {
    await waitFor(() => f.byId('plugins-list').textContent.includes('catalog-rule.py'));
    pickRule(f, 'catalog-rule'); await waitFor(() => f.byId('plugin-package-editor').hidden === false);
    assert.equal(f.byId('plugin-package-id').value, 'emby');
    assert.ok(f.calls.some(call => call.endpoint === '/plugin-packages/emby/settings'));
    assert.equal(f.calls.some(call => call.endpoint === '/plugin-packages/catalog-rule/settings'), false);
    await f.route('channels'); f.byId('page-actions').querySelector('button').click();
    await waitFor(() => f.byId('channel-dialog').open);
    changeRouting(f, f.byId('channel-plugin'), 'catalog-rule');
    assert.ok(f.byId('channel-plugin-fields').querySelector('[data-channel-field-key="rating"]'));
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});

domTest('two rules share package archive cards and details while package and rule searches stay distinct', async () => {
  const f = fixture({ hash: '#archives' });
  f.server.archives[0].rule_id = 'catalog-a'; f.server.archives[0].rule_name = '番号规则甲';
  f.server.archives.push({ ...f.server.archives[0], archive_id: `arc_${'b'.repeat(64)}`, rule_id: 'catalog-b', rule_name: '番号规则乙' });
  try {
    await waitFor(() => f.byId('archives-list').querySelectorAll('.emby-archive-card').length === 2);
    assert.match(f.byId('archives-list').textContent, /番号规则甲/);
    assert.match(f.byId('archives-list').textContent, /番号规则乙/);
    f.input('archive-search', 'Emby');
    await waitFor(() => f.byId('archives-list').querySelectorAll('.emby-archive-card').length === 2);
    assert.equal(f.byId('archives-list').querySelectorAll('.emby-archive-card').length, 2);
    f.input('archive-search', 'catalog-a');
    await waitFor(() => f.byId('archives-list').querySelectorAll('.emby-archive-card').length === 1);
    assert.equal(f.byId('archives-list').querySelectorAll('.emby-archive-card').length, 1);
    assert.match(f.byId('archives-list').textContent, /番号规则甲/);
    const detail = f.byId('archives-list').querySelector('button'); detail.click();
    await waitFor(() => f.byId('detail-dialog').open);
    assert.match(f.byId('detail-kicker').textContent, /Emby/);
    assert.match(f.byId('detail-body').textContent, /番号规则甲/);
    assert.deepEqual(f.errors, []);
  } finally { f.dom.window.close(); }
});
