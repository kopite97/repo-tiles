import {renderBoard} from './charts.js';

const el = id => document.getElementById(id);
const state = {member:'all', selected:0, end:0, temp:{}};
const initial = {audience:'public', graph:true, heatmap:true, days:14,
  heatDays:innerWidth < 440 ? 91 : innerWidth < 760 ? 182 : 365};
let data, previous, pending;

function draw() {
  if (!data) return;
  const view = {...initial, ...state.temp};
  // The public history stops at 365 days, even for a window near the oldest date.
  state.end = Math.min(state.end, data.series[0].counts.length - view.days);
  renderBoard(data, view, state, draw);
}

async function refresh() {
  if (pending || document.hidden) return;
  const request = pending = new AbortController();
  const timeout = setTimeout(() => request.abort(), 8000);
  el('retry').disabled = true;
  try {
    const response = await fetch('/embed/team/activity.json', {
      cache:'no-store', credentials:'omit', redirect:'error', signal:request.signal
    });
    if (!response.ok) throw new Error();
    const payload = await response.text();
    if (pending !== request || document.hidden || previous === payload) return;
    const {today, counts} = JSON.parse(payload);
    if (!Array.isArray(counts) || counts.length !== 365 ||
        !counts.every(n => Number.isSafeInteger(n) && n >= 0)) throw new Error();
    if (data?.today !== today) state.end = state.selected = 0;
    data = {today, timezone:'Asia/Seoul', series:[{key:'all', counts}]};
    el('board').hidden = false;
    el('notice').hidden = true;
    draw();
    previous = payload;
  } catch {
    if (pending !== request) return;
    data = previous = null;
    el('board').hidden = el('tooltip').hidden = true;
    el('notice').hidden = el('retry').hidden = false;
    el('message').textContent = '지금은 팀 활동을 표시할 수 없습니다.';
  } finally {
    clearTimeout(timeout);
    if (pending === request) {
      pending = null;
      el('retry').disabled = false;
    }
  }
}

el('retry').onclick = refresh;
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', draw);
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    pending?.abort();
    pending = null;
    el('board').hidden = el('tooltip').hidden = true;
    previous = null;
  } else refresh();
});
setInterval(refresh, 60_000);
refresh();
