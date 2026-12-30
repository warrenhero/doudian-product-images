const ident = decodeURIComponent(location.pathname.split('/').filter(Boolean).pop() || '');
const round = new URLSearchParams(location.search).get('round');
const apiBase = `/api/r/${encodeURIComponent(ident)}` + (round ? `?round=${encodeURIComponent(round)}` : '');
let data = null;
let busy = false;

const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
}[c]));

function toast(text) {
  const el = $('#toast');
  el.textContent = text;
  el.classList.add('show');
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => el.classList.remove('show'), 3200);
}

function shot(ref, tag, hint) {
  if (!ref) return `<div class="shot"><div class="missing">${esc(hint || '暂无')}</div><div class="tag">${esc(tag)}</div></div>`;
  return `<div class="shot" data-full="${esc(ref.full)}" data-cap="${esc(tag)}">
    <img loading="lazy" src="${esc(ref.thumb)}" alt="${esc(tag)}">
    <div class="tag">${esc(tag)}</div>
  </div>`;
}

// 1:1、3:4 成品有抖音排版图时优先展示抖音排版
const squareOf = (it) => it.layout || it.refined;
const tallOf = (it) => it.layout3x4 || it.main3x4;

function groupCard(g) {
  const multi = g.items.length > 1;
  const itemHtml = g.items.map(it => {
    const suffix = multi ? ` · ${it.label}` : '';
    const failure = it.failure || g.failure;
    return shot(squareOf(it), `成品图·1:1${suffix}`, failure) +
      shot(tallOf(it), `成品图·3:4${suffix}`, failure || '暂无3:4成品');
  }).join('');
  const only = g.items.length === 1 ? g.items[0] : null;
  const radios = g.items.map(it => {
    const checked = g.selected === it.variant ? 'checked' : '';
    return `<label><input type="radio" name="pick-${esc(g.key)}" value="${esc(it.variant)}" ${checked}>
      ${esc(it.label)}</label>`;
  }).join('');
  const versionPick = only
    ? `<div class="radios"><span class="fixed-version" data-variant="${esc(only.variant)}" title="当前仅一个版本，无需选择">${esc(only.label)}</span></div>`
    : `<div class="radios">${radios}</div>`;
  const original = shot(g.original, '原图');
  const uncropped = shot(g.uncropped, '成品图·原比例', g.failure || '暂无原比例成品');
  return `<section class="card" data-key="${esc(g.key)}">
    <div class="card-head">
      <h3>${esc(g.title)}</h3>
      <span class="sub">${esc(g.subtitle || '')}</span>
    </div>
    <div class="grid">${original}${uncropped}${itemHtml}</div>
    <div class="choose">
      ${versionPick}
      <label class="reject-toggle"><input type="checkbox" class="reject-box"> 本图不合格</label>
    </div>
    <div class="reason"><textarea placeholder="写清问题，例如：袖口褶皱没熨平 / 颜色偏黄 / 边缘有白边"></textarea></div>
  </section>`;
}

function derivedSection(list) {
  if (!list.length) return '';
  return `<div class="section-title"><h2>衍生图</h2><span>跟随对应主图所选版本</span></div>
  <section class="card"><div class="derived">${list.map(d => `
    <div class="shot" data-full="${esc(d.image.full)}" data-cap="${esc(d.title + ' · ' + d.label)}">
      <img loading="lazy" src="${esc(d.image.thumb)}" alt="${esc(d.title)}">
      <div class="cap"><b>${esc(d.title)}</b><span>${esc(d.label)}</span></div>
    </div>`).join('')}</div></section>`;
}

function washSection(list) {
  if (!list.length) return '';
  return `<div class="section-title"><h2>水洗标</h2><span>原图 / 美化成品；文字不合适可标为不合格重做</span></div>` +
    list.map(g => `<section class="card" data-key="${esc(g.key)}">
      <div class="card-head"><h3>${esc(g.title)}</h3><span class="sub">${esc(g.subtitle || '')}</span></div>
      <div class="grid">${shot(g.original, '原图')}${g.items.map(it => shot(it.refined, it.label, it.failure || g.failure)).join('')}</div>
      <div class="choose">
        <label class="reject-toggle"><input type="checkbox" class="reject-box"> 本图不合格</label>
      </div>
      <div class="reason"><textarea placeholder="写清问题，例如：成分表文字被改写 / 洗涤图标缺失 / 文字模糊"></textarea></div>
    </section>`).join('');
}

function sizeSection(list) {
  if (!list.length) return '';
  return `<div class="section-title"><h2>尺码图</h2><span>原图 / 尺码图（1:1 与 3:4）；数字或版式不合适可标为不合格重做</span></div>` +
    list.map(g => {
      const originals = (g.originals && g.originals.length ? g.originals : [g.original])
        .map((ref, i) => shot(ref, i ? `原图 ${i + 1}` : '原图')).join('');
      return `<section class="card" data-key="${esc(g.key)}">
        <div class="card-head"><h3>${esc(g.title)}</h3><span class="sub">${esc(g.subtitle || '')}</span></div>
        <div class="grid">${originals}${g.items.map(it => shot(it.refined, it.label)).join('')}</div>
        <div class="choose">
          <label class="reject-toggle"><input type="checkbox" class="reject-box"> 本图不合格</label>
        </div>
        <div class="reason"><textarea placeholder="写清问题，例如：尺码数字识别错误 / 文字排版重叠 / 尺码表缺列"></textarea></div>
      </section>`;
    }).join('');
}

function render() {
  $('#title').textContent = `${data.product} · ${data.version_label || ('0.' + data.version + '.0')}`;
  $('#meta').textContent = [data.category, data.material,
    `第 ${data.round} 轮`].filter(Boolean).join(' · ');
  $('#status').textContent = data.can_submit
    ? (data.auto_archived ? '已归档 · 请复核' : '待审核')
    : (data.auto_archived ? '已完成' : '仅供查看');
  if (data.auto_archived && data.can_submit) {
    $('#notice').hidden = false;
    $('#notice').textContent = '成品已自动归档到 03_成图。确认无误请点提交；标为不合格的图会移出成图并重做。';
  }
  if (!data.can_submit) {
    $('#notice').hidden = false;
    $('#notice').textContent = '本轮已处理或已过期，本页仅供查看；请从最新飞书卡片进入。';
    $('#submit').disabled = true;
    $('#reject-all').disabled = true;
  }
  const mainGroups = data.groups.filter(g => g.kind === 'main');
  const details = data.groups.filter(g => g.kind === 'detail');
  const washes = data.groups.filter(g => g.kind === 'wash');
  const sizes = data.groups.filter(g => g.kind === 'size');
  $('#content').innerHTML =
    `<div class="section-title"><h2>主图</h2><span>原图 / 成品图·原比例 / 成品图·1:1 / 成品图·3:4</span></div>` +
    mainGroups.map(groupCard).join('') +
    `<div class="section-title"><h2>细节图</h2><span>原图 / 成品图·原比例 / 成品图·1:1 / 成品图·3:4（优先抖音排版）</span></div>` +
    details.map(groupCard).join('') +
    washSection(washes) +
    sizeSection(sizes) +
    derivedSection(data.derived);
  bindCards();
  updateSummary();
}

function bindCards() {
  document.querySelectorAll('.card[data-key]').forEach(card => {
    const box = card.querySelector('.reason');
    const reason = box.querySelector('textarea');
    const toggle = card.querySelector('.reject-box');
    toggle.addEventListener('change', () => {
      card.classList.toggle('rejected', toggle.checked);
      if (toggle.checked) reason.focus();
      updateSummary();
    });
    reason.addEventListener('input', updateSummary);
    card.querySelectorAll('input[type=radio]').forEach(r =>
      r.addEventListener('change', updateSummary));
  });
  document.querySelectorAll('.shot[data-full]').forEach(node =>
    node.addEventListener('click', () => {
      const scope = node.closest('.card') || node.parentElement || document;
      const nodes = [...scope.querySelectorAll('.shot[data-full]')];
      const shots = nodes.map(n => ({ full: n.dataset.full, cap: n.dataset.cap }));
      openModal(shots, nodes.indexOf(node));
    }));
}

let modalShots = [];
let modalIndex = -1;

function showModal(index) {
  if (!modalShots.length) return;
  modalIndex = (index + modalShots.length) % modalShots.length;
  const cur = modalShots[modalIndex];
  $('#modal-img').src = cur.full;
  const count = modalShots.length > 1 ? `（${modalIndex + 1}/${modalShots.length}）` : '';
  $('#modal-cap').textContent = (cur.cap || '') + count;
  $('#modal-prev').hidden = modalShots.length < 2;
  $('#modal-next').hidden = modalShots.length < 2;
}

function openModal(shots, index) {
  modalShots = shots;
  showModal(index);
  $('#modal').classList.add('open');
}

function stepModal(delta) {
  if (modalIndex < 0) return;
  showModal(modalIndex + delta);
}

function closeModal() {
  $('#modal').classList.remove('open');
  $('#modal-img').src = '';
  modalShots = [];
  modalIndex = -1;
}

function rejectedCards() {
  return [...document.querySelectorAll('.card[data-key]')]
    .filter(card => card.querySelector('.reject-box').checked);
}

function updateSummary() {
  if (!data || !data.can_submit) return;
  const rejected = rejectedCards();
  if (rejected.length) {
    $('#summary').textContent = data.auto_archived
      ? `${rejected.length} 张标为不合格，提交后将移出成图并只重做这些图`
      : `${rejected.length} 张标为不合格，提交后将只重做这些图`;
    $('#submit').textContent = '提交并重做不合格图';
  } else if (data.auto_archived) {
    $('#summary').textContent = '成品已自动归档；全部合格可直接提交确认';
    $('#submit').textContent = '确认归档结果';
  } else {
    $('#summary').textContent = '全部合格，提交后按所选版本归档';
    $('#submit').textContent = '提交并归档';
  }
}

function collect() {
  const selections = {};
  const rejections = {};
  let badReason = null;
  document.querySelectorAll('.card[data-key]').forEach(card => {
    const key = card.dataset.key;
    const checked = card.querySelector('.reject-box').checked;
    if (checked) {
      const reason = card.querySelector('.reason textarea').value.trim();
      if (!reason) { badReason = card.querySelector('h3').textContent; return; }
      rejections[key] = reason;
      return;
    }
    const picked = card.querySelector('input[type=radio]:checked');
    const fixed = card.querySelector('.fixed-version');
    if (picked) selections[key] = picked.value;
    else if (fixed) selections[key] = fixed.dataset.variant;
  });
  if (badReason) {
    toast(`请填写「${badReason}」的不合格理由`);
    return null;
  }
  return { selections, rejections };
}

async function submit() {
  if (busy || !data || !data.can_submit) return;
  const payload = collect();
  if (!payload) return;
  const isReject = Object.keys(payload.rejections).length > 0;
  const text = isReject
    ? `确认将 ${Object.keys(payload.rejections).length} 张图移出成图并重做？`
    : (data.auto_archived ? '确认归档结果无误？' : '确认全部合格并按所选版本归档？');
  if (!confirm(text)) return;
  busy = true;
  $('#submit').disabled = true;
  try {
    const resp = await fetch(apiBase, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        action: isReject ? 'reject' : 'approve',
        selections: payload.selections,
        rejections: payload.rejections
      })
    });
    const out = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(out.error || `提交失败（${resp.status}）`);
    data.can_submit = false;
    $('#notice').hidden = false;
    $('#notice').textContent = isReject
      ? '已提交，正在重做不合格的图。请等待新的审核通知。'
      : (data.auto_archived ? '已确认归档结果，可关闭本页。' : '已提交，正在归档。可关闭本页。');
    toast(isReject ? '已提交重做' : (data.auto_archived ? '已确认归档' : '已提交归档'));
    $('#reject-all').disabled = true;
  } catch (err) {
    toast(err.message || '提交失败');
    $('#submit').disabled = false;
  } finally {
    busy = false;
  }
}

function rejectAll() {
  if (!data || !data.can_submit) return;
  document.querySelectorAll('.card[data-key]').forEach(card => {
    const box = card.querySelector('.reject-box');
    if (!box.checked) {
      box.checked = true;
      card.classList.add('rejected');
    }
  });
  const first = document.querySelector('.card.rejected .reason textarea');
  if (first) first.focus();
  updateSummary();
  toast('已全部标为不合格，请逐张填写理由');
}

$('#submit').addEventListener('click', submit);
$('#reject-all').addEventListener('click', rejectAll);
$('#modal-close').addEventListener('click', closeModal);
$('#modal-prev').addEventListener('click', (e) => { e.stopPropagation(); stepModal(-1); });
$('#modal-next').addEventListener('click', (e) => { e.stopPropagation(); stepModal(1); });
$('#modal').addEventListener('click', (e) => { if (e.target.id === 'modal') closeModal(); });
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    if ($('#modal').classList.contains('open')) closeModal();
    return;
  }
  if (!$('#modal').classList.contains('open')) return;
  if (e.key === 'ArrowLeft') { e.preventDefault(); stepModal(-1); }
  else if (e.key === 'ArrowRight') { e.preventDefault(); stepModal(1); }
});

(async () => {
  try {
    const resp = await fetch(apiBase);
    const out = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(out.error || `加载失败（${resp.status}）`);
    data = out;
    render();
  } catch (err) {
    $('#content').innerHTML = `<div class="empty">${esc(err.message || '加载失败')}</div>`;
  }
})();
