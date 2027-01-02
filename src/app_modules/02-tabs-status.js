// —— 职责：标签页切换与服务状态轮询 ——
let activeTab = 'extract';
let startupPath = new URLSearchParams(location.search).get('path');
const allTabs = () => [...document.querySelectorAll('.tab')];
function showTab(name) {
  const changed = activeTab !== name;
  if (changed && !cfg) document.documentElement.dataset.startupTab = name;
  if (changed && activeTab === 'extract') {
    startupPath = null;
    clearAutoStartPending();
  }
  if (changed && activeTab === 'tasks' && name !== 'tasks' && typeof clearDownloadPoll === 'function') {
    clearDownloadPoll();
  }
  activeTab = name;
  const tabs = allTabs();
  for (const t of tabs) {
    const on = t.dataset.tab === name;
    t.classList.toggle('active', on);
    t.setAttribute('aria-selected', on ? 'true' : 'false');
    t.tabIndex = on ? 0 : -1;  
  }
  for (const p of document.querySelectorAll('.panel')) {
    const on = p.id === 'panel-' + name;
    p.hidden = !on;
    p.setAttribute('aria-hidden', on ? 'false' : 'true');
  }
  const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (changed) document.body.scrollTo({ top: 0, behavior: reduce ? 'auto' : 'smooth' });
  if (!cfg) return;
  if (name === 'settings') { loadVault(); loadAuthorizations(); }
  else if (changed) maskVaultPasswords();
  if (name === 'tasks') {
    startMonitor(); loadRecoveries(); refreshDownloads();
    if (typeof scheduleDownloadPoll === 'function') scheduleDownloadPoll();
  }
  // 离开任务页后，monitorTick 在空闲时自行停止。
}
for (const t of document.querySelectorAll('.tab')) {
  t.onclick = () => showTab(t.dataset.tab);
  
  t.addEventListener('keydown', (e) => {
    const tabs = allTabs();
    const i = tabs.indexOf(t);
    let next = null;
    if (e.key === 'ArrowRight') next = tabs[(i + 1) % tabs.length];
    else if (e.key === 'ArrowLeft') next = tabs[(i + tabs.length - 1) % tabs.length];
    else if (e.key === 'Home') next = tabs[0];
    else if (e.key === 'End') next = tabs[tabs.length - 1];
    if (!next) return;
    e.preventDefault();
    showTab(next.dataset.tab);
    next.focus();
  });
}


let statusMsg = '';
function setStatus(ok, text) {
  const el = $('conn-status');
  if (!el) return;
  statusMsg = ok ? '' : (text || '连接失败');
  el.hidden = !statusMsg;
  el.textContent = statusMsg;
}
// 服务状态并入任务轮询（monitorTick）：任务页/监控期间每轮 /api/jobs 的结果已能反映连接状态，
// 不再另跑 3s 一次的 /api/ping 定时器，避免两条轮询并存与慢网堆叠。
window.addEventListener('pagehide', () => {
  if (!document.persisted) stopMonitor();
});
window.addEventListener('pageshow', (e) => {
  if (e.persisted && cfg) startMonitor();
});
