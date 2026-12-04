'use strict';
// DOM transport fixtures exercise the real page. Backend semantics have an
// independent real-engine, authenticated HTTP suite; these are not live data.
module.exports = ({ domTest, assert, fixture, tick, waitFor }) => {
  const response = (body, status = 200) => new Response(JSON.stringify(body), { status });
  const caps = {
    source_types: [{ id: 'channel', label: '频道' }, { id: 'group', label: '群组' }],
    sources: [{ id: '-1001', label: '合成来源' }], plugins: [{ id: 'emby', label: 'Emby' }, { id: 'notes', label: 'Notes' }],
    rules: [{ id: 'rule-a', label: '规则甲', plugin_id: 'emby' }, { id: 'rule-b', label: '规则乙', plugin_id: 'emby' }],
    search_fields: [{ id: 'all', label: '全部可搜索信息' }, { id: 'notes:collection', local_id: 'collection', plugin_id: 'notes', plugin_name: 'Notes', label: '合集' }],
    sorts: [{ id: 'archived_at', label: '归档时间' }, { id: 'media_size', label: '媒体大小' }, { id: 'emby:total_reactions', plugin_name: 'Emby', label: '作品总反应数量' }, { id: 'notes:score', plugin_name: 'Notes', label: '分值' }],
    filters: [{ id: 'notes:score', plugin_name: 'Notes', label: '分值范围', type: 'number' },
      { id: 'notes:kind', plugin_name: 'Notes', label: '分类', type: 'select', options: [{ value: 'docs', label: '文档' }] }],
    actions: [{ id: 'emby:refresh_reactions', local_id: 'refresh_reactions', plugin_id: 'emby', plugin_name: 'Emby', label: '刷新全包反应并更新本地 NFO 评分',
      description: '更新本插件及关联规则的全部归档作品本地 NFO；评分 = Telegram 各表情反应 count 之和 ÷ 10，保留小数且不封顶；已知空列表写 0，未知或读取失败不写 0；不改分类 customrating；不重新下载或重新整理。范围不受筛选和分页限制。' },
    { id: 'notes:mark', local_id: 'mark', plugin_id: 'notes', plugin_name: 'Notes', label: '生成插件凭据' }], unavailable: [],
  };
  function setup() {
    const f = fixture({ hash: '#archives' });
    f.server.overrides.set('GET /archive-options', async () => response(caps));
    return f;
  }
  function change(f, id, value) { f.byId(id).value = value; f.byId(id).dispatchEvent(new f.win.Event('change', { bubbles: true })); }
  async function ready(f) { await waitFor(() => f.byId('archives-list').children.length && f.byId('archive-sort').options.length === 4); }
  const gets = f => f.calls.filter(call => call.endpoint === '/archives' && call.method === 'GET');
  const notices = f => f.byId('task-toasts');
  function taskTimers(f) {
    const timers = [], original = f.win.setTimeout.bind(f.win);
    f.win.setTimeout = (fn, ms, ...args) => {
      if (ms === 6500) { timers.push(() => fn(...args)); return 900000 + timers.length; }
      return original(fn, ms, ...args);
    };
    return timers;
  }
  function backgroundTask(f, initial = {}) {
    let task = null;
    f.server.overrides.set('GET /archive-actions/preview', async () => response({ plugin_id: 'notes', action: 'mark', scope: 'plugin_all', total: 2, expected_revision: 'c'.repeat(64) }));
    f.server.overrides.set('POST /plugin-packages/notes/archive-actions/mark', async call => {
      task = { id: call.body.request_id, plugin_id: 'notes', action: 'mark', scope: 'plugin_all', status: 'running', total: 2, processed: 0, succeeded: 0, failed: 0, unavailable: 0, errors: [], ...initial };
      f.server.overrides.set(`GET /archive-actions/${task.id}`, async () => response({ task }));
      return response({ task }, 202);
    });
    f.server.overrides.set('GET /archive-actions', async () => response({ tasks: task ? [task] : [] }));
    return {
      get task() { return task; },
      update(patch) { task = { ...task, ...patch }; },
      async start() {
        f.byId('archive-function-menu').querySelector('[data-action="notes:mark"]').click();
        await waitFor(() => task && f.calls.some(call => call.endpoint === `/archive-actions/${task.id}`));
        await tick();
      },
    };
  }

  domTest('archive search sends whole-library query after pagination and resets offset', async () => {
    const f = setup();
    try {
      const template = f.server.archives[0];
      f.server.archives = Array.from({ length: 30 }, (_, index) => ({ ...template, archive_id: `arc_${String(index).padStart(64, '0')}`, title: index === 29 ? '跨页目标' : `Synthetic ${index}`, plugin_data: { ...template.plugin_data, card: { ...template.plugin_data.card, title: index === 29 ? '跨页目标' : `Synthetic ${index}` } } }));
      await ready(f); assert.equal(f.byId('archives-list').children.length, 24);
      [...f.byId('archives-pagination').querySelectorAll('button')].at(-1).click();
      await waitFor(() => gets(f).at(-1).query.offset === '24' && f.byId('archives-list').children.length === 6);
      f.input('archive-search', '跨页目标');
      await waitFor(() => gets(f).at(-1).query.q === '跨页目标' && f.byId('archives-list').children.length === 1);
      assert.equal(gets(f).at(-1).query.offset, '0');
      assert.match(f.byId('archive-summary').textContent, /共 1 部.*全部 30/);
      assert.equal(f.byId('archive-condition-chips').children.length, 1);
      f.byId('archive-condition-chips').querySelector('button').click();
      await waitFor(() => f.byId('archives-list').children.length === 24);
      assert.equal(f.byId('archive-search').value, '');
    } finally { f.dom.window.close(); }
  });

  domTest('installed plugin controls combine dimensions, namespace extensions and reset without losing drafts on poll', async () => {
    const f = setup();
    try {
      await ready(f);
      for (const value of ['channel', 'group']) f.byId('archive-filters').querySelector(`input[data-filter="source_types"][value="${value}"]`).click();
      f.byId('archive-filters').querySelector('input[data-filter="rule_ids"][value="rule-a"]').click();
      const minimum = f.byId('archive-filters').querySelector('[data-plugin-filter="notes:score"][data-bound="min"]'); minimum.value = '3'; minimum.dispatchEvent(new f.win.Event('change', { bubbles: true }));
      change(f, 'archive-sort', 'notes:score'); change(f, 'archive-direction', 'asc'); change(f, 'archive-search-field', 'notes:collection');
      f.input('archive-search', 'docs');
      await waitFor(() => gets(f).at(-1).query.q === 'docs');
      const last = gets(f).at(-1);
      assert.equal(last.query.sort, 'notes:score'); assert.equal(last.query.direction, 'asc');
      assert.equal(last.query.search_field, 'notes:collection'); assert.deepEqual(JSON.parse(last.query.plugin_filters), { 'notes:score': { min: 3 } });

      // The transport fixture records Object.fromEntries; the real DOM keeps both selected inputs.
      assert.equal(f.byId('archive-filters').querySelectorAll('[data-filter="source_types"]:checked').length, 2);
      await f.poll();
      assert.equal(minimum.value, '3'); assert.equal(f.byId('archive-search').value, 'docs');
      assert.equal(f.byId('archive-sort').value, 'notes:score');
      f.byId('archive-reset').click();
      await waitFor(() => gets(f).at(-1).query.sort === 'archived_at' && !gets(f).at(-1).query.q);
      assert.equal(f.byId('archive-condition-chips').children.length, 0);
      assert.equal(f.byId('archive-filters').querySelectorAll('input:checked').length, 0);
      assert.equal(f.byId('archive-sort').value, 'archived_at'); assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('known zero and unknown reaction snapshots remain visually distinct', async () => {
    const f = setup();
    try {
      f.server.archives[0].reaction_counts = [];
      await ready(f);
      assert.match(f.byId('archives-list').querySelector('.archive-reaction-values').textContent, /总反应 0/);
      f.server.archives[0].reaction_counts = null;
      await f.poll();
      assert.match(f.byId('archives-list').querySelector('.archive-reaction-values').textContent, /反应未获取/);
      assert.doesNotMatch(f.byId('archives-list').querySelector('.archive-reaction-values').textContent, /总反应 0/);
    } finally { f.dom.window.close(); }
  });

  domTest('late unfiltered archive reply cannot replace a newer server search result', async () => {
    const f = setup(); let release;
    try {
      await ready(f);
      const old = { ...f.server.archives[0] };
      f.server.overrides.set('GET /archives', async call => {
        if (!call.query.q) { await new Promise(resolve => { release = resolve; }); return response({ archives: [old], total: 1 }); }
        return response({ archives: [], total: 0, unfiltered_total: 1 });
      });
      const poll = f.poll(); await waitFor(() => !!release);
      f.input('archive-search', 'not-present');
      await waitFor(() => f.byId('archives-list').textContent.includes('没有匹配'));
      release(); await poll; await tick();
      assert.match(f.byId('archives-list').textContent, /没有匹配/);
      assert.match(f.byId('archive-summary').textContent, /共 0 部/);
    } finally { release?.(); f.dom.window.close(); }
  });

  domTest('collection action previews entire plugin, confirms count, reads exact task, then refreshes active query', async () => {
    const f = setup(); let task, request;
    const timers = taskTimers(f);
    try {
      await ready(f); f.input('archive-search', '兼容');
      await waitFor(() => gets(f).at(-1).query.q === '兼容');
      const actionButton = f.byId('archive-function-menu').querySelector('[data-action="emby:refresh_reactions"]');
      assert.equal(actionButton.textContent, 'Emby · 刷新全包反应并更新本地 NFO 评分');
      assert.match(actionButton.title, /本地 NFO/);
      assert.match(actionButton.title, /Telegram 各表情反应 count 之和 ÷ 10/);
      assert.match(actionButton.title, /customrating/);
      f.server.overrides.set('GET /archive-actions/preview', async () => response({ plugin_id: 'emby', action: 'refresh_reactions', scope: 'plugin_all', total: 37, expected_revision: 'c'.repeat(64) }));
      f.server.overrides.set('POST /plugin-packages/emby/archive-actions/refresh_reactions', async call => {
        request = call;
        task = { id: call.body.request_id, plugin_id: 'emby', action: 'refresh_reactions', scope: 'plugin_all', status: 'running', total: 37, processed: 0, succeeded: 0, failed: 0, unavailable: 0, message: '正在处理', errors: [] };
        f.server.overrides.set(`GET /archive-actions/${task.id}`, async () => response({ task }));
        return response({ task }, 202);
      });
      f.server.overrides.set('GET /archive-actions', async () => response({ tasks: task ? [task] : [] }));
      f.byId('archive-function-menu').querySelector('[data-action="emby:refresh_reactions"]').click();
      await waitFor(() => !!request && f.calls.some(call => task && call.endpoint === `/archive-actions/${task.id}`));
      await tick();
      assert.equal(f.byId('archive-action-progress'), null);
      assert.equal(notices(f).children.length, 0);
      assert.equal(f.byId('toasts').children.length, 0, 'background acceptance is silent');
      assert.equal(f.byId('archive-function-menu').querySelector('button').disabled, true);
      assert.match(f.confirmMessages.at(-1), /全部 37 件.*关联规则/); assert.match(f.confirmMessages.at(-1), /不受当前筛选或分页限制/);
      assert.match(f.confirmMessages.at(-1), /本地 NFO/);
      assert.match(f.confirmMessages.at(-1), /Telegram 各表情反应 count 之和 ÷ 10/);
      assert.match(f.confirmMessages.at(-1), /保留小数且不封顶/);
      assert.match(f.confirmMessages.at(-1), /已知空列表写 0/);
      assert.match(f.confirmMessages.at(-1), /未知或读取失败不写 0/);
      assert.match(f.confirmMessages.at(-1), /不改分类 customrating/);
      assert.match(f.confirmMessages.at(-1), /不重新下载或重新整理/);
      assert.deepEqual(Object.keys(request.body).sort(), ['confirm', 'expected_revision', 'request_id', 'scope']);
      assert.equal(request.options.headers['X-CSRF-Token'], 'fixture-csrf');
      assert.ok(f.calls.some(call => call.endpoint === `/archive-actions/${task.id}`));
      assert.doesNotMatch(f.byId('toasts').textContent, /全部.*完成/);
      const before = gets(f).length;
      task = { ...task, status: 'partial', processed: 37, succeeded: 35, unavailable: 2, message: '部分作品未更新', errors: [{ archive_id: 'synthetic-id', error: 'NotFoundError' }] };
      await f.poll();
      assert.match(notices(f).textContent, /部分完成.*成功 35.*失败 0.*不可用 2/);
      assert.equal(notices(f).querySelectorAll('[role="alert"]').length, 1);
      assert.equal(notices(f).querySelector('button'), null, 'notification does not require confirmation or dismissal');
      assert.equal(f.confirmMessages.length, 1, 'completion never opens another confirmation');
      assert.ok(gets(f).length > before); assert.equal(gets(f).at(-1).query.q, '兼容');
      await f.poll();
      assert.equal(notices(f).children.length, 1, 'the same task is announced only once');
      assert.equal(timers.length, 1); timers[0]();
      assert.equal(notices(f).children.length, 0, 'partial-result notice also expires automatically');
      assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('collection action cancellation before confirm is inert and mismatched readback never claims acceptance', async () => {
    const f = setup(); let written = false;
    try {
      await ready(f);
      const preview = { plugin_id: 'notes', action: 'mark', scope: 'plugin_all', total: 2, expected_revision: 'a'.repeat(64) };
      f.server.overrides.set('GET /archive-actions/preview', async () => response(preview));
      f.win.confirm = () => false;
      f.byId('archive-function-menu').querySelector('[data-action="notes:mark"]').click(); await tick();
      assert.equal(f.calls.filter(call => call.endpoint.includes('/archive-actions/') && call.method === 'POST').length, 0);
      f.win.confirm = () => true;
      f.server.overrides.set('POST /plugin-packages/notes/archive-actions/mark', async call => {
        written = true;
        f.server.overrides.set(`GET /archive-actions/${call.body.request_id}`, async () => response({ task: { id: 'b'.repeat(32) } }));
        return response({ task: {} }, 202);
      });
      f.byId('archive-function-menu').querySelector('[data-action="notes:mark"]').click();
      await waitFor(() => written && notices(f).textContent.includes('提交结果未确认'));
      assert.doesNotMatch(notices(f).textContent, /任务已持久接受|已完成/);
    } finally { f.dom.window.close(); }
  });

  domTest('background plugin tasks complete off the archive page and expire without a modal', async () => {
    const f = setup(); const timers = taskTimers(f);
    try {
      await ready(f); const job = backgroundTask(f); await job.start();
      await f.route('events');
      assert.equal(notices(f).children.length, 0);
      job.update({ status: 'completed', processed: 2, succeeded: 2 });
      await f.poll();
      assert.match(notices(f).textContent, /生成插件凭据.*已完成.*成功 2/);
      assert.equal(f.byId('page-events').hidden, false);
      assert.equal(f.confirmMessages.length, 1);
      assert.equal(notices(f).querySelector('button'), null);
      await f.poll(); assert.equal(notices(f).children.length, 1);
      assert.equal(timers.length, 1); timers[0](); assert.equal(notices(f).children.length, 0);
      assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('an immediately finished plugin task waits for archive readback before notifying', async () => {
    const f = setup(); let release;
    try {
      await ready(f); const job = backgroundTask(f, { status: 'completed', processed: 2, succeeded: 2 });
      f.server.overrides.set('GET /archives', async () => {
        await new Promise(resolve => { release = resolve; });
        return response({ archives: f.server.archives, total: f.server.archives.length });
      });
      await job.start(); await waitFor(() => !!release);
      assert.equal(notices(f).children.length, 0);
      release(); await waitFor(() => notices(f).textContent.includes('已完成'));
      f.server.overrides.delete('GET /archives');
      assert.equal(notices(f).children.length, 1);
      await f.poll(); assert.equal(notices(f).children.length, 1);
      assert.deepEqual(f.errors, []);
    } finally { release?.(); f.dom.window.close(); }
  });

  domTest('plugin terminal readback failure stays uncertain and retries without duplicate completion notices', async () => {
    const f = setup();
    try {
      await ready(f); const job = backgroundTask(f); await job.start();
      job.update({ status: 'completed', processed: 2, succeeded: 2 });
      f.server.overrides.set('GET /archives', async () => response({ error: 'synthetic readback unavailable' }, 503));
      await f.poll();
      assert.match(notices(f).textContent, /读回.*未确认/);
      assert.equal(notices(f).querySelector('[role="status"]'), null);
      await f.poll(); assert.equal(notices(f).children.length, 1, 'a repeated readback error is not spammed');
      f.server.overrides.delete('GET /archives');
      await f.poll();
      assert.equal(notices(f).querySelectorAll('[role="status"]').length, 1);
      assert.match(notices(f).textContent, /生成插件凭据.*已完成/);
      await f.poll(); assert.equal(notices(f).querySelectorAll('[role="status"]').length, 1);
      assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('task status polling failures do not become completion or block unrelated navigation', async () => {
    const f = setup(); const timers = taskTimers(f);
    try {
      await ready(f); const job = backgroundTask(f); await job.start();
      f.server.overrides.set('GET /archive-actions', async () => response({ error: 'synthetic task transport unavailable' }, 503));
      await f.poll(); await f.poll();
      assert.equal(notices(f).children.length, 1);
      assert.match(notices(f).textContent, /任务状态.*无法确认/);
      assert.equal(notices(f).querySelector('[role="status"]'), null);
      await f.route('events');
      job.update({ status: 'completed', processed: 2, succeeded: 2 });
      f.server.overrides.set('GET /archive-actions', async () => response({ tasks: [job.task] }));
      await f.poll(); assert.match(notices(f).textContent, /生成插件凭据.*已完成/);
      assert.equal(timers.length, 2); timers.forEach(expire => expire());
      assert.equal(notices(f).children.length, 0); assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('an accepted task recovers exact readback failure and missing recent-list entries in the background', async () => {
    const f = setup();
    try {
      await ready(f); const job = backgroundTask(f);
      const post = f.server.overrides.get('POST /plugin-packages/notes/archive-actions/mark');
      let failOnce = true;
      f.server.overrides.set('POST /plugin-packages/notes/archive-actions/mark', async call => {
        const accepted = await post(call);
        f.server.overrides.set(`GET /archive-actions/${job.task.id}`, async () => {
          if (failOnce) { failOnce = false; return response({ error: 'synthetic exact readback failure' }, 503); }
          return response({ task: job.task });
        });
        return accepted;
      });
      f.server.overrides.set('GET /archive-actions', async () => response({ tasks: [] }));
      await job.start();
      await f.route('events');
      job.update({ status: 'completed', processed: 2, succeeded: 2 });
      await f.poll();
      assert.equal(notices(f).querySelectorAll('[role="status"]').length, 1);
      assert.match(notices(f).textContent, /生成插件凭据.*已完成/);
      assert.equal(f.calls.filter(call => call.method === 'POST' && call.endpoint.includes('/archive-actions/')).length, 1, 'reconciliation never resubmits the mutation');
      assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('logout clears transient plugin results instead of leaking them into the login screen', async () => {
    const f = setup();
    try {
      await ready(f); const job = backgroundTask(f); await job.start();
      job.update({ status: 'completed', processed: 2, succeeded: 2 });
      await f.poll(); assert.equal(notices(f).children.length, 1);
      f.byId('logout').click(); await waitFor(() => !f.byId('auth').hidden);
      assert.equal(notices(f).children.length, 0); assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('task completion remains single-shot across concurrent archive refreshes', async () => {
    const f = setup(); let release;
    try {
      await ready(f); const job = backgroundTask(f); await job.start();
      await f.route('events');
      job.update({ status: 'completed', processed: 2, succeeded: 2 });
      f.server.overrides.set('GET /archives', async () => {
        await new Promise(resolve => { release = resolve; });
        return response({ archives: f.server.archives, total: f.server.archives.length });
      });
      const poll = f.poll(); await waitFor(() => !!release);
      f.win.document.dispatchEvent(new f.win.Event('visibilitychange'));
      await tick(); assert.equal(notices(f).children.length, 0);
      release(); await poll; f.server.overrides.delete('GET /archives');
      await waitFor(() => notices(f).children.length === 1);
      await f.poll(); assert.equal(notices(f).children.length, 1);
      assert.deepEqual(f.errors, []);
    } finally { release?.(); f.dom.window.close(); }
  });

  domTest('old completed tasks stay silent while an already running task is watched to completion', async () => {
    const f = setup();
    try {
      let active = { id: 'a'.repeat(32), plugin_id: 'notes', action: 'mark', scope: 'plugin_all', status: 'running', total: 2, processed: 0, succeeded: 0, failed: 0, unavailable: 0 };
      const old = { ...active, id: 'b'.repeat(32), status: 'completed', processed: 2, succeeded: 2 };
      f.server.overrides.set('GET /archive-actions', async () => response({ tasks: [active, old] }));
      await ready(f); await tick(); assert.equal(notices(f).children.length, 0);
      active = { ...active, status: 'completed', processed: 2, succeeded: 2 };
      await f.poll(); assert.equal(notices(f).children.length, 1);
      await f.poll(); assert.equal(notices(f).children.length, 1);
      assert.equal(f.confirmMessages.length, 0); assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('failed cancelled and interrupted plugin tasks give transient truthful result notices', async () => {
    for (const [status, label] of [['failed', '失败'], ['cancelled', '已取消'], ['interrupted', '已中断']]) {
      const f = setup(); const timers = taskTimers(f);
      try {
        await ready(f); const job = backgroundTask(f); await job.start();
        job.update({ status, processed: 1, succeeded: 0, failed: 1 });
        await f.poll();
        assert.match(notices(f).textContent, new RegExp(`生成插件凭据.*${label}.*成功 0.*失败 1`));
        assert.equal(notices(f).querySelectorAll('[role="alert"]').length, 1);
        assert.equal(notices(f).querySelector('[role="status"]'), null);
        assert.equal(notices(f).querySelector('button'), null);
        assert.equal(timers.length, 1); timers[0](); assert.equal(notices(f).children.length, 0);
        await f.poll(); assert.equal(notices(f).children.length, 0); assert.deepEqual(f.errors, []);
      } finally { f.dom.window.close(); }
    }
  });

  domTest('unavailable plugin options preserve core search, surface errors, and stay inside archive page', async () => {
    const f = setup();
    try {
      await ready(f);
      f.server.overrides.set('GET /archive-options', async () => response({ error: 'synthetic unavailable' }, 503));
      await f.poll();
      assert.equal(f.byId('archive-options-error').hidden, false);
      assert.match(f.byId('archive-options-error').textContent, /基础搜索与排序仍可使用/);
      f.input('archive-search', 'missing');
      await waitFor(() => f.byId('archives-list').textContent.includes('没有匹配'));
      await f.route('overview');
      assert.equal(f.byId('page-archives').hidden, true);
      assert.doesNotMatch(f.byId('page-actions').textContent, /插件功能/);
    } finally { f.dom.window.close(); }
  });
};
