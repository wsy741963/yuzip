// —— 职责：toast、弹窗焦点陷阱与文本复制 ——
let toastTimer = null;
function toast(msg, type = 'info') {
  const el = $('toast');
  const kind = ['info', 'success', 'warning', 'error'].includes(type) ? type : 'info';
  el.textContent = msg;
  el.dataset.type = kind;
  el.setAttribute('role', kind === 'error' || kind === 'warning' ? 'alert' : 'status');
  el.hidden = false;
  el.title = '点击关闭提示（也可按 Esc）';
  clearTimeout(toastTimer);
  const delay = kind === 'error' ? 6000 : kind === 'warning' ? 5000 : 3600;
  toastTimer = setTimeout(() => { el.hidden = true; }, delay);
}
$('toast').addEventListener('click', () => {
  clearTimeout(toastTimer);
  $('toast').hidden = true;
});
// 值快照只存内存，避免密码经 dataset 落进 DOM 属性
const fieldErrorValues = new WeakMap();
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
  const ids = (input.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
  if (!ids.includes(err.id)) ids.push(err.id);
  input.setAttribute('aria-describedby', ids.join(' '));
  fieldErrorValues.set(input, input.value ?? '');
  if (!input.dataset.fieldErrorBound) {
    input.addEventListener('input', () => clearFieldError(input));
    input.addEventListener('change', () => {
      if (input.value !== fieldErrorValues.get(input)) clearFieldError(input);
    });
    input.dataset.fieldErrorBound = '1';
  }
}
function clearFieldError(input) {
  if (!input) return;
  fieldErrorValues.delete(input);
  const id = (input.id || 'field') + '-error';
  input.removeAttribute('aria-invalid');
  const ids = (input.getAttribute('aria-describedby') || '').split(/\s+/).filter(token => token && token !== id);
  if (ids.length) input.setAttribute('aria-describedby', ids.join(' '));
  else input.removeAttribute('aria-describedby');
  const anchor = input.closest('.pwd-field') || input;
  const next = anchor.nextElementSibling;
  if (next && next.classList.contains('field-error')) next.remove();
}

// 弹窗回调队列：同一时刻只处理一项，结束后再取下一项
function createCallbackQueue(deliver) {
  const items = [];
  const cooldownMs = 250;
  let busy = false;
  let finish = null;
  let current = null;
  let pumpTimer = null;
  let cooldownUntil = 0;
  function pump() {
    if (busy || !items.length) return;
    // 关闭上一条后的短冷却内不弹出下一条，避免双击第二击落到新弹窗确认键上。
    const wait = cooldownUntil - Date.now();
    if (wait > 0) {
      if (pumpTimer == null) pumpTimer = setTimeout(() => { pumpTimer = null; pump(); }, wait);
      return;
    }
    busy = true;
    const item = items.shift();
    current = item;
    finish = () => {
      if (!busy) return;
      busy = false;
      cooldownUntil = Date.now() + cooldownMs;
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
const modalStack = [];
let modalZSeq = 1000;
function isModalElementVisible(el) {
  if (!el || el.hidden) return false;
  if (typeof document.contains === 'function' && !document.contains(el)) return false;
  if (el.closest && el.closest('[hidden]')) return false;
  return true;
}
function topModalEntry() {
  for (let i = modalStack.length - 1; i >= 0; i--) {
    if (isModalElementVisible(modalStack[i].el)) return modalStack[i];
  }
  return null;
}
function anyModalOpen() {
  return !!topModalEntry();
}
function openModal(id, focusSelector) {
  const el = $(id);
  if (!el) return;
  const idx = modalStack.findIndex(item => item.el === el);
  const trigger = idx >= 0 ? modalStack[idx].trigger : document.activeElement;
  if (idx >= 0) modalStack.splice(idx, 1);
  modalStack.push({ id, el, trigger });
  el.hidden = false;
  // 单调递增 z-index 保证后开或重新置顶的弹窗始终在最上层
  el.style.zIndex = String(++modalZSeq);
  document.body.style.overflow = 'hidden';
  document.querySelector('.app')?.setAttribute('inert', '');
  const box = el.querySelector('.modal-box');
  if (box) { box.tabIndex = -1; box.scrollTop = 0; }
  const target = (focusSelector && el.querySelector(focusSelector)) ||
    el.querySelector('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled])');
  if (target) setTimeout(() => { if (topModalEntry()?.el === el) target.focus(); }, 0);
}
function restoreModalFocus(closedEntry, wasTop) {
  const top = topModalEntry();
  if (!top) {
    document.body.style.overflow = '';
    document.querySelector('.app')?.removeAttribute('inert');
  }
  if (!wasTop) return;
  const trigger = closedEntry.trigger;
  // 延迟到当前按键事件结束再归还焦点，避免回车关闭弹窗后同一次回车又激活触发按钮重开弹窗。
  setTimeout(() => {
    const currentTop = topModalEntry();
    if (!currentTop) {
      if (isModalElementVisible(trigger) && typeof trigger.focus === 'function') trigger.focus();
      return;
    }
    if (isModalElementVisible(trigger) && currentTop.el.contains && currentTop.el.contains(trigger)) {
      trigger.focus();
      return;
    }
    const next = currentTop.el.querySelector('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled])') || currentTop.el.querySelector('.modal-box');
    if (next) next.focus();
  }, 0);
}
function closeModal(id) {
  const el = $(id);
  if (!el) return;
  const idx = modalStack.findIndex(item => item.el === el || item.id === id);
  const wasTop = idx >= 0 && idx === modalStack.length - 1;
  const entry = idx >= 0 ? modalStack[idx] : { id, el, trigger: null };
  if (idx >= 0) modalStack.splice(idx, 1);
  el.hidden = true;
  restoreModalFocus(entry, wasTop);
}

document.addEventListener('keydown', (e) => {
  const entry = topModalEntry();
  if (!entry) {
    if (e.key === 'Escape' && !$('toast').hidden) $('toast').hidden = true;
    return;
  }
  const topId = entry.id;
  const box = entry.el.querySelector('.modal-box');
  if (e.key === 'Escape') {
    e.preventDefault();
    if (topId === 'alert-modal') $('alert-ok').click();
    else if (topId === 'pwd-modal') closePrompt();
    else if (topId === 'vault-edit-modal') closeVaultEdit();
    else if (topId === 'backup-modal') $('backup-cancel').click();
    else if (topId === 'size-confirm-modal') $('size-confirm-cancel').click();
    else if (topId === 'download-history-modal') $('download-history-cancel').click();
    else if (topId === 'browse-modal') closeBrowseModal();
    else closeModal(topId);
    return;
  }
  if (e.key !== 'Tab' || !box) return;
  const focusable = [...box.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])')]
    .filter(el => el.offsetParent !== null && !el.hidden && !el.closest('[hidden]'));
  if (!focusable.length) { e.preventDefault(); box.focus(); return; }
  const first = focusable[0], last = focusable[focusable.length - 1];
  if (!focusable.includes(document.activeElement)) {
    e.preventDefault();
    (e.shiftKey ? last : first).focus();
  } else if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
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
