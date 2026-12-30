// The same chart components as the deployed widget, fed exclusively by H1 fixtures.
import {renderBoard} from '/embed/assets/charts.js';
import {periods} from '/embed/assets/model.js';

const byId = id => document.getElementById(id);
const board = byId('board');
const preview = location.pathname === '/preview';
const palette = {
  purple:['#7451d7','#bb9afa'], blue:['#2666ca','#83b9ff'],
  mint:['#0a8067','#87e2ca'], orange:['#c05c0b','#ffb283']
};
const dark = matchMedia('(prefers-color-scheme: dark)');
const sheet = document.createElement('link');
sheet.rel = 'stylesheet';
sheet.href = '/app/frame.css';
document.head.append(sheet);
const title = document.createElement('h2');
title.className = 'custom';
board.prepend(title);
if (location.pathname.startsWith('/embed/w/')) {
  const logo = board.querySelector('footer .flex');
  const start = document.createElement('a');
  start.href = '/start';
  start.target = '_blank';
  start.rel = 'noopener noreferrer';
  start.textContent = 'RepoTiles ↗';
  start.title = '내 저장소로 위젯 만들기';
  start.setAttribute('aria-label', 'RepoTiles에서 내 위젯 만들기 (새 탭)');
  logo.replaceChildren(logo.querySelector('img'), start);
}
let feed, saved = '', selection, fetching = false;
const heatPeriods = [...periods.heatDays];
const initial = () => ({member:'all', selected:0, end:0, temp:{}});
const autoHeat = () => innerWidth < 440 ? 91 : innerWidth < 835 ? 182 : 365;

function draw() {
  if (!feed) return;
  const {style:s, today, counts} = feed;
  const dim = s.theme === 'dark' || (s.theme === 'auto' && dark.matches);
  const html = document.documentElement;
  html.dataset.theme = dim ? 'dark' : 'light';
  html.classList.toggle('transparent', s.transparent);
  html.style.setProperty('--a', palette[s.color][Number(dim)]);
  title.textContent = feed.title;
  title.hidden = !feed.title;
  byId('notice').hidden = true;
  board.hidden = false;
  periods.heatDays = heatPeriods.filter(n => n <= s.limit);
  const heat = s.weeks ? (s.weeks === 52 ? 365 : s.weeks * 7) : autoHeat();
  const view = {audience:'public', graph:s.layout !== 'heatmap', heatmap:s.layout !== 'graph',
    days:s.days, heatDays:Math.max(91, Math.min(s.limit, heat)), ...selection.temp};
  selection.end = Math.min(selection.end, counts.length - view.days);
  renderBoard({series:[{key:'all', counts}], timezone:'Asia/Seoul', today}, view, selection, draw);
  byId('source').textContent = '가상 데이터 · ' + today.replaceAll('-', '.') + ' KST';
}
function show(next) {
  if (!next || !palette[next.style?.color] || next.counts?.length !== next.style.limit) return;
  const signature = JSON.stringify(next);
  if (signature === saved) return;
  saved = signature;
  feed = next;
  selection = initial();
  draw();
}
async function refresh() {
  if (fetching || document.hidden) return;
  fetching = true;
  try {
    const res = await fetch(location.pathname + '/activity.json',
      {credentials:'omit', cache:'no-store', signal:AbortSignal.timeout(6000)});
    if (!res.ok) throw new Error();
    show(await res.json());
  } catch {
    feed = null;
    saved = '';
    board.hidden = byId('tooltip').hidden = true;
    byId('notice').hidden = byId('retry').hidden = false;
    byId('message').textContent = '현재 이 위젯을 볼 수 없습니다.';
  } finally { fetching = false; }
}

dark.addEventListener('change', draw);
let lastWidth = innerWidth;
addEventListener('resize', () => {
  if (innerWidth !== lastWidth) { lastWidth = innerWidth; draw(); }
});
if (parent !== window) {
  new ResizeObserver(() => {
    const height = Math.ceil(document.querySelector('main').getBoundingClientRect().height);
    if (height > 0) parent.postMessage({type:'h1-height', height}, location.origin);
  }).observe(document.querySelector('main'));
}
if (preview) {
  addEventListener('message', e => {
    if (parent !== window && e.origin === location.origin && e.source === parent && e.data?.type === 'h1-preview')
      show(e.data.payload);
  });
  parent.postMessage({type:'h1-ready'}, location.origin);
} else {
  byId('retry').onclick = refresh;
  document.addEventListener('visibilitychange', refresh);
  setInterval(refresh, 15000);
  refresh();
}
