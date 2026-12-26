// —— 职责：toast、弹窗焦点陷阱与文本复制 ——
let toastTimer = null;
function toast(msg, type = 'info') {
  const el = $('toast');
  const kind = ['info', 'success', 'warning', 'error'].includes(type) ? type : 'info';
  el.textContent = msg;
  el.dataset.type = kind;
  el.setAttribute('role', kind === 'error' || kind === 'warning' ? 'alert' : 'status');
  el.hidden = false;
  clearTimeout(toastTimer);
  const delay = kind === 'error' ? 6000 : kind === 'warning' ? 5000 : 3600;
  toastTimer = setTimeout(() => { el.hidden = true; }, delay);
}
$('toast').addEventListener('click', () => {
  clearTimeout(toastTimer);
  $('toast').hidden = true;
});
function setFieldError(input, message) {
  if (!input) return;
  clearFieldError(input);
  input.setAttribute('aria-invalid', 'true');
  const err = document.createElement('p');
  err.className = 'field-error';
  err.id = (input.id || 'field') + '-error';
  err.textContent = message;
  const anchor = input.closest('.pwd-field') || input;
  anchor.insertAdjacentElement('afterend', err);
  input.setAttribute('aria-describedby', err.id);
  if (!input.dataset.fieldErrorBound) {
    input.addEventListener('input', () => clearFieldError(input));
    input.dataset.fieldErrorBound = '1';
  }
}
function clearFieldError(input) {
  if (!input) return;
  const id = (input.id || 'field') + '-error';
  input.removeAttribute('aria-invalid');
  if (input.getAttribute('aria-describedby') === id) input.removeAttribute('aria-describedby');
  const anchor = input.closest('.pwd-field') || input;
  const next = anchor.nextElementSibling;
  if (next && next.classList.contains('field-error')) next.remove();
}

// 弹窗回调队列：同一时刻只处理一项，结束后再取下一项
function createCallbackQueue(deliver) {
  const items = [];
  let busy = false;
  let finish = null;
  let current = null;
  function pump() {
    if (busy || !items.length) return;
    busy = true;
    const item = items.shift();
    current = item;
    finish = () => {
      if (!busy) return;
      busy = false;
      finish = null;
      current = null;
      pump();
    };
    deliver(item, finish);
  }
  return {
    push(item) { items.push(item); pump(); },
    finish() { if (finish) finish(); },
    get current() { return current; },
  };
}


const MODAL_IDS = ['alert-modal', 'pwd-modal', 'vault-edit-modal', 'backup-modal', 'browse-modal', 'size-confirm-modal', 'download-history-modal'];
let modalTrigger = null;
function anyModalOpen() {
  return MODAL_IDS.some(id => !$(id).hidden);
}
function openModal(id, focusSelector) {
  if (!anyModalOpen()) modalTrigger = document.activeElement;
  $(id).hidden = false;
  document.body.style.overflow = 'hidden';
  const target = (focusSelector && $(id).querySelector(focusSelector)) ||
    $(id).querySelector('button:not([disabled]), input:not([disabled]), select:not([disabled])');
  if (target) setTimeout(() => target.focus(), 0);
}
function restoreModalFocus() {
  if (anyModalOpen()) return;
  document.body.style.overflow = '';
  const trigger = modalTrigger;
  modalTrigger = null;
  if (!trigger || typeof trigger.focus !== 'function') return;
  // 延迟到当前按键事件结束再归还焦点，避免回车关闭弹窗后同一次回车又激活触发按钮重开弹窗。
  setTimeout(() => { if (!anyModalOpen()) trigger.focus(); }, 0);
}
function closeModal(id) {
  $(id).hidden = true;
  restoreModalFocus();
}

document.addEventListener('keydown', (e) => {
  const open = [...document.querySelectorAll('.modal')].filter(el => !el.hidden).map(el => el.id);
  if (!open.length) return;
  const box = $(open[open.length - 1]).querySelector('.modal-box');
  if (e.key === 'Escape') {
    e.preventDefault();
    if (open[open.length - 1] === 'alert-modal') $('alert-ok').click();
    else if (open[open.length - 1] === 'pwd-modal') closePrompt();
    else if (open[open.length - 1] === 'vault-edit-modal') closeVaultEdit();
    else if (open[open.length - 1] === 'backup-modal') $('backup-cancel').click();
    else if (open[open.length - 1] === 'size-confirm-modal') $('size-confirm-cancel').click();
    else if (open[open.length - 1] === 'download-history-modal') $('download-history-cancel').click();
    else closeBrowseModal();
    return;
  }
  if (e.key !== 'Tab' || !box) return;
  const focusable = [...box.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])')]
    .filter(el => el.offsetParent !== null);
  if (!focusable.length) return;
  const first = focusable[0], last = focusable[focusable.length - 1];
  if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
});

// iframe 中 Clipboard API 常被禁用，故回退 textarea
function copyText(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(text).catch(() => legacyCopy(text));
  }
  return legacyCopy(text);
}
function legacyCopy(text) {
  return new Promise((resolve, reject) => {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.cssText = 'position:fixed;left:-9999px;top:0';
    document.body.appendChild(ta);
    ta.focus(); ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
    document.body.removeChild(ta);
    ok ? resolve() : reject(new Error('copy failed'));
  });
}
