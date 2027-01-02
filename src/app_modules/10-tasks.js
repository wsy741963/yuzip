// —— 职责：任务轮询、任务行渲染、启动任务 ——
function rememberJob(id) {
  seenJobs.add(id);
  if (seenJobs.size > SEEN_JOBS_MAX) seenJobs.delete(seenJobs.values().next().value);
}
const seenJobs = new Set();
// 内层包密码提示去重：同一 promptId 只弹一次；用户取消=跳过该内层包
const promptedJobPrompts = new Set();
function handleActiveJobPrompt(j) {
  const prompt = j.passwordPrompt;
  if (!prompt || !prompt.id || promptedJobPrompts.has(prompt.id)) return;
  promptedJobPrompts.add(prompt.id);
  if (promptedJobPrompts.size > 200) promptedJobPrompts.delete(promptedJobPrompts.values().next().value);
  askPassword(prompt.message || ('内层压缩包「' + (prompt.name || '') + '」需要密码'), (pwd, encoding) => {
    api('/api/job-password', 'POST', {
      id: j.id, promptId: prompt.id, password: pwd, passwordEncoding: encoding || ''
    }).catch(e => {
      promptedJobPrompts.delete(prompt.id);
      toast('提交压缩包密码失败：' + e.message, 'error');
    });
  }, 'extract', () => {
    api('/api/job-password', 'POST', { id: j.id, promptId: prompt.id, action: 'skip' })
      .catch(e => {
        promptedJobPrompts.delete(prompt.id);
        toast('跳过压缩包失败：' + e.message, 'error');
      });
  });
}
let jobsInFlight = false;     // 上一个任务请求未回来时复用其结果
let jobsInFlightPromise = null;
let monitorScheduleGen = 0;   // 防止等待在途请求期间新排的定时器被旧轮询覆盖
let monitorTimer = null;      // 面板打开时轮询任务列表（setTimeout 链，空闲退避）
let monitorRunning = false;
let monitorKick = false;

const POLL_ACTIVE_MS = 1200;
let monitorDelay = POLL_ACTIVE_MS;

let firstTaskSync = true;

function describe(j) {
  // 进行中任务无 result，不能落到“完成”兜底，否则被误读为已结束
  
  if (!j.done) return j.stage || '';
  const r = j.result || {};
  if (j.cancelled) return '已停止';
  if (j.confirmResolved === 'continued') return '已确认继续解压，任务已重新提交';
  if (j.confirmResolved === 'cancelled') return '已取消解压';
  if (j.needConfirm && !j.ok && j.errorCode !== 'unsafe_archive') return formatUiMessage(j.error) || '体积超限，等待确认';
  if (j.done && !j.ok) return '失败：' + (j.error ? formatUiMessage(j.error) : (j.errorCode === 'unsafe_archive' ? '压缩包含不安全的路径或链接，已拦截' : '未知错误'));
  if (r.dest) {
    const enc = r.filenameEncoding ? `，文件名按 ${r.filenameEncoding.toUpperCase()} 还原` : '';
    const main = `已解压 ${r.files != null ? r.files + ' 个文件' : '内容'}到 ${r.dest}${enc}`;
    
    return r.note ? `${main}；${r.note}` : main;
  }
  if (r.output) {
    const parts = [`已生成 ${r.output}`];
    if (r.volumes) parts.push(`共 ${r.volumes} 个分卷`);
    
    const main = parts.join('，');
    return r.note ? `${main}；${r.note}` : main;
  }
  return r.note || '完成';
}

function jobStatus(j) {
  if (j.state === 'settling') return { text: '等待批次收尾', cls: 'queued' };
  if (j.state === 'interrupted') return { text: '已中断', cls: 'failed' };
  if (j.state === 'committing') return { text: '提交中', cls: 'running' };
  if (j.queued && !j.done) return { text: '排队中', cls: 'queued' };
  if (!j.done && j.passwordPrompt) return { text: '等待密码', cls: 'queued' };
  if (!j.done) return { text: '进行中', cls: 'running' };
  if (j.confirmResolved === 'continued') return { text: '已继续', cls: 'done' };
  if (j.confirmResolved === 'cancelled' || j.cancelled || (j.error && j.error.indexOf('已取消') >= 0)) return { text: '已停止', cls: 'cancelled' };
  if (j.ok && (j.state === 'partial' || j.result?.originalDeleteError || j.result?.nestedPartial || j.result?.partial || j.result?.skipped)) return { text: '部分完成', cls: 'partial' };
  if (j.ok) return { text: '完成', cls: 'done' };
  if (j.needConfirm && j.errorCode !== 'unsafe_archive') return { text: '待确认', cls: 'queued' };
  if (j.needPassword) return { text: '需要密码', cls: 'failed' };
  return { text: '失败', cls: 'failed' };
}

function fmtElapsed(sec) {
  if (!sec && sec !== 0) return '';
  const m = Math.floor(sec / 60), s = Math.floor(sec % 60);
  if (!m) return s + ' 秒';
  return m + ' 分 ' + s + ' 秒';
}

function taskMetaText(j) {
  if (j.state === 'waiting' && j.expiresAt) {
    return '请在 ' + new Date(j.expiresAt * 1000).toLocaleTimeString() + ' 前处理';
  }
  const pct = Math.round(j.progress || 0);
  let s = '';
  if (j.result?.nestedPartial) return '已解开 ' + (j.result.nestedCount || 0) + ' / ' + (j.result.nestedTotal || '—') + ' 个内层包';
  if (j.queued) return '等待执行名额';
  s += pct + '%';
  if (!j.done && j.speedMBps > 0) s += ' · ' + j.speedMBps.toFixed(1) + ' MB/s';
  if (j.started) s += ' · 用时 ' + fmtElapsed(j.elapsed);
  if (j.batchId) s += ' · 批次 ' + j.batchId.slice(-5);
  return s;
}

function renderNestedDetails(row, j) {
  const result = j.result;
  if (!result?.nestedTotal || row.querySelector('.nested-details')) return;
  if (!result.nestedDetails) {
    if (row.querySelector('.load-details')) return;
    const btn = document.createElement('button');
    btn.className = 'ghost load-details';
    btn.textContent = '内层明细 · 解开 ' + (result.nestedCount || 0) + ' / ' + result.nestedTotal + ' · 保留 ' + result.nestedKept;
    btn.onclick = async () => {
      try {
        const r = await api('/api/job?id=' + encodeURIComponent(j.id));
        btn.remove();
        renderNestedDetails(row, r.job);
        const details = row.querySelector('.nested-details');
        if (details) details.open = true;
      } catch (e) { btn.disabled = false; btn.textContent = '重新加载内层明细'; toast('读取内层明细失败：' + e.message, 'error'); }
    };
    row.querySelector('.task-detail').after(btn);
    return;
  }
  const details = document.createElement('details');
  details.className = 'nested-details';
  const summary = document.createElement('summary');
  const total = result.nestedTotal;
  const shown = result.nestedDetails.length;
  const counts = '解开 ' + (result.nestedCount || 0) + '，保留 ' + (result.nestedKept || 0);
  summary.textContent = '内层解压明细（' + counts + (shown < total ? '，显示 ' + shown + ' / ' + total : '') + '）';
  details.appendChild(summary);
  for (const item of result.nestedDetails) {
    const line = document.createElement('div');
    line.className = 'nested-row';
    const text = document.createElement('span');
    text.textContent = '第 ' + item.depth + ' 层 · ' + item.path + ' · ' + item.reason;
    if (item.state !== 'done') text.className = 'nested-warning';
    line.appendChild(text);
    if (item.token) {
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'ghost';
      retry.textContent = '单独重试';
      retry.title = '新建任务，自动重命名并保留此压缩包';
      retry.onclick = async () => {
        retry.disabled = true;
        try {
          await api('/api/retry-nested', 'POST', { id: j.id, token: item.token });
          retry.textContent = '已提交';
          startMonitor();
        } catch (e) {
          retry.disabled = false;
          toast('重试失败：' + e.message, 'error');
        }
      };
      line.appendChild(retry);
    }
    details.appendChild(line);
  }
  row.querySelector('.task-detail').after(details);
}

// 任务行操作按钮（重新输入密码 / 查看并确认 / 重试 / 停止任务 / 删除记录）：全量创建与增量更新共用同一份定义。
const TASK_ACTIONS = {
  retry: {
    cls: 'ghost task-retry', text: '重新输入密码',
    onclick: j => () => retryPasswordJob(j.id, j.kind),
  },
  confirm: {
    cls: 'ghost task-confirm', text: '查看并确认',
    onclick: j => () => showSizeConfirm(j.id, j.error),
  },
  retryFailed: {
    cls: 'ghost task-retry-failed', text: '重试',
    onclick: j => async (ev) => {
      const btn = ev && ev.currentTarget;
      if (btn) btn.disabled = true;
      try {
        const r = await api('/api/job-retry', 'POST', { id: j.id });
        toast(r && r.id ? '任务已重新提交' : '无法重试该任务', r && r.id ? 'success' : 'warning');
        startMonitor();
        await refreshTasks();
      } catch (e) {
        toast('重试失败：' + e.message, 'error');
      } finally {
        if (btn) btn.disabled = false;
      }
    },
  },
  stop: {
    cls: 'ghost danger task-stop', text: '停止任务',
    onclick: j => {
      let stopping = false;
      return async ev => {
        const btn = ev?.currentTarget;
        if (stopping) return;
        stopping = true;
        if (btn) { btn.disabled = true; btn.textContent = '停止中…'; }
        try {
          const r = await api('/api/cancel', 'POST', { id: j.id });
          toast(r && r.cancelled ? '已请求停止' : '任务不存在或已结束', r && r.cancelled ? 'success' : 'info');
          await refreshTasks();
        } catch (e) { toast('停止失败：' + e.message, 'error'); }
        finally {
          stopping = false;
          if (btn) { btn.disabled = false; btn.textContent = '停止任务'; }
        }
      };
    },
  },
  remove: {
    cls: 'ghost danger task-remove', text: '删除记录',
    onclick: j => async (ev) => {
      const btn = ev && ev.currentTarget;
      if (btn?.disabled) return;
      if (btn) btn.disabled = true;
      try {
        if (!j.done) {
          // 进行中的任务：先确认，删除记录会同时停止任务。
          const ok = await confirmDialog('任务尚未结束，删除记录将停止该任务，是否继续？',
            { title: '删除任务记录', action: '停止并删除', danger: true });
          if (!ok) return;
        }
        const r = await api('/api/job-delete', 'POST', { id: j.id });
        toast(r && r.removed ? '记录已删除' : '已请求停止，任务结束后自动移除记录', 'success');
        await refreshTasks();
      } catch (e) {
        toast('删除失败：' + e.message, 'error');
      } finally {
        if (btn) btn.disabled = false;
      }
    },
  },
};
function canRetryFailed(j) {
  return !!(j.done && !j.ok && j.retryable && !j.needPassword && !j.needConfirm && !j.cancelled);
}
function makeTaskAction(kind, j) {
  const def = TASK_ACTIONS[kind];
  const btn = document.createElement('button');
  btn.className = def.cls; btn.type = 'button'; btn.textContent = def.text;
  btn.onclick = def.onclick(j);
  return btn;
}

function taskFolder(j) {
  // 解压返回实际落盘目录，压缩返回成品文件名。其他任务的 output 可能是命令日志。
  const {dest, output} = j.result || {};
  if (j.kind === 'extract' && dest?.startsWith('/')) return dest;
  if (j.kind === 'archive' && output?.startsWith('/')) return parentPath(output) || '/';
  return '';
}

async function openTaskFolder(button, folder) {
  if (button.disabled) return;
  if (app.isStandaloneWeb || typeof app.openFileManager !== 'function') {
    toast('请在飞牛中打开文件管理器，目录为 ' + folder);
    return;
  }
  button.disabled = true;
  try {
    const res = await app.openFileManager(folder);
    if (res === false || res?.code != null && res.code !== 0 || res?.success === false)
      throw Error(res?.msg || res?.message || '飞牛未能打开该目录');
  } catch (e) {
    toast(grantUnavailable(e) ? '当前飞牛版本不支持打开文件管理器' :
      '无法打开文件夹，' + (e?.msg || e?.message || '请检查目录和访问权限'));
  } finally {
    button.disabled = false;
  }
}

function clampProgress(value) {
  return Math.max(0, Math.min(100, Math.round(Number(value) || 0)));
}

function taskRow(j, expanded) {
  const st = jobStatus(j);
  const progress = clampProgress(j.progress);
  const row = document.createElement('div');
  row.className = 'task-row ' + st.cls + (expanded ? ' expanded' : '');
  row.dataset.id = j.id;

  const head = document.createElement('div');
  head.className = 'task-row-head';
  const title = document.createElement('span');
  title.className = 'task-name';
  title.textContent = j.title || j.kind;
  const status = document.createElement('span');
  status.className = 'task-status ' + st.cls;
  status.textContent = st.text;
  head.append(title, status);

  const bar = document.createElement('div');
  bar.className = 'progress task-bar';
  bar.setAttribute('role', 'progressbar');
  bar.setAttribute('aria-label', (j.title || '任务') + ' 进度');
  bar.setAttribute('aria-valuemin', '0');
  bar.setAttribute('aria-valuemax', '100');
  bar.setAttribute('aria-valuenow', String(progress));
  const fill = document.createElement('div');
  fill.className = 'task-fill' + (j.cancelled ? ' cancelled' : '');
  fill.style.width = progress + '%';
  bar.appendChild(fill);

  const meta = document.createElement('div');
  meta.className = 'task-meta muted';
  meta.textContent = taskMetaText(j);

  const detail = document.createElement('div');
  detail.className = 'task-detail';
  detail.textContent = describe(j);

  const actions = document.createElement('div');
  actions.className = 'task-actions';
  const logToggle = document.createElement('button');
  logToggle.className = 'ghost'; logToggle.type = 'button';
  logToggle.textContent = row.classList.contains('expanded') ? '收起输出' : '查看输出';
  logToggle.onclick = async () => {
    const expanded = row.classList.toggle('expanded');
    logToggle.textContent = expanded ? '收起输出' : '查看输出';
    if (expanded) await loadTaskLog(row, j.id);
    if (expanded) { const pre = row.querySelector('.task-console'); if (pre) pre.scrollTop = pre.scrollHeight; }
  };
  actions.appendChild(logToggle);
  const folder = taskFolder(j);
  if (folder) {
    const open = document.createElement('button');
    open.type = 'button'; open.className = 'ghost open-folder';
    open.textContent = '打开文件夹'; open.title = folder;
    open.onclick = () => openTaskFolder(open, folder);
    actions.appendChild(open);
  }
  // 轮询只回末尾日志，复制时才取完整
  const copy = document.createElement('button');
  copy.className = 'ghost copy-output'; copy.type = 'button';
  copy.textContent = '复制输出';
  copy.onclick = async () => {
    let text = '';
    try {
      const r = await api('/api/job/log?id=' + encodeURIComponent(j.id));
      if (r && Array.isArray(r.log) && r.log.length) text = formatLogSizes(r.log.join('\n'));
    } catch (e) {  }
    if (!text) {
      const pre = row.querySelector('.task-console');
      text = (pre ? pre.textContent : '') || formatUiMessage(j.error || '');
    }
    if (text === '暂无输出') text = '';
    if (!text) { toast('暂无可复制的输出'); return; }
    copyText(text).then(() => toast('输出已复制', 'success')).catch(() => toast('复制失败：请长按输出内容手动复制', 'error'));
  };
  actions.appendChild(copy);
  if (j.done && j.needPassword && !j.ok) actions.appendChild(makeTaskAction('retry', j));
  if (j.done && j.needConfirm && !j.ok && j.errorCode !== 'unsafe_archive') actions.appendChild(makeTaskAction('confirm', j));
  if (canRetryFailed(j)) actions.appendChild(makeTaskAction('retryFailed', j));
  if (j.queued && !j.done) {
    const first = document.createElement('button');
    first.className = 'ghost task-first'; first.type = 'button'; first.textContent = '优先执行';
    first.onclick = async () => {
      if (first.disabled) return;
      first.disabled = true;
      try { const r = await api('/api/prioritize','POST',{id:j.id}); toast(r.moved ? '已移至队首' : '任务已启动', 'success'); await refreshTasks(); }
      catch(e) { toast('调整顺序失败：' + e.message, 'error'); }
      finally { first.disabled = false; }
    };
    actions.appendChild(first);
  }
  if (!j.done) actions.appendChild(makeTaskAction('stop', j));
  actions.appendChild(makeTaskAction('remove', j));

  const console_ = document.createElement('pre');
  console_.className = 'task-console';
  console_.textContent = jobLogText(j);

  row.append(head, bar, meta, detail, actions, console_);
  renderNestedDetails(row, j);
  return row;
}

// 只更新变化部分，保留展开态/滚动位/焦点
function updateTaskRow(row, j) {
  const st = jobStatus(j);
  const progress = clampProgress(j.progress);
  row.className = 'task-row ' + st.cls + (row.classList.contains('expanded') ? ' expanded' : '');
  const status = row.querySelector('.task-status');
  if (status && (status.className !== 'task-status ' + st.cls || status.textContent !== st.text)) {
    status.className = 'task-status ' + st.cls; status.textContent = st.text;
  }
  const fill = row.querySelector('.task-fill');
  if (fill) {
    fill.className = 'task-fill' + (j.cancelled ? ' cancelled' : '');
    fill.style.width = progress + '%';
  }
  const progressBar = row.querySelector('.progress');
  if (progressBar?.setAttribute) progressBar.setAttribute('aria-valuenow', String(progress));
  const meta = row.querySelector('.task-meta');
  if (meta) {
    const t = taskMetaText(j);
    if (meta.textContent !== t) meta.textContent = t;
  }
  const detail = row.querySelector('.task-detail');
  if (detail) { const t = describe(j); if (detail.textContent !== t) detail.textContent = t; }
  renderNestedDetails(row, j);
  const actions = row.querySelector('.task-actions');
  if (actions) {
    if (!j.queued) actions.querySelector('.task-first')?.remove();
    // 增量同步：按需增删按钮；重试/确认/停止插在删除记录之前，删除记录始终保留。
    for (const [kind, want] of [
      ['retry', !!(j.done && j.needPassword && !j.ok)],
      ['confirm', !!(j.done && j.needConfirm && !j.ok && j.errorCode !== 'unsafe_archive')],
      ['retryFailed', canRetryFailed(j)],
      ['stop', !j.done],
    ]) {
      const sel = '.' + TASK_ACTIONS[kind].cls.split(' ').pop();
      const existing = actions.querySelector(sel);
      if (want && !existing) {
        const btn = makeTaskAction(kind, j);
        const later = actions.querySelector(kind === 'stop' ? '.task-remove' : '.task-stop, .task-remove');
        if (later && later !== btn) actions.insertBefore(btn, later); else actions.appendChild(btn);
      } else if (!want && existing) {
        existing.remove();
      }
    }
    if (!actions.querySelector('.task-remove')) actions.appendChild(makeTaskAction('remove', j));
  }
  if (!j.done && row.classList.contains('expanded')) loadTaskLog(row, j.id);
}

const taskLogFetchAt = new WeakMap();
const taskLogText = new WeakMap();
const taskLogSeq = new WeakMap();
const taskLogErrorAt = new WeakMap();
async function loadTaskLog(row, id) {
  if (row.dataset.loading || row.isConnected === false) return;
  const now = Date.now();
  if (now - (taskLogFetchAt.get(row) || 0) < 1500) return;
  taskLogFetchAt.set(row, now);
  const seq = (taskLogSeq.get(row) || 0) + 1;
  taskLogSeq.set(row, seq);
  row.dataset.loading = '1';
  try {
    const r = await api('/api/job/log?id=' + encodeURIComponent(id));
    if (taskLogSeq.get(row) !== seq || row.isConnected === false) return;
    const pre = row.querySelector('.task-console');
    const text = jobLogText(r);
    if (taskLogText.get(row) === text) return;
    taskLogText.set(row, text);
    const follow = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 24;
    pre.textContent = text;
    if (follow) pre.scrollTop = pre.scrollHeight;
  } catch (e) {
    if (taskLogSeq.get(row) === seq && now - (taskLogErrorAt.get(row) || 0) > 10000) {
      taskLogErrorAt.set(row, now);
      toast('读取任务输出失败：' + e.message, 'error');
    }
  } finally {
    if (taskLogSeq.get(row) === seq) delete row.dataset.loading;
  }
}

const historyRows = new Map();
let historyLimit = 40;
let batchTotals = {};
const collapsedBatches = new Set();
function category(j) {
  if (j.state === 'settling') return 'running';
  if (j.passwordPrompt || j.needPassword || j.needConfirm || j.state === 'partial' || j.result?.originalDeleteError || j.result?.nestedPartial ||
      j.result?.partial || j.result?.skipped || (j.done && !j.ok && !j.cancelled && !j.confirmResolved)) return 'attention';
  return j.done ? 'ended' : 'running';
}
function drawTaskList(list, jobs) {
  const filter = $('task-filter').value;
  const order = ['attention','running','ended'];
  const totals = order.map(k => jobs.filter(j => category(j) === k).length);
  $('task-totals').textContent = '待处理 ' + totals[0] + ' · 执行中与排队 ' + totals[1] + ' · 已结束 ' + totals[2];
  const sorted = [...jobs].sort((a,b) => order.indexOf(category(a)) - order.indexOf(category(b)) || b.started - a.started);
  const elements = new Map([...list.children].map(r => [r.dataset.id,r]));
  const groups = new Map();
  for (const j of sorted) {
    if (filter === 'retryable' ? !j.retryable : filter && category(j) !== filter) continue;
    const id = j.batchId || j.id;
    if (!groups.has(id)) groups.set(id, []);
    groups.get(id).push(j);
  }
  let anchor = list.firstChild;
  function place(row,id) {
    elements.delete(id);
    row.dataset.id = id;
    if (anchor !== row) list.insertBefore(row,anchor);
    anchor = row.nextSibling;
  }
  for (const [id, rows] of groups) {
    const total = batchTotals[id];
    if (rows.length > 1 || total?.total > 1) {
      const key = 'batch-' + id;
      const btn = elements.get(key) || document.createElement('button');
      btn.className = 'ghost batch-group';
      btn.type = 'button';
      btn.setAttribute('aria-expanded', String(!collapsedBatches.has(id)));
      btn.textContent = '批次 ' + id.slice(-5) +
        ' · 已结束 ' + (total?.done ?? rows.filter(j => j.done).length) + ' / ' + (total?.total ?? rows.length) + ' · 待处理 ' + rows.filter(j => category(j) === 'attention').length +
        (collapsedBatches.has(id) ? ' · 展开' : ' · 收起');
      btn.onclick = () => {
        if (collapsedBatches.has(id)) collapsedBatches.delete(id); else collapsedBatches.add(id);
        drawTaskList(list,jobs);
      };
      place(btn,key);
      const pending = rows.filter(j => !j.done);
      if (pending.length) {
        const stopKey = 'stop-' + id;
        const stop = elements.get(stopKey) || document.createElement('button');
        stop.className = 'ghost danger batch-stop';
        stop.textContent = '停止本组 ' + pending.length + ' 项';
        stop.onclick = async () => {
          if (!(await confirmDialog('停止当前组的 ' + pending.length + ' 个未结束任务？',
            { title: '停止任务', action: '停止', danger: true }))) return;
          stop.disabled = true;
          let failed = 0;
          for (const j of pending) {
            try { await api('/api/cancel','POST',{id:j.id}); }
            catch { failed++; }
          }
          stop.disabled = false;
          if (failed) toast('批量停止失败：' + failed + ' 个任务未停止，请检查任务状态', 'error');
          refreshTasks(true);
        };
        place(stop,stopKey);
      }
      if (collapsedBatches.has(id)) continue;
    }
    for (const j of rows) {
      let row = elements.get(j.id);
      if (!row) row = taskRow(j,false);
      else if (row.dataset.done !== String(j.done) || (row.dataset.state === 'settling' && j.state !== 'settling')) {
        const fresh = taskRow(j,row.classList.contains('expanded'));
        row.replaceWith(fresh);
        if (anchor === row) anchor = fresh;
        row = fresh;
        if (row.classList.contains('expanded')) loadTaskLog(row,j.id);
      } else if (!j.clearable) updateTaskRow(row,j);
      row.dataset.done = String(j.done);
      row.dataset.state = j.state || '';
      place(row,j.id);
    }
  }
  for (const row of elements.values()) row.remove();
  const empty = $('tasks-empty');
  if (empty) {
    empty.hidden = list.children.length > 0;
    empty.textContent = jobs.length ? '当前筛选条件下没有任务，可切换上方筛选查看其他任务。' :
      '还没有任务。开始解压或压缩后，进度会显示在这里。';
  }
}
$('task-filter').onchange = () => refreshTasks(true);
$('task-more').onclick = () => {
  if (historyLimit >= 200) { toast('最多显示最近 200 条任务', 'info'); return; }
  historyLimit = Math.min(200, historyLimit + 40);
  $('task-more').title = historyLimit >= 200 ? '最多显示最近 200 条任务' : '';
  refreshTasks(true);
};

// 在途请求共享同一 Promise；仅用户主动操作登记尾随刷新，经 scheduleMonitor 排队补发
let jobsRefreshAgain = false;
function refreshTasks(fromUser = false) {
  if (jobsInFlight) {
    if (fromUser) jobsRefreshAgain = true;
    return jobsInFlightPromise;
  }
  jobsInFlight = true;
  jobsInFlightPromise = runRefreshTasks();
  return jobsInFlightPromise;
}
async function runRefreshTasks() {
  try {
    // 请求发出后才提交的新任务可能不在本次响应中，必须保留其密码重试参数。
    const tracked = [...jobParams.keys()];
    // 已缓存的可清除历史记录全部放入 since，避免超过 60 条的部分每次轮询重复全量下发
    const since = [...historyRows.keys()].slice(0, Math.min(200, historyLimit)).join(',');
    const revision = downloadRevision;
    const snapshot = activeTab === 'tasks' ? '&downloads=' + encodeURIComponent(revision) : '';
    const r = await api('/api/jobs?compact=1&limit=' + historyLimit + '&since=' + since + snapshot, 'GET', null, 20000);
    if (r.downloads && !downloadBusy && revision === downloadRevision) renderDownloads(r.downloads);
    batchTotals = r.batches || {};
    setStatus(true, '');
    const changed = new Map((r.jobs || []).map(j => [j.id,j]));
    const jobs = r.ids ? r.ids.map(id => changed.get(id) || historyRows.get(id)).filter(Boolean) : [...changed.values()];
    historyRows.clear();
    for (const j of jobs) if (j.clearable) historyRows.set(j.id,j);
    $('task-more').hidden = !r.more;
    $('task-more').title = historyLimit >= 200 ? '最多显示最近 200 条任务' : '';
    const active = jobs.filter(j => !j.done || j.state === 'settling').length;
    const badge = $('task-badge');
    badge.hidden = active === 0;
    badge.textContent = active;
    $('tasks-empty').hidden = jobs.length > 0;
    const qi = $('queue-info');
    if (qi) {
      
      const parts = [];
      if (r.max) parts.push('重任务上限 ' + r.max + ' · 当前生效 ' + (r.effectiveMax ?? r.max));
      if (r.lightMax) parts.push('轻任务并发 ' + r.lightMax);
      qi.textContent = parts.length
        ? `· ${parts.join('/')}${r.queued ? ' · 排队 ' + r.queued : ''}`
        : '';
    }
    
    const ph = $('parallel-hint');
    if (ph) {
      const activeCount = (r.running || 0) + (r.lightRunning || 0);
      const waiting = jobs.filter(j => j.passwordPrompt || j.needPassword || j.needConfirm).length;
      ph.textContent = '全局运行 ' + activeCount + ' · 列表与预检 ' + (r.syncRunning || 0) + ' · 本账号等待输入 ' + waiting;
    }
    const pl = $('parallel-limit');
    if (pl) {
      pl.disabled = cfg?.canSetParallel === false;
      pl.title = pl.disabled ? '只有飞牛管理员可以修改全局并发' : '';
    }
    if (pl && r.max) {
      if (Number(pl.value) !== r.max) {
        // 仅下拉存在该选项时赋值，否则空串被后端当成 0
        if ([...pl.options].some(o => Number(o.value) === r.max)) pl.value = String(r.max);
      }
      if (pl.dataset) pl.dataset.confirmedValue = String(r.max);
    }
    const list = $('task-list');
    // 后端只留 JOB_MAX 个任务，同步清理参数
    const liveIds = new Set(jobs.map(j => j.id));
    for (const key of tracked) if (!liveIds.has(key)) jobParams.delete(key);

    drawTaskList(list, jobs);

    for (const j of jobs) {
      if (!j.done) handleActiveJobPrompt(j);
      if (j.done && !seenJobs.has(j.id)) {
        // 等待批次收尾的任务先跳过，收尾完成后进入终态提示
        if (j.state === 'settling') continue;
        // 服务端按任务 id 封存参数，待密码/待确认任务即使首刷也要弹框，不依赖本会话 jobParams
        if (j.needPassword && !j.ok) {
          rememberJob(j.id);
          // 仅当缓存密码属于本任务包才清，否则会清空用户另一个包的密码
          const taskPath = j.path || '';
          if (!sessionPasswordPath || sessionPasswordPath === taskPath) clearSessionPassword();
          askPassword(formatUiMessage(j.error) || '重新输入该任务的密码', (pwd, encoding) => {
            submitRetryPassword(j.id, pwd, encoding);
          }, passwordModeForEndpoint(j.kind));
        } else if (j.needConfirm && !j.ok && j.errorCode !== 'unsafe_archive') {
          rememberJob(j.id);
          showSizeConfirm(j.id, j.error);
        } else if (firstTaskSync && !jobParams.has(j.id)) {
          // 仅跳过首刷时的普通历史任务提示
          rememberJob(j.id);
        } else {
          rememberJob(j.id);
          toast(j.ok ? '任务' + jobStatus(j).text + ' · ' + (j.title || j.kind) : (j.cancelled ? '任务已停止' : '任务失败：' + (j.error ? formatUiMessage(j.error) : (j.errorCode === 'unsafe_archive' ? '压缩包含不安全的路径或链接，已拦截' : '未知错误'))), j.ok ? 'success' : j.cancelled ? 'info' : 'error');
        }
      }
    }
    firstTaskSync = false;   
    return jobs;
  } catch (e) {
    setStatus(false, '任务监测连接失败: ' + e.message);
    return null;
  } finally {
    jobsInFlight = false;
    jobsInFlightPromise = null;
    if (jobsRefreshAgain) {
      jobsRefreshAgain = false;
      if (monitorRunning) scheduleMonitor(0);
      else refreshTasks();
    }
  }
}

// 密码重试由服务端按任务 id 取封存参数并新建单任务，不再依赖本会话 jobParams 或整批重提
async function submitRetryPassword(id, pwd, encoding) {
  try {
    const r = await api('/api/retry-password', 'POST', {
      id, password: pwd, passwordEncoding: encoding || ''
    });
    if (r && r.path && (!sessionPasswordPath || sessionPasswordPath === r.path)) {
      setSessionPassword(pwd, encoding || '', r.path);
    }
    // 新任务不登记 seenJobs：若密码仍错，下一次轮询仍会弹出输入框
    startMonitor();
    return r;
  } catch (e) {
    toast('重新提交密码失败：' + e.message, 'error');
    refreshTasks();
    return null;
  }
}

function retryPasswordJob(id, kind) {
  askPassword('重新输入该任务的密码', (pwd, encoding) => {
    submitRetryPassword(id, pwd, encoding);
  }, passwordModeForEndpoint(kind), null);
}

// 服务端按 id 存参数，前端重开后仍可处理，不依赖 jobParams

async function resolveSizeConfirm(id, action) {
  rememberJob(id);   // 立即登记，避免请求返回前轮询重复弹窗
  try {
    const r = await api('/api/resolve-confirm', 'POST', { id, action });
    // 继续后的新任务不登记 seenJobs，否则它首次需要密码时不会弹框
    if (action === 'continued' && r.id) { startMonitor(); }
    refreshTasks(true);
    if (action === 'cancelled') toast('已取消解压');
  } catch (e) {
    toast('处理失败：' + e.message, 'error');
  }
}
function showSizeConfirm(id, message) {
  showConfirm(message || '该任务解压体积超过上限，是否继续解压？',
    () => resolveSizeConfirm(id, 'continued'), {
      title: '体积超限提醒', action: '继续解压', cancel: '取消解压',
      hint: '体积上限不再拦截，压缩比异常和不安全路径仍会拦截；请确认磁盘空间充足。',
      onCancel: () => resolveSizeConfirm(id, 'cancelled')
    });
}

function anyActiveJobs(jobs) {
  if (!jobs) return true;   
  return jobs.some(j => !j.done || j.state === 'settling');
}
function stopMonitor() {
  monitorRunning = false;
  monitorKick = false;
  monitorScheduleGen++;
  clearTimeout(monitorTimer); monitorTimer = null;
}
function scheduleMonitor(delay) {
  monitorScheduleGen++;
  clearTimeout(monitorTimer);
  monitorTimer = setTimeout(monitorTick, delay);
}
// 空闲/后台逐级退避到5s，失败指数退避到30s，别一直空转
async function monitorTick() {
  monitorTimer = null;
  if (!monitorRunning) return;
  if (document.hidden) { scheduleMonitor(Math.max(monitorDelay, 3000)); return; }
  const gen = monitorScheduleGen;
  let jobs = null;
  try {
    jobs = await refreshTasks();
  } catch (e) {
    jobs = null;
    setStatus(false, '任务监测连接失败: ' + e.message);
  }
  if (!monitorRunning || monitorScheduleGen !== gen) return;
  if (!jobs) {
    monitorDelay = Math.min(Math.max(monitorDelay || 1200, 1200) * 2, 30000);
    scheduleMonitor(monitorDelay);
    return;
  }
  const idle = !anyActiveJobs(jobs);
  // 请求在飞期间启动过新任务：即使旧响应显示空闲，也不能停轮询。
  if (idle && activeTab !== 'tasks' && !monitorKick) { stopMonitor(); return; }
  monitorKick = false;
  monitorDelay = idle ? Math.min(monitorDelay * 2, 5000) : POLL_ACTIVE_MS;
  scheduleMonitor(monitorDelay);
}
document.addEventListener('visibilitychange', () => {
  if (!monitorRunning) return;
  if (document.hidden) {
    clearTimeout(monitorTimer);
    monitorTimer = null;
    monitorScheduleGen++;
  } else {
    monitorDelay = POLL_ACTIVE_MS;
    scheduleMonitor(300);
  }
});
function startMonitor(skipRefresh) {
  if (monitorRunning) {
    // 新任务要尽快反映，把退避定时器拨回活跃间隔
    monitorDelay = POLL_ACTIVE_MS;
    monitorKick = true;
    if (monitorTimer != null) scheduleMonitor(POLL_ACTIVE_MS);
    return;
  }
  monitorRunning = true;
  monitorDelay = POLL_ACTIVE_MS;
  if (!skipRefresh) refreshTasks();
  scheduleMonitor(monitorDelay);
}

// —— 提交幂等键：仅内存保存“结果未知”的提交，超时/断网重试同 payload 时复用，成功后清理 ——
const SUBMIT_ID_TTL_MS = 10 * 60 * 1000;
const SUBMIT_ID_MAX = 128;
const pendingSubmitIds = new Map();

function stableSubmitText(value) {
  if (value === null || typeof value !== 'object') {
    return JSON.stringify(value === undefined ? null : value);
  }
  if (Array.isArray(value)) return '[' + value.map(stableSubmitText).join(',') + ']';
  return '{' + Object.keys(value).filter(k => value[k] !== undefined).sort()
    .map(k => JSON.stringify(k) + ':' + stableSubmitText(value[k])).join(',') + '}';
}

// 只把指纹放入内存键，避免密码等 payload 原文滞留在键里。
function submitPayloadFingerprint(value) {
  const text = stableSubmitText(value);
  let h1 = 0x811c9dc5, h2 = 0x9e3779b9;
  for (let i = 0; i < text.length; i++) {
    const c = text.charCodeAt(i);
    h1 = Math.imul(h1 ^ c, 0x01000193) >>> 0;
    h2 = Math.imul(h2 ^ c, 0x85ebca6b) >>> 0;
  }
  return h1.toString(16) + h2.toString(16);
}

function newClientRequestId() {
  if (typeof crypto !== 'undefined' && crypto && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return 'req_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 12);
}

function clientRequestIdFor(endpoint, body) {
  const now = Date.now();
  for (const [k, v] of pendingSubmitIds) {
    if (now - v.ts > SUBMIT_ID_TTL_MS) pendingSubmitIds.delete(k);
  }
  const key = String(endpoint) + '|' + submitPayloadFingerprint(body);
  const hit = pendingSubmitIds.get(key);
  if (hit) return {key, id: hit.id};
  const id = newClientRequestId();
  pendingSubmitIds.set(key, {id, ts: now});
  while (pendingSubmitIds.size > SUBMIT_ID_MAX) {
    pendingSubmitIds.delete(pendingSubmitIds.keys().next().value);
  }
  return {key, id};
}

function clearClientRequestId(key) {
  pendingSubmitIds.delete(key);
}

async function startJob(endpoint, payload, title, onSubmitted) {
  const body = Object.assign({}, payload, { title });
  const submitReq = clientRequestIdFor(endpoint, body);
  body.clientRequestId = submitReq.id;
  try {
    const r = await api(endpoint, 'POST', body);
    clearClientRequestId(submitReq.key);
    if (r.id) {
      jobParams.set(r.id, { endpoint, payload: {path: payload.path}, title });
      startMonitor();  // 内部会首次 refreshTasks，勿再重复轮询
      if (typeof onSubmitted === 'function') onSubmitted();
    }
    return r.id || null;
  } catch (e) {
    if (e.needPassword) {
      clearClientRequestId(submitReq.key);
      const bindPath = (payload && (payload.path || (payload.paths && payload.paths[0]))) || '';
      if (!sessionPasswordPath || sessionPasswordPath === bindPath) clearSessionPassword();
      askPassword(e.message, (pwd, encoding) => {
        
        setSessionPassword(pwd, encoding, bindPath);
        startJob(endpoint, withPassword(payload, pwd, encoding), title, onSubmitted);
      }, passwordModeForEndpoint(endpoint), () => toast('已取消，本次任务未提交'));
      return null;
    }
    if (isUncertainSubmitError(e)) {
      // 超时/断网时服务端可能已受理，只刷新确认，绝不自动重发 POST；保留幂等键供用户重试时复用。
      toast('任务可能已进入队列，请先到任务页确认，避免重复创建', 'warning');
      try { Promise.resolve(refreshTasks()).catch(() => {}); } catch (_) {}
      return null;
    }
    clearClientRequestId(submitReq.key);
    toast('启动失败：' + (e.message || (e.errorCode === 'unsafe_archive' ? '压缩包含不安全的路径或链接，已拦截' : '')), 'error');
    return null;
  }
}

// 只认 api 层 networkError 标记或超时/断网文案（含 Safari Load failed），避免把下游 onSubmitted 抛出的 TypeError/AbortError 误判为已受理。
function isUncertainSubmitError(e) {
  if (!e || e.status || e.needPassword) return false;
  if (e.networkError === true) return true;
  return /超时|无法连接|断网|Failed to fetch|Load failed|NetworkError/i.test(String(e.message || ''));
}


// webview 恢复勾选不触发 change，故主动复位：覆盖默认关，自动重命名默认开。
$('btn-list').onclick = () => onExtractPrimary();
$('codepage').onchange = () => {
  const paths = extractSelection();
  // 批量改编码不能走单路径 /api/list，清空列表让用户重新批量解压
  if (paths.length >= 2) { invalidateListing(); return; }
  if (paths.length === 1) doList();
};


let recoveryRequest, recoveryInFlight = false, recoveryNotifyPending = false;
async function loadRecoveries(notify = false) {
  // 启动初始化与切页可能同时触发，合并为一次在途请求；后到的 notify 复用同批结果提示
  if (recoveryInFlight) {
    if (notify) recoveryNotifyPending = true;
    return;
  }
  recoveryInFlight = true;
  recoveryNotifyPending = recoveryNotifyPending || notify;
  const request = recoveryRequest = {};
  try {
    const {items = []} = await api('/api/recoveries');
    if (request !== recoveryRequest) return;
    $('recoveries').hidden = !items.length;
    const list = $('restore-list');
    list.replaceChildren();
    for (const item of items) {
      const btn = document.createElement('button');
      btn.className = 'ghost';
      btn.textContent = '核对 ' + item.count + ' 个旧文件 · ' + item.folder;
      btn.onclick = () => showConfirm('原位置已有文件时将另存为“.恢复”副本。\n' +
        (item.count > item.paths.length ? '仅列前 20 项，将恢复全部 ' + item.count + ' 项。\n' : '') +
        item.paths.join('\n'), async () => {
          btn.disabled = true;
          try {
            const r = await api('/api/recover','POST',{id:item.id},120000);
            showAlert('已恢复 ' + r.paths.length + ' 个旧文件',r.paths.slice(0,100).join('\n'));
          } catch (e) { showAlert('恢复未完成', e.message); }
          finally { loadRecoveries(); }
        }, { title: '核对恢复清单', action: '恢复旧文件' });
      list.appendChild(btn);
    }
    if (items.length && (notify || recoveryNotifyPending)) toast('发现待恢复的旧文件，请在任务页核对');
  } catch (e) { toast('无法检查待恢复文件: ' + e.message, 'warning'); }
  finally { recoveryInFlight = false; recoveryNotifyPending = false; }
}
