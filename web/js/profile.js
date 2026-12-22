/* profile.js —— 用户画像弹窗 pf-panel：统计条形图、LLM 叙事（规则综述先行，
   模型画像异步重绘）、偏好记忆摘要。
   依赖 window.App：esc/DIM_NAMES（api.js）、state（main.js）、
   skeleton/openDrawer（library.js）。对外暴露：openProfile / closeProfile / pfPanel。 */
(function(){
const esc = App.esc;
const DIM_NAMES = App.DIM_NAMES;
const state = App.state;
const skeleton = App.skeleton;
const openDrawer = App.openDrawer;

/* ── 用户画像面板 ── */
const pfPanel = document.getElementById('pf-panel');
const pfScrim = document.getElementById('pf-scrim');
const pfBody = document.getElementById('pf-body');
const pfRegen = document.getElementById('pf-regen');
let pfBusy = false, pfTimer = null;

function pfBarRows(items, opts){
  const o = opts || {};
  const max = Math.max(1, ...items.map(x => o.value(x)));
  return items.map(x => {
    const v = o.value(x);
    const label = o.label(x);
    const neg = o.neg ? o.neg(x) : false;
    return `<div class="pf-bar-row${neg ? ' neg' : ''}">
      <span class="pf-bar-name">${esc(o.name(x))}</span>
      <span class="pf-bar-val">${esc(label)}</span>
      <div class="pf-bar-track"><i style="width:${Math.max(5, Math.round(v / max * 100))}%"></i></div>
    </div>`;
  }).join('');
}

function renderProfile(d, narrative, source, note){
  const st = d.stats || {};
  const top = d.top_genres || [];
  const avoid = d.avoid_genres || [];
  const dims = d.dimensions || [];
  const maxDim = Math.max(1, ...dims.map(x => Math.abs(Number(x.avg_polarity) || 0)));
  const dimRows = dims.slice(0, 8).map(x => {
    const p = Number(x.avg_polarity) || 0;
    return `<div class="pf-bar-row${p < 0 ? ' neg' : ''}">
      <span class="pf-bar-name">${esc(x.dim_zh || DIM_NAMES[x.dim] || x.dim)}</span>
      <span class="pf-bar-val">${p > 0 ? '+' : ''}${p.toFixed(2)} · ${x.mentions} 次</span>
      <div class="pf-bar-track"><i style="width:${Math.max(6, Math.round(Math.abs(p) / maxDim * 100))}%"></i></div>
    </div>`;
  }).join('');
  const tags = (items, cls) => (items || []).map(x =>
    `<span class="pf-tag ${cls || ''}">${esc(x.name)} <b>${x.count}</b></span>`).join('');
  const mems = (d.memories || []).map(m => {
    const pos = (m.polarity || 0) >= 0;
    const ev = m.evidence_count ? ` · ${m.evidence_count} 条评价证据` : '';
    return `<div class="pf-mem">
      <span class="pol${pos ? '' : ' neg'}">${pos ? '正向' : '负向'}</span>
      <div>${esc(m.statement || '')}<small>${m.basis === 'explicit' ? '你明确写的' : '从评价推断'}${ev}</small></div>
    </div>`;
  }).join('');
  const themes = list => (list || []).length
    ? `<ul class="pf-list">${list.map(x => `<li>${esc(x)}</li>`).join('')}</ul>`
    : `<p class="pf-empty">还不够多，先多记几条带原话的评价。</p>`;
  const drift = (d.taste_drift || []).length
    ? `<div class="pf-drift">${d.taste_drift.map(x =>
        `<span>${esc(x.year || '—')} · 均分 ${esc(x.avg_stars ?? '—')}（${esc(x.reviews ?? 0)} 条）</span>`).join('')}</div>`
    : `<p class="pf-empty">记录还在同一年里，暂时看不出年度漂移。</p>`;

  const rated = st.would_relisten_rate != null;
  pfBody.innerHTML = `
    <div class="pf-portrait${source === 'rule' && note && note.includes('正在生成') ? ' is-loading' : ''}" id="pf-portrait">
      <div class="pf-portrait-label">
        <b>${source === 'llm' ? 'AI PORTRAIT' : 'RULE PORTRAIT'}</b>
        <span>${source === 'llm' ? '模型根据你的档案写成' : '规则综述'}</span>
      </div>
      <p class="pf-portrait-text" id="pf-portrait-text">${esc(narrative || d.summary || '')}</p>
      ${note ? `<p class="pf-note" id="pf-note">${esc(note)}</p>` : '<p class="pf-note" id="pf-note"></p>'}
    </div>
    <div class="pf-stats">
      <div class="pf-stat acid"><b>${esc(st.albums ?? 0)}</b><span>专辑 / Albums</span></div>
      <div class="pf-stat"><b>${esc(st.reviews ?? 0)}</b><span>评价 / Reviews</span></div>
      <div class="pf-stat"><b>${st.avg_stars != null ? Number(st.avg_stars).toFixed(2) : '—'}</b><span>平均分 / Avg</span></div>
      <div class="pf-stat"><b>${rated ? Math.round(st.would_relisten_rate * 100) + '%' : '—'}</b><span>愿意再听 / Replay</span></div>
    </div>
    <div class="pf-grid">
      <section class="pf-card">
        <h4><span>偏爱的流派</span><i>Top genres</i></h4>
        ${top.length ? pfBarRows(top, {
          value: x => x.albums || 1,
          name: x => x.genre,
          label: x => (x.avg_stars != null ? Number(x.avg_stars).toFixed(1) + '★ · ' : '') + (x.albums || 0) + ' 张'
        }) : '<p class="pf-empty">还没有形成明显的流派偏好。</p>'}
      </section>
      <section class="pf-card">
        <h4><span>要避开的流派</span><i>Avoid</i></h4>
        ${avoid.length ? pfBarRows(avoid, {
          value: x => x.albums || 1,
          name: x => x.genre,
          label: x => (x.avg_stars != null ? Number(x.avg_stars).toFixed(1) + '★ · ' : '') + (x.albums || 0) + ' 张',
          neg: () => true
        }) : '<p class="pf-empty">目前没有明显低分的流派。</p>'}
      </section>
      <section class="pf-card">
        <h4><span>最在意的维度</span><i>Dimensions</i></h4>
        ${dimRows || '<p class="pf-empty">写评价时提到制作、人声、编曲等维度后，这里会显示你的敏感项。</p>'}
      </section>
      <section class="pf-card">
        <h4><span>收藏分布</span><i>Decades / 地区 / 语言</i></h4>
        ${(d.decades || []).length ? `<div class="pf-tagwrap" style="margin-bottom:10px">${(d.decades || []).map(x => `<span class="pf-tag">${esc(x.name)} <b>${x.count}</b></span>`).join('')}</div>` : ''}
        ${(d.countries || []).length ? `<div class="pf-tagwrap" style="margin-bottom:10px">${tags(d.countries)}</div>` : ''}
        ${(d.languages || []).length ? `<div class="pf-tagwrap">${tags(d.languages, 'hot')}</div>` : ''}
        ${!(d.decades || []).length && !(d.countries || []).length && !(d.languages || []).length ? '<p class="pf-empty">还没有足够的元数据。</p>' : ''}
      </section>
      <section class="pf-card wide">
        <h4><span>长期偏好记忆</span><i>${(d.memories || []).length} 条生效</i><button type="button" data-pf-prefs>管理</button></h4>
        ${mems || '<p class="pf-empty">推断偏好至少需要 2 条评价证据；现在还没有稳定的长期倾向。</p>'}
      </section>
      <section class="pf-card">
        <h4><span>你会反复夸</span><i>Praise</i></h4>
        ${themes(d.praise_themes)}
      </section>
      <section class="pf-card">
        <h4><span>你会反复嫌</span><i>Complaints</i></h4>
        ${themes(d.complaint_themes)}
      </section>
      <section class="pf-card wide">
        <h4><span>还没碰过的流派</span><i>Unseen</i></h4>
        ${(d.unseen_genres || []).length ? `<div class="pf-tagwrap">${(d.unseen_genres || []).map(x => `<span class="pf-tag">${esc(x)}</span>`).join('')}</div>` : '<p class="pf-empty">暂时没有待探索的流派。</p>'}
        <div style="margin-top:14px">${drift}</div>
      </section>
    </div>
    <p class="pf-foot">画像只读：不改动评价与偏好记忆。「推断偏好」必须有至少 2 条评价作为证据，单次对话不会升级为长期偏好。</p>`;
}

async function generateProfileNarrative(){
  const portrait = document.getElementById('pf-portrait');
  const textEl = document.getElementById('pf-portrait-text');
  const noteEl = document.getElementById('pf-note');
  if (portrait && textEl){
    portrait.classList.add('is-loading');
    textEl.textContent = (state.taste && state.taste.summary) || '正在生成…';
    if (noteEl) noteEl.textContent = '正在根据你的评价生成模型画像…';
  }
  pfRegen.disabled = true;
  try{
    const r = await fetch('/api/profile/generate', {method: 'POST'});
    const d = await r.json();
    if (!r.ok || !d.ok) throw new Error(d.error || ('HTTP ' + r.status));
    state.taste = d;
    renderProfile(d, d.narrative || d.summary, d.source || 'rule', d.note || '');
  }catch(e){
    if (portrait){ portrait.classList.remove('is-loading'); }
    if (noteEl) noteEl.textContent = '模型画像生成失败，先保留规则综述：' + (e.message || e);
  }finally{
    pfRegen.disabled = false;
  }
}

async function loadProfile(){
  clearTimeout(pfTimer);
  pfBody.innerHTML = skeleton();
  try{
    const r = await fetch('/api/profile?refresh=true', {cache: 'no-store'});
    if (r.status === 404) throw new Error('服务端还没加载画像接口（多半是还在跑旧进程），重启 ./run.sh 后刷新页面即可');
    const d = await r.json();
    if (!r.ok || !d.ok) throw new Error(d.error || ('HTTP ' + r.status));
    state.taste = d;
    renderProfile(d, d.summary, 'rule', '正在根据你的评价生成模型画像…');
    generateProfileNarrative();
  }catch(e){
    pfBody.innerHTML = `<div class="state-box"><b>画像读取失败</b><span>${esc(e.message || e)}</span><button type="button" class="btn-ghost" id="pf-retry">重试</button></div>`;
    const retry = document.getElementById('pf-retry');
    if (retry) retry.addEventListener('click', loadProfile);
  }
}

function openProfile(){
  clearTimeout(pfTimer);
  pfPanel.hidden = false; pfScrim.hidden = false;
  requestAnimationFrame(() => { pfPanel.classList.add('on'); pfScrim.classList.add('on'); });
  document.getElementById('pf-close').focus();
  loadProfile();
}

function closeProfile(){
  pfPanel.classList.remove('on'); pfScrim.classList.remove('on');
  pfTimer = setTimeout(() => { pfPanel.hidden = true; pfScrim.hidden = true; }, 280);
}

/* ── 画像事件 ── */
document.getElementById('open-profile').addEventListener('click', openProfile);
document.getElementById('open-profile-m').addEventListener('click', openProfile);
document.getElementById('pf-close').addEventListener('click', closeProfile);
pfScrim.addEventListener('click', closeProfile);
pfRegen.addEventListener('click', generateProfileNarrative);
pfBody.addEventListener('click', e => {
  if (e.target.closest('[data-pf-prefs]')){
    closeProfile();
    openDrawer('prefs');
  }
});


App.openProfile = openProfile;
App.closeProfile = closeProfile;
App.pfPanel = pfPanel;
})();
