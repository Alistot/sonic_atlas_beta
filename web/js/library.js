/* library.js —— 抽屉三 tab（专辑库 / 评价管理 / 偏好记忆）、专辑详情子视图、
   删除确认 modal、toast、加载/空/错误态。
   依赖 window.App：esc/fmtStars/fmtTime/dimensionChips（api.js）、
   state/refreshStats（main.js）；运行期经 App 引用 profile.js 的 pfPanel/closeProfile。
   对外暴露：toast / askConfirm / skeleton / loadDrawer / openDrawer / closeLib。 */
(function(){
const { esc, fmtStars, fmtTime, dimensionChips } = App;
const state = App.state;
const refreshStats = App.refreshStats;
const input = document.getElementById('input');   // 全局键盘 '/' 时排除输入框

/* ── 弹窗与轻提示 ── */
const modalScrim = document.getElementById('modal-scrim');
let modalResolve = null;
function askConfirm({kicker, title, body, confirmText}){
  document.getElementById('modal-kicker').textContent = kicker || 'CONFIRM';
  document.getElementById('modal-title').textContent = title || '确认操作';
  document.getElementById('modal-body').textContent = body || '';
  document.getElementById('modal-ok').textContent = confirmText || '确认';
  modalScrim.hidden = false;
  document.getElementById('modal-cancel').focus();
  return new Promise(resolve => { modalResolve = resolve; });
}
function closeModal(result){
  if (!modalResolve) return;
  const resolve = modalResolve; modalResolve = null;
  modalScrim.hidden = true;
  resolve(result);
}
document.getElementById('modal-cancel').addEventListener('click', () => closeModal(false));
document.getElementById('modal-ok').addEventListener('click', () => closeModal(true));
modalScrim.addEventListener('click', e => { if (e.target === modalScrim) closeModal(false); });

let toastTimer = null;
function toast(msg, isErr){
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.toggle('is-err', !!isErr);
  el.classList.add('on');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('on'), 3400);
}

/* ── 抽屉与评价管理 ── */
const drawer = document.getElementById('drawer');
const scrim = document.getElementById('scrim');
const dbody = document.getElementById('dbody');
const dctl = document.getElementById('dctl');
const dq = document.getElementById('dq');
const dsort = document.getElementById('dsort');

function syncTabs(){
  document.querySelectorAll('.dtab').forEach(btn => {
    const on = btn.dataset.tab === state.tab;
    btn.classList.toggle('is-on', on);
    btn.setAttribute('aria-selected', on ? 'true' : 'false');
  });
}

function configureControls(){
  const inDetail = !!state.detailId;
  if (state.tab === 'prefs'){ dctl.hidden = true; return; }
  dctl.hidden = inDetail;
  if (inDetail) return;
  dq.placeholder = state.tab === 'albums' ? '搜专辑、艺人、流派…' : '搜专辑、艺人、评价原话…';
  if (state.tab === 'albums'){
    dsort.innerHTML = '<option value="rating">按评分</option><option value="recent">按最新收录</option><option value="title">按专辑名</option>';
    if (!['rating','recent','title'].includes(state.sort)) state.sort = 'rating';
  } else {
    dsort.innerHTML = '<option value="recent">最新在前</option><option value="oldest">最早在前</option><option value="rating">按评分</option>';
    if (!['recent','oldest','rating'].includes(state.sort)) state.sort = 'recent';
  }
  dsort.value = state.sort;
}

function skeleton(){
  return `<div class="skel" aria-label="读取中"><i></i><i></i><i></i><i></i></div>`;
}

function openDrawer(tab){
  state.tab = tab || 'albums';
  state.detailId = null; state.profile = null;
  state.q = ''; dq.value = '';
  state.sort = state.tab === 'albums' ? 'rating' : 'recent';
  syncTabs(); configureControls();
  drawer.classList.add('on'); scrim.classList.add('on');
  loadDrawer();
  document.getElementById('dclose').focus();
}
function closeLib(){
  drawer.classList.remove('on'); scrim.classList.remove('on');
  state.detailId = null; state.profile = null;
}
function setTab(tab){
  if (state.tab === tab && !state.detailId) return;
  state.tab = tab; state.detailId = null; state.profile = null;
  state.q = ''; dq.value = '';
  state.sort = tab === 'albums' ? 'rating' : 'recent';
  syncTabs(); configureControls(); loadDrawer();
}

async function loadDrawer(){
  if (state.detailId){ return loadDetail(state.detailId); }
  syncTabs(); configureControls();
  dbody.innerHTML = skeleton();
  try{
    if (state.tab === 'albums'){
      const r = await fetch('/api/albums?limit=200');
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const d = await r.json();
      state.lib = d.albums || [];
      document.getElementById('tab-albums-n').textContent = state.lib.length;
      renderAlbums();
    } else if (state.tab === 'prefs'){
      const r = await fetch('/api/preferences?include_dismissed=true&refresh=true');
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const d = await r.json();
      state.prefs = d.memories || [];
      document.getElementById('tab-prefs-n').textContent = state.prefs.filter(x => x.status === 'active').length;
      renderPrefs();
    } else {
      const r = await fetch('/api/reviews?limit=500');
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const d = await r.json();
      state.reviews = d.reviews || [];
      document.getElementById('tab-reviews-n').textContent = state.reviews.filter(x => x.is_effective).length;
      renderReviews();
    }
  }catch(e){
    dbody.innerHTML = `<div class="state-box"><b>读取失败</b><span>专辑库暂时没有响应（${esc(e.message || e)}）。</span><button type="button" class="btn-ghost" data-retry>重试</button></div>`;
  }
}

function renderAlbums(){
  const q = (dq.value || '').trim().toLowerCase();
  let rows = state.lib.filter(a => {
    if (!q) return true;
    return (a.title || '').toLowerCase().includes(q)
        || (a.artist || '').toLowerCase().includes(q)
        || (a.genres || []).join(' ').toLowerCase().includes(q);
  });
  rows.sort((a, b) => {
    if (state.sort === 'title') return (a.title || '').localeCompare(b.title || '');
    if (state.sort === 'recent') return (b.album_id || 0) - (a.album_id || 0);
    return (b.stars ?? -1) - (a.stars ?? -1);
  });
  if (!rows.length){
    dbody.innerHTML = state.lib.length
      ? `<div class="state-box"><b>没有匹配的专辑</b><span>换个关键词，或者切到「评价管理」按原话找。</span></div>`
      : `<div class="state-box"><b>库里还没有专辑</b><span>回到对话，随口说一句听后感——第一张专辑就会落在这里。</span></div>`;
    return;
  }
  dbody.innerHTML = rows.map(a => {
    const rated = a.stars != null;
    const genres = (a.genres || []).slice(0, 2).join(' / ');
    const meta = [a.artist, a.year, genres].filter(Boolean).map(esc).join(' · ');
    return `<div class="row" role="button" tabindex="0" data-open="${a.album_id}">
      <span class="main">
        <span class="ti">${esc(a.title || '')}</span>
        <span class="me">${meta || '—'}</span>
      </span>
      <span class="st${rated ? '' : ' unrated'}">${rated ? '★ ' + fmtStars(a.stars) : '未评'}</span>
      <button type="button" class="row-del" data-delalbum="${a.album_id}"
              title="删除这张专辑（含全部评价）" aria-label="删除 ${esc(a.title || '')}">✕</button>
    </div>`;
  }).join('');
}

function renderReviews(){
  const q = (dq.value || '').trim().toLowerCase();
  let rows = state.reviews.filter(r => {
    if (!q) return true;
    return (r.album_title || '').toLowerCase().includes(q)
        || (r.artist || '').toLowerCase().includes(q)
        || (r.body || '').toLowerCase().includes(q);
  });
  rows.sort((a, b) => {
    if (state.sort === 'oldest') return String(a.created_at || '').localeCompare(String(b.created_at || '')) || a.review_id - b.review_id;
    if (state.sort === 'rating') return (b.stars ?? -1) - (a.stars ?? -1);
    return String(b.created_at || '').localeCompare(String(a.created_at || '')) || b.review_id - a.review_id;
  });
  if (!rows.length){
    dbody.innerHTML = `<div class="state-box"><b>${state.reviews.length ? '没有匹配的评价' : '还没有评价'}</b><span>${state.reviews.length ? '换个关键词再试。' : '在对话里说一句「听了……，给几分」，评价就会出现在这里。'}</span></div>`;
    return;
  }
  dbody.innerHTML = rows.map(r => `
    <div class="rev-row">
      <button type="button" class="row-open" data-open="${r.album_id}">
        <span class="rev-line1">
          <span class="rev-album">${esc(r.album_title || '')}</span>
          <span class="rev-artist">${esc(r.artist || '')}${r.year ? ' · ' + r.year : ''}</span>
        </span>
        <span class="rev-snippet">${esc(r.body || '（没有原话）')}</span>
        <span class="rev-meta">${esc(fmtTime(r.created_at))} · #${r.review_id}</span>
      </button>
      <div class="rev-side">
        <span class="rev-stars">${r.stars != null ? '★ ' + fmtStars(r.stars) : '未评分'}</span>
        ${r.is_effective ? '<span class="badge badge-live">生效</span>' : '<span class="badge badge-old">历史</span>'}
        <button type="button" class="rev-del" data-delrev="${r.review_id}" aria-label="删除《${esc(r.album_title)}》的评价 #${r.review_id}">删除</button>
      </div>
    </div>`).join('');
}

function renderPrefs(){
  const rows = state.prefs || [];
  const head = `<p class="pref-note">长期偏好要有证据：推断项至少来自 2 条评价，单次对话的说法不会变成长期偏好。新评价会重算并修正这里；你也可以手动添加、忽略或删除。</p>
    <div class="pref-form">
      <input id="pref-say" type="text" placeholder="比如：喜欢鼓组突出、节奏复杂的专辑" aria-label="新增偏好">
      <select id="pref-pol" aria-label="正向或负向">
        <option value="1">喜欢 / 正向</option>
        <option value="-1">避开 / 负向</option>
      </select>
      <button type="button" class="btn-ghost" data-pref-add>添加</button>
    </div>`;
  if (!rows.length){
    dbody.innerHTML = head + `<div class="state-box"><b>还没有偏好记忆</b><span>多写几条评价，或在上面的输入框里手动记一条。</span></div>`;
    return;
  }
  dbody.innerHTML = head + rows.map(m => {
    const off = m.status !== 'active';
    const pos = (m.polarity || 0) >= 0;
    const bits = [];
    if (m.kind === 'genre') bits.push('流派');
    const basis = m.basis === 'explicit' ? '你明确说的' : '从评价推断';
    const ev = (m.evidence_review_ids || m.evidence || []).length;
    return `<div class="pref-card${off ? ' is-off' : ''}">
      <p class="pref-say">${esc(m.statement || '')}</p>
      <div class="pref-meta">
        <span class="badge ${pos ? 'pos' : 'neg'}">${pos ? '正向' : '负向'}</span>
        <span class="badge">${esc(basis)}${m.basis !== 'explicit' && ev ? ' · ' + ev + ' 条证据' : ''}</span>
        ${m.confidence != null ? `<span class="badge">置信 ${Number(m.confidence).toFixed(2)}</span>` : ''}
        ${off ? '<span class="badge off">已忽略</span>' : ''}
        <span class="pref-act">
          <button type="button" data-pref-toggle="${m.id}" data-pref-status="${off ? 'active' : 'dismissed'}">${off ? '恢复' : '忽略'}</button>
          <button type="button" data-pref-del="${m.id}">删除</button>
        </span>
      </div>
    </div>`;
  }).join('');
}

async function addPref(){
  const say = (document.getElementById('pref-say')?.value || '').trim();
  const pol = Number(document.getElementById('pref-pol')?.value || 1);
  if (!say){ toast('写一句偏好再添加', true); return; }
  try{
    const r = await fetch('/api/preferences', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({statement: say, kind: 'taste', polarity: pol, basis: 'explicit'})
    });
    const d = await r.json();
    if (!d.ok){ toast(d.error || '添加失败', true); return; }
    toast(d.created ? '已记下这条偏好' : '已有相同偏好，已合并');
    await loadDrawer();
  }catch(e){ toast('添加失败：' + (e.message || e), true); }
}

async function togglePref(id, status){
  try{
    const r = await fetch('/api/preferences/' + id, {
      method: 'PATCH', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({status})
    });
    const d = await r.json();
    if (!d.ok){ toast(d.error || '修改失败', true); return; }
    toast(status === 'active' ? '已恢复这条偏好' : '已忽略，不再参与推荐排序');
    await loadDrawer();
  }catch(e){ toast('修改失败：' + (e.message || e), true); }
}

async function deletePref(id){
  const m = (state.prefs || []).find(x => x.id === Number(id));
  const ok = await askConfirm({
    kicker: 'DELETE PREFERENCE / 删除偏好',
    title: '删除这条偏好记忆？',
    body: (m?.statement || '') + '\n\n删除后不再参与推荐排序；之后若证据仍成立，重算时可能再次生成。',
    confirmText: '删除这条偏好'
  });
  if (!ok) return;
  try{
    const r = await fetch('/api/preferences/' + id, {method: 'DELETE'});
    const d = await r.json();
    if (!d.ok){ toast(d.error || '删除失败', true); return; }
    toast('已删除这条偏好');
    await loadDrawer();
  }catch(e){ toast('删除失败：' + (e.message || e), true); }
}

function renderCurrentList(){
  if (state.detailId) return;
  if (state.tab === 'albums') renderAlbums();
  else if (state.tab === 'prefs') renderPrefs();
  else renderReviews();
}

async function loadDetail(id){
  state.detailId = id; state.profile = null;
  syncTabs(); configureControls();
  dbody.scrollTop = 0;
  dbody.innerHTML = skeleton();
  try{
    const r = await fetch('/api/albums/' + id);
    const d = await r.json();
    if (!d.ok) throw new Error(d.error || '读取失败');
    state.profile = d.album;
    renderDetail();
  }catch(e){
    dbody.innerHTML = `<div class="state-box"><b>读取失败</b><span>${esc(e.message || e)}</span><button type="button" class="btn-ghost" data-back>返回列表</button></div>`;
  }
}

function renderDetail(){
  const a = state.profile;
  if (!a) return;
  const revs = (a.reviews || []).slice().sort((x, y) =>
    (Number(y.is_effective) - Number(x.is_effective))
    || String(y.created_at || '').localeCompare(String(x.created_at || ''))
    || (y.review_id - x.review_id));
  const eff = revs.find(r => r.is_effective) || null;
  const rated = a.stars != null;

  const blocks = revs.length
    ? revs.map(rv => `
      <article class="rev-card${rv.is_effective ? ' is-current' : ''}">
        <div class="rev-card-top">
          <span class="badge ${rv.is_effective ? 'badge-live' : 'badge-old'}">${rv.is_effective ? '当前生效' : '历史版本'}</span>
          <span class="rev-stars">${rv.stars != null ? '★ ' + fmtStars(rv.stars) : '仅原话 · 未评分'}</span>
          <time>${esc(fmtTime(rv.created_at))}</time>
          <button type="button" class="rev-del" data-delrev="${rv.review_id}">${rv.is_effective ? '删当前' : '删除'}</button>
        </div>
        ${rv.body ? `<p class="rev-quote">${esc(rv.body)}</p>` : ''}
        ${dimensionChips(rv.dims)}
      </article>`).join('')
    : `<div class="rev-empty">这张还没有你的评价。回到对话里说一句听感，或者直接报一个分数。</div>`;

  dbody.innerHTML = `
    <div class="detail">
      <button type="button" class="back-btn" data-back>← 返回列表</button>
      <div class="detail-head">
        <div>
          <div class="detail-kicker">ALBUM FILE / #${String(a.id).padStart(3, '0')}</div>
          <h3>${esc(a.title || '')}</h3>
          <div class="by">${esc(a.artist || '')}${a.year ? ' · ' + a.year : ''}${a.type ? ' · ' + esc(a.type) : ''}</div>
        </div>
        <div class="score-badge${rated ? '' : ' is-empty'}">
          <span>MY RATING</span>
          <b>${rated ? fmtStars(a.stars) : '—'}</b>
          <em>${rated ? '/ 5' : '未评'}</em>
        </div>
      </div>

      <dl class="kv">
        <dt>流派</dt><dd>${esc((a.genres || []).join(' / ') || '未标注')}</dd>
        <dt>国家或地区</dt><dd>${esc(a.country || '未知')}</dd>
        <dt>语言</dt><dd>${esc(a.language_display || a.language || '未知')}</dd>
        <dt>网站评分</dt><dd>${a.mb_score != null ? 'MusicBrainz ' + a.mb_score + '/5（' + (a.mb_votes || 0) + ' 票）' : '无'}</dd>
        <dt>评价版本</dt><dd>${a.review_count || revs.length || 0} 条</dd>
      </dl>

      <section class="detail-section" aria-label="评价记录">
        <div class="sect-title-dark"><span>评价记录</span><i>${revs.length} 条版本 · ${eff ? '当前 ★' + fmtStars(eff.stars) : '当前未评'}</i></div>
        ${eff ? '<p class="rev-note">删除当前生效的评价会回退到上一条；如果这是唯一一条，这张会回到未评分。历史版本也可单独删除，前后版本会自动接上。</p>' : ''}
        <div class="rev-list">${blocks}</div>
      </section>

      <div class="danger-row">
        <button type="button" class="danger" data-delalbum="${a.id}">删除这张（含全部评价）</button>
        <div class="dnote">删除前会先把专辑、评价与维度写成 JSON 备份到 data/deleted/，可还原。</div>
      </div>
    </div>`;
}

async function deleteReview(id){
  const rv = (state.profile && state.profile.reviews || []).find(r => r.review_id === Number(id))
          || state.reviews.find(r => r.review_id === Number(id));
  if (!rv) { toast('找不到这条评价，刷新后再试', true); return; }
  const albumTitle = (state.profile && state.profile.id === rv.album_id && state.profile.title)
    || rv.album_title
    || ((state.lib.find(a => a.album_id === rv.album_id) || {}).title)
    || '这张专辑';
  const starTxt = rv.stars != null ? '★' + fmtStars(rv.stars) : '无评分原话';
  const effectTxt = rv.is_effective
    ? '这是当前生效的版本。删除后会自动回退到上一条；若没有更早的版本，这张专辑会回到未评分。'
    : '这是改口链中的一条历史版本。删除后，它前后的版本会自动接上，当前评分不受影响。';
  const ok = await askConfirm({
    kicker: 'DELETE REVIEW / 删除评价',
    title: '删除这条评价？',
    body: `《${albumTitle}》· ${starTxt} · ${fmtTime(rv.created_at)}。\n\n${effectTxt}\n\n删前会在 data/deleted/ 留一份 JSON 备份。`,
    confirmText: '删除这条评价'
  });
  if (!ok) return;

  try{
    const r = await fetch(`/api/reviews/${id}/delete`, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({confirm: true})
    });
    const d = await r.json();
    if (!d.ok){ toast(d.error || '删除失败', true); return; }
    if (rv.is_effective){
      toast(d.new_effective_id ? '已删除，当前评分回退到上一版本' : '已删除，这张专辑回到未评分');
    } else {
      toast('已删除这条历史评价');
    }
    await refreshStats();
    if (state.detailId){ await loadDetail(state.detailId); }
    else { await loadDrawer(); }
  }catch(e){
    toast('删除失败：' + (e.message || e), true);
  }
}

async function deleteAlbum(id){
  const a = (state.profile && state.profile.id === Number(id)) ? state.profile
          : state.lib.find(x => x.album_id === Number(id));
  const title = a ? a.title : '这张专辑';
  const count = a && (a.review_count ?? (a.reviews || []).length);
  const ok = await askConfirm({
    kicker: 'DELETE ALBUM / 删除专辑',
    title: `删除《${title}》？`,
    body: `会连同这张专辑的${count != null ? ' ' + count + ' 条评价、' : '全部评价、'}维度与元数据一起删除。\n\n删前会把完整快照落成 JSON 备份到 data/deleted/，之后可以还原。`,
    confirmText: '删除整张专辑'
  });
  if (!ok) return;
  try{
    const r = await fetch(`/api/albums/${id}/delete`, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({confirm: true})
    });
    const d = await r.json();
    if (!d.ok){ toast(d.error || '删除失败', true); return; }
    toast('已删除专辑，备份已写入 data/deleted/');
    const fromDetail = state.detailId != null;
    state.detailId = null; state.profile = null;
    if (!fromDetail && drawer.classList.contains('on')){
      await loadDrawer();          // 列表态删除：留在列表，数量即时刷新
    } else {
      closeLib();
    }
    await refreshStats();
  }catch(e){
    toast('删除失败：' + (e.message || e), true);
  }
}

/* ── 抽屉事件 ── */
document.getElementById('open-lib').addEventListener('click', () => openDrawer('albums'));
document.getElementById('open-reviews').addEventListener('click', () => openDrawer('reviews'));
document.getElementById('dclose').addEventListener('click', closeLib);
scrim.addEventListener('click', closeLib);
document.querySelectorAll('.dtab').forEach(btn => btn.addEventListener('click', () => setTab(btn.dataset.tab)));
dq.addEventListener('input', () => { state.q = dq.value; renderCurrentList(); });
dsort.addEventListener('change', () => { state.sort = dsort.value; renderCurrentList(); });


dbody.addEventListener('click', e => {
  const back = e.target.closest('[data-back]');
  if (back){
    state.detailId = null; state.profile = null; state.tab = 'albums';
    state.sort = 'rating'; state.q = ''; dq.value = '';
    syncTabs(); configureControls(); loadDrawer();
    return;
  }
  const retry = e.target.closest('[data-retry]');
  if (retry){ loadDrawer(); return; }
  const prefAdd = e.target.closest('[data-pref-add]');
  if (prefAdd){ e.preventDefault(); addPref(); return; }
  const prefToggle = e.target.closest('[data-pref-toggle]');
  if (prefToggle){ e.preventDefault(); togglePref(prefToggle.dataset.prefToggle, prefToggle.dataset.prefStatus); return; }
  const prefDel = e.target.closest('[data-pref-del]');
  if (prefDel){ e.preventDefault(); deletePref(prefDel.dataset.prefDel); return; }
  const delRev = e.target.closest('[data-delrev]');
  if (delRev){ e.preventDefault(); deleteReview(delRev.dataset.delrev); return; }
  const delAlbum = e.target.closest('[data-delalbum]');
  if (delAlbum){ e.preventDefault(); deleteAlbum(delAlbum.dataset.delalbum); return; }
  const open = e.target.closest('[data-open]');
  if (open){ e.preventDefault(); loadDetail(open.dataset.open); return; }
});

/* ── 全局键盘：Esc 逐层关闭（modal → 画像 → 抽屉），/ 呼出抽屉 ── */
document.addEventListener('keydown', e => {
  if (e.key === 'Escape'){
    if (!modalScrim.hidden){ closeModal(false); return; }
    if (App.pfPanel && App.pfPanel.classList.contains('on')){ App.closeProfile(); return; }
    if (drawer.classList.contains('on')) closeLib();
  }
  if (e.key === '/' && document.activeElement !== input && !drawer.classList.contains('on')
      && modalScrim.hidden && !(App.pfPanel && App.pfPanel.classList.contains('on'))){
    e.preventDefault(); openDrawer('albums');
  }
});


App.toast = toast;
App.askConfirm = askConfirm;
App.skeleton = skeleton;
App.loadDrawer = loadDrawer;
App.openDrawer = openDrawer;
App.closeLib = closeLib;
})();
