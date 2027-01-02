// —— 职责：密码库读取、渲染与增删改 ——
const vaultGuard = createStaleGuard();
function invalidateVault() { vaultGuard.invalidate(); vaultLoaded = false; vaultPromise = null; }

function reloadVault() { invalidateVault(); return loadVault(); }
function loadVault(quiet = false) {
  if (vaultLoaded) return Promise.resolve();
  if (vaultPromise) {
    if (!quiet) vaultPromise.reportError = true;
    return vaultPromise;
  }
  const seq = vaultGuard.next();
  const promise = api('/api/vault', 'POST', { action: 'list' }).then((r) => {
    if (!vaultGuard.isCurrent(seq)) return;
    vault = r.items || [];
    $('vault-count').textContent = vault.length + " / " + (r.capacity || 200);
    renderVault();
    vaultLoaded = true;
    updateFoldSummaries();
  }).catch((e) => {
    if (!vaultGuard.isCurrent(seq)) return;
    vaultLoaded = false;
    if (promise.reportError || !quiet) toast('密码库读取失败: ' + e.message);
  }).finally(() => {
    if (vaultGuard.isCurrent(seq)) vaultPromise = null;
  });
  promise.reportError = !quiet;
  vaultPromise = promise;
  return promise;
}
function maskVaultPasswords() {
  for (const row of document.querySelectorAll('#vault-list .vault-row')) {
    if (row._maskPassword) row._maskPassword();
  }
  for (const pw of document.querySelectorAll('#vault-list .vault-pw')) pw.textContent = '••••••';
}
function renderVault() {
  const box = $('vault-list');
  for (const row of box.querySelectorAll('.vault-row')) row._maskPassword?.();
  box.innerHTML = '';
  if (!vault.length) {
    box.innerHTML = '<p class="muted empty">还没有保存的密码。保存后可在密码弹窗中选用。</p>';
    return;
  }
  const query = $('vault-search').value.trim().toLowerCase();
  let shown = 0;
  for (const v of vault) {
    if (!(v.label || '未命名').toLowerCase().includes(query)) continue;
    shown++;
    const row = document.createElement('div');
    row.className = 'vault-row';
    const name = document.createElement('span');
    name.className = 'vault-name';
    name.textContent = v.label || '未命名';
    const pw = document.createElement('span');
    pw.className = 'vault-pw muted';
    pw.textContent = '••••••';
    const eye = document.createElement('button');
    eye.className = 'ghost'; eye.type = 'button'; eye.textContent = '显示'; eye.title = '显示/隐藏';
    let revealTimer = null, revealToken = 0;
    const hidePassword = () => {
      revealToken++;
      clearTimeout(revealTimer); revealTimer = null;
      pw.textContent = '••••••'; eye.textContent = '显示'; eye.setAttribute('aria-pressed', 'false');
    };
    eye.setAttribute('aria-pressed', 'false');
    eye.setAttribute('aria-label', (v.label || '未命名') + '：显示或隐藏密码');
    eye.onclick = async () => {
      if (eye.disabled) return;
      if (pw.textContent !== '••••••') { hidePassword(); return; }
      const token = ++revealToken;
      eye.disabled = true;
      eye.textContent = '读取中…';
      try {
        const r = await api('/api/vault', 'POST', {action:'reveal', id:v.id});
        if (token !== revealToken || activeTab !== 'settings' || document.hidden || !pw.isConnected) return;
        clearTimeout(revealTimer);
        pw.textContent = r.password;
        eye.textContent = '隐藏';
        eye.setAttribute('aria-pressed', 'true');
        revealTimer = setTimeout(hidePassword, 15000);
      } catch (e) {
        if (token === revealToken) toast('读取密码失败: ' + e.message, 'error');
      } finally {
        // 单个眼睛按钮在请求期间禁用，不会并发新请求；切页/遮罩打断后也要复位按钮。
        eye.disabled = false;
        eye.textContent = pw.textContent === '••••••' ? '显示' : '隐藏';
      }
    };
    row._maskPassword = hidePassword;
    const edit = document.createElement('button');
    edit.className = 'ghost'; edit.textContent = '修改'; edit.title = '修改';
    edit.onclick = () => openVaultEdit(v, edit);
    const del = document.createElement('button');
    del.className = 'ghost danger'; del.textContent = '删除'; del.title = '删除';
    del.onclick = () => showConfirm('删除「' + name.textContent + '」？删除后不可恢复。', async () => {
      try { await api('/api/vault', 'POST', { action: 'delete', id: v.id }); await reloadVault(); toast('已删除', 'success'); }
      catch (e) { toast('删除失败: ' + e.message, 'error'); }
    }, { title: '删除密码', action: '删除', danger: true });
    const main = document.createElement('div');
    main.className = 'vault-main';
    const enc = passwordEncodingValue(v.encoding);
    if (enc) {
      const badge = document.createElement('span');
      badge.className = 'vault-enc';
      badge.textContent = passwordEncodingLabel(v.encoding);
      badge.title = '密码编码 ' + passwordEncodingLabel(v.encoding);
      main.append(name, badge, pw);
    } else {
      main.append(name, pw);
    }
    const actions = document.createElement('div');
    actions.className = 'vault-actions';
    actions.append(eye, edit, del);
    row.append(main, actions);
    box.appendChild(row);
  }
  if (!shown) {
    const empty = document.createElement('p');
    empty.className = 'muted empty';
    empty.textContent = '没有匹配「' + $('vault-search').value.trim() + '」的密码条目';
    box.appendChild(empty);
  }
}

function vaultTimeLabel() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
    ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
}
async function savePassword(password, label, encoding = '') {
  try {
    const payload = { action: 'save', password, label };
    if (encoding) payload.encoding = encoding;
    const r = await api('/api/vault', 'POST', payload);
    await reloadVault();
    return r;
  } catch (e) {
    toast('保存密码失败: ' + e.message, 'error');
    return null;
  }
}
let editingVaultId = null;
async function openVaultEdit(v, trigger) {
  const id = v.id;
  if (trigger?.disabled) return;
  if (trigger) { trigger.disabled = true; trigger.textContent = '读取中…'; }
  try {
    const r = await api('/api/vault', 'POST', {action:'reveal', id});
    if (activeTab !== 'settings' || document.hidden) return;
    editingVaultId = id;
    clearFieldError($('vault-edit-pass'));
    $('vault-edit-pass').value = r.password;
    syncPasswordClear($('vault-edit-pass'), $('vault-edit-pass-clear'));
    $('vault-edit-label').value = v.label || '';
    syncPasswordVisibility($('vault-edit-pass'), $('vault-edit-pass-show'), false);
    openModal('vault-edit-modal', '#vault-edit-pass');
  } catch (e) { toast('读取密码失败: ' + e.message, 'error'); }
  finally {
    if (trigger?.isConnected !== false && trigger) {
      trigger.disabled = false;
      trigger.textContent = '修改';
    }
  }
}
function closeVaultEdit() {
  closeModal('vault-edit-modal');
  editingVaultId = null;
  $('vault-edit-pass').value = '';
  syncPasswordClear($('vault-edit-pass'), $('vault-edit-pass-clear'));
  $('vault-edit-label').value = '';
  syncPasswordVisibility($('vault-edit-pass'), $('vault-edit-pass-show'), false);
}
$('vault-edit-cancel').onclick = closeVaultEdit;
let vaultEditSaving = false;
$('vault-edit-save').onclick = async () => {
  if (vaultEditSaving) return;
  const password = $('vault-edit-pass').value;
  if (!password) { setFieldError($('vault-edit-pass'), '请输入密码'); $('vault-edit-pass').focus(); toast('请输入密码', 'error'); return; }
  if (!editingVaultId) return;
  vaultEditSaving = true;
  $('vault-edit-save').disabled = true;
  $('vault-edit-save').textContent = '保存中…';
  try {
    await api('/api/vault', 'POST', { action: 'update', id: editingVaultId,
      password, label: $('vault-edit-label').value.trim() });
    closeVaultEdit();
    await reloadVault();
    toast('已修改', 'success');
  } catch (e) { toast('修改失败: ' + e.message, 'error'); }
  finally {
    vaultEditSaving = false;
    $('vault-edit-save').disabled = false;
    $('vault-edit-save').textContent = '保存';
  }
};
$('vault-edit-pass').onkeydown = (e) => {
  if (e.key === 'Enter' && !passwordImeBlocking(e, $('vault-edit-pass'))) {
    e.preventDefault();
    $('vault-edit-save').click();
  }
};

let vaultAdding = false;
$('btn-vault-add').onclick = async () => {
  if (vaultAdding) return;
  const pw = $('vault-pass').value;
  if (!pw) { setFieldError($('vault-pass'), '请输入要保存的密码'); $('vault-pass').focus(); toast('请输入密码', 'warning'); return; }
  vaultAdding = true;
  $('btn-vault-add').disabled = true;
  $('btn-vault-add').textContent = '保存中…';
  try {
    if (await savePassword(pw, $('vault-label').value.trim() || vaultTimeLabel())) {
      toast('已保存到密码库', 'success');
      $('vault-pass').value = '';
      syncPasswordClear($('vault-pass'), $('vault-pass-clear'));
      $('vault-label').value = '';
      syncPasswordVisibility($('vault-pass'), $('vault-pass-show'), false);
    }
  } finally {
    vaultAdding = false;
    $('btn-vault-add').disabled = false;
    $('btn-vault-add').textContent = '保存';
  }
};
$('vault-pass').onkeydown = (e) => {
  if (e.key === 'Enter' && !passwordImeBlocking(e, $('vault-pass'))) {
    e.preventDefault();
    $('btn-vault-add').click();
  }
};

$('vault-search').oninput = (() => {
  let t = null;
  return () => { clearTimeout(t); t = setTimeout(renderVault, 150); };
})();
document.addEventListener('visibilitychange', () => { if (document.hidden) maskVaultPasswords(); });

// 备份只在浏览器中加解密。文件中保留格式版本、盐及随机 IV。
let vaultBackupBusy = false;
async function vaultBackup(file) {
  if (vaultBackupBusy) return;
  if (!window.crypto?.subtle) return toast('请通过 HTTPS 使用加密备份', 'warning');
  if (!file && !vault.length) return toast('密码库为空', 'info');
  if (file && file.size > 4 * 1024 * 1024) return toast('备份文件过大（上限 4 MB）', 'warning');
  const password = await backupPassphrase(!file);
  if (!password) return;
  vaultBackupBusy = true;
  const exportBtn = $('vault-export'), importBtn = $('vault-import');
  exportBtn.disabled = true; importBtn.disabled = true;
  exportBtn.textContent = file ? '导出' : '正在导出…';
  importBtn.textContent = file ? '正在导入…' : '导入';
  const utf = new TextEncoder();
  const encode = bytes => {
    let s = '';
    for (const b of new Uint8Array(bytes)) s += String.fromCharCode(b);
    return btoa(s);
  };
  const decode = text => Uint8Array.from(atob(text), c => c.charCodeAt(0));
  try {
    const backup = file ? JSON.parse(await file.text()) : null;
    if (file && backup?.format !== 'YuZip-1') throw Error('备份格式不匹配');
    const salt = file ? decode(backup.salt) : crypto.getRandomValues(new Uint8Array(16));
    const iv = file ? decode(backup.iv) : crypto.getRandomValues(new Uint8Array(12));
    const base = await crypto.subtle.importKey('raw', utf.encode(password), 'PBKDF2', false, ['deriveKey']);
    const key = await crypto.subtle.deriveKey({name:'PBKDF2', salt, iterations:600000, hash:'SHA-256'},
      base, {name:'AES-GCM', length:256}, false, ['encrypt','decrypt']);
    const params = {name:'AES-GCM', iv};
    if (file) {
      const data = await crypto.subtle.decrypt(params, key, decode(backup.data));
      const items = JSON.parse(new TextDecoder().decode(data));
      if (!Array.isArray(items)) throw Error('备份内容格式不正确');
      if (!(await confirmDialog('合并导入 ' + items.length + ' 条记录？相同密码与编码保留当前备注。',
        { title: '导入密码库', action: '导入' }))) return;
      await api('/api/vault','POST',{action:'import',items});
      await reloadVault();
      toast('导入完成', 'success');
    } else {
      const items = [];
      for (const v of vault) {
        const r = await api('/api/vault','POST',{action:'reveal',id:v.id});
        items.push({label:v.label,password:r.password,encoding:v.encoding});
      }
      const data = await crypto.subtle.encrypt(params,key,utf.encode(JSON.stringify(items)));
      const blob = new Blob([JSON.stringify({format:'YuZip-1',salt:encode(salt),iv:encode(iv),data:encode(data)})]);
      const a = document.createElement('a');
      const blobUrl = URL.createObjectURL(blob);
      a.href = blobUrl; a.download = 'YuZip-vault.json';
      document.body.appendChild(a);
      try { a.click(); } finally { a.remove(); }
      setTimeout(() => URL.revokeObjectURL(blobUrl), 30000);
      toast('密码库备份已导出', 'success');
    }
  } catch(e) { toast('备份操作失败，请核对密码和文件。' + e.message, 'error'); }
  finally {
    vaultBackupBusy = false;
    exportBtn.disabled = false; importBtn.disabled = false;
    exportBtn.textContent = '导出'; importBtn.textContent = '导入';
  }
}
let backupResolve = null;
function settleBackup(ok) {
  if (!backupResolve) return;
  const input = $('backup-pass');
  const value = ok ? input.value : '';
  clearFieldError(input);
  if (ok && value.length < 10) {
    setFieldError(input, '备份密码至少需要 10 个字符');
    toast('备份密码至少 10 个字符', 'warning');
    input.focus();
    return;
  }
  closeModal('backup-modal');
  input.value = '';
  syncPasswordVisibility(input, $('backup-pass-show'), false);
  const resolve = backupResolve;
  backupResolve = null;
  resolve(value);
}
$('backup-ok').onclick = () => settleBackup(true);
$('backup-cancel').onclick = () => settleBackup(false);
function backupPassphrase(saving) {
  return new Promise(resolve => {
    if (backupResolve) { const prev = backupResolve; backupResolve = null; prev(''); }
    backupResolve = resolve;
    $('backup-title').textContent = saving ? '设置备份密码' : '输入备份密码';
    $('backup-hint').textContent = saving ? '至少 10 个字符，请妥善保存。' : '请输入导出密码库时设置的备份密码。';
    $('backup-ok').textContent = saving ? '导出密码库' : '导入密码库';
    const input = $('backup-pass');
    input.value = '';
    input.placeholder = saving ? '至少 10 个字符' : '备份密码';
    syncPasswordVisibility(input, $('backup-pass-show'), false);
    openModal('backup-modal', '#backup-pass');
  });
}
$('vault-export').onclick = () => vaultBackup();
$('vault-import').onclick = () => $('vault-file').click();
$('vault-file').onchange = e => {
  const file = e.target.files[0];
  if (file) vaultBackup(file);
  e.target.value = '';
};
