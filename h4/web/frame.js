import {renderBoard} from './charts.js';
import {periods} from './model.js';
import {preferences} from './preferences.js';

const $=id=>document.getElementById(id);
const board=$('board'), main=document.querySelector('main');
const preview=location.pathname==='/preview';
const manage=preview?location.origin:document.body.dataset.manage;
const palette={purple:['#7451d7','#bb9afa'],blue:['#2666ca','#83b9ff'],mint:['#0a8067','#87e2ca'],orange:['#c05c0b','#ffb283']};
const dark=matchMedia('(prefers-color-scheme: dark)');
const pref=preview?null:preferences(location.pathname.split('/').at(-1));
const css=document.createElement('link');
css.rel='stylesheet';
css.href='/embed/assets/frame.css';
document.head.append(css);
const heading=document.createElement('h2');
heading.className='custom';
board.prepend(heading);
const settings=document.createElement('button');
settings.id='customize';
settings.textContent='내 화면 설정';
const dialog=document.createElement('dialog');
dialog.id='prefs';
dialog.setAttribute('aria-label','내 화면 설정');
const warning=document.createElement('p');
warning.id='temporary';
warning.hidden=true;
warning.textContent='이 브라우저에서 설정을 저장할 수 없어 현재 화면에만 적용합니다.';
if(!preview){
  const logo=board.querySelector('footer .flex');
  const start=document.createElement('a');
  start.href=manage+'/start';
  start.target='_blank';
  start.rel='noopener noreferrer';
  start.textContent='RepoTiles ↗';
  logo.replaceChildren(logo.querySelector('img'),start);
  board.querySelector('footer').append(settings);
  board.append(warning);
  document.body.append(dialog);
}
let feed,selection,prefs={},fetching=false,closed=false,signature='';
const initial=()=>({member:'all',selected:0,end:0,temp:{}});
const autoHeat=()=>innerWidth<440?91:innerWidth<835?182:365;
function draw(){
  if(!feed)return;
  const {style:s,title,today,counts}=feed;
  const theme=prefs.theme??s.theme;
  const dim=theme==='dark'||(theme==='auto'&&dark.matches);
  const html=document.documentElement;
  html.dataset.theme=dim?'dark':'light';
  html.classList.toggle('transparent',s.transparent);
  html.style.setProperty('--a',palette[prefs.color??s.color][Number(dim)]);
  heading.textContent=title;
  heading.hidden=!title;
  settings.hidden=!s.personal;
  warning.hidden=!s.personal||!pref?.temporary();
  $('notice').hidden=true;
  board.hidden=false;
  periods.heatDays=[91,182,365].filter(n=>n<=s.limit);
  const heat=s.weeks===52?365:s.weeks*7||autoHeat();
  const view={audience:'public',graph:s.layout!=='heatmap',heatmap:s.layout!=='graph',
    days:selection.temp.days??prefs.days??s.days,
    heatDays:Math.min(s.limit,selection.temp.heatDays??prefs.heatDays??heat)};
  selection.end=Math.min(selection.end,counts.length-view.days);
  // A narrower publication can replace a wider one in an already open tab.
  // Don't leave the old dates or chart in the hidden section of the page.
  if(!view.heatmap)$('grid').replaceChildren();
  if(!view.graph){
    $('points').replaceChildren();
    window.echarts.getInstanceByDom($('chart'))?.clear();
  }
  $('tooltip').replaceChildren();
  $('jump').replaceChildren();
  renderBoard({series:[{key:'all',counts}],timezone:'Asia/Seoul',today},view,selection,draw);
  if(!preview&&manage.startsWith('http:'))$('source').textContent='모의 수집 · '+today.replaceAll('-','.')+' KST';
}
function show(next){
  if(!next||!Object.hasOwn(palette,next.style?.color)||![30,91,182,365].includes(next.style.limit)
      ||!Array.isArray(next.counts)||next.counts.length!==next.style.limit
      ||next.counts.some(n=>!Number.isSafeInteger(n)||n<0))throw new Error('잘못된 집계');
  const sig=JSON.stringify(next);
  if(signature===sig)return;
  if(!feed||feed.version!==next.version||preview||feed.today!==next.today){
    dialog.close();
    selection=initial();
    prefs=pref?.get(next.style)||{};
  }
  feed=next;
  signature=sig;
  draw();
}
function field(key,label,choices){
  return `<label>${label}<select name="${key}"><option value="">위젯 기본값</option>${choices.map(([id,text])=>
    `<option value="${id}"${id===prefs[key]?' selected':''}>${text}</option>`).join('')}</select></label>`;
}
settings.onclick=()=>{
  const s=feed.style;
  if(!s.personal)return;
  dialog.innerHTML=`<h2>내 화면 설정</h2>
    ${field('theme','테마',[['auto','시스템'],['light','라이트'],['dark','다크']])}
    ${field('color','강조색',[['purple','보라'],['blue','파랑'],['mint','민트'],['orange','주황']])}
    ${s.layout==='heatmap'?'':field('days','그래프 기간',[7,14,30].map(n=>[n,n+'일']))}
    ${s.layout==='graph'?'':field('heatDays','히트맵 기간',periods.heatDays.map(n=>[n,n===365?'최근 1년':n/7+'주']))}
    <p>${pref.temporary()?warning.textContent:'이 브라우저의 이 위젯에만 저장됩니다.'}</p>
    <div><button id="reset">기본값 복원</button><button id="cancel">취소</button><button id="save">적용</button></div>`;
  function apply(values){
    prefs=pref.put(s,values);
    selection=initial();
    dialog.close();
    draw();
  }
  $('cancel').onclick=()=>dialog.close();
  $('reset').onclick=()=>apply({});
  $('save').onclick=()=>{
    const next={};
    for(const sel of dialog.querySelectorAll('select')){
      if(sel.value)next[sel.name]=['days','heatDays'].includes(sel.name)?Number(sel.value):sel.value;
    }
    apply(next);
  };
  dialog.showModal();
};
function clear(){
  closed=true;
  feed=null;
  dialog.close();
  dialog.replaceChildren();
  board.hidden=$('tooltip').hidden=true;
  window.echarts.getInstanceByDom($('chart'))?.dispose();
  for(const id of ['grid','chart','points','sum','range','date','count','activity','readout','source','tooltip','jump'])$(id).replaceChildren();
  signature='';
  heading.textContent='';
  $('notice').hidden=$('retry').hidden=false;
  $('message').textContent='현재 이 위젯을 볼 수 없습니다.';
  $('retry').onclick=()=>location.reload();
}
async function refresh(){
  if(fetching||document.hidden||closed)return;
  fetching=true;
  try{
    const res=await fetch(location.pathname+'/activity.json',{
      credentials:'omit',cache:'no-store',signal:AbortSignal.timeout(6000)});
    if(!res.ok)throw new Error();
    show(await res.json());
  }catch{clear();}
  finally{fetching=false;}
}
dark.addEventListener('change',draw);
let width=innerWidth;
addEventListener('resize',()=>{if(width!==innerWidth){width=innerWidth;draw();}});
// Only the private preview and local Notion simulator consume resize messages.
if(parent!==window&&(preview||manage.startsWith('http:')))new ResizeObserver(()=>{
  const height=main.getBoundingClientRect().height;
  if(height>0)parent.postMessage({type:'h4-height',height},manage);
}).observe(main);
if(preview){
  addEventListener('message',e=>{
    if(parent!==window&&e.source===parent&&e.origin===manage&&e.data?.type==='h4-preview')show(e.data.payload);
  });
  parent.postMessage({type:'h4-ready'},manage);
}else{
  document.addEventListener('visibilitychange',refresh);
  addEventListener('pageshow',e=>{if(e.persisted)refresh();});
  setInterval(refresh,60000);
  refresh();
}
