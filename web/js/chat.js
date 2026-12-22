/* chat.js —— 消息流：user/agent 消息、录入回执卡、推荐卡、followup 按钮、
   执行轨迹 details（最终渲染 + Phase 7 实时流式追加）、composer 与防 busy 重入。
   依赖 window.App：esc/dimensionChips/readSSE（api.js）、state/sessionId/refreshStats（main.js）、
   loadDrawer/toast（library.js，运行期经 App 调用）。 */
(function(){
const { esc, dimensionChips, readSSE } = App;
const state = App.state;
const sessionId = App.sessionId;
const refreshStats = App.refreshStats;

const thread = document.getElementById('thread-inner');
const threadBox = document.getElementById('thread');
const input = document.getElementById('input');
const sendBtn = document.getElementById('send');
const drawerEl = document.getElementById('drawer');

function scrollDown(){
  if (window.matchMedia('(max-width: 900px)').matches){
    window.scrollTo(0, document.documentElement.scrollHeight);
  } else {
    threadBox.scrollTop = threadBox.scrollHeight;
  }
}

const LABEL = {ingest:'录入评价', album_chat:'聊专辑', artist_chat:'聊乐队 / 艺人',
  library_query:'查我的库', recommend:'推荐', correct:'更正', smalltalk:'闲聊'};
const TOOLNAME = {mb_search:'MusicBrainz 检索', album_ingest:'抓取专辑', review_save:'写入评价',
  review_search:'检索评价', db_query:'查库', preference_profile:'读口味画像', mb_browse:'按流派外探',
  web_research:'查外部资料', score:'打分排序', explain:'写推荐理由', rec_log:'记录推荐',
  anchor:'锁定种子', edition:'版式与曲目', rematch:'重新定位', disambiguate:'同名消歧',
  artist_profile:'艺人档案', library_common:'库内共通点', editorial:'Pitchfork / RYM',
  identity:'认这张专辑', fingerprint:'拆声音坐标', propose:'找同轴唱片', filter:'硬过滤',
  tracklist:'曲目表', llm:'模型环节', resolver:'多源定位', research:'收集专辑资料'};
// 计划里的动作是英文 id，直接摊给用户看像调试信息
const ACTION_CN = {read_preferences:'读口味画像', library_candidates:'库内候选', anchor:'锁定种子专辑',
  mb_browse:'外部检索', fingerprint:'拆声音坐标', propose:'找同轴唱片', filter:'硬过滤',
  score:'打分排序', explain:'写理由与介绍', log:'记录推荐',
  confirm:'确认专辑与艺人', genre:'讲音乐流派', year:'确认创作年代', artist:'讲这位艺术家',
  background:'讲创作背景', clues:'讲专辑线索', influences:'讲它受谁影响', impact:'讲它对后来的影响',
  hook:'提一个可聊的点', ask:'问听感与方向'};

/* 轨迹条目渲染：plan 与工具事件共用；最终渲染（addAgent）与实时追加（send）同一格式 */
function traceItemHtml(t){
  if (t.type === 'plan') return `<li><i>plan</i>${esc(t.goal || '')}</li>`;
  return `<li><i>${esc(TOOLNAME[t.tool] || t.tool)}</i>${esc(t.digest || '')}</li>`;
}

/* ── 录入回执卡：事实、评分、维度一眼看清 ── */
function renderReceipt(r){
  const created = r.state === 'created';
  const rated = r.stars != null;
  const types = [r.type, ...(r.secondary_types || [])].filter(Boolean);
  const meta = [r.year || '年份未知', [r.country, r.language].filter(Boolean).join(' · ') || '国家或地区未知',
                types.filter(t => t && t !== 'Album').join(' / ')].filter(Boolean).join(' · ');
  const genres = (r.genres || []).map(g => `<span class="genre">${esc(g)}</span>`).join('');
  const mb = (r.mb_score != null && (r.mb_votes || 0) >= 10)
    ? `<div class="rc-meta">MusicBrainz ${esc(r.mb_score)}/5 · ${esc(r.mb_votes)} 票</div>` : '';
  const dims = dimensionChips(r.dims);
  let lower = '';
  if (r.body) lower += `<div class="rc-quote"><b>你刚才说的</b>${esc(r.body)}</div>`;
  if (r.complaint) lower += `<p class="rc-complaint">我记下的嫌弃点：“${esc(r.complaint)}”</p>`;
  if (dims) lower += dims;
  const notes = [];
  if (r.supersede) notes.push('这条评价串在旧评价后面，旧观点保留，以后能看出你改口。');
  if (r.review_recorded === false) notes.push('这句评价之前已经记过了，没有重复写。');
  if (notes.length) lower += `<p class="rc-note">${esc(notes.join(' '))}</p>`;
  return `<section class="receipt" aria-label="录入回执">
    <div class="receipt-top">
      <span class="stamp${created ? '' : ' is-refresh'}">${created ? '已录入 / LOGGED' : '已存在 · 元数据已刷新 / REFRESHED'}</span>
      ${r.review_recorded === false ? '' : '<span class="rid">REVIEW RECORDED</span>'}
    </div>
    <div class="receipt-main">
      <div>
        <div class="receipt-kicker">ALBUM FILE / 专辑档案</div>
        <h3>${esc(r.title || '')}</h3>
        <div class="rc-artist">${esc(r.artist || '未知艺人')}</div>
        <div class="rc-meta">${esc(meta)}</div>
        ${mb}
        ${genres ? `<div class="rc-tags">${genres}</div>` : ''}
      </div>
      <div class="rc-score${rated ? '' : ' is-empty'}">
        <span>MY RATING</span>
        ${rated ? `<b>${Number(r.stars).toFixed(1)}</b><em>/ 5</em>` : '<b>—</b><em>未评分</em>'}
      </div>
    </div>
    ${lower ? `<div class="rc-lower">${lower}</div>` : ''}
  </section>`;
}

/* ── 渲染一条 agent 回复 ── */
function addAgent({text, trace, data, intent}){
  const wrap = document.createElement('div');
  wrap.className = 'msg-agent reveal';

  let html = `<div class="who">${esc(LABEL[intent] || 'Atlas')}</div>`;
  if (data && data.receipt && data.receipt.kind === 'ingest_receipt'){
    html += renderReceipt(data.receipt);
  } else {
    html += `<div class="body">${esc(text)}</div>`;
  }

  // 聊新专辑时把评价来源摊出来：取到哪家、链接在哪，用户能自己核
  if (data && data.editorial && data.editorial.sources && data.editorial.sources.length){
    html += `<div class="srcs">评价来源：` + data.editorial.sources.map(s =>
      `<a href="${esc(s.url || '#')}" target="_blank" rel="noopener">${esc(s.title || '原文')}</a>`
    ).join(' · ') + `</div>`;
  }

  if (data && data.plan && data.plan.length){
    html += `<div class="plan"><div class="plan-head"><b>RUN OF SHOW</b><span>${esc(data.goal || '本轮计划')}</span></div><ol class="plan-list">`;
    html += data.plan.map((s, i) => {
      const label = ACTION_CN[s.action] || s.action;
      const digest = s.result_digest || s.detail || '';
      return `<li><span class="pn">${String(i + 1).padStart(2, '0')}</span><span>${esc(label)}${digest ? ' — ' + esc(digest) : ''}</span></li>`;
    }).join('');
    html += `</ol></div>`;
  }

  if (data && data.candidates && data.candidates.length){
    const anchorArtist = ((data.anchor || {}).artist || '').toLowerCase();
    html += `<div class="cards">` + data.candidates.map((c, i) => {
      const same = anchorArtist && (c.artist || '').toLowerCase() === anchorArtist;
      const tags = (c.genres || []).slice(0, 2).map(g => `<span class="tag">${esc(g)}</span>`).join('');
      const src = same ? `<span class="tag same">同一艺人</span>`
                       : `<span class="tag">${(c.source === 'llm' || c.source === 'mb' || c.source === 'resolver') ? '库外' : '库内'}</span>`;
      return `
      <article class="card" style="animation-delay:${50 + i * 70}ms">
        <div class="rank">${String(i + 1).padStart(2, '0')}</div>
        <div class="cbody">
          <h4>${esc(c.title)}</h4>
          <div class="meta">
            <span>${esc(c.artist)}</span><span class="sep">/</span>
            <span>${esc(c.year || '—')}</span>${tags}${src}
          </div>
          ${c.intro ? `<p class="intro">${esc(c.intro)}</p>` : ''}
          ${c.reason ? `<div class="why">${esc(c.reason)}</div>` : ''}
          <div class="act" data-album="${c.album_id ?? ''}" data-rg="${esc(c.mb_rg_id || '')}">
            <button type="button" class="fb" data-act="accepted">想听这张</button>
            <button type="button" class="fb" data-act="ignored">不感兴趣</button>
          </div>
        </div>
      </article>`;
    }).join('') + `</div>`;
  }

  // 接着聊：把 agent 建议的下一句做成按钮，点了直接发
  if (data && data.followups && data.followups.length){
    html += `<div class="follow"><span class="lbl">接着聊</span>` +
      data.followups.map(t => `<button type="button" data-send="${esc(t)}">${esc(t)}</button>`).join('') + `</div>`;
  }

  if (trace && trace.length){
    html += `<details class="trace"><summary>执行轨迹 ${trace.length} 步</summary><ol>` +
      trace.map(traceItemHtml).join('') + `</ol></details>`;
  }

  wrap.innerHTML = html;
  thread.appendChild(wrap); scrollDown();
}

/* 用户消息气泡（Phase 7 拆分时遗漏，致 send() 抛 ReferenceError 卡死发送） */
function addUser(text){
  const w = document.createElement('div');
  w.className = 'msg-user reveal';
  w.innerHTML = `<p>${esc(text)}</p>`;
  thread.appendChild(w); scrollDown();
}

function addNotice(text, isErr){
  const w = document.createElement('div');
  w.className = 'msg-agent notice reveal' + (isErr ? ' err' : '');
  w.innerHTML = `<div class="who">${isErr ? '出错' : '提示'}</div><div class="body">${esc(text)}</div>`;
  thread.appendChild(w); scrollDown();
}

/* ── 发消息 ── */
let busy = false;
async function send(text){
  if (!text.trim() || busy) return;
  busy = true; sendBtn.disabled = true;
  addUser(text);
  input.value = ''; autoGrow();

  const pending = document.createElement('div');
  pending.className = 'msg-agent reveal';
  pending.innerHTML = `<div class="who">Atlas</div>
    <div class="typing"><span></span><span></span><span></span><em style="font-style:normal;margin-left:6px" id="phase">在想…</em></div>`;
  thread.appendChild(pending); scrollDown();
  const phase = pending.querySelector('#phase');

  let trace = [], finalMsg = null, intent = null, errText = null;

  // Phase 7：后端 trace 事件边执行边推（recommend 流程），在 pending 消息里
  // 挂一个实时轨迹 details 逐条追加；非流式 agent 的 trace 完成后一次性成批
  // 到达——同一条追加路径天然兼容两种节奏。最终回复仍由 addAgent 一次性
  // 渲染全量轨迹（summary「执行轨迹 N 步」格式不变）。
  let liveTrace = null;
  function ensureLiveTrace(taskId){
    if (!liveTrace){
      liveTrace = document.createElement('details');
      liveTrace.className = 'trace';
      liveTrace.open = true;
      liveTrace.innerHTML = `<summary>执行轨迹 0 步</summary><ol></ol>`;
      pending.appendChild(liveTrace); scrollDown();
    }
    if (taskId && !liveTrace.dataset.taskId){
      liveTrace.dataset.taskId = taskId;
      const li = document.createElement('li');
      li.innerHTML = `<i>task</i>任务 ${esc(taskId)} · 轨迹实时更新中`;
      liveTrace.querySelector('ol').prepend(li);
    }
    liveTrace.querySelector('summary').textContent = liveTrace.dataset.taskId
      ? `任务 ${liveTrace.dataset.taskId} · 轨迹实时更新中（${trace.length} 步）`
      : `执行轨迹 ${trace.length} 步`;
    return liveTrace;
  }

  try{
    const resp = await fetch('/api/chat', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({message: text, session_id: sessionId})
    });
    if (!resp.ok || !resp.body) throw new Error('HTTP ' + resp.status);
    // 分帧解析（getReader + TextDecoder + \n\n 切帧）在 api.js 的 readSSE
    await readSSE(resp, ev => {
      if (ev.type === 'intent'){ intent = ev.intent; phase.textContent = (LABEL[intent] || '处理') + '…'; }
      else if (ev.type === 'task'){ ensureLiveTrace(ev.task_id || ''); }
      else if (ev.type === 'tool' || ev.type === 'plan'){
        trace.push(ev); phase.textContent = '执行中…';
        ensureLiveTrace('').querySelector('ol').insertAdjacentHTML('beforeend', traceItemHtml(ev));
      }
      else if (ev.type === 'message'){ finalMsg = ev; }
      else if (ev.type === 'error'){ errText = ev.message; }
      // done：本轮结束标记，收到即可，无需渲染
    });
  }catch(e){
    errText = String(e.message || e);
  }

  pending.remove();
  if (errText && !finalMsg){ addNotice(errText, true); }
  else if (finalMsg){ addAgent({text: finalMsg.text, trace, data: finalMsg.data, intent: finalMsg.intent || intent}); }
  else { addNotice('没有收到回复，服务可能中断了。', true); }

  busy = false; sendBtn.disabled = false;
  refreshStats();
  if (drawerEl.classList.contains('on') && !state.detailId) App.loadDrawer();
  if (!window.matchMedia('(max-width: 900px)').matches) input.focus();
}

/* ── 输入框 ── */
function autoGrow(){
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 150) + 'px';
  document.getElementById('counter').textContent = input.value.length ? input.value.length + ' 字' : '';
}
input.addEventListener('input', autoGrow);
input.addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey){ e.preventDefault(); send(input.value); }
});
sendBtn.addEventListener('click', () => send(input.value));

document.addEventListener('click', e => {
  const trigger = e.target.closest('[data-send]');
  if (trigger && !busy){
    e.preventDefault();
    send(trigger.dataset.send || trigger.textContent.trim());
  }
});

thread.addEventListener('click', async e => {
  const btn = e.target.closest('.fb'); if (!btn) return;
  const box = btn.closest('.act');
  const album = box.dataset.album ? Number(box.dataset.album) : null;
  const rg = box.dataset.rg || null;
  const action = btn.dataset.act;
  box.querySelectorAll('.fb').forEach(b => b.disabled = true);
  btn.classList.add('done');
  btn.textContent = action === 'accepted' ? '已记下：想听' : '已记下：不感兴趣';
  try{
    const r = await fetch('/api/feedback', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({album_id: album, mb_rg_id: rg, action})});
    if (!r.ok) throw new Error('HTTP ' + r.status);
  }catch(err){
    btn.textContent = '没记上，稍后再试';
    App.toast('反馈没有送达，稍后再试一次', true);
  }
});

App.send = send;
App.autoGrow = autoGrow;
})();
