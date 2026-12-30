// —— 职责：fnOS 文件选择器与内置浏览器 ——
const PICK_CANCELLED = 'cancelled';
const PICK_FAILED = 'failed';
function pickerCancelled(error) {
  if (error == null || error === false || error === '') return true;
  if (error === -1 || error?.code === -1 || error?.code === '-1') return true;
  // fnOS 选择器点取消/关闭时返回通用失败对象 {code:1,msg:"Operation failed",data:[]}。
  // 仅在 data 为空数组且消息为空/通用时视为取消；有具体原因或路径时仍按失败提示。
  if (typeof error === 'object' && error.code != null && String(error.code) !== '0' &&
      Array.isArray(error.data) && error.data.length === 0 &&
      /^(operation failed|failed|error)?$/i.test(String(error.msg ?? error.message ?? '').trim())) return true;
  return [error, error?.name, error?.code, error?.message, error?.msg, error?.status, error?.reason]
    .some(v => typeof v === 'string' && /cancel|abort|dismiss|用户关闭|取消|关闭选择器/i.test(v));
}
function authorizationCancelled(error) {
  return !!(error?.authDenied ||
    [error?.msg, error?.message, error?.reason].some(v => typeof v === 'string' &&
      /拒绝|\bdenied\b|未授权|未获得授权|无权限|未同意|取消授权/i.test(v)));
}
async function pickInto(target, directory, multiple) {
  if (app.isStandaloneWeb) return PICK_FAILED;
  if (grantBusy) { toast('正在处理目录授权，请稍后重试'); return PICK_CANCELLED; }
  let picked;
  let legacy = !cfg?.canRequestAccess || typeof app.pickUserFile !== 'function';
  if (!legacy) {
    try {
      const res = await app.pickUserFile({multiple:!!multiple && !directory, directory:!!directory,
        title:directory ? '选择文件夹' : '选择文件', okText:'选择并授权'});
      picked = Array.isArray(res) ? res.map(grantPath) : grantResult(res);
    } catch (e) {
      if (pickerCancelled(e)) {
        if (authorizationCancelled(e)) toast(authorizationFailure(e).message);
        return PICK_CANCELLED;
      }
      if (!grantUnavailable(e)) {
        toast(authorizationCancelled(e) ? authorizationFailure(e).message :
          e.msg || e.message || '飞牛未授予访问权限');
        return PICK_CANCELLED;
      }
      legacy = true;
    }
  }
  if (legacy) {
    try {
      picked = await app.pickFile({ multiple: !!multiple, directory: !!directory });
    } catch (e) {
      if (pickerCancelled(e)) {
        if (authorizationCancelled(e)) toast(authorizationFailure(e).message);
        return PICK_CANCELLED;
      }
      toast('飞牛选择器不可用，已切换至内置浏览器');
      return PICK_FAILED;
    }
  }
  if (!Array.isArray(picked) || !picked.length) return PICK_CANCELLED;
  if (directory && (target.id === 'download-source' || target.id === 'download-dest')) {
    return await pickDownloadDirectory(target, picked[0]) ? picked[0] : PICK_CANCELLED;
  }
  const request = directory ? {dirs:picked} : {files:picked};
  if (!await ensureAccess({...request, picked:!legacy, legacy})) return PICK_CANCELLED;
  {
    if (target === $('open-path')) {
      // 选中的包进 chip（显示文件名），输入框不堆路径；已选的继续保留
      addExtractPicked(picked);
      target.value = '';
      invalidateListing();
    } else if (target.id === 'src-path') {
      sources = mergePaths(sources, picked);
      target.value = '';
      refreshSources();
    } else {
      target.value = picked[0];
      target.dispatchEvent(new Event('input',{bubbles:true}));
    }
  }
  return picked[0];
}

let browseTarget = null;
let browsePath = '';
let browseMulti = false;
let browseDirOnly = false;
let browseSelection = new Set();
const browseRecent = [];
function renderPickedPaths() {
  const box = $('browse-picked');
  box.replaceChildren();
  box.hidden = !browseSelection.size;
  for (const path of browseSelection) {
    const remove = document.createElement('button');
    remove.type = 'button'; remove.className = 'ghost';
    remove.title = path; remove.textContent = path + ' ×';
    remove.setAttribute('aria-label', '取消选中 ' + path);
    remove.onclick = () => { browseSelection.delete(path); refreshBrowseRows(); };
    box.appendChild(remove);
  }
}
function refreshBrowseRows() {
  renderPickedPaths();
  // 只更新勾选态，避免丢滚动位
  for (const b of document.querySelectorAll('#browse-list .browse-item')) {
    const path = b.dataset.browsePath;
    if (!path) continue;
    const on = browseSelection.has(path);
    if (on === b.classList.contains('selected')) continue;
    b.classList.toggle('selected', on);
    if (b.classList.contains('browse-file')) b.setAttribute('aria-pressed', String(on));
    const mark = b.querySelector('.browse-check');
    if (mark) {
      mark.textContent = on ? '已选' : '未选';
      if (mark.getAttribute('role') === 'checkbox') mark.setAttribute('aria-checked', on ? 'true' : 'false');
    }
  }
}
function renderBrowseRoots() {
  const box = $('browse-quick');
  const list = $('browse-quick-list');
  if (!box || !list) return;
  const roots = [...grantRoots.map(path => ({ path, label:'授权 · ' + path.split('/').pop() })),
    ...(cfg?.browseRoots || []), ...browseRecent.map(path => ({path,label:'最近 · ' + path.split('/').pop()}))];
  const seen = new Set();
  list.innerHTML = '';
  if (!roots.length) { box.hidden = true; return; }
  box.hidden = false;
  for (const root of roots) {
    if (seen.has(root.path)) continue;
    seen.add(root.path);
    const b = document.createElement('button');
    b.className = 'browse-root'; b.type = 'button';
    b.textContent = root.label || root.path;
    b.title = root.path;
    
    b.onclick = () => renderBrowser(root.path);
    list.appendChild(b);
  }
}
async function openBrowser(target, startPath, multi, isDir) {
  browseTarget = target;
  browseMulti = !!multi;
  browseDirOnly = !!isDir;
  browseSelection = new Set(
    browseMulti && !browseDirOnly ? normalizePathList(target.value) : []
  );
  $('browse-hint').hidden = !browseMulti || browseDirOnly;
  $('browse-current-folder').hidden = !browseMulti;
  $('browse-ok').textContent = browseMulti ? '添加所选' : '选择此路径';
  $('browse-ok').disabled = false;
  browseModalSeq++;
  // 起点取首段路径的父目录，别整串按 / 切
  const first = target.value.split(/\r?\n|,\s*(?=\/vol\d+\/)/)[0].trim();
  browsePath = (startPath || (first ? first.split('/').slice(0, -1).join('/') : '') || (cfg && cfg.home) || '');
  renderPickedPaths();
  renderBrowseRoots();
  openModal('browse-modal', '#browse-modal .modal-box');
  // 快捷根目录只在内置浏览器中使用。慢速 ACL 查询不阻塞首屏或当前目录。
  if (cfg?.deferBrowseRoots) {
    cfg.browseRoots = [];
    const selection = browseSelection;
    api('/api/browse-roots').then(result => {
      if (selection !== browseSelection || !browseTarget) return;
      cfg.browseRoots = result.browseRoots;
      renderBrowseRoots();
    }).catch(() => { /* 快捷入口不可用时仍可直接浏览有权访问的目录 */ });
  }
  if (cfg?.canRequestAccess) {
    const seq = browseGuard.next();
    await loadAuthorizations();
    if (!browseGuard.isCurrent(seq) || browseTarget !== target) return;
    renderBrowseRoots();
    if (grantRoots.length && !grantRoots.some(root => coversDirectory(root, browsePath))) {
      browsePath = grantRoots[0];
    }
  }
  await renderBrowser(browsePath);
}
let searchTimer, browseModalSeq = 0;
async function renderBrowser(path, offset=0, query='') {
  $('browse-list').setAttribute('aria-busy', 'true');
  if (offset > 0) {
    const liveQuery = ($('browse-search').value || '').trim();
    // 防抖未落定时先按实时关键词查首屏，避免旧 offset 与旧关键词混用
    if (searchTimer) {
      clearTimeout(searchTimer);
      searchTimer = null;
      const currentPath = $('browse-path').value.trim() || browsePath || path;
      return renderBrowser(currentPath, 0, liveQuery);
    }
    query = liveQuery;
  } else {
    clearTimeout(searchTimer);
    searchTimer = null;
  }
  const seq = browseGuard.next();
  if (!offset) {
    const loading = document.createElement('p');
    loading.className = 'empty browse-loading';
    loading.textContent = '正在加载目录…';
    $('browse-list').replaceChildren(loading);
  }
  try {
    const r = await api('/api/browse', 'POST', { path: path || '', offset, limit: 120, query, dirsOnly:browseDirOnly });
    if (!browseGuard.isCurrent(seq)) return;  // 丢弃乱序回包，只渲染最后一次点击的目录
    browsePath = r.path;
    if (r.path && !browseRecent.includes(r.path)) {
      browseRecent.unshift(r.path);
      browseRecent.length = Math.min(5, browseRecent.length);
    }
    $('browse-path').value = r.path;
    // 分页时不回写搜索框，避免打断正在输入的内容
    $('btn-browse-current-folder').textContent =
      '选择当前文件夹：' + (r.path.split('/').pop() || r.path);
    if (!offset) $('browse-search').value = query;
    const crumb = $('browse-crumb');
    crumb.replaceChildren();
    let prefix = '';
    for (const part of r.path.split('/').filter(Boolean)) {
      const segment = document.createElement('button');
      prefix += '/' + part;
      const dest = prefix;
      segment.textContent = part; segment.className = 'ghost';
      segment.onclick = () => renderBrowser(dest);
      crumb.append(' / ', segment);
    }
    const list = $('browse-list');
    if (!offset) list.innerHTML = '';
    list.querySelector('.browse-next')?.remove();
    // 卷根之上不可浏览，省略「上级目录」以免请求越界
    const parent = parentPath(r.path);
    if (parent && !offset) {
      const up = document.createElement('button');
      up.className = 'browse-item browse-up'; up.type = 'button';
      up.textContent = '↑ 上级目录';
      up.onclick = () => renderBrowser(parent);
      list.appendChild(up);
    }
    if (!r.next && !r.entries.length && !list.querySelector("[data-browse-name]")) {
      const empty = document.createElement('p'); empty.className = 'muted empty';
      empty.textContent = '此目录下没有可访问的文件或文件夹'; list.appendChild(empty);
    }
    for (const e of r.entries) {
      if (!e.dir && browseDirOnly) continue;
      const multiFolder = e.dir && browseMulti;
      const b = document.createElement(multiFolder ? 'div' : 'button');
      b.className = 'browse-item';
      if (!multiFolder) b.type = 'button';
      b.dataset.browsePath = e.path;
      b.dataset.browseName = e.name;
      if (e.dir) {
        const chosen = browseMulti && browseSelection.has(e.path);
        b.classList.add('browse-folder');
        if (chosen) b.classList.add('selected');
        if (multiFolder) {
          // 外层容器与进入、勾选两个按钮平级，避免 button 内嵌套可交互控件
          const toggle = () => {
            if (browseSelection.has(e.path)) browseSelection.delete(e.path);
            else browseSelection.add(e.path);
            refreshBrowseRows();
          };
          const mark = document.createElement('button');
          mark.type = 'button';
          mark.className = 'browse-check';
          mark.textContent = chosen ? '已选' : '未选';
          mark.setAttribute('role', 'checkbox');
          mark.setAttribute('aria-checked', chosen ? 'true' : 'false');
          mark.setAttribute('aria-label', '选择 ' + e.name);
          mark.onclick = (ev) => { ev.stopPropagation(); toggle(); };
          const openDir = document.createElement('button');
          openDir.type = 'button';
          openDir.className = 'browse-open';
          openDir.textContent = e.name;
          openDir.onclick = (ev) => { ev.stopPropagation(); renderBrowser(e.path, 0, ''); };
          b.onclick = toggle;
          b.appendChild(mark);
          b.appendChild(openDir);
        } else {
          b.textContent = e.name;
          // 单选进目录时清此前文件选择，避免确定时取到旧文件
          b.onclick = () => { browseSelection.clear(); renderBrowser(e.path); };
        }
      } else {
        const chosen = browseSelection.has(e.path);
        b.classList.add('browse-file');
        if (chosen) b.classList.add('selected');
        b.setAttribute('aria-pressed', String(chosen));
        const mark = document.createElement('span');
        mark.className = 'browse-check';
        mark.setAttribute('aria-hidden', 'true');
        mark.textContent = chosen ? '已选' : '未选';
        const label = document.createElement('span');
        label.className = 'browse-file-name';
        label.textContent = e.name;
        b.append(mark, label);
        b.onclick = () => {
          if (browseMulti) {
            if (browseSelection.has(e.path)) browseSelection.delete(e.path);
            else browseSelection.add(e.path);
            refreshBrowseRows();
          } else {
            
            browseSelection.clear(); browseSelection.add(e.path);
            $('browse-path').value = e.path;
            refreshBrowseRows();
          }
        };
      }
      list.appendChild(b);
    }
    if (r.next) {
      const more = document.createElement('button');
      more.className = 'ghost browse-next';
      more.textContent = '加载更多';
      more.onclick = () => {
        more.disabled = true;
        more.textContent = '加载中…';
        renderBrowser(r.path, r.next, ($('browse-search').value || '').trim());
      };
      list.appendChild(more);
    }
  } catch (err) {
    if (!browseGuard.isCurrent(seq)) return;
    const list = $('browse-list');
    if (!offset) {
      list.innerHTML = '';
      const p = document.createElement('p'); p.className = 'empty'; p.textContent = '无法打开目录：' + err.message;
      list.appendChild(p);
    } else {
      // 分页失败保留已加载行与勾选态，仅恢复“加载更多”供重试
      const more = list.querySelector('.browse-next');
      if (more) { more.disabled = false; more.textContent = '重试加载'; }
      toast('加载目录失败: ' + (err.message || '请重试'), 'error');
    }
  } finally {
    if (browseGuard.isCurrent(seq)) $('browse-list').setAttribute('aria-busy', 'false');
  }
}
$('btn-browse-current-folder').onclick = () => {
  
  if (!browseTarget || !browseMulti || !browsePath) return;
  if (browseSelection.has(browsePath)) browseSelection.delete(browsePath);
  else browseSelection.add(browsePath);
  refreshBrowseRows();
};
function closeBrowseModal() {
  browseModalSeq++;
  clearTimeout(searchTimer);
  browseGuard.invalidate();
  closeModal('browse-modal'); browseTarget = null; browseDirOnly = false; browseSelection.clear();
}
let browseSubmitting = false;
$('browse-cancel').onclick = closeBrowseModal;
$('browse-ok').onclick = async () => {
  if (!browseTarget || browseSubmitting) return;
  const targetEl = browseTarget, seq = browseModalSeq;
  const typed = $('browse-path').value.trim();
  const label = browseMulti ? '添加所选' : '选择此路径';
  browseSubmitting = true;
  $('browse-ok').disabled = true;
  $('browse-ok').textContent = '正在确认…';
  try {
    if (browseDirOnly && ['download-source','download-dest'].includes(targetEl.id)) {
      const path = typed || browsePath;
      closeBrowseModal();
      await pickDownloadDirectory(targetEl, path);
      return;
    }
    if (browseMulti) {
      if (typed && typed !== browsePath) {
        for (const p of normalizePathList(typed)) browseSelection.add(p);
        refreshBrowseRows();
      }
      const picked = [...browseSelection];
      if (!picked.length) { toast('请先勾选或输入要添加的路径', 'info'); return; }
      // 内置浏览器写回路径不走原生选择器，须在此补齐授权；失败时保留选择器和已选项。
      if (cfg?.canRequestAccess && !await ensureAccess(
          targetEl === $('src-path') ? {sources: picked} : {files: picked})) {
        toast('未取得所选路径的访问权限，选择器已保持打开，可调整后重试', 'warning');
        return;
      }
      if (browseTarget !== targetEl || seq !== browseModalSeq) return;
      if (targetEl === $('src-path')) {
        sources = mergePaths(sources, picked);
        targetEl.value = '';
        refreshSources();
      } else if (targetEl === $('open-path')) {
        // 与压缩页一致：选中的包进 chip（显示文件名），输入框不堆路径
        addExtractPicked(picked);
        targetEl.value = '';
        invalidateListing();
      } else {
        const existing = targetEl.value.split(/\r?\n|,\s*(?=\/vol\d+\/)/).map(s => s.trim()).filter(Boolean);
        targetEl.value = [...new Set([...existing, ...picked])].join(', ');
        targetEl.dispatchEvent(new Event('input', {bubbles:true}));
      }
    } else {
      // 选中项优先于路径栏（路径栏仅手输兜底）
      const chosen = !browseDirOnly && browseSelection.size === 1 ? [...browseSelection][0] : null;
      const value = chosen || typed || browsePath;
      if (!value) { toast('请先选择或输入路径', 'info'); return; }
      targetEl.value = value;
      targetEl.dispatchEvent(new Event('input', {bubbles:true}));
      if (targetEl === $('open-path')) invalidateListing();
    }
    closeBrowseModal();
  } catch (e) {
    toast('路径确认失败: ' + e.message, 'error');
  } finally {
    browseSubmitting = false;
    if (seq === browseModalSeq) {
      $('browse-ok').disabled = false;
      $('browse-ok').textContent = label;
    }
  }
};
$('browse-path').onkeydown = (e) => {
  if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    const next = $('browse-path').value.trim();
    if (next) {
      browseSelection.clear();
      refreshBrowseRows();
      renderBrowser(next, 0, '');
    }
  }
};

for (const [btnId, target, isDir, multi] of [
  ['btn-pick', $('open-path'), false, true],
  ['btn-pick-src', $('src-path'), false, true],
  ['btn-pick-src-dir', $('src-path'), true, true],
  ['btn-pick-dest', $('extract-dest'), true, false],
  ['download-pick-source', $('download-source'), true, false],
  ['download-pick-dest', $('download-dest'), true, false],
  ['btn-pick-out', $('archive-out'), true, false],
]) {
  const btn = $(btnId);
  if (!btn) continue;
  if (typeof app.pickUserFile === 'function' || typeof app.pickFile === 'function') {
    btn.onclick = async () => {
      if (btn.disabled) return;
      btn.disabled = true;
      try {
        if (await pickInto(target, isDir, multi) === PICK_FAILED) await openBrowser(target, '', multi, isDir);
      } finally { btn.disabled = false; }
    };
  } else {
    btn.onclick = () => openBrowser(target, '', multi, isDir);
  }
}

$('browse-search').oninput = () => {
  const query = $('browse-search').value.trim();
  browseGuard.invalidate();
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    searchTimer = null;
    renderBrowser(browsePath,0,query);
  },220);
};
