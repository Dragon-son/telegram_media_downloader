'use strict';

module.exports = ({ domTest, assert, fixture, tick, waitFor }) => {
  function realJobs() {
    return [
      { id: 'job-queued', title: '排队源', status: 'queued', kind: 'message', chat_id: -1001, chat_title: '排队频道', message_id: 11 },
      { id: 'job-running', title: '运行源', status: 'running', kind: 'message', chat_id: -1002, chat_title: '运行频道', message_id: 12 },
      { id: 'job-downloading', title: '下载源', status: 'downloading', kind: 'message', chat_id: -1003, chat_title: '下载频道', message_id: 13 },
      { id: 'job-organizing', title: '整理源', status: 'organizing', kind: 'message', chat_id: -1004, chat_title: '整理频道', message_id: 14 },
      { id: 'job-completed', title: '完成源', status: 'completed', kind: 'message' },
      { id: 'job-cancelled', title: '已取消源', status: 'cancelled', kind: 'message' },
      { id: 'job-unrelated', title: '其他失败任务', status: 'failed', kind: 'message' },
    ];
  }
  async function downloadsWith(f, jobs) {
    await f.route('overview');
    f.server.jobs = jobs;
    await f.route('downloads');
    await waitFor(() => f.byId('jobs-list').textContent.includes('排队源'));
  }
  function cancelButton(f, id) {
    return f.byId('jobs-list').querySelector(`[data-job-id="${id}"]`);
  }

  domTest('individual cancellation uses exact real ID, honest confirmation scope and readback', async () => {
    const f = fixture({ hash: '#downloads' });
    const confirmations = [];
    f.win.confirm = message => { confirmations.push(message); return true; };
    try {
      await waitFor(() => !f.byId('app').hidden);
      f.server.cancelResponses.set('job-queued', { status: 'cancelled' });
      await downloadsWith(f, realJobs());
      assert.ok(cancelButton(f, 'job-queued'));
      assert.ok(cancelButton(f, 'job-running'));
      assert.ok(cancelButton(f, 'job-downloading'));
      assert.equal(cancelButton(f, 'job-organizing').disabled, true);
      assert.match(cancelButton(f, 'job-organizing').title, /原子发布/);
      assert.equal(cancelButton(f, 'job-completed'), null);
      assert.equal(cancelButton(f, 'job-cancelled'), null);
      cancelButton(f, 'job-queued').click();
      await waitFor(() => f.server.jobs.find(job => job.id === 'job-queued').status === 'cancelled');
      assert.match(confirmations[0], /job-queued/);
      assert.match(confirmations[0], /排队频道/);
      assert.match(confirmations[0], /不会删除文件、缓存或 Telegram 消息/);
      assert.deepEqual(f.calls.filter(call => call.endpoint.endsWith('/cancel')).map(call => call.endpoint), ['/jobs/job-queued/cancel']);
      const reads = f.calls.filter(call => call.endpoint === '/jobs/job-queued' && call.method === 'GET');
      assert.ok(reads.length >= 2, 'exact target is read before and after cancellation');
      assert.equal(f.byId('jobs-list').textContent.includes('已取消'), true);
      f.byId('job-status').value = 'cancelled'; f.byId('job-status').dispatchEvent(new f.win.Event('change', { bubbles: true }));
      await waitFor(() => f.byId('jobs-list').textContent.includes('排队源') && !f.byId('jobs-list').textContent.includes('运行源'));
      assert.equal(f.byId('jobs-list').textContent.includes('运行源'), false);
      assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('grouped job children and compact download groups expose only backend-listed real IDs', async () => {
    const f = fixture({ hash: '#downloads' });
    f.win.confirm = () => true;
    try {
      await waitFor(() => !f.byId('app').hidden);
      f.server.jobs = [{ id: 'child-a', status: 'running', title: '子任务 A', chat_id: -2001, message_id: 21 }, { id: 'child-b', status: 'downloading', title: '子任务 B', chat_id: -2001, message_id: 21 }, { id: 'legacy-only', status: 'running', title: '旧字段任务' }];
      f.server.jobGroups = [{ id: 'group-1', chat_id: -2001, chat_title: '紧凑来源', message_id: 21, status: 'running', files: [], jobs: [{ ...f.server.jobs[0] }, { ...f.server.jobs[1] }], cancellable_job_ids: ['child-a'], cancelling_job_ids: ['child-b'] }];
      f.server.messageGroups = [{ id: 'download-group-1', chat_id: -2001, chat_title: '下载来源', message_id: 21, status: 'downloading', files: [], job_ids: ['legacy-only', 'child-a'], cancellable_job_ids: ['child-a'], cancelling_job_ids: ['child-b'] }];
      await f.route('overview'); await f.route('downloads');
      await waitFor(() => f.byId('jobs-list').querySelector('.message-group'));
      const toggle = f.byId('jobs-list').querySelector('.group-toggle'); toggle.click();
      assert.equal(cancelButton(f, 'child-a').disabled, false);
      assert.equal(cancelButton(f, 'child-b').disabled, true);
      assert.ok(cancelButton(f, 'child-b').querySelector('.button-spinner'));
      assert.equal(cancelButton(f, 'legacy-only'), null);
      const downloadCancel = f.byId('downloads-list').querySelector('[data-job-id="child-a"]');
      assert.ok(downloadCancel, 'compact download group has a per-real-ID control');
      assert.equal(f.byId('downloads-list').querySelector('[data-job-id="legacy-only"]'), null);
      assert.equal(f.byId('downloads-list').textContent.includes('旧字段任务'), false);
      assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('cancellation lock survives DOM replacement and unrelated jobs stay actionable', async () => {
    const f = fixture({ hash: '#downloads' });
    f.win.confirm = () => true;
    let release;
    let blockExactRead = true;
    try {
      await waitFor(() => !f.byId('app').hidden);
      const jobs = realJobs();
      f.server.jobs = jobs;
      f.server.overrides.set('GET /jobs/job-queued', async () => {
        if (blockExactRead) {
          blockExactRead = false;
          await new Promise(resolve => { release = resolve; });
        }
        return new Response(JSON.stringify({ job: jobs[0] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      });
      await f.route('overview'); await f.route('downloads');
      const first = cancelButton(f, 'job-queued'); first.click();
      await waitFor(() => !!release);
      assert.equal(cancelButton(f, 'job-queued').disabled, true);
      assert.ok(cancelButton(f, 'job-queued').querySelector('.button-spinner'));
      await f.poll();
      assert.equal(cancelButton(f, 'job-queued').disabled, true);
      assert.equal(cancelButton(f, 'job-running').disabled, false);
      release();
      await waitFor(() => f.byId('toasts').textContent.includes('取消') || f.byId('global-error').textContent.includes('取消'));
      assert.equal(f.calls.filter(call => call.endpoint.endsWith('/cancel')).length, 1);
      assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });

  domTest('cancel timeout and lying success reconcile without claiming cancellation', async () => {
    const timeoutFixture = fixture({ hash: '#downloads' });
    timeoutFixture.win.confirm = () => true;
    try {
      await waitFor(() => !timeoutFixture.byId('app').hidden);
      timeoutFixture.server.jobs = [{ id: 'job-timeout', title: '超时任务', status: 'queued', chat_id: -4001, message_id: 41 }];
      await timeoutFixture.route('overview'); await timeoutFixture.route('downloads');
      timeoutFixture.server.overrides.set('POST /jobs/job-timeout/cancel', async () => { const error = new Error('aborted'); error.name = 'AbortError'; throw error; });
      cancelButton(timeoutFixture, 'job-timeout').click();
      await waitFor(() => timeoutFixture.byId('toasts').textContent.includes('请求超时'));
      assert.equal(timeoutFixture.server.jobs[0].status, 'queued');
      assert.ok(timeoutFixture.calls.filter(call => call.endpoint === '/jobs/job-timeout' && call.method === 'GET').length >= 2);
      assert.equal(timeoutFixture.byId('jobs-list').textContent.includes('已取消'), false);
    } finally { timeoutFixture.dom.window.close(); }

    const lyingFixture = fixture({ hash: '#downloads' });
    lyingFixture.win.confirm = () => true;
    try {
      await waitFor(() => !lyingFixture.byId('app').hidden);
      lyingFixture.server.jobs = [{ id: 'job-lying', title: '虚假成功任务', status: 'queued', chat_id: -4002, message_id: 42 }];
      await lyingFixture.route('overview'); await lyingFixture.route('downloads');
      lyingFixture.server.overrides.set('POST /jobs/job-lying/cancel', () => new Response(JSON.stringify({ job: { id: 'job-lying', status: 'cancelled' } }), { status: 202, headers: { 'Content-Type': 'application/json' } }));
      cancelButton(lyingFixture, 'job-lying').click();
      await waitFor(() => lyingFixture.byId('toasts').textContent.includes('精确读回状态'));
      assert.equal(lyingFixture.server.jobs[0].status, 'queued');
      assert.equal(lyingFixture.byId('jobs-list').textContent.includes('已取消'), false);
    } finally { lyingFixture.dom.window.close(); }
  });

  domTest('cancel conflict, timeout/readback mismatch and cancelled filtering stay explicit failures', async () => {
    const f = fixture({ hash: '#downloads' });
    f.win.confirm = () => true;
    try {
      await waitFor(() => !f.byId('app').hidden);
      f.server.jobs = [{ id: 'job-conflict', status: 'queued', title: '冲突任务', chat_id: -3001, message_id: 31 }];
      await f.route('overview'); await f.route('downloads');
      f.server.overrides.set('POST /jobs/job-conflict/cancel', () => new Response(JSON.stringify({ error: 'version conflict' }), { status: 409, headers: { 'Content-Type': 'application/json' } }));
      cancelButton(f, 'job-conflict').click();
      await waitFor(() => f.byId('toasts').textContent.includes('version conflict') || f.byId('global-error').textContent.includes('version conflict'));
      assert.equal(f.byId('jobs-list').textContent.includes('已取消'), false);
      assert.equal(f.server.jobs[0].status, 'queued');
      f.server.overrides.delete('POST /jobs/job-conflict/cancel');
      f.server.cancelResponses.set('job-conflict', { status: 'cancelling' });
      f.server.overrides.set('GET /jobs/job-conflict', () => new Response(JSON.stringify({ job: { id: 'wrong-id', status: 'cancelled' } }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      cancelButton(f, 'job-conflict').click();
      await waitFor(() => f.byId('toasts').textContent.includes('错误的任务 ID') || f.byId('global-error').textContent.includes('错误的任务 ID'));
      assert.equal(f.byId('jobs-list').textContent.includes('已取消'), false);
      f.byId('job-status').value = 'cancelled'; f.byId('job-status').dispatchEvent(new f.win.Event('change', { bubbles: true }));
      await waitFor(() => f.byId('jobs-list').textContent.includes('没有任务'));
      assert.deepEqual(f.errors, []);
    } finally { f.dom.window.close(); }
  });
};
