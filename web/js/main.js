/* main.js —— 全局状态、开场 welcome（黑胶盘面动画入口）、统计卡刷新、init。
   第二个加载（在 api.js 之后）：App.state / App.sessionId / App.refreshStats
   供 chat / library / profile 取用；init 挂在 DOMContentLoaded，
   其余模块就绪后执行。 */
window.App = window.App || {};
(function(App){
  const thread = document.getElementById('thread-inner');

const sessionId = (localStorage.getItem('sa_sid') || (crypto.randomUUID ? crypto.randomUUID() : 'sid-' + Date.now()));
localStorage.setItem('sa_sid', sessionId);
App.sessionId = sessionId;

const state = {
  tab: 'albums',
  detailId: null,
  profile: null,
  lib: [],
  reviews: [],
  prefs: [],
  taste: null,
  q: '',
  sort: 'rating',
};
App.state = state;

/* ── 开场 ── */
function greet(){
  const w = document.createElement('section');
  w.className = 'welcome reveal';
  w.setAttribute('aria-label', '欢迎');
  w.innerHTML = `
    <div class="welcome-copy">
      <div class="eyebrow"><b>001</b> PRIVATE LISTENING INDEX</div>
      <h1>听进去，<br><span class="hl">记下来。</span></h1>
      <p>这是你一个人的听觉档案。随口说一句听后感，我抓元数据、记下你的判断；也可以问我库里的事，或者让我按你的口味找下一张。评价随时能在「评价管理」里单独删掉。</p>
      <div class="welcome-tags"><span>事实录入</span><span>聊专辑</span><span>库内检索</span><span>同轴推荐</span><span>Excel 导出</span></div>
    </div>
    <div class="welcome-art" aria-hidden="true">
      <span class="orbit"></span><span class="orbit-b"></span><span class="disc"></span>
    </div>`;
  thread.appendChild(w);
}
App.greet = greet;

/* ── 状态与统计 ── */
async function refreshStats(){
  try{
    const r = await fetch('/api/health'); const d = await r.json();
    const c = d.counts || {};
    const active = c.active_reviews != null ? c.active_reviews : c.reviews;
    document.getElementById('s-albums').textContent = c.albums ?? '–';
    document.getElementById('s-reviews').textContent = active ?? '–';
    document.getElementById('s-versions').textContent = `共 ${c.reviews ?? '–'} 条版本`;
    document.getElementById('lib-count').textContent = c.albums ?? '–';
    document.getElementById('rev-count').textContent = active ?? '–';
    document.getElementById('tab-albums-n').textContent = c.albums ?? '–';
    document.getElementById('tab-reviews-n').textContent = active ?? '–';

    const on = d.llm.provider !== 'offline';
    document.getElementById('dot').className = 'dot' + (on ? '' : ' off');
    // 四种状态要说清：在线 / 在线但端点被纠正 / 配了但不通 / 没配
    let label;
    if (on && d.llm.note) label = `${d.llm.model} · 在线（端点已纠正）`;
    else if (on) label = `${d.llm.model} · 在线`;
    else if (d.llm.configured) label = '规则模式 · ' + (d.llm.reason || '模型不可用');
    else label = '离线规则模式';
    document.getElementById('llm-status').textContent = label;
    document.getElementById('llm-status').title =
      [d.llm.base_url, d.llm.note, d.llm.reason].filter(Boolean).join(' · ');
    document.getElementById('tool-count').textContent = `${(d.tools || []).length} 个工具`;
  }catch(e){
    document.getElementById('llm-status').textContent = '服务未连接';
    document.getElementById('dot').className = 'dot off';
  }
}
App.refreshStats = refreshStats;

/* ── init：welcome 黑胶开场 → 统计卡 → 输入框就位 ── */
document.addEventListener('DOMContentLoaded', () => {
  greet();
  App.refreshStats();
  App.autoGrow();            // chat.js 提供
  document.getElementById('input').focus();
});

})(window.App);
