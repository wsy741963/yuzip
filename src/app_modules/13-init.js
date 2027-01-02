// —— 职责：事件绑定与初始化 ——
$('open-path').addEventListener('input', invalidateListing);
$('open-path').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); onExtractPrimary(); }
});

// 点背景关闭复用 03-modal.js 的 MODAL_IDS，避免两处硬编码清单漂移；密码框除外——
// 密码流程必须用取消按钮明确退出，背景误触不应丢弃输入。
for (const id of MODAL_IDS) {
  if (id === 'pwd-modal') continue;
  $(id).addEventListener('mousedown', (e) => {
    if (e.target !== $(id)) return;
    if (id === 'alert-modal') $('alert-ok').click();
    else if (id === 'vault-edit-modal') closeVaultEdit();
    else if (id === 'backup-modal') $('backup-cancel').click();
    else if (id === 'size-confirm-modal') $('size-confirm-cancel').click();
    else if (id === 'download-history-modal') $('download-history-cancel').click();
    else $('browse-cancel').click();
  });
}


// 悬浮说明按视口夹取位置，支持触屏点按开关、键盘 Esc 关闭与读屏关联。
const helpButtons = [...document.querySelectorAll('.help')];
const closeHelpTips = (except) => {
  for (const other of helpButtons) {
    if (other === except) continue;
    other.classList.remove('help-open');
    other.setAttribute('aria-expanded', 'false');
  }
};
for (const [index, btn] of helpButtons.entries()) {
  const pop = btn.querySelector('.help-pop');
  pop.id = 'help-tip-' + (index + 1);
  btn.setAttribute('aria-describedby', pop.id);
  btn.setAttribute('aria-expanded', 'false');
  const place = () => {
    pop.style.visibility = 'hidden';
    pop.style.display = 'block';
    const r = btn.getBoundingClientRect(), w = pop.offsetWidth, h = pop.offsetHeight, pad = 12;
    const left = Math.max(pad, Math.min(r.left + r.width / 2 - w / 2, innerWidth - w - pad));
    const above = r.top - h - 10;
    const top = above >= pad ? above : Math.min(r.bottom + 10, innerHeight - h - pad);
    pop.style.left = left + 'px';
    pop.style.top = Math.max(pad, top) + 'px';
    pop.style.visibility = '';
    pop.style.display = '';
  };
  btn.addEventListener('mouseenter', place);
  btn.addEventListener('focus', () => { place(); btn.setAttribute('aria-expanded', 'true'); });
  btn.addEventListener('blur', () => {
    if (!btn.classList.contains('help-open')) btn.setAttribute('aria-expanded', 'false');
  });
  btn.addEventListener('click', e => {
    e.stopPropagation();
    const open = !btn.classList.contains('help-open');
    closeHelpTips(btn);
    btn.classList.toggle('help-open', open);
    btn.setAttribute('aria-expanded', String(open));
    if (open) place();
  });
  btn.addEventListener('keydown', e => {
    if (e.key === 'Escape' && (btn.classList.contains('help-open') || getComputedStyle(pop).display === 'block')) {
      e.preventDefault();
      e.stopPropagation();
      closeHelpTips();
      btn.blur();
    }
  });
}
document.addEventListener('click', () => closeHelpTips());
window.addEventListener('resize', () => closeHelpTips());

try {
  const lang = (navigator.language || '').toLowerCase();
  if (!lang.startsWith('zh')) document.title = 'YuZip';
} catch (e) {  }

// 业务控件只在本次网关配置通过校验、下拉和一次性选项就绪后解锁。
const accountSections = document.querySelectorAll('#panel-extract, #panel-create, #panel-tasks, #panel-settings .card');
function lockAccountSections(locked) {
  for (const section of accountSections) {
    section.toggleAttribute('inert', locked);
    section.setAttribute('aria-busy', String(locked));
  }
}
// 兼容尚不支持 inert 的旧版内嵌浏览器。
if (!('inert' in HTMLElement.prototype)) {
  for (const type of ['click', 'keydown', 'beforeinput', 'change', 'focusin']) {
    document.addEventListener(type, event => {
      if (!event.target.closest?.('[inert]')) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      if (type === 'focusin') event.target.blur();
    }, true);
  }
}

async function initializeAccount(request) {
  const status = $('config-status');
  const retry = $('config-retry');
  retry.hidden = true;
  status.classList.add('pending');
  $('config-message').textContent = startupPath ? '正在读取设置，随后打开压缩包…' : '正在读取当前账号设置…';
  try {
    const {config, error, redirecting} = await request;
    if (redirecting) return;
    if (error) throw Error(error);
    applyConfig(config);
    renderSettingsForm();
    resetOnceOptions();
    loadDefaults();
    restoreFolds();
  } catch (error) {
    cfg = null;
    $('config-message').textContent = '加载设置失败，文件操作已暂停。' + error.message;
    status.classList.remove('pending');
    retry.hidden = false;
    return;
  }
  status.hidden = true;
  lockAccountSections(false);
  loadRecoveries(true);
  if (activeTab === 'settings') { loadVault(); loadAuthorizations(); }
  else if (!startupPath) {
    // 空闲时预热设置页的密码库与授权状态，避免与首屏文件列表、后台任务恢复抢占请求。
    const preheat = () => {
      if (activeTab !== 'settings') { loadVault(true); loadAuthorizations(true); }
    };
    if (window.requestIdleCallback) requestIdleCallback(preheat, {timeout: 1500});
    else setTimeout(preheat, 200);
  }
  // 文件关联优先，避免恢复后台任务抢走焦点、打断仍在等待授权的打开操作。
  initFromUrl();
  if (activeTab === 'tasks') { startMonitor(); refreshDownloads(); }
  else resumeBackgroundJobs();
}

lockAccountSections(true);
const restoredTab = document.documentElement.dataset.startupTab;
if (restoredTab) {
  startupPath = null;
  showTab(restoredTab);
}
restoreFolds();
renderSources();
renderExtractChips();
$('config-retry').onclick = () => initializeAccount(window.loadStartupConfig());
const startupConfigRequest = window.startupConfig;
delete window.startupConfig;
const accountStartup = Promise.resolve().then(() => initializeAccount(startupConfigRequest));
accountStartup.then(() => {
  // 成功或已展示「加载设置失败」错误 UI 的拒绝都清除启动遮罩，避免后续普通报错覆盖错误提示。
  delete document.documentElement.dataset.starting;
}, (error) => {
  // 未预期的初始化异常先保留标记让 startupFailed 兜底接管，再异步抛出触发 window error。
  setTimeout(() => { throw error; }, 0);
  setTimeout(() => { delete document.documentElement.dataset.starting; }, 1000);
});
