/* api.js —— window.App 命名空间与共享基础工具（必须最先加载）。
   职责：esc() 全局转义（XSS 纪律）、星分/时间格式化、评价维度标签与 chips、
   fetch SSE 分帧解析（resp.body.getReader() + TextDecoder 增量解码，按空行 \n\n 切帧）。
   其余模块统一从 window.App 取用共享成员。 */
window.App = window.App || {};
(function(App){

App.esc = function esc(s){
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
App.fmtStars = function fmtStars(v){
  return v == null ? '' : Number(v).toFixed(1);
}
App.fmtTime = function fmtTime(s){
  return String(s || '').slice(0, 16).replace('T', ' ');
}

App.DIM_NAMES = {production:'制作', mixing:'混音', vocals:'人声', lyrics:'歌词',
  energy:'能量', coherence:'整体性', originality:'原创性', songwriting:'写作', arrangement:'编曲'};

App.dimensionChips = function dimensionChips(dims){
  const entries = Object.entries(dims || {});
  if (!entries.length) return '';
  return `<div class="dims">` + entries.map(([k, v]) => {
    const n = Number(v);
    return `<span class="dim ${n >= 0 ? 'up' : 'down'}">${App.esc(App.DIM_NAMES[k] || k)} ${n > 0 ? '+' : ''}${n}</span>`;
  }).join('') + `</div>`;
}

/* SSE 分帧解析：每解析出一个完整 data: 事件就回调 onEvent(ev)。
   帧 = 以空行（\n\n）分隔的块；块内取 data: 行 JSON.parse，坏帧静默跳过。
   与后端 sse() 输出（data: {json}\n\n）一一对应；事件类型由调用方分发。 */
App.readSSE = async function readSSE(resp, onEvent){
  const reader = resp.body.getReader();
  const dec = new TextDecoder();
  let buf = '';
  while (true){
    const {value, done} = await reader.read();
    if (done) break;
    buf += dec.decode(value, {stream: true});
    const parts = buf.split('\n\n');
    buf = parts.pop();
    for (const part of parts){
      const line = part.split('\n').find(l => l.startsWith('data:'));
      if (!line) continue;
      let ev; try { ev = JSON.parse(line.slice(5).trim()); } catch { continue; }
      onEvent(ev);
    }
  }
};

})(window.App);
