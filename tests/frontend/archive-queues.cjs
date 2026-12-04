'use strict';
// Real DOM interactions share the authenticated, offline-only API fixture.
module.exports = ({ domTest, assert, fixture, tick, waitFor }) => {
  const response = body => new Response(JSON.stringify(body), { headers: { 'Content-Type': 'application/json' } });
  const archive = (index = 0, extra = {}) => {
    const title = extra.title || `作品 ${index}`;
    const author = extra.author || '作者';
    const plot = extra.plot || '';
    const archiveId = `arc_${Number(index).toString(16).padStart(64, '0')}`;
    return {
      archive_id: archiveId, plugin_id: 'emby', plugin_version: 1, plugin_data: { schema_version: 1,
        card: { kind: 'emby', title, author, plot }, compatibility: { title, author, plot } },
      job_id: 'same-message', index, title, author, directory: `/fixture/library/work-${index}`,
      deletable: true, deletion_revision: 'a'.repeat(64), ...extra,
    };
  };
  const deleteButtons = f => [...f.byId('archives-list').querySelectorAll('button')].filter(node => node.textContent.includes('删除记录及本地整理文件'));
  const deletes = f => f.calls.filter(call => call.method === 'DELETE');
  const archiveId = index => `arc_${Number(index).toString(16).padStart(64, '0')}`;
  const deleteEndpoint = index => `/archive-items/${archiveId(index)}`;
  const actionEndpoint = (index, action) => `/archive-items/${archiveId(index)}/actions/${action}`;
  const file = (id, extra = {}) => ({ id: `file-${id}`, message_id: id, filename: `${id}.mp4`, status: 'downloading', downloaded: null, total_size: null, download_progress: null, ...extra });
  const group = (id = 'album:stable', extra = {}) => ({ id, chat_id: -10077, chat_title: '测试频道', message_id: 41, message_ids: [41, 42], media_group_id: 'album-reliable', files: [file(41), file(42, { downloaded: 512, total_size: 1024, download_progress: 50 })], jobs: [], job_ids: [], file_count: 2, status: 'running', progress: 100, step: 'metadata_refresh', downloaded: null, total_size: null, download_progress: null, download_speed: null, errors: [], ...extra });
  const toggle = (f, area = 'jobs-list') => f.byId(area).querySelector('.group-toggle');
  const expand = (f, area = 'jobs-list') => { const node = toggle(f, area); node.click(); assert.equal(node.getAttribute('aria-expanded'), 'true'); };

  domTest('archive delete confirms exact title, path and scope; cancel is inert and compatibility rows stay disabled', async () => {
    const f = fixture({ hash: '#archives' });
    try {
      f.server.archives = [archive(), archive(1, { deletable: false, deletion_reason: '目录所有权无法确认' }), archive(2, { deletion_revision: null }), archive(3, { deletable: undefined, deletion_revision: undefined })];
      await waitFor(() => deleteButtons(f).length === 4);
      const buttons = deleteButtons(f);
      assert.equal(buttons[0].disabled, false);
      for (const node of buttons.slice(1)) assert.equal(node.disabled, true);
      assert.match(f.byId('archives-list').textContent, /目录所有权无法确认/);
      assert.match(f.byId('archives-list').textContent, /版本|revision|令牌/);
      let prompt;
      f.win.confirm = text => { prompt = text; return false; };
      buttons[0].click(); await tick();
      assert.match(prompt, new RegExp(archiveId(0))); assert.match(prompt, /\/fixture\/library\/work-0/);
      assert.match(prompt, /仅|只/); assert.match(prompt, /兄弟|其他作品/); assert.match(prompt, /原.*缓存/); assert.match(prompt, /Telegram/);
      assert.equal(deletes(f).length, 0);
      [...f.byId('archives-list').querySelectorAll('button')].find(node => node.textContent.includes('作品详情')).click();
      assert.ok(f.byId('detail-dialog').open);
      assert.ok([...f.byId('detail-body').querySelectorAll('button')].some(node => node.textContent.includes('删除记录及本地整理文件')));
      assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('archive card shows concrete reaction counts with a right-aligned refresh control', async () => {
    const f = fixture({ hash: '#archives' }); let release, releaseReadback, holdActionReadback = true;
    try {
      f.server.archives = [archive(0, {
        source_chat_title: '归档来源群组', source_chat_id: -10077, source_message_id: 42,
        source_message_url: 'https://t.me/source_group/42',
        reaction_counts: [{ emoji: '👍', count: 4 }],
        reaction_counts_checked_at: '2026-12-02T05:00:00+00:00',
      }), archive(1)];
      await waitFor(() => f.byId('archives-list').querySelector('.archive-reaction-row'));
      let row = f.byId('archives-list').querySelector('.archive-reaction-row');
      assert.match(row.textContent, /👍 4/);
      assert.doesNotMatch(row.textContent, /反应数量|读取于|尚未记录|暂无反应/);
      assert.equal(row.lastElementChild.getAttribute('aria-label'), '刷新反应并更新 NFO 评分');
      assert.equal(row.lastElementChild.title, '刷新反应并更新 NFO 评分');
      assert.equal(row.previousElementSibling.textContent, '作品详情 →');
      const emptyCard = [...f.byId('archives-list').querySelectorAll('.archive-card')]
        .find(card => card.querySelector('h3')?.textContent === '作品 1');
      const emptyRow = emptyCard.querySelector('.archive-reaction-row');
      assert.equal(emptyRow.querySelector('.archive-reaction-values').textContent, '反应未获取');
      assert.doesNotMatch(emptyRow.textContent, /暂无|尚未记录|反应数量/);
      assert.equal(emptyRow.lastElementChild.getAttribute('aria-label'), '刷新反应并更新 NFO 评分');
      assert.equal(emptyRow.lastElementChild.title, '刷新反应并更新 NFO 评分');
      const beforeGets = f.calls.filter(call => call.endpoint === '/archives' && call.method === 'GET').length;
      f.server.overrides.set(`POST ${actionEndpoint(0, 'refresh_reactions')}`, async () => {
        await new Promise(resolve => { release = resolve; });
        const updated = f.server.archives.find(item => item.archive_id === archiveId(0));
        Object.assign(updated, {
          source_chat_title: '归档来源群组', source_chat_id: -10077, source_message_id: 42,
          source_message_url: 'https://t.me/source_group/42',
          reaction_counts: [{ emoji: '❤️', count: 9 }], deletion_revision: 'b'.repeat(64),
          reaction_counts_checked_at: '2026-12-02T05:01:00+00:00' });
        return response({ archive: { ...updated }, archive_entry: { ...updated } });
      });
      f.server.overrides.set('GET /archives', async call => {
        if (call.query.limit === '1000' && holdActionReadback) {
          holdActionReadback = false;
          await new Promise(resolve => { releaseReadback = resolve; });
        }
        const offset = Number(call.query.offset || 0), limit = Number(call.query.limit || 24);
        return response({ archives: f.server.archives.slice(offset, offset + limit), total: f.server.archives.length });
      });
      const refresh = row.lastElementChild; refresh.click();
      await waitFor(() => !!release);
      assert.equal(refresh.disabled, true); assert.equal(refresh.getAttribute('aria-busy'), 'true');
      await f.poll();
      assert.equal(f.calls.filter(call => call.endpoint === '/archives' && call.method === 'GET').length, beforeGets);
      release(); await waitFor(() => !!releaseReadback);
      assert.equal(f.byId('toasts').querySelector('[role="status"]'), null, 'success waits for the full archive readback');
      releaseReadback();
      await waitFor(() => f.byId('archives-list').querySelector('.archive-reaction-row')?.textContent.includes('❤️ 9'));
      await waitFor(() => f.calls.some(call => call.endpoint === '/archives' && call.method === 'GET' && call.query.limit === '1000'));
      const request = f.calls.find(call => call.endpoint === actionEndpoint(0, 'refresh_reactions'));
      assert.equal(request.method, 'POST'); assert.deepEqual(request.body, {});
      assert.equal(request.options.headers['X-CSRF-Token'], 'fixture-csrf');
      assert.equal(request.options.credentials, 'same-origin');
      assert.match(f.byId('toasts').textContent, /动作结果已读回确认/);

      [...f.byId('archives-list').querySelectorAll('button')].find(node => node.textContent.includes('作品详情')).click();
      const details = f.byId('detail-body');
      const definitionRows = [...details.querySelectorAll('.definition-row')];
      const sourceRow = definitionRows.find(node => node.textContent.startsWith('来源频道/群组'));
      assert.ok(sourceRow, 'source field remains present after adding query metadata');
      assert.match(sourceRow.textContent, /来源频道\/群组.*归档来源群组/);
      const messageRow = definitionRows.find(node => node.textContent.startsWith('消息链接'));
      assert.ok(messageRow, 'original-message field remains present');
      const link = messageRow.querySelector('a');
      assert.equal(link.href, 'https://t.me/source_group/42');
      assert.equal(link.target, '_blank'); assert.match(link.rel, /noopener/); assert.match(link.rel, /noreferrer/);
      assert.equal(details.querySelector('.archive-reaction-row'), null);
      assert.deepEqual(f.errors, []);

      deleteButtons(f)[0].click();
      await waitFor(() => deletes(f).length === 1);
      assert.equal(deletes(f)[0].body.expected_revision, 'b'.repeat(64), 'the refresh readback replaces the visible archive revision');
      await waitFor(() => f.byId('toasts').textContent.includes('已删除'));
    } finally { release?.(); releaseReadback?.(); f.dom.window.close(); }
  });

  domTest('failed reaction refresh preserves the previous snapshot and never reports zero', async () => {
    const f = fixture({ hash: '#archives' });
    try {
      f.server.archives = [archive(0, { reaction_counts: [{ emoji: '👍', count: 5 }],
        source_chat_title: '来源频道', source_message_url: 'javascript:alert(1)' })];
      await waitFor(() => f.byId('archives-list').querySelector('.archive-reaction-row'));
      const beforeGets = f.calls.filter(call => call.endpoint === '/archives' && call.method === 'GET').length;
      f.server.overrides.set(`POST ${actionEndpoint(0, 'refresh_reactions')}`, async () =>
        new Response('{"error":"读取失败"}', { status: 503, headers: { 'Content-Type': 'application/json' } }));
      f.byId('archives-list').querySelector('[aria-label="刷新反应并更新 NFO 评分"]').click();
      await waitFor(() => !!f.byId('toasts').querySelector('[role="alert"]'));
      const row = f.byId('archives-list').querySelector('.archive-reaction-row');
      assert.match(row.textContent, /👍 5/);
      assert.doesNotMatch(row.textContent, /暂无反应|尚未记录|反应数量/);
      assert.match(f.byId('toasts').textContent, /读取失败/);
      assert.equal(f.byId('toasts').querySelector('[role="status"]'), null);
      assert.equal(f.calls.filter(call => call.endpoint === '/archives' && call.method === 'GET').length, beforeGets);
      [...f.byId('archives-list').querySelectorAll('button')].find(node => node.textContent.includes('作品详情')).click();
      assert.equal(f.byId('detail-body').querySelector('a'), null);
      assert.match(f.byId('detail-body').textContent, /暂无可用的消息链接/);
      assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('archive action readback mismatch never reports a confirmed result', async () => {
    const f = fixture({ hash: '#archives' });
    try {
      f.server.archives = [archive(0, { reaction_counts: [{ emoji: '👍', count: 5 }] })];
      await waitFor(() => f.byId('archives-list').querySelector('.archive-reaction-row'));
      f.server.overrides.set(`POST ${actionEndpoint(0, 'refresh_reactions')}`, async () => {
        const stale = f.server.archives[0];
        return response({ archive: { ...stale, reaction_counts: [{ emoji: '👍', count: 6 }] } });
      });
      f.byId('archives-list').querySelector('[aria-label="刷新反应并更新 NFO 评分"]').click();
      await waitFor(() => !!f.byId('toasts').querySelector('[role="alert"]'));
      assert.match(f.byId('toasts').textContent, /归档列表读回不一致.*未确认/);
      assert.equal(f.byId('toasts').querySelector('[role="status"]'), null);
      assert.match(f.byId('archives-list').textContent, /👍 5/);
      assert.ok(f.calls.some(call => call.endpoint === '/archives' && call.query.limit === '1000'));
      assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('archive delete sends one revision-guarded target, prevents duplicates/poll writes and waits for GET verification', async () => {
    const f = fixture({ hash: '#archives' });
    let releaseDelete, releaseCheck;
    try {
      f.server.archives = [archive(), archive(1)];
      await waitFor(() => deleteButtons(f).length === 2);
      f.server.overrides.set(`DELETE ${deleteEndpoint(0)}`, async () => {
        await new Promise(resolve => { releaseDelete = resolve; });
        f.server.archives = f.server.archives.filter(item => item.index !== 0);
        const checkGate = new Promise(resolve => { releaseCheck = resolve; });
        f.server.overrides.set('GET /archives', async () => { await checkGate; return response({ archives: f.server.archives, total: 1 }); });
        return response({ deleted: true });
      });
      const staleButton = deleteButtons(f)[0]; staleButton.click(); await waitFor(() => !!releaseDelete);
      staleButton.click();
      assert.ok(deleteButtons(f).every(node => node.disabled));
      const beforePoll = f.calls.filter(call => call.endpoint === '/archives' && call.method === 'GET').length;
      await f.poll();
      assert.equal(f.calls.filter(call => call.endpoint === '/archives' && call.method === 'GET').length, beforePoll);
      assert.equal(deletes(f).length, 1);
      assert.deepEqual(deletes(f)[0].body, { delete_files: true, expected_revision: 'a'.repeat(64) });
      assert.equal(deletes(f)[0].options.headers['X-CSRF-Token'], 'fixture-csrf');
      assert.equal(deletes(f)[0].options.credentials, 'same-origin');
      assert.doesNotMatch(f.byId('toasts').textContent, /已删除/);
      releaseDelete(); await waitFor(() => !!releaseCheck);
      assert.doesNotMatch(f.byId('toasts').textContent, /已删除/);
      releaseCheck(); await waitFor(() => f.byId('toasts').textContent.includes('已删除'));
      assert.match(f.byId('archives-list').textContent, /作品 1/);
      assert.doesNotMatch(f.byId('archives-list').textContent, /作品 0/);
      assert.match(f.byId('archive-summary').textContent, /共 1 部/);
      assert.equal(deletes(f).length, 1); assert.deepEqual(f.errors, []);
    } finally { releaseDelete?.(); releaseCheck?.(); f.dom.window.close(); }
  });

  domTest('archive delete repairs an empty last page without hiding siblings', async () => {
    const f = fixture({ hash: '#archives' });
    try {
      f.server.archives = Array.from({ length: 25 }, (_, index) => archive(index));
      await waitFor(() => deleteButtons(f).length === 24);
      [...f.byId('archives-pagination').querySelectorAll('button')].find(node => node.textContent === '下一页').click();
      await waitFor(() => deleteButtons(f).length === 1 && f.byId('archives-list').textContent.includes('作品 24'));
      deleteButtons(f)[0].click();
      await waitFor(() => f.byId('toasts').textContent.includes('已删除'));
      assert.equal(deleteButtons(f).length, 24);
      assert.match(f.byId('archives-pagination').textContent, /共 24 条.*当前 1–24/);
      assert.equal(f.byId('archives-pagination').querySelector('button').disabled, true);
      assert.equal(f.server.archives.length, 24);
      assert.equal(deletes(f)[0].endpoint, deleteEndpoint(24)); assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('archive timeout/failure always reconciles and never becomes a success toast', async () => {
    for (const removed of [false, true]) {
      const f = fixture({ hash: '#archives' });
      try {
        f.server.archives = [archive(), archive(1)];
        await waitFor(() => deleteButtons(f).length === 2);
        f.server.overrides.set(`DELETE ${deleteEndpoint(0)}`, async () => {
          if (removed) f.server.archives.shift();
          throw new f.win.DOMException('network timeout', 'AbortError');
        });
        deleteButtons(f)[0].click();
        await waitFor(() => !!f.byId('toasts').querySelector('[role="alert"]'));
        assert.match(f.byId('toasts').textContent, /超时/);
        assert.equal(f.byId('toasts').querySelector('[role="status"]'), null);
        assert.ok(f.calls.filter(call => call.endpoint === '/archives' && call.method === 'GET').length >= 2);
        assert.equal(deleteButtons(f).length, removed ? 1 : 2);
        assert.match(f.byId('archives-list').textContent, /作品 1/); assert.deepEqual(f.errors, []);
      } finally { f.dom.window.close(); }
    }
  });

  domTest('archive HTTP conflict, lying success and failed verification remain explicit failures', async () => {
    for (const outcome of ['conflict', 'still-present', 'get-fails']) {
      const f = fixture({ hash: '#archives' });
      try {
        f.server.archives = [archive()];
        await waitFor(() => deleteButtons(f).length === 1);
        f.server.overrides.set(`DELETE ${deleteEndpoint(0)}`, async () => {
          if (outcome === 'get-fails') f.server.overrides.set('GET /archives', async () => new Response('{"error":"readback unavailable"}', { status: 503 }));
          return outcome === 'conflict' ? new Response('{"error":"版本冲突，请刷新"}', { status: 409 }) : response({ deleted: true });
        });
        deleteButtons(f)[0].click(); await waitFor(() => !!f.byId('toasts').querySelector('[role="alert"]'));
        assert.equal(f.byId('toasts').querySelector('[role="status"]'), null);
        assert.match(f.byId('toasts').textContent, outcome === 'conflict' ? /版本冲突/ : outcome === 'get-fails' ? /readback unavailable/ : /仍|未.*消失/);
        assert.ok(f.calls.filter(call => call.endpoint === '/archives' && call.method === 'GET').length >= 2); assert.deepEqual(f.errors, []);
      } finally { f.dom.window.close(); }
    }
  });

  domTest('a stale archive GET cannot overwrite deletion verification', async () => {
    const f = fixture({ hash: '#archives' }); let releaseStale;
    try {
      f.server.archives = [archive(), archive(1)];
      await waitFor(() => deleteButtons(f).length === 2);
      const old = structuredClone(f.server.archives);
      f.server.overrides.set('GET /archives', async () => {
        await new Promise(resolve => { releaseStale = resolve; });
        return response({ archives: old, total: 2 });
      });
      f.byId('refresh').click(); await waitFor(() => !!releaseStale);
      f.server.overrides.delete('GET /archives');
      deleteButtons(f)[0].click(); await waitFor(() => f.byId('toasts').textContent.includes('已删除'));
      releaseStale(); await tick();
      assert.equal(deleteButtons(f).length, 1); assert.match(f.byId('archive-summary').textContent, /共 1 部/); assert.deepEqual(f.errors, []);
    } finally { releaseStale?.(); f.dom.window.close(); }
  });

  domTest('message queue renders source identity, real files/errors and retries only a real child ID', async () => {
    const f = fixture({ hash: '#downloads' });
    try {
      const failed = { ...f.server.jobs[0], id: 'failed-child', kind: 'telegram_message', progress: 100, step: 'metadata_refresh' };
      const running = { id: 'running-child', status: 'running', progress: null, error: null };
      f.server.jobs = [failed, running];
      f.server.jobGroups = [group('album:stable', { jobs: [failed, running], job_ids: [failed.id, running.id], status: 'failed', errors: [{ job_id: failed.id, error: failed.error }] })];
      await waitFor(() => !!toggle(f));
      assert.match(toggle(f).textContent, /测试频道.*消息 ID.*41/);
      assert.match(f.byId('jobs-list').textContent, /媒体组.*album-reliable/);
      assert.match(f.byId('jobs-list').textContent, /磁盘不可写/);
      assert.ok(f.calls.some(call => call.endpoint === '/jobs' && call.query.group_by === 'message' && call.query.limit === '20' && call.query.offset === '0'));
      expand(f);
      assert.equal(f.byId('jobs-list').querySelectorAll('.queue-file').length, 2);
      const files = [...f.byId('jobs-list').querySelectorAll('.queue-file')];
      assert.match(files[0].textContent, /未知/); assert.equal(files[0].querySelector('progress').hasAttribute('value'), false);
      assert.equal(files[1].querySelector('progress').value, 50);
      assert.match(f.byId('jobs-list').textContent, /流程|任务进度/);
      const retry = [...f.byId('jobs-list').querySelectorAll('button')].find(node => node.textContent === '重试');
      retry.click();
      await waitFor(() => f.byId('toasts').textContent.includes('已重新提交'));
      assert.equal(f.calls.filter(call => call.endpoint.endsWith('/retry')).length, 1);
      assert.equal(f.calls.find(call => call.endpoint.endsWith('/retry')).endpoint, '/jobs/failed-child/retry');
      assert.equal(toggle(f).getAttribute('aria-expanded'), 'true');
      f.byId('jobs-list').querySelector('[aria-label="查看任务详情"]').click();
      assert.equal(f.byId('detail-dialog').open, true); assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('grouped downloads keep unknown byte progress and expansion across polls; legacy flat downloads still work', async () => {
    const f = fixture({ hash: '#downloads' });
    try {
      f.server.messageGroups = [group('album:transfer', { jobs: undefined })];
      f.server.downloads = [{ id: 'legacy-hidden', filename: 'legacy-only.mp4', progress: 100 }];
      await waitFor(() => !!toggle(f, 'downloads-list'));
      assert.match(f.byId('download-count').textContent, /1 组.*2 个文件/);
      assert.doesNotMatch(f.byId('downloads-list').textContent, /legacy-only/);
      const groupProgress = f.byId('downloads-list').querySelector('.group-download-progress progress');
      assert.equal(groupProgress.hasAttribute('value'), false);
      assert.doesNotMatch(f.byId('downloads-list').textContent, /100\.0%/);
      expand(f, 'downloads-list');
      f.server.messageGroups[0].files[0] = file(41, { downloaded: 256, total_size: 1024, download_progress: 25 });
      await f.poll();
      assert.equal(toggle(f, 'downloads-list').getAttribute('aria-expanded'), 'true');
      assert.equal(f.byId('downloads-list').querySelector('.queue-file progress').value, 25);
      f.byId('downloads-list').querySelector('[aria-label="查看文件传输详情"]').click(); assert.equal(f.byId('detail-dialog').open, true);
      f.server.messageGroups = null; await f.poll();
      assert.match(f.byId('downloads-list').textContent, /legacy-only.mp4/); assert.equal(toggle(f, 'downloads-list'), null); assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('message group pagination/filtering preserve whole children; backfills have independent identity and overview keeps flat totals', async () => {
    const f = fixture({ hash: '#downloads' });
    try {
      f.server.jobs = Array.from({ length: 45 }, (_, index) => ({ id: `job-${index}`, status: index === 0 ? 'failed' : 'running', kind: 'backfill' }));
      f.server.jobGroups = Array.from({ length: 21 }, (_, index) => group(`batch:${index}`, { chat_id: null, chat_title: '', message_id: null, message_ids: [], media_group_id: null, files: [], file_count: 0, jobs: index === 0 ? f.server.jobs.slice(0, 2) : [f.server.jobs[index + 1]] }));
      await waitFor(() => f.byId('jobs-list').querySelectorAll('.message-group').length === 20);
      assert.match(toggle(f).textContent, /独立批次/); assert.doesNotMatch(toggle(f).textContent, /消息 ID.*0/);
      assert.match(f.byId('jobs-pagination').textContent, /21/);
      [...f.byId('jobs-pagination').querySelectorAll('button')].find(node => node.textContent === '下一页').click();
      await waitFor(() => f.byId('jobs-list').querySelectorAll('.message-group').length === 1);
      assert.ok(f.calls.some(call => call.endpoint === '/jobs' && call.query.group_by === 'message' && call.query.offset === '20'));
      f.byId('job-status').value = 'failed'; f.byId('job-status').dispatchEvent(new f.win.Event('change', { bubbles: true }));
      await waitFor(() => f.calls.some(call => call.endpoint === '/jobs' && call.query.status === 'failed' && call.query.offset === '0'));
      await tick(); expand(f);
      assert.match(f.byId('jobs-list').textContent, /job-0/); assert.match(f.byId('jobs-list').textContent, /job-1/);
      await f.route('overview'); await waitFor(() => f.byId('overview-stats').textContent.includes('45'));
      const stats = [...f.byId('overview-stats').querySelectorAll('.stat-card')];
      assert.equal(stats.find(node => node.textContent.includes('处理任务')).querySelector('.stat-value').textContent, '45');
      assert.ok(f.calls.some(call => call.endpoint === '/jobs' && !call.query.group_by && call.query.limit === '5'));
      assert.equal(f.byId('overview-jobs').querySelectorAll('.message-group').length, 0); assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('archive detail deletes its exact index, closes after verification and correctly renders an empty library', async () => {
    const f = fixture({ hash: '#archives' });
    try {
      f.server.archives = [archive(7, { title: '<img src=x onerror=1>标题' })];
      await waitFor(() => deleteButtons(f).length === 1);
      f.byId('archives-list').querySelector('.text-link').click();
      assert.equal(f.byId('detail-body').querySelector('img'), null);
      f.byId('detail-body').querySelector('.archive-delete').click();
      await waitFor(() => f.byId('toasts').textContent.includes('已删除'));
      assert.equal(f.byId('detail-dialog').open, false);
      assert.equal(deletes(f)[0].endpoint, deleteEndpoint(7));
      assert.match(f.byId('archive-summary').textContent, /共 0 部/);
      assert.match(f.byId('archives-list').textContent, /作品库还是空的/);
      assert.ok([...f.byId('archives-pagination').querySelectorAll('button')].every(node => node.disabled));
      assert.equal(f.byId('toasts').querySelector('img'), null); assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('archive verification scans every page and rejects shifting or duplicate pagination', async () => {
    for (const outcome of ['moved', 'total-changed', 'duplicate']) {
      const f = fixture({ hash: '#archives' });
      try {
        f.server.archives = Array.from({ length: 1001 }, (_, index) => archive(index));
        await waitFor(() => deleteButtons(f).length === 24);
        f.server.overrides.set(`DELETE ${deleteEndpoint(0)}`, async () => {
          if (outcome === 'moved') f.server.archives.push(f.server.archives.shift());
          else f.server.overrides.set('GET /archives', async call => response(Number(call.query.offset) === 0 ? { archives: f.server.archives.slice(1, 1001), total: 1001 } : { archives: [f.server.archives[1]], total: outcome === 'total-changed' ? 1002 : 1001 }));
          return response({ deleted: true });
        });
        deleteButtons(f)[0].click(); await waitFor(() => !!f.byId('toasts').querySelector('[role="alert"]'));
        assert.equal(f.byId('toasts').querySelector('[role="status"]'), null);
        assert.ok(f.calls.some(call => call.endpoint === '/archives' && call.query.offset === '1000' && call.query.limit === '1000'));
        assert.match(f.byId('toasts').textContent, outcome === 'moved' ? /仍/ : /分页|重复|核对/); assert.deepEqual(f.errors, []);
      } finally { f.dom.window.close(); }
    }
  });

  domTest('archive sibling details opened during deletion are unlocked with fresh data afterwards', async () => {
    const f = fixture({ hash: '#archives' }); let release;
    try {
      f.server.archives = [archive(), archive(1)];
      await waitFor(() => deleteButtons(f).length === 2);
      f.server.overrides.set(`DELETE ${deleteEndpoint(0)}`, async () => {
        await new Promise(resolve => { release = resolve; });
        f.server.archives.shift(); return response({ deleted: true });
      });
      deleteButtons(f)[0].click(); await waitFor(() => !!release);
      f.byId('archives-list').querySelectorAll('.text-link')[1].click();
      assert.equal(f.byId('detail-body').querySelector('.archive-delete').disabled, true);
      release(); await waitFor(() => f.byId('toasts').textContent.includes('已删除'));
      assert.equal(f.byId('detail-dialog').open, true);
      assert.equal(f.byId('detail-body').querySelector('.archive-delete').disabled, false); assert.deepEqual(f.errors, []);
    } finally { release?.(); f.dom.window.close(); }
  });

  domTest('group retry remains locked across polls and unknown values stay distinct from real zero', async () => {
    const f = fixture({ hash: '#downloads' }); let release;
    try {
      f.server.jobGroups = [group('message:retry', { jobs: f.server.jobs, files: [file(41, { status: 'queued', downloaded: 0, total_size: 1024, download_progress: 0 }), file(42)], download_progress: null })];
      await waitFor(() => !!toggle(f)); expand(f);
      f.server.overrides.set('POST /jobs/job-stable/retry', async () => {
        await new Promise(resolve => { release = resolve; });
        f.server.jobs[0].status = 'queued'; return response({ retried: true });
      });
      const retry = () => [...f.byId('jobs-list').querySelectorAll('button')].find(node => node.textContent === '重试');
      retry().click(); await waitFor(() => !!release); await f.poll();
      assert.equal(retry().disabled, true); retry().click();
      assert.equal(f.calls.filter(call => call.endpoint.endsWith('/retry')).length, 1);
      const files = f.byId('jobs-list').querySelectorAll('.queue-file');
      assert.equal(files[0].querySelector('progress').getAttribute('value'), '0');
      assert.match(files[0].textContent, /0 B \/ 1.0 KiB/);
      assert.equal(files[1].querySelector('progress').hasAttribute('value'), false);
      assert.match(files[1].textContent, /未知 \/ 未知/);
      release(); await waitFor(() => f.byId('toasts').textContent.includes('已重新提交'));
      assert.equal(toggle(f).getAttribute('aria-expanded'), 'true'); assert.deepEqual(f.errors, []);
    } finally { release?.(); f.dom.window.close(); }
  });

  domTest('new backfills verify the real child ID inside a message-group envelope', async () => {
    const f = fixture({ hash: '#channels' });
    try {
      f.server.jobGroups = [];
      f.server.overrides.set('POST /channels/channel-stable/backfill', async () => {
        const job = { id: 'real-backfill-child', status: 'queued', kind: 'backfill', progress: null };
        f.server.jobs.unshift(job);
        f.server.jobGroups.unshift(group('batch:not-a-job-id', { message_id: null, message_ids: [], media_group_id: null, files: [], jobs: [job], job_ids: [job.id] }));
        return response({ job });
      });
      await waitFor(() => f.byId('channels-list').querySelector('.task-card'));
      [...f.byId('channels-list').querySelectorAll('button')].find(node => node.textContent.includes('历史补采')).click();
      f.input('backfill-start', '100'); f.input('backfill-end', '120'); f.submit('backfill-form');
      await waitFor(() => !f.byId('backfill-dialog').open);
      assert.match(f.byId('toasts').textContent, /补采任务已入队.*real-backfill-child/);
      assert.ok(f.calls.some(call => call.endpoint === '/jobs' && call.query.group_by === 'message'));
      assert.equal(f.byId('backfill-error').hidden, true); assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('late grouped jobs cannot overwrite overview flat task counts or flat rows', async () => {
    const f = fixture({ hash: '#downloads' }); let release;
    try {
      f.server.jobs = Array.from({ length: 9 }, (_, index) => ({ id: `job-${index}`, status: 'queued' }));
      f.server.overrides.set('GET /jobs', async call => {
        if (call.query.group_by === 'message') { await new Promise(resolve => { release = resolve; }); return response({ jobs: [group('album:late')], total: 1, group_by: 'message' }); }
        return response({ jobs: f.server.jobs.slice(0, 5), total: 9 });
      });
      await waitFor(() => !!release); await f.route('overview');
      await waitFor(() => f.byId('overview-stats').querySelectorAll('.stat-value')[1]?.textContent === '9');
      release(); await tick();
      assert.equal(f.byId('overview-stats').querySelectorAll('.stat-value')[1].textContent, '9');
      assert.equal(f.byId('overview-jobs').querySelectorAll('.data-row').length, 5);
      assert.equal(f.byId('overview-jobs').querySelectorAll('.message-group').length, 0); assert.deepEqual(f.errors, []);
    } finally { release?.(); f.dom.window.close(); }
  });
};
