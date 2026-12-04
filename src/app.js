import { TrimApp } from './vendor/trimjs.js';

const app = new TrimApp();
const $ = (id) => document.getElementById(id);
let cfg = null;
let listing = null;
let jobId = null;
let pollTimer = null;
let sources = [];

// Resolve API calls relative to the page so the app keeps working whatever
// gateway prefix fnOS mounts it under.
// fnOS mounts the app at GATEWAY_PREFIX and may or may not keep the trailing
// slash, so normalise it before building API URLs.
const BASE = (() => {
  const p = location.pathname.replace(/index\.html?$/i, '');
  return p.endsWith('/') ? p : p + '/';
})();
async function api(path, method = 'GET', payload = null) {
  const init = { method, headers: {} };
  if (payload) { init.headers['Content-Type'] = 'application/json'; init.body = JSON.stringify(payload); }
  const r = await fetch(BASE + path.replace(/^\//, ''), init);
  let data = null;
  try { data = await r.json(); } catch (e) { data = null; }
  if (!r.ok || (data && data.ok === false)) {
    throw new Error((data && data.error) || ('HTTP ' + r.status));
  }
  return data || {};
}

function setStatus(ok, text) {
  $('status-dot').className = 'dot ' + (ok ? 'online' : 'offline');
  $('status-text').textContent = text;
}

let toastTimer = null;
// Transient hint that works even before the task card is visible; results that
// must persist are written to #task-result separately.
function toast(msg) {
  const el = $('toast');
  if (!el) { $('task-result').textContent = msg; return; }
  el.textContent = msg; el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 4200);
}
function setResult(msg) { $('task-result').textContent = msg; }

async function loadConfig() {
  try {
    cfg = await api('/api/config');
    setStatus(true, '已连接 · 7-Zip ' + (cfg.engine || ''));
    const cp = $('codepage');
    cp.innerHTML = '';
    for (const c of cfg.codepages) {
      const o = document.createElement('option'); o.value = c.value; o.textContent = c.label; cp.appendChild(o);
    }
    const fmt = $('archive-fmt'); fmt.innerHTML = '';
    for (const f of cfg.formats) {
      const o = document.createElement('option'); o.value = f; o.textContent = f; fmt.appendChild(o);
    }
    $('archive-fmt').title = '仅解压：' + cfg.extractOnly.join(', ');
  } catch (e) { setStatus(false, '连接失败: ' + e.message); }
}

function initFromUrl() {
  const p = new URLSearchParams(location.search).get('path');
  if (p) { $('open-path').value = p; $('path-hint').textContent = '已从文件管理器关联打开'; doList(); }
}

async function doList() {
  const path = $('open-path').value.trim();
  if (!path) return;
  try {
    listing = await api('/api/list', 'POST', {
      path, codepage: $('codepage').value, password: $('password').value || ''
    });
    listing.selected = [];
    $('list-card').hidden = false;
    $('list-summary').textContent = `${listing.count} 项${listing.zip ? ' · ZIP 格式' : ''}`;
    const fl = $('filelist'); fl.innerHTML = '';
    for (const e of listing.entries) {
      const row = document.createElement('div'); row.className = 'file-row';
      const sel = document.createElement('input'); sel.type = 'checkbox';
      sel.checked = false;
      sel.onchange = () => {
        const key = e.Path || '';
        if (sel.checked) { if (!listing.selected.includes(key)) listing.selected.push(key); }
        else { listing.selected = listing.selected.filter(x => x !== key); }
      };
      row.appendChild(sel);
      const name = document.createElement('span'); name.textContent = $('codepage').value && e.FixedPath ? e.FixedPath : (e.Path || '');
      if (e.Garbled) name.className = 'bad';
      const sz = document.createElement('span'); sz.textContent = e.Size ? (Number(e.Size)/1024).toFixed(1)+' KB' : '';
      row.append(name, sz); fl.appendChild(row);
    }
    $('btn-extract').disabled = false; $('btn-extract2').disabled = false;
    if (listing.suggestCodepage && $('codepage').value === '') {
      toast('检测到乱码文件名，请尝试切换 GBK / BIG5 / SHIFT-JIS 后重新列出并解压');
    }
    toast('已列出 ' + listing.count + ' 项');
  } catch (e) { toast('列出失败: ' + e.message); }
}

function renderSources() {
  const c = $('src-chips'); c.innerHTML = '';
  sources.forEach((s, i) => {
    const chip = document.createElement('span'); chip.className = 'chip'; chip.textContent = s;
    const x = document.createElement('span'); x.textContent = '×'; x.onclick = () => { sources.splice(i,1); renderSources(); };
    chip.appendChild(x); c.appendChild(chip);
  });
  $('btn-archive').disabled = sources.length === 0;
}

function defaultOut() {
  const first = sources[0] || '';
  const base = first.split('/').pop().replace(/\.[^.]+$/, '') || 'archive';
  const dir = first.substring(0, first.lastIndexOf('/')) || '/vol1/1000';
  return dir + '/' + base + '.' + $('archive-fmt').value;
}

async function startJob(endpoint, payload, title) {
  try {
    const r = await api(endpoint, 'POST', payload);
    jobId = r.id; $('task-card').hidden = false; $('task-title').textContent = title;
    setResult('进行中…'); $('progress-bar').style.width = '0%';
    clearInterval(pollTimer); pollTimer = setInterval(pollJob, 300);
  } catch (e) { toast('失败: ' + e.message); }
}

// Human-readable summary of a finished job instead of a raw JSON dump.
function describe(j) {
  const r = j.result || {};
  if (r.dest) {
    const enc = r.filenameEncoding ? `，文件名按 ${r.filenameEncoding.toUpperCase()} 还原` : '';
    return `已解压 ${r.files != null ? r.files + ' 个文件' : ''}到 ${r.dest}${enc}`;
  }
  if (r.output) {
    const parts = [`已生成 ${r.output}`];
    if (r.volumes) parts.push(`分卷 ${r.volumes} 个`);
    return parts.join('，');
  }
  return '完成';
}

async function pollJob() {
  if (!jobId) return;
  try {
    const r = await api('/api/job?id=' + encodeURIComponent(jobId));
    const j = r.job;
    $('progress-bar').style.width = (j.progress || 0) + '%';
    $('task-log').textContent = (j.log || []).join('\n');
    if (j.done) {
      clearInterval(pollTimer); pollTimer = null;
      const msg = j.ok ? describe(j) : ('失败: ' + (j.error || ''));
      toast(j.ok ? '任务完成' : '任务失败');
      setResult(msg);
    }
  } catch (e) { clearInterval(pollTimer); toast('查询失败: ' + e.message); }
}

$('btn-refresh').onclick = loadConfig;
$('btn-list').onclick = doList;
$('codepage').onchange = doList;
$('btn-extract').onclick = () => startJob('/api/extract', {
  path: $('open-path').value.trim(), dest: $('extract-dest').value.trim() || null,
  codepage: $('codepage').value, overwrite: $('overwrite').checked,
  password: $('password').value || '',
  threads: Number($('ex-threads').value), members: listing ? (listing.selected || null) : null
}, '解压 ' + $('open-path').value.split('/').pop());
$('btn-extract2').onclick = $('btn-extract').onclick;
$('btn-add-src').onclick = () => {
  const vals = $('src-path').value.split(',').map(s => s.trim()).filter(Boolean);
  sources = [...new Set([...sources, ...vals])]; $('src-path').value = ''; renderSources();
};
$('archive-fmt').onchange = () => { if (!$('archive-out').value) $('archive-out').placeholder = defaultOut(); };
$('btn-archive').onclick = () => startJob('/api/archive', {
  sources, output: $('archive-out').value.trim() || defaultOut(), fmt: $('archive-fmt').value,
  level: Number($('level').value), threads: Number($('ar-threads').value),
  volume: $('volume').value, password: $('archive-password').value || null,
  utf8: $('archive-codepage').value === 'utf-8',
  archiveCodepage: $('archive-codepage').value
}, '压缩 ' + sources.length + ' 项');
$('btn-cancel').onclick = async () => {
  if (!jobId) return;
  try { await api('/api/cancel', 'POST', { id: jobId }); toast('已请求取消'); }
  catch (e) { toast('取消失败: ' + e.message); }
};

// fnOS 提供的文件选择器（仅在网关内可用，失败就保持手动输入）
async function pickInto(input, directory, append) {
  try {
    const picked = await app.pickFile({ multiple: false, directory: !!directory });
    if (picked && picked.length) {
      if (append) {
        const vals = input.value.split(',').map(s => s.trim()).filter(Boolean);
        input.value = [...new Set([...vals, picked[0]])].join(', ');
      } else {
        input.value = picked[0];
      }
    }
  } catch (e) { toast('打开选择器失败，请手动输入路径: ' + e.message); }
}
if (typeof app.pickFile === 'function') {
  $('btn-pick').hidden = false; $('btn-pick-src').hidden = false;
  $('btn-pick').onclick = () => pickInto($('open-path'), false, false);
  $('btn-pick-src').onclick = () => pickInto($('src-path'), true, true);
}

loadConfig();
initFromUrl();
renderSources();
