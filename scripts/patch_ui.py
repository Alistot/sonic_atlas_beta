"""把专辑库抽屉写进 web/index.html。用独立脚本是为了避免 heredoc 里的转义把 JS 搞坏。"""
import pathlib

html_path = pathlib.Path("web/index.html")
html = html_path.read_text()

CSS = r"""
  /* ── 专辑库抽屉 ── */
  .lib-btn{
    display:flex; align-items:center; justify-content:space-between; gap:10px; width:100%;
    font:inherit; font-size:13px; text-align:left; cursor:pointer; padding:11px 13px;
    border:1px solid var(--rule); border-radius:var(--r); background:var(--paper-2);
    color:var(--ink); transition:160ms var(--ease);
  }
  .lib-btn:hover{border-color:var(--accent); color:var(--accent); background:var(--accent-soft)}
  .lib-btn b{font-family:var(--mono); font-weight:500; font-size:12px; color:var(--ink-3)}

  .scrim{position:fixed; inset:0; background:rgba(21,19,15,.28); opacity:0; pointer-events:none;
    transition:opacity 200ms var(--ease); z-index:20}
  .scrim.on{opacity:1; pointer-events:auto}

  .drawer{
    position:fixed; top:0; right:0; bottom:0; width:min(440px,94vw); z-index:21;
    background:var(--paper); border-left:1px solid var(--rule);
    transform:translateX(102%); transition:transform 260ms var(--ease);
    display:flex; flex-direction:column; box-shadow:-18px 0 40px rgba(21,19,15,.07);
  }
  .drawer.on{transform:none}
  .dhead{padding:20px 20px 12px; border-bottom:1px solid var(--rule)}
  .dhead .t{font-family:var(--serif); font-size:20px; display:flex; align-items:center;
    justify-content:space-between}
  .dhead .x{font:inherit; background:none; border:none; cursor:pointer; color:var(--ink-3);
    font-size:20px; line-height:1; padding:2px 6px}
  .dhead .x:hover{color:var(--accent)}
  .dctl{display:flex; gap:8px; margin-top:14px}
  .dctl input, .dctl select{
    font:inherit; font-size:12.5px; padding:8px 10px; border:1px solid var(--rule);
    border-radius:8px; background:var(--paper-2); color:var(--ink); min-height:36px;
  }
  .dctl input{flex:1; min-width:0}
  .dctl input:focus, .dctl select:focus{outline:none; border-color:var(--accent)}

  .dbody{flex:1; overflow:auto; padding:12px 12px 28px}
  .row{
    display:flex; gap:12px; align-items:baseline; padding:11px 10px; border-radius:9px;
    cursor:pointer; border:1px solid transparent; transition:140ms var(--ease);
  }
  .row:hover{background:var(--paper-2); border-color:var(--rule)}
  .row .main{min-width:0; flex:1}
  .row .ti{font-family:var(--serif); font-size:14.5px; white-space:nowrap; overflow:hidden;
    text-overflow:ellipsis}
  .row .me{font-size:11.5px; color:var(--ink-3); white-space:nowrap; overflow:hidden;
    text-overflow:ellipsis}
  .row .st{font-family:var(--mono); font-size:13px; color:var(--accent); white-space:nowrap}
  .empty{color:var(--ink-3); font-size:12.5px; padding:22px 10px; text-align:center}

  .detail{padding:4px 6px 10px}
  .detail h3{font-family:var(--serif); font-size:19px; margin:2px 0 4px; line-height:1.3}
  .detail .by{font-size:12.5px; color:var(--ink-2); margin-bottom:14px}
  .kv{display:grid; grid-template-columns:88px 1fr; gap:7px 12px; font-size:12.5px;
    padding:12px 0; border-top:1px solid var(--rule); border-bottom:1px solid var(--rule)}
  .kv dt{color:var(--ink-3); margin:0}
  .kv dd{margin:0; color:var(--ink)}
  .quote{font-family:var(--serif); font-size:14px; line-height:1.75; color:var(--ink);
    background:var(--paper-2); border-left:2px solid var(--accent); padding:11px 13px;
    border-radius:0 8px 8px 0; margin:14px 0}
  .quote .who{font-family:var(--sans); font-size:11px; color:var(--ink-3); display:block;
    margin-bottom:5px; letter-spacing:.03em}
  .dims{display:flex; flex-wrap:wrap; gap:6px; margin:10px 0 16px}
  .dim{font-size:11px; padding:3px 9px; border-radius:999px; border:1px solid var(--rule);
    background:var(--paper-2); color:var(--ink-2)}
  .dim.up{color:#2F6B45; border-color:#C9DCCF; background:#EFF6F0}
  .dim.down{color:var(--accent); border-color:#EBCFC7; background:var(--accent-soft)}
  .hist{font-size:12px; color:var(--ink-2); margin:6px 0 18px}
  .hist div{padding:5px 0; border-bottom:1px dashed var(--rule); display:flex; gap:8px}
  .hist .n{font-family:var(--mono); color:var(--ink-3); font-size:11px; min-width:34px}
  .danger{
    font:inherit; font-size:12px; padding:8px 14px; border-radius:999px; cursor:pointer;
    border:1px solid #E3C3BB; background:transparent; color:var(--accent); transition:150ms var(--ease)
  }
  .danger:hover{background:var(--accent-soft)}
  .dnote{font-size:11px; color:var(--ink-3); margin-top:8px}

  /* 输入区 */"""

html = html.replace("  /* 输入区 */", CSS, 1)

ASIDE = r"""    <button class="lib-btn" id="open-lib">
      <span>我的专辑库</span><b id="lib-count">–</b>
    </button>
    <div>
      <div class="sect-title">试着说</div>"""
html = html.replace("""    <div>
      <div class="sect-title">试着说</div>""", ASIDE, 1)

DRAWER = r"""
<div class="scrim" id="scrim"></div>
<aside class="drawer" id="drawer" aria-label="我的专辑库">
  <div class="dhead">
    <div class="t"><span id="dtitle">我的专辑库</span><button class="x" id="dclose">×</button></div>
    <div class="dctl">
      <input id="dq" placeholder="搜专辑、艺人、流派…">
      <select id="dsort">
        <option value="rating">按评分</option>
        <option value="recent">按最近评价</option>
        <option value="title">按专辑名</option>
      </select>
    </div>
  </div>
  <div class="dbody" id="dbody"></div>
</aside>
"""
html = html.replace("</div>\n\n<script>", "</div>\n" + DRAWER + "\n<script>", 1)

JS = r"""
/* ── 专辑库抽屉 ── */
let LIB = [];
const drawer = document.getElementById('drawer');
const scrim  = document.getElementById('scrim');
const dbody  = document.getElementById('dbody');

function openLib(){ drawer.classList.add('on'); scrim.classList.add('on'); loadLib(); }
function closeLib(){ drawer.classList.remove('on'); scrim.classList.remove('on');
  document.getElementById('dtitle').textContent = '我的专辑库'; loadLib(); }

async function loadLib(){
  try{
    const r = await fetch('/api/albums?limit=200'); const d = await r.json();
    LIB = d.albums || [];
    document.getElementById('lib-count').textContent = LIB.length;
    renderList();
  }catch(e){ dbody.innerHTML = '<div class="empty">读不到专辑库</div>'; }
}

function renderList(){
  const q = (document.getElementById('dq').value || '').trim().toLowerCase();
  const sort = document.getElementById('dsort').value;
  let rows = LIB.filter(a=>{
    if(!q) return true;
    return (a.title||'').toLowerCase().includes(q)
        || (a.artist||'').toLowerCase().includes(q)
        || (a.genres||[]).join(' ').toLowerCase().includes(q);
  });
  rows.sort((a,b)=>{
    if(sort==='title') return (a.title||'').localeCompare(b.title||'');
    if(sort==='recent') return String(b.album_id).localeCompare(String(a.album_id));
    return (b.stars ?? -1) - (a.stars ?? -1);
  });
  if(!rows.length){ dbody.innerHTML = '<div class="empty">没有匹配的专辑</div>'; return; }
  dbody.innerHTML = rows.map(a=>`
    <div class="row" data-id="${a.album_id}">
      <div class="main">
        <div class="ti">${esc(a.title||'')}</div>
        <div class="me">${esc(a.artist||'')}${a.year? ' · '+a.year : ''} · ${esc((a.genres||[]).slice(0,2).join('/'))}</div>
      </div>
      <div class="st">${a.stars!=null ? '★'+a.stars : '未评'}</div>
    </div>`).join('');
}

async function openDetail(id){
  document.getElementById('dtitle').textContent = '专辑详情';
  dbody.innerHTML = '<div class="empty">读取中…</div>';
  try{
    const r = await fetch('/api/albums/'+id); const d = await r.json();
    if(!d.ok){ dbody.innerHTML = '<div class="empty">'+esc(d.error||'读取失败')+'</div>'; return; }
    const a = d.album;
    const revs = (a.reviews||[]);
    const cur = revs.length ? revs[0] : null;      // 接口按时间倒序，第一条是当前生效版本
    const dimName = {production:'制作', mixing:'混音', vocals:'人声', lyrics:'歌词',
      energy:'能量', coherence:'整体性', originality:'原创性', songwriting:'写作',
      arrangement:'编曲'};
    const dims = cur ? Object.entries(cur.dims||{}).map(([k,v])=>
      `<span class="dim ${v>0?'up':'down'}">${esc(dimName[k]||k)} ${v>0?'+':''}${v}</span>`).join('') : '';
    const hist = revs.slice(1).map(rv=>
      `<div><span class="n">#${rv.review_id}</span><span>${rv.stars!=null?'★'+rv.stars:'无评分'} · ${esc((rv.created_at||'').slice(0,16).replace('T',' '))}</span></div>`).join('');

    dbody.innerHTML = `
      <div class="detail">
        <h3>${esc(a.title||'')}</h3>
        <div class="by">${esc(a.artist||'')}${a.year? ' · '+a.year:''}${a.type? ' · '+esc(a.type):''}</div>
        <dl class="kv">
          <dt>流派</dt><dd>${esc((a.genres||[]).join(' / ')||'未标注')}</dd>
          <dt>国家或地区</dt><dd>${esc(a.country||'未知')}</dd>
          <dt>语言</dt><dd>${esc(a.language_display || a.language || '未知')}</dd>
          <dt>网站评分</dt><dd>${a.mb_score!=null? 'MusicBrainz '+a.mb_score+'/5（'+ (a.mb_votes||0) +' 票）':'无'}</dd>
          <dt>我的评分</dt><dd>${a.stars!=null? '★'+a.stars : '未评分'}</dd>
          <dt>评价次数</dt><dd>${a.review_count||0}</dd>
        </dl>
        ${cur ? `<div class="quote"><span class="who">${esc((cur.created_at||'').slice(0,10))} 你说的</span>${esc(cur.body||'')}</div>` : ''}
        ${dims ? `<div class="dims">${dims}</div>` : ''}
        ${hist ? `<div class="sect-title" style="margin-bottom:6px">改口记录</div><div class="hist">${hist}</div>` : ''}
        <button class="danger" data-del="${a.id}">删除这张（含全部评价）</button>
        <div class="dnote">删除会先落 JSON 备份到 data/deleted/，可还原。</div>
      </div>`;
  }catch(e){ dbody.innerHTML = '<div class="empty">读取失败</div>'; }
}

async function deleteAlbum(id){
  const first = await fetch('/api/albums/'+id+'/delete', {method:'POST',
    headers:{'Content-Type':'application/json'}, body: JSON.stringify({confirm:false})});
  const info = await first.json();
  if(!info.need_confirm){ alert(info.error || '删除失败'); return; }
  if(!confirm('删除《'+info.title+'》及其 '+info.reviews+' 条评价？删前会存备份。')) return;
  const r = await fetch('/api/albums/'+id+'/delete', {method:'POST',
    headers:{'Content-Type':'application/json'}, body: JSON.stringify({confirm:true})});
  const res = await r.json();
  if(res.ok){ closeLib(); refreshStats(); }
  else alert(res.error || '删除失败');
}

document.getElementById('open-lib').addEventListener('click', openLib);
document.getElementById('dclose').addEventListener('click', closeLib);
scrim.addEventListener('click', closeLib);
document.getElementById('dq').addEventListener('input', renderList);
document.getElementById('dsort').addEventListener('change', renderList);
dbody.addEventListener('click', e=>{
  const del = e.target.closest('[data-del]');
  if(del){ deleteAlbum(del.dataset.del); return; }
  const row = e.target.closest('.row');
  if(row) openDetail(row.dataset.id);
});
document.addEventListener('keydown', e=>{
  if(e.key==='Escape') closeLib();
  if(e.key==='/' && document.activeElement!==document.getElementById('input')
     && !drawer.classList.contains('on')){ e.preventDefault(); openLib(); }
});

greet(); refreshStats(); autoGrow(); input.focus();"""

html = html.replace("greet(); refreshStats(); autoGrow(); input.focus();", JS, 1)
html_path.write_text(html)
print("前端已写入：抽屉 + 列表 + 详情 + 删除")
