// 使用真实前端分片，替换 DOM 和 HTTP，核对文件管理器打开后的任务提交次数。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

function setup() {
  const elements = {};
  const ctx = vm.createContext({
    URLSearchParams, location: { search: '' },
    $: id => elements[id] ||= { value: '', dataset: {}, classList: { toggle() {} },
      querySelectorAll: () => [], addEventListener() {}, setAttribute() {} },
    document: { querySelectorAll: () => [], addEventListener() {}, hidden: false },
    cfg: { settings: { autoStartFromOpen: true } },
    listing: null, sessionPassword: '', sessionPasswordPath: '',
    treeRoot: null, treeNodes: new Map(), totalExtractSize: () => 0,
    sourceStats: {}, extractStatKey: '',
    listGuard: (() => { let s = 0; return { next: () => ++s, isCurrent: x => x === s, invalidate: () => { s++; } }; })(),
    normalizePathList: v => String(v || '').split(',').map(s => s.trim()).filter(Boolean),
    mergePaths: (a, b) => [...new Set([...a, ...b])],
    cachedPasswordFor: () => ({ password: '', passwordEncoding: '' }),
    syncArchiveButton() {}, renderListing() {}, toast() {},
    showAlert: assert.fail, asks: [], jobs: [], probe: {}, result: {},
    activeTab: 'extract', tab: null, jobParams: new Map(),
    showTab(name) { ctx.tab = name; ctx.activeTab = name; },
  });
  ctx.askPassword = (message, ok, mode, cancel) => ctx.asks.push({ ok, cancel });
  ctx.setSessionPassword = pwd => { ctx.sessionPassword = pwd; };
  ctx.clearSessionPassword = () => { ctx.sessionPassword = ''; };
  ctx.startJob = async (url, payload, title, onSubmitted) => {
    ctx.jobs.push(payload);
    if (onSubmitted) onSubmitted();
    return 'job-' + ctx.jobs.length;
  };
  ctx.api = async url => {
    if (url === '/api/probe') return ctx.probe;
    assert.equal(url, '/api/list');
    if (ctx.result.needPassword) throw ctx.result;
    return { entries: [{ Path: 'hello' }], ...ctx.result };
  };
  for (const mod of ['06b-features', '07-listing', '11-archive']) {
    const file = path.join(__dirname, '../src/app_modules', mod + '.js');
    vm.runInContext(fs.readFileSync(file, 'utf8'), ctx, { filename: file });
  }
  ctx.$('open-path').value = '/vol1/test.7z';
  ctx.setAutoStartPending(ctx.$('open-path').value);
  return ctx;
}

test('后缀兜底只预览，重新列出仍不自动启动，手动解压可用', async () => {
  const app = setup();
  app.result = app.probe = { fromSuffix: true };
  await app.doList();
  app.result = {};
  await app.doList();
  assert.equal(app.jobs.length, 0);
  await app.$('btn-extract').onclick();
  assert.equal(app.jobs.length, 1);
});

test('确认格式时只自动启动一次，提交前再次探测到兜底则停止', async () => {
  const app = setup();
  await app.doList();
  await app.doList();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(app.jobs.length, 1);
  assert.equal(app.tab, 'tasks');
  const changed = setup();
  changed.probe.fromSuffix = true;
  await changed.doList();
  assert.equal(changed.jobs.length, 0);
  assert.equal(changed.tab, null);
});

test('密码弹窗后仍遵守兜底规则，自动命中时清除先前的错误输入', async () => {
  const app = setup();
  app.result = { needPassword: true };
  await app.doList();
  assert.equal(app.asks.length, 1);
  app.result = { fromSuffix: true, autoPassword: { used: true, source: '密码库' } };
  app.asks[0].ok('bad');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(app.sessionPassword, '');
  assert.equal(app.jobs.length, 0);
});

function setupTasks() {
  const app = setup();
  app.activeTab = 'tasks';
  for (const mod of ['10-downloads', '10-tasks']) {
    const file = path.join(__dirname, '../src/app_modules', mod + '.js');
    vm.runInContext(fs.readFileSync(file, 'utf8'), app, { filename: file });
  }
  return app;
}

test('旧轮询响应不会移除刚提交任务的密码重试参数', async () => {
  const app = setupTasks();
  app.jobParams = new Map([['old', {}]]);
  app.$('task-list').children = [];
  app.setStatus = () => {};
  let finish;
  app.api = () => new Promise(resolve => { finish = resolve; });
  const refresh = app.refreshTasks();
  app.jobParams.set('new', { payload: { path: '/vol1/test.exe' } });
  finish({ jobs: [] });
  await refresh;
  assert.deepEqual([...app.jobParams.keys()], ['new']);
});

test('首刷的待密码任务也弹框，不按历史任务跳过', async () => {
  const app = setupTasks();
  vm.runInContext('var SEEN_JOBS_MAX = 500;', app);   // 09-sources.js 中定义，这里只需常量值
  app.setStatus = () => {};
  app.drawTaskList = () => {};
  app.passwordModeForEndpoint = () => 'extract';   // 04-password.js 中定义，此处只需返回 extract 模式
  app.jobParams = new Map();   // 首刷没有本会话的 jobParams
  const prompts = [];
  app.askPassword = (message, ok, mode, cancel) => prompts.push({ message, ok, mode, cancel });
  app.api = async () => ({ jobs: [
    { id: 'pw-first', done: true, needPassword: true, ok: false, kind: 'extract' }
  ] });
  const jobs = await app.refreshTasks();
  assert.equal(jobs.length, 1);
  assert.equal(prompts.length, 1);
  assert.match(prompts[0].message, /重新输入该任务的密码/);
  assert.equal(prompts[0].mode, 'extract');
  assert.equal(vm.runInContext('seenJobs.has("pw-first")', app), true);
  assert.equal(vm.runInContext('firstTaskSync', app), false);
});

test('待确认任务继续后生成的新任务仍会在首刷弹密码框', async () => {
  const app = setupTasks();
  vm.runInContext('var SEEN_JOBS_MAX = 500;', app);
  app.setStatus = () => {};
  app.drawTaskList = () => {};
  app.passwordModeForEndpoint = () => 'extract';
  app.startMonitor = () => {};
  app.jobParams = new Map();
  const prompts = [];
  app.askPassword = (message, ok, mode, cancel) => prompts.push({ message, ok, mode, cancel });
  app.api = async url => {
    if (url === '/api/resolve-confirm') return { id: 'continued-1' };
    return { jobs: [{ id: 'continued-1', done: true, needPassword: true, ok: false, kind: 'extract' }] };
  };
  await app.resolveSizeConfirm('confirm-1', 'continued');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(prompts.length, 1);
  assert.match(prompts[0].message, /重新输入该任务的密码/);
});

test('勾选目录后取消内层包，只提交剩余文件，重新勾选后恢复目录状态', async () => {
  const app = setup();
  const file = path.join(__dirname, '../src/app_modules/08-tree.js');
  vm.runInContext(fs.readFileSync(file, 'utf8'), app, { filename: file });
  app.$('filelist').querySelectorAll = () => [];
  app.listing = { path: app.$('open-path').value, selected: [],
    entries: [{ Path: 'dir/sub/a.zip' }, { Path: 'dir/sub/b.7z' }, { Path: 'other.txt' },
      { Path: 'empty', Folder: true }] };
  app.document.createElement = () => ({ dataset: {}, style: {}, appendChild() {}, setAttribute() {} });
  vm.runInContext(`
    treeRoot = buildEntryTree(listing.entries);
    const dir = treeRoot.children.get('dir');
    const child = dir.children.get('sub').children.get('b.7z');
  `, app);
  assert.equal(vm.runInContext("makeTreeRow(dir, 0)._sel.disabled", app), false);
  assert.equal(vm.runInContext("makeTreeRow(treeRoot.children.get('empty'), 0)._sel.disabled", app), true);
  vm.runInContext(`
    setNodeChecked(dir, true);
    setNodeChecked(child, false);
  `, app);
  await app.$('btn-extract').onclick();
  assert.deepEqual([...app.jobs[0].members], ['dir/sub/a.zip']);
  assert.equal(vm.runInContext("nodeState(treeRoot.children.get('dir'))", app), 'partial');
  vm.runInContext('setNodeChecked(child, true)', app);
  assert.equal(vm.runInContext("nodeState(treeRoot.children.get('dir'))", app), 'checked');
  app.$('sel-all').checked = true;
  app.$('sel-all').onchange();
  vm.runInContext('setNodeChecked(child, false)', app);
  assert.deepEqual([...app.listing.selected].sort(), ['dir/sub/a.zip', 'other.txt']);
});

test('全选使用标志位提交全部内容，首次取消时才展开成员集合', async () => {
  const app = setup();
  const file = path.join(__dirname, '../src/app_modules/08-tree.js');
  vm.runInContext(fs.readFileSync(file, 'utf8'), app, { filename: file });
  app.$('filelist').querySelectorAll = () => [];
  app.listing = { path: app.$('open-path').value, selected: [],
    entries: [{ Path: 'a/one.txt' }, { Path: 'a/two.txt' }, { Path: 'b.txt' }] };
  vm.runInContext(`
    treeRoot = buildEntryTree(listing.entries);
    $('sel-all').checked = true;
    $('sel-all').onchange();
  `, app);
  assert.equal(app.listing.selectAll, true);
  assert.equal(app.listing.selected.size, 0);
  assert.equal(vm.runInContext("nodeState(treeRoot.children.get('a'))", app), 'checked');
  await app.$('btn-extract').onclick();
  assert.equal(app.jobs[0].members, null);
  vm.runInContext(`
    const a = treeRoot.children.get('a');
    setNodeChecked(a.children.get('one.txt'), false);
  `, app);
  assert.equal(app.listing.selectAll, false);
  assert.deepEqual([...app.listing.selected].sort(), ['a/two.txt', 'b.txt']);
  assert.equal(vm.runInContext("nodeState(treeRoot.children.get('a'))", app), 'partial');
});

test('文件管理器选入的单包在输入框留空时仍可验密、自动解压或手动解压', async () => {
  const app = setup();
  const path = '/vol1/旅行,资料.exe';
  app.$('open-path').value = '';
  app.addExtractPicked([path]);
  app.setAutoStartPending(path);
  app.syncExtractMode();
  assert.equal(app.$('btn-extract').disabled, true);
  app.result = { needPassword: true };
  await app.doList();
  app.result = {};
  app.asks[0].ok('correct');
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(app.jobs.map(job => job.path), [path]);
  assert.equal(app.$('btn-extract').disabled, false);
  await app.$('btn-extract').onclick();
  assert.equal(app.jobs.length, 2);
});

test('单包预览后可手动解压，探测期间增加第二个包不自动提交任何任务', async () => {
  const app = setup();
  app.result = { fromSuffix: true };
  app.renderListing = () => app.syncExtractMode();
  app.syncExtractMode();
  await app.doList();
  assert.equal(app.$('btn-extract').disabled, false);
  assert.equal(app.jobs.length, 0);
  app.listing.fromSuffix = false;
  const pending = app.startExtractNow(true);
  app.addExtractPicked(['/vol1/another.zip']);
  await pending;
  assert.equal(app.jobs.length, 0);
  assert.equal(app.$('btn-extract').textContent, '批量解压(2 个包)');
  assert.equal(app.$('btn-extract').disabled, false);

  // 用户主动点击才进入上游的批量预检和提交逻辑。
  const calls = [];
  app.api = async (url, method, data) => {
    calls.push({ url, data });
    return url === '/api/batch-extract' ? { ids: ['batch-1', 'batch-2'], count: 2 } : {};
  };
  app.startMonitor = () => {};
  app.$('policy').value = 'overwrite';
  await app.$('btn-extract').onclick();
  assert.deepEqual(calls.map(c => c.url), ['/api/batch-precheck', '/api/batch-extract']);
  assert.deepEqual([...calls[1].data.paths], ['/vol1/test.7z', '/vol1/another.zip']);
  assert.equal(calls[1].data.overwrite, true);
  assert.equal(calls[1].data.autoRename, false);
  assert.equal(app.tab, 'tasks');
});

test('批次复用启用后由后台逐包验密，默认仍在预检时询问', async () => {
  for (const share of [false, true]) {
    const ctx = setup();
    ctx.cfg.settings = { autoPassword: true, batchPassword: share };
    ctx.extractSelection = () => ['/one.zip', '/two.zip'];
    ctx.syncExtractMode = ctx.startMonitor = () => {};
    const sent = [];
    ctx.api = async (url, data, payload) => {
      if (url === '/api/batch-precheck') return { needPassword: true };
      assert.equal(url, '/api/batch-extract');
      sent.push(payload);
      return { ids: [] };
    };
    const pending = ctx.onBatchExtract();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(ctx.asks.length, share ? 0 : 1);
    if (!share) ctx.asks[0].ok('legacy', '');
    await pending;
    assert.equal(sent.length, 1);
    assert.equal(sent[0].password, share ? '' : 'legacy');
  }
});

test('任务列表区分等待密码、部分完成和完成', () => {
  const ctx = setupTasks();
  assert.equal(ctx.jobStatus({ passwordPrompt: {} }).text, '等待密码');
  assert.equal(ctx.jobStatus({ done: true, ok: true, result: { nestedPartial: true } }).text, '部分完成');
  assert.equal(ctx.jobStatus({ done: true, ok: true }).text, '完成');
});

test('主题跟随飞牛，手动固定时忽略宿主变化', async () => {
  const ctx = setup();
  let change;
  ctx.app = {
    isWeb: true, isStandaloneWeb: false, ready: async () => {},
    getPlatformConfig: async () => ({ theme: 'dark' }),
    $on: (event, fn) => { assert.equal(event, 'os/theme'); change = fn; }
  };
  Object.assign(ctx, {setTimeout, clearTimeout});
  ctx.window = ctx.document;
  ctx.document.addEventListener = () => {};
  ctx.document.documentElement = { dataset: {} };
  ctx.$('theme-toggle').setAttribute = () => {};
  const file = path.join(__dirname, '../src/app_modules/02-theme.js');
  vm.runInContext(fs.readFileSync(file, 'utf8'), ctx);
  await new Promise(resolve => setImmediate(resolve));
  const state = ctx.document.documentElement.dataset;
  assert.equal(state.theme, 'dark');
  change('light'); assert.equal(state.theme, 'light');
  ctx.$('theme-toggle').onclick(); change('light'); assert.equal(state.theme, 'dark');
  ctx.$('theme-toggle').onclick(); change('dark'); assert.equal(state.theme, 'light');
  ctx.$('theme-toggle').onclick(); assert.equal(state.theme, 'dark');
});

test('飞牛取消选择不补弹，接口失败仍可使用内置浏览器', async () => {
  const ctx = setup();
  ctx.grantBusy = false;
  ctx.app = { pickFile: async () => [] };
  const file = path.join(__dirname, '../src/app_modules/12-browser.js');
  vm.runInContext(fs.readFileSync(file, 'utf8'), ctx);
  let fallback = 0;
  ctx.openBrowser = () => { fallback++; };
  for (const cancel of [undefined, [], null, {code:-1}, 'cancel', {name:'AbortError'}, new Error('用户取消')]) {
    ctx.app.pickFile = async () => { if (Array.isArray(cancel)) return cancel; throw cancel; };
    await ctx.$('btn-pick').onclick();
  }
  assert.equal(fallback, 0);
  ctx.app.pickFile = async () => { throw new Error('unsupported'); };
  await ctx.$('btn-pick').onclick();
  assert.equal(fallback, 1);
});

function setupBatch(paths) {
  const ctx = setup();
  ctx.AbortController = AbortController;
  ctx.extractSelection = () => paths.slice();
  ctx.syncExtractMode = ctx.startMonitor = () => {};
  ctx.$('policy').value = 'overwrite';
  ctx.$('ex-threads').value = '2';
  ctx.alerts = [];
  ctx.showAlert = (...args) => ctx.alerts.push(args);
  ctx.toasts = [];
  ctx.toast = (msg, type) => ctx.toasts.push({ msg, type });
  return ctx;
}

test('5 个以上压缩包批量预检各分片 id 独立且全部成功提交，不弹 409 失败', async () => {
  const paths = Array.from({ length: 17 }, (_, i) => '/vol1/pack-' + i + '.zip');
  const ctx = setupBatch(paths);
  const inFlight = new Set();
  const prechecks = [];
  const submits = [];
  ctx.api = async (url, method, data) => {
    if (url === '/api/batch-precheck') {
      assert.equal(inFlight.has(data.id), false, '同 id 并发会被服务端 409 拒绝');
      inFlight.add(data.id);
      prechecks.push({ id: data.id, paths: [...data.paths] });
      await new Promise(resolve => setTimeout(resolve, 5));
      inFlight.delete(data.id);
      return { needPassword: false, wrongPassword: [], splitVolumes: [] };
    }
    assert.equal(url, '/api/batch-extract');
    submits.push({ ...data, paths: [...data.paths] });
    return { ids: paths.map((_, i) => 'batch-' + i), count: paths.length };
  };
  await ctx.onBatchExtract();
  assert.equal(prechecks.length, 5);
  assert.ok(prechecks.every(p => typeof p.id === 'string' && p.id));
  assert.equal(new Set(prechecks.map(p => p.id)).size, prechecks.length);
  assert.deepEqual(prechecks.flatMap(p => p.paths), paths);
  assert.equal(submits.length, 1);
  assert.deepEqual(submits[0].paths, paths);
  assert.deepEqual(ctx.alerts, []);
  assert.equal(ctx.tab, 'tasks');
  assert.equal(ctx.$('precheck-cancel').hidden, true);
});

test('取消批量预检对已派发的所有分片 id 请求取消且不串下一轮', async () => {
  const paths = Array.from({ length: 20 }, (_, i) => '/vol1/cancel-' + i + '.zip');
  const ctx = setupBatch(paths);
  const started = [];
  const cancelledIds = [];
  let batchSubmits = 0;
  ctx.api = (url, method, data, timeout, signal) => {
    if (url === '/api/cancel-precheck') {
      cancelledIds.push(data.id);
      return Promise.resolve({ ok: true });
    }
    if (url === '/api/batch-extract') {
      batchSubmits++;
      return Promise.resolve({ ids: [], count: 0 });
    }
    assert.equal(url, '/api/batch-precheck');
    started.push({ id: data.id, signal });
    // 第 4 片立即完成，让空闲 worker 继续派发第 5 片，其余 4 片保持挂起直到取消。
    if (started.length === 4) {
      return Promise.resolve({ needPassword: false, wrongPassword: [], splitVolumes: [] });
    }
    return new Promise((resolve, reject) => {
      signal?.addEventListener('abort', () => {
        const err = new Error('aborted');
        err.name = 'AbortError';
        reject(err);
      }, { once: true });
    });
  };
  const pending = ctx.onBatchExtract();
  await new Promise(resolve => setTimeout(resolve, 10));
  assert.equal(started.length, 5);
  assert.equal(new Set(started.map(s => s.id)).size, 5);
  assert.equal(ctx.$('precheck-cancel').hidden, false);
  ctx.$('precheck-cancel').onclick();
  assert.equal(started.every(s => s.signal.aborted), true);
  await pending;
  assert.equal(cancelledIds.length, started.length);
  assert.deepEqual([...cancelledIds].sort(), started.map(s => s.id).sort());
  assert.equal(batchSubmits, 0);
  assert.deepEqual(ctx.alerts, []);
  assert.equal(ctx.$('precheck-cancel').hidden, true);
  assert.equal(ctx.$('precheck-cancel').onclick, null);

  // 紧接着重试新一轮，预检 id 与上一轮不重叠且可正常提交。
  const round1Ids = new Set(started.map(s => s.id));
  const round2Ids = [];
  ctx.api = async (url, method, data) => {
    if (url === '/api/batch-precheck') {
      assert.equal(round1Ids.has(data.id), false);
      round2Ids.push(data.id);
      return { needPassword: false, wrongPassword: [], splitVolumes: [] };
    }
    assert.equal(url, '/api/batch-extract');
    batchSubmits++;
    return { ids: [], count: data.paths.length };
  };
  await ctx.onBatchExtract();
  assert.equal(round2Ids.length, 5);
  assert.equal(batchSubmits, 1);
  assert.deepEqual(ctx.alerts, []);
});

test('loadDefaults 后触发 archive-fmt onchange 仍刷新格式能力并保存偏好', async () => {
  const ctx = setup();
  ctx.sources = [];
  ctx.fallbackCapabilities = {};
  ctx.$('archive-fmt').value = '7z';
  ctx.$('archive-out').value = '/vol1/out.7z';
  ctx.cfg.settings = { defaultFormat: '7z' };
  const head = { querySelector: () => ({ textContent: '设置' }), append() {} };
  const card = { classList: { toggle() {}, contains: () => false }, querySelector: () => head, append() {} };
  ctx.document.querySelector = () => card;
  ctx.document.querySelectorAll = () => [card];
  ctx.document.createElement = () => ({ classList: { toggle() {}, contains: () => false }, setAttribute() {} });
  const file = path.join(__dirname, '../src/app_modules/12-workspace.js');
  vm.runInContext(fs.readFileSync(file, 'utf8'), ctx, { filename: file });

  let fmtSyncs = 0, btnSyncs = 0;
  ctx.saveRetry = () => {};
  ctx.syncArchiveFormatOptions = () => { fmtSyncs++; };
  ctx.syncArchiveButton = () => { btnSyncs++; };
  const saved = [];
  ctx.api = async (url, method, data) => {
    assert.equal(url, '/api/settings');
    saved.push({ ...data });
    return { settings: { ...ctx.cfg.settings, ...data } };
  };

  ctx.loadDefaults();
  fmtSyncs = btnSyncs = 0;
  assert.equal(typeof ctx.$('archive-fmt').onchange, 'function');
  ctx.$('archive-fmt').value = 'zip';
  ctx.$('archive-fmt').onchange();
  assert.equal(fmtSyncs, 1);
  assert.equal(btnSyncs, 1);
  await vm.runInContext('settingsSaveChain', ctx);
  assert.deepEqual(saved, [{ defaultFormat: 'zip' }]);
  assert.equal(ctx.cfg.settings.defaultFormat, 'zip');

  ctx.$('level').value = '9';
  ctx.$('level').onchange();
  assert.equal(fmtSyncs, 1);
  assert.equal(btnSyncs, 1);
  await vm.runInContext('settingsSaveChain', ctx);
  assert.deepEqual(saved, [{ defaultFormat: 'zip' }, { defaultLevel: '9' }]);
  assert.equal(ctx.cfg.settings.defaultLevel, '9');
});

// —— 任务提交超时/断网防重复与 HTTP 业务错误区分 ——
test('startJob 超时/断网提示先到任务页确认并刷新，HTTP 业务错误保留原提示且不重发 POST', async () => {
  const app = setupTasks();
  app.startMonitor = () => {};
  const toasts = [];
  app.toast = (msg, type) => toasts.push({ msg, type });
  let refreshCalls = 0, posts = 0;
  app.refreshTasks = () => { refreshCalls++; return Promise.resolve([]); };

  app.api = async () => { posts++; throw new Error('请求超时，请稍后重试'); };
  assert.equal(await app.startJob('/api/extract', { path: '/a.zip' }, '解压'), null);
  assert.equal(posts, 1);
  assert.equal(refreshCalls, 1);
  assert.equal(toasts[0].type, 'warning');
  assert.match(toasts[0].msg, /任务可能已进入队列/);
  assert.match(toasts[0].msg, /避免重复创建/);

  // 刷新本身 reject 也不能向外抛未处理 rejection。
  app.refreshTasks = () => Promise.reject(new Error('refresh failed'));
  const netErr = new Error('无法连接服务，请检查网络后重试');
  netErr.networkError = true;
  app.api = async () => { posts++; throw netErr; };
  assert.equal(await app.startJob('/api/extract', { path: '/a.zip' }, '解压'), null);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(posts, 2);
  assert.equal(refreshCalls, 1);

  app.api = async () => { posts++; const e = new Error('磁盘空间不足'); e.status = 400; throw e; };
  assert.equal(await app.startJob('/api/extract', { path: '/a.zip' }, '解压'), null);
  assert.equal(posts, 3);
  assert.equal(toasts.at(-1).type, 'error');
  assert.match(toasts.at(-1).msg, /启动失败: 磁盘空间不足/);

  // 明确 HTTP 504 带 status，按 HTTP 错误处理。
  app.api = async () => { posts++; const e = new Error('服务响应超时，请稍后重试'); e.status = 504; throw e; };
  await app.startJob('/api/extract', { path: '/a.zip' }, '解压');
  assert.equal(toasts.at(-1).type, 'error');
});

test('startJob 下游 onSubmitted 抛 TypeError/AbortError 不误判已入队，Safari Load failed 按结果未知处理', async () => {
  const app = setupTasks();
  app.startMonitor = () => {};
  const toasts = [];
  app.toast = (msg, type) => toasts.push({ msg, type });
  let refreshCalls = 0;
  app.refreshTasks = () => { refreshCalls++; return Promise.resolve([]); };

  app.api = async () => ({ id: 'job-ok' });
  assert.equal(await app.startJob('/api/extract', { path: '/a.zip' }, '解压', () => {
    throw new TypeError('onSubmitted is not a function');
  }), null);
  assert.equal(toasts.at(-1).type, 'error');
  assert.match(toasts.at(-1).msg, /启动失败: onSubmitted is not a function/);
  assert.equal(refreshCalls, 0);

  const abort = new Error('The operation was aborted');
  abort.name = 'AbortError';
  assert.equal(await app.startJob('/api/extract', { path: '/a.zip' }, '解压', () => { throw abort; }), null);
  assert.equal(toasts.at(-1).type, 'error');
  assert.equal(refreshCalls, 0);

  app.api = async () => { throw new TypeError('Load failed'); };
  assert.equal(await app.startJob('/api/extract', { path: '/a.zip' }, '解压'), null);
  assert.equal(toasts.at(-1).type, 'warning');
  assert.match(toasts.at(-1).msg, /任务可能已进入队列/);
  assert.equal(refreshCalls, 1);
});

test('进度条 width 与 aria-valuenow 共用 0-100 夹取值', () => {
  const app = setupTasks();
  const created = [];
  app.document.createElement = () => {
    const el = { style: {}, dataset: {}, attrs: {}, className: '',
      classList: { contains: () => false, toggle() {} },
      setAttribute(k, v) { this.attrs[k] = String(v); },
      append() {}, appendChild() {}, querySelector: () => null };
    created.push(el);
    return el;
  };
  app.makeTaskAction = () => ({ style: {}, dataset: {}, classList: { contains: () => false }, setAttribute() {}, appendChild() {} });
  for (const [raw, expected] of [[180, '100'], [-5, '0'], [37.4, '37'], [undefined, '0']]) {
    created.length = 0;
    app.taskRow({ id: 'r1', kind: 'extract', done: true, progress: raw }, false);
    const bar = created.find(el => el.className === 'progress task-bar');
    const fill = created.find(el => el.className.startsWith('task-fill'));
    assert.equal(fill.style.width, expected + '%');
    assert.equal(bar.attrs['aria-valuenow'], expected);
  }

  const fill = { style: {}, className: '' };
  const bar = { attrs: {}, setAttribute(k, v) { this.attrs[k] = String(v); } };
  const fakeRow = { className: '', classList: { contains: () => false },
    querySelector(sel) {
      if (sel === '.task-fill') return fill;
      if (sel === '.progress') return bar;
      return null;
    } };
  for (const [raw, expected] of [[180, '100'], [-5, '0'], [37.4, '37']]) {
    app.updateTaskRow(fakeRow, { id: 'r1', kind: 'extract', progress: raw });
    assert.equal(fill.style.width, expected + '%');
    assert.equal(bar.attrs['aria-valuenow'], expected);
  }
});

// —— 下载联动轮询切页清理与恢复 ——
test('离开任务页清理下载轮询定时器，非任务页不请求，切回后恢复调度', async () => {
  const app = setupTasks();
  app.setTimeout = setTimeout;
  app.clearTimeout = clearTimeout;
  app.activeTab = 'tasks';
  let requested = 0;
  app.api = async () => { requested++; return { unchanged: true }; };
  vm.runInContext(`
    downloadStatus = { connected: true, checkInterval: 3, serverNow: 100, nextCheck: 103,
      rules: [{ id: 'r', enabled: true }] };
  `, app);
  app.activeTab = 'settings';
  await app.pollDownloadStatus();
  assert.equal(requested, 0);

  app.activeTab = 'tasks';
  vm.runInContext('scheduleDownloadPoll()', app);
  assert.notEqual(vm.runInContext('downloadPollTimer', app), null);
  app.clearDownloadPoll();
  assert.equal(vm.runInContext('downloadPollTimer', app), null);

  const cleared = [], scheduled = [];
  const ctx = vm.createContext({
    URLSearchParams, location: { search: '' }, console,
    window: { addEventListener() {}, matchMedia: () => ({ matches: true }) },
    document: { querySelectorAll: () => [], addEventListener() {}, body: { scrollTo() {} },
      documentElement: { dataset: {} } },
    $: () => null, cfg: { settings: {} }, activeTab: 'tasks',
    clearAutoStartPending() {}, maskVaultPasswords() {}, loadVault() {}, loadAuthorizations() {},
    startMonitor() {}, loadRecoveries() {}, refreshDownloads() { scheduled.push('refresh'); },
    clearDownloadPoll() { cleared.push(1); },
    scheduleDownloadPoll() { scheduled.push('poll'); },
  });
  const tabsFile = path.join(__dirname, '../src/app_modules/02-tabs-status.js');
  vm.runInContext(fs.readFileSync(tabsFile, 'utf8'), ctx, { filename: tabsFile });
  ctx.showTab('tasks'); // 模块内 activeTab 初值为 extract，先切到 tasks
  scheduled.length = 0;
  ctx.showTab('extract');
  assert.equal(cleared.length, 1);
  ctx.showTab('tasks');
  assert.deepEqual(scheduled, ['refresh', 'poll']);
  ctx.showTab('settings');
  assert.equal(cleared.length, 2);
});

// —— 连续确认弹窗冷却 ——
test('createCallbackQueue 关闭后 250ms 内不弹出下一条，冷却后正常单击/键盘确认', () => {
  const timers = [];
  let now = 1000;
  const ctx = vm.createContext({
    setTimeout: (fn, ms) => { timers.push({ fn, at: now + ms }); return timers.length; },
    clearTimeout() {},
    Date: { now: () => now },
    document: { addEventListener() {} },
    $: () => ({ addEventListener() {} }),
    navigator: {},
  });
  const file = path.join(__dirname, '../src/app_modules/03-modal.js');
  vm.runInContext(fs.readFileSync(file, 'utf8'), ctx, { filename: file });
  const seen = [];
  const queue = ctx.createCallbackQueue(item => seen.push(item));
  queue.push('a');
  queue.push('b');
  assert.deepEqual(seen, ['a']);
  queue.finish(); // 双击第一击关闭 a
  assert.deepEqual(seen, ['a'], '冷却内不能立刻投递 b');
  now += 120;    // 双击第二击时刻（<250ms）
  for (const t of timers.filter(t => t.at <= now)) t.fn();
  assert.deepEqual(seen, ['a'], '双击第二击到达时 b 仍未弹出');
  now = 1250;
  for (const t of timers.splice(0).filter(t => t.at <= now)) t.fn();
  assert.deepEqual(seen, ['a', 'b']);

  // 正常间隔后的操作在冷却已过时立即投递。
  now = 2000;
  queue.push('c');
  queue.finish(); // 结束 b，为排队的 c 排定 2250 冷却结束定时器
  now = 2260;
  for (const t of timers.splice(0).filter(t => t.at <= now)) t.fn();
  queue.finish(); // 结束 c（当前无排队项）
  now = 2600;
  queue.push('d'); // 空闲且冷却已过，立即同步投递
  assert.deepEqual(seen, ['a', 'b', 'c', 'd']);
});

// —— 密码库导出链接生命周期 ——
test('密码库导出将临时 a 挂到 body、点击后移除并回收原 Blob URL', () => {
  const src = fs.readFileSync(path.join(__dirname, '../src/app_modules/05-vault.js'), 'utf8');
  const start = src.indexOf("const a = document.createElement('a');");
  const end = src.indexOf("toast('密码库备份已导出', 'success');");
  assert.ok(start > 0 && end > start);
  const snippet = src.slice(start, end);
  const order = [];
  let removed = false, revoked = null, delay = null, appended = false;
  const a = {
    click() { order.push('click'); assert.equal(removed, false); assert.equal(appended, true); },
    remove() { removed = true; order.push('remove'); },
  };
  vm.runInNewContext(snippet, {
    document: {
      createElement: tag => (assert.equal(tag, 'a'), a),
      body: { appendChild(el) { assert.equal(el, a); appended = true; order.push('append'); } },
    },
    URL: { createObjectURL: () => 'blob:mock-1', revokeObjectURL: u => { revoked = u; } },
    setTimeout(fn, ms) { delay = ms; fn(); },
    blob: {},
  });
  assert.deepEqual(order, ['append', 'click', 'remove']);
  assert.equal(removed, true);
  assert.equal(revoked, 'blob:mock-1');
  assert.equal(delay, 30000);
});

// —— 启动兜底标记时序 ——
test('13-init 成功/配置错误路径清理 data-starting，未预期异常留给 startupFailed 兜底', async () => {
  const src = fs.readFileSync(path.join(__dirname, '../src/app_modules/13-init.js'), 'utf8');
  const tail = src.slice(src.indexOf('const startupConfigRequest ='));

  async function runCase(impl, simulateWindow) {
    const dataset = { starting: 'frame' };
    const timers = [];
    let startupFailedCalls = 0;
    const startupPromise = Promise.resolve({ marker: 'startup-config' });
    const ctx = {
      window: { startupConfig: startupPromise },
      document: { documentElement: { dataset } },
      initializeAccount: (arg) => { ctx.receivedArg = arg; return impl(arg); },
      setTimeout(fn, ms) { timers.push({ fn, ms }); return timers.length; },
    };
    vm.runInNewContext(tail, ctx);
    assert.equal(dataset.starting, 'frame', '同步阶段不应提前删除 data-starting');
    await new Promise(resolve => setImmediate(resolve));
    await new Promise(resolve => setImmediate(resolve));
    if (simulateWindow) {
      for (const t of timers.filter(t => t.ms === 0)) {
        try { t.fn(); } catch (err) {
          // 模拟 index.html startupFailed：仅在 data-starting 仍存在时清理。
          if (dataset.starting !== undefined) { startupFailedCalls++; delete dataset.starting; }
        }
      }
      for (const t of timers.filter(t => t.ms !== 0)) t.fn();
    }
    assert.equal(ctx.receivedArg, startupPromise,
      'initializeAccount 必须收到原 startupConfig Promise 引用，不能因 delete window.startupConfig 收到 undefined');
    return { dataset, startupFailedCalls, received: ctx.receivedArg };
  }

  const okRes = await runCase(() => Promise.resolve(), false);
  assert.equal('starting' in okRes.dataset, false);

  const cfgErr = await runCase(() => Promise.resolve(), false);
  assert.equal('starting' in cfgErr.dataset, false);
  assert.equal(cfgErr.startupFailedCalls, 0);

  const pending = await runCase(() => new Promise(() => {}), false);
  assert.equal(pending.dataset.starting, 'frame', '初始化未完成时标记保留');

  const badRes = await runCase(() => Promise.reject(new Error('initFromUrl boom')), true);
  assert.equal(badRes.startupFailedCalls, 1);
  assert.equal('starting' in badRes.dataset, false);
});

// —— 提交幂等键：超时/断网重试复用，成功/明确错误/密码重试换新 ——
test('startJob 超时/断网重试复用 clientRequestId，成功与明确 HTTP 错误后换新 id', async () => {
  const app = setupTasks();
  app.startMonitor = () => {};
  app.toast = () => {};
  app.refreshTasks = () => Promise.resolve([]);
  const sent = [];
  app.api = async (url, method, body) => {
    sent.push({url, method, body: {...body}});
    throw new Error('请求超时，请稍后重试');
  };
  await app.startJob('/api/extract', { path: '/vol1/a.zip' }, '解压');
  await app.startJob('/api/extract', { path: '/vol1/a.zip' }, '解压');
  assert.equal(sent.length, 2);
  assert.match(sent[0].body.clientRequestId, /^[A-Za-z0-9_-]{8,80}$/);
  assert.equal(sent[1].body.clientRequestId, sent[0].body.clientRequestId);
  // 不同 payload 不复用
  await app.startJob('/api/extract', { path: '/vol1/b.zip' }, '解压');
  assert.notEqual(sent[2].body.clientRequestId, sent[0].body.clientRequestId);
  // 成功后清理：同 payload 再次提交换新 id
  app.api = async (url, method, body) => { sent.push({url, method, body: {...body}}); return { id: 'job-1' }; };
  await app.startJob('/api/extract', { path: '/vol1/a.zip' }, '解压');
  await app.startJob('/api/extract', { path: '/vol1/a.zip' }, '解压');
  assert.notEqual(sent[4].body.clientRequestId, sent[3].body.clientRequestId);
  // 明确 HTTP 错误清理 pending
  app.api = async (url, method, body) => {
    sent.push({url, method, body: {...body}});
    const e = new Error('参数错误');
    e.status = 400;
    throw e;
  };
  await app.startJob('/api/extract', { path: '/vol1/c.zip' }, '解压');
  await app.startJob('/api/extract', { path: '/vol1/c.zip' }, '解压');
  assert.notEqual(sent[6].body.clientRequestId, sent[5].body.clientRequestId);
  // 密码重试不复用旧 id，且不把密码写入提示
  let asked;
  app.askPassword = (message, ok) => { asked = ok; };
  app.passwordModeForEndpoint = () => 'extract';
  app.withPassword = (payload, pwd, enc) => ({...payload, password: pwd, passwordEncoding: enc});
  app.api = async (url, method, body) => {
    sent.push({url, method, body: {...body}});
    if (body.password !== 'pw') { const e = new Error('需要密码'); e.needPassword = true; throw e; }
    return { id: 'job-pw' };
  };
  await app.startJob('/api/extract', { path: '/vol1/d.zip', password: '' }, '解压');
  const firstPwdId = sent.at(-1).body.clientRequestId;
  asked('pw', 'utf-8');
  await new Promise(resolve => setImmediate(resolve));
  assert.notEqual(sent.at(-1).body.clientRequestId, firstPwdId);
  assert.equal(sent.at(-1).body.password, 'pw');
});

test('批量解压超时/断网复用 clientRequestId，成功后清理，明确 HTTP 错误保留原提示', async () => {
  const paths = ['/vol1/a.zip', '/vol1/b.zip'];
  const ctx = setupBatch(paths);
  for (const mod of ['10-downloads', '10-tasks']) {
    const file = path.join(__dirname, '../src/app_modules', mod + '.js');
    vm.runInContext(fs.readFileSync(file, 'utf8'), ctx, { filename: file });
  }
  ctx.startMonitor = () => {};
  ctx.refreshTasks = () => Promise.resolve([]);
  const submitted = [];
  let mode = 'timeout';
  ctx.api = async (url, method, data) => {
    if (url === '/api/batch-precheck') return { needPassword: false, wrongPassword: [], splitVolumes: [] };
    assert.equal(url, '/api/batch-extract');
    submitted.push({...data});
    if (mode === 'timeout') throw new Error('请求超时，请稍后重试');
    if (mode === 'http') { const e = new Error('磁盘空间不足'); e.status = 400; throw e; }
    return { ids: ['batch-1', 'batch-2'], count: 2 };
  };
  await ctx.onBatchExtract();
  await ctx.onBatchExtract();
  assert.equal(submitted.length, 2);
  assert.match(submitted[0].clientRequestId, /^[A-Za-z0-9_-]{8,80}$/);
  assert.equal(submitted[1].clientRequestId, submitted[0].clientRequestId);
  assert.equal(ctx.toasts.at(-1).type, 'warning');
  mode = 'ok';
  await ctx.onBatchExtract();
  assert.equal(submitted.length, 3);
  assert.equal(submitted[2].clientRequestId, submitted[0].clientRequestId);
  await ctx.onBatchExtract();
  assert.notEqual(submitted[3].clientRequestId, submitted[2].clientRequestId);
  mode = 'http';
  await ctx.onBatchExtract();
  assert.match(ctx.alerts.at(-1)[1], /磁盘空间不足/);
  assert.equal(ctx.alerts.at(-1)[0], '批量解压提交失败');
  mode = 'ok';
  await ctx.onBatchExtract();
  assert.notEqual(submitted[5].clientRequestId, submitted[4].clientRequestId);
});
