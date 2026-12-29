import {dateRows, stats, level, tickFor, clampDates, periods} from './model.js';

const $ = id => document.getElementById(id);
const text = (id,value) => $(id).textContent=value;
const fmt = n => n.toLocaleString('ko-KR');
const ink = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const levels = [0,28,52,75,100];
const short = r => r.stamp+' ('+r.day+')';
const label = r => short(r)+' · '+fmt(r.count)+'건'+(view.merges ? ' · '+mergeLabel(r.merges) : '');
const mergeLabel = n => '머지 '+fmt(n)+'건 '+(view.merge?'포함':'제외');
const button = (name, action, pressed) => {
  const b = document.createElement('button');
  b.textContent = name;
  b.onclick = action;
  if (pressed !== undefined) b.setAttribute('aria-pressed', String(pressed));
  return b;
};
let rows, state, view, update, chart, items, cells, start, shown;
function tooltip(b, r) {
  const tip=$('tooltip');
  tip.textContent=label(r);
  tip.hidden=false;
  const box=b.getBoundingClientRect();
  tip.style.left = Math.max(5, Math.min(innerWidth-tip.offsetWidth-5, box.left+(box.width-tip.offsetWidth)/2))+'px';
  tip.style.top = (box.top>tip.offsetHeight+6 ? box.top-tip.offsetHeight-6 : box.bottom+5)+'px';
}
function hideTip(){ $('tooltip').hidden=true; }
window.addEventListener('scroll', hideTip,true);
function focusCell(b) {
  if (!b) return;
  b.parentElement.querySelector('[tabindex="0"]')?.setAttribute('tabindex','-1');
  b.tabIndex=0;
  b.focus({preventScroll:true});
  b.scrollIntoView({block:'nearest',inline:'nearest'});
}
function dayButton(r, heat) {
  const b=button('',()=>{
    state.selected=r.i;
    if (heat) state.end=Math.min(r.i,view.heatDays-1);
    update('date');
    const target=heat?cells[r.i]:items[r.i];
    if (target) target.focus({preventScroll:true});
    hideTip();
  },r.i===state.selected);
  b.setAttribute('aria-label',label(r));
  b.tabIndex = r.i===state.selected ? 0 : -1;
  b.onfocus=b.onmouseenter=()=>{
    if (!heat) highlight(r.i);
    tooltip(b,r);
  };
  b.onblur=b.onmouseleave=()=>{
    if (!heat) highlight(state.selected);
    hideTip();
  };
  b.onkeydown=e=>{
    const step={ArrowLeft:heat?7:1,ArrowRight:heat?-7:-1,ArrowUp:1,ArrowDown:-1}[e.key];
    if (!step) return;
    e.preventDefault();
    focusCell((heat?cells:items)[r.i+step]);
  };
  return b;
}
function highlight(i) {
  const r=rows[i];
  if (!r) return;
  text('date',short(r));
  text('count',fmt(r.count)+'건');
  text('readout',r.iso.replaceAll('-','.')+' ('+r.day+') · '+fmt(r.count)+'건'+(view.merges?' · '+mergeLabel(r.merges):''));
  if (shown !== i) {
    cells[shown]?.setAttribute('aria-pressed','false');
    cells[i]?.setAttribute('aria-pressed','true');
    shown=i;
  }
  if (!view.graph || !chart) return;
  const x=start-i;
  if (x<0 || x>=view.days) return;
  const a=ink('--a');
  chart.setOption({series:[{
    markPoint:{silent:true,symbol:'circle',symbolSize:16,label:{show:false},
      itemStyle:{color:'transparent',borderWidth:1.5,borderColor:a},
      data:[{coord:[x,r.count]}]},
    markLine:{silent:true,symbol:'none',label:{show:false},lineStyle:{color:a,opacity:.65,type:'dashed'},
      data:[[{coord:[x,0]},{coord:[x,r.count]}]]}
  }]});
}
function drawLine() {
  if (!view?.graph || !$('chart').clientWidth) return;
  chart ??= window.echarts.init($('chart'),null,{renderer:'svg'});
  chart.resize({silent:true});
  const slice=rows.slice(state.end, state.end+view.days).reverse();
  start=slice[0].i;
  const tick=tickFor(Math.max(...slice.map(r=>r.count)));
  const left=22+String(tick*4).length*7, right=21;
  const w=chart.getWidth(), step=(w-left-right)/(view.days-1);
  const interval=Math.max(1,Math.ceil(46/step));
  const axis = {show:false};
  const a=ink('--a');
  const grad = new window.echarts.graphic.LinearGradient(0,0,0,1,[
    {offset:0,color:a+'73'}, {offset:1,color:a+'05'}
  ]);
  chart.setOption({
    animation:false,
    textStyle:{fontFamily:'Segoe UI, Malgun Gothic, sans-serif'},
    grid:{left,right,top:23,bottom:27,outerBoundsMode:'none'},
    xAxis:{type:'category',boundaryGap:false,data:slice.map(r=>r.stamp),axisTick:axis,
      axisLine:axis,axisLabel:{fontSize:11,color:ink('--muted'),margin:12,
      interval:k=>k===view.days-1 || k%interval===0 && view.days-1-k>=interval}},
    yAxis:{type:'value',min:0,max:tick*4,interval:tick,axisLabel:{fontSize:11,color:ink('--muted'),margin:9},
      splitLine:{lineStyle:{type:'dashed',color:ink('--gridline')}}},
    series:[{type:'line',silent:true,clip:false,data:slice.map(r=>r.count),symbol:'circle',symbolSize:view.days===7?8:5,
      itemStyle:{color:'#faf8ff',borderColor:a,borderWidth:1.7},
      lineStyle:{width:2.6,color:a},areaStyle:{color:grad},
      label:{show:step>40,position:'top',distance:6,fontSize:11,color:ink('--text')}}]
  },true);
  $('points').replaceChildren();
  items={};
  slice.forEach((r,k)=>{
    const b=dayButton(r,false);
    b.style.left=(k?left+(k-.5)*step:0)+'px';
    b.style.right=(k===view.days-1?0:w-left-(k+.5)*step)+'px';
    $('points').append(b);
    items[r.i]=b;
  });
  highlight(state.selected);
}

function drawGrid(offset) {
  const grid=$('grid'), scroller=$('scroll');
  const size=view.heatDays, weekday=rows[offset].weekday;
  const cols=Math.ceil((size+6-weekday)/7);
  const changed=grid.style.getPropertyValue('--cols')!==String(cols);
  const previous=scroller.scrollLeft;
  grid.style.setProperty('--cols',cols);
  grid.replaceChildren();
  let last=-10;
  for (let i=offset+size-1;i>=offset;i--){
    const r=rows[i];
    const col=cols-Math.floor((i-offset+6-weekday)/7);
    if (r.iso.endsWith('-01') && col-last>=3 && col<cols) {
      const m=document.createElement('span');
      m.textContent=Number(r.iso.slice(5,7))+'월';
      m.style.gridArea='1 / '+col;
      grid.append(m);
      last=col;
    }
    const b=dayButton(r,true);
    b.style.gridArea=(r.weekday+2)+' / '+col;
    b.style.setProperty('--level',levels[level(r.count)]+'%');
    grid.append(b);
    cells[i]=b;
  }
  scroller.scrollLeft=changed ? scroller.scrollWidth : previous;
  const target=cells[state.selected];
  if (target) {
    const x=target.getBoundingClientRect().left-scroller.getBoundingClientRect().left;
    if (x<0 || x+target.offsetWidth>scroller.clientWidth) scroller.scrollLeft+=x-scroller.clientWidth/2;
  }
}
function controls(data) {
  const people=$('people');
  if(people){people.replaceChildren();people.hidden=!view.people}
  if($('filters'))$('filters').hidden=!view.people&&!view.merges&&!view.bots;
  if($('filterOptions'))$('filterOptions').hidden=!view.merges&&!view.bots;
  if(people&&view.people) {
    const options=[{key:'all',label:'팀 전체'}, ...data.series.filter(s=>s.key!=='bot' && s.key!=='all')];
    options.forEach(({key,label},index)=>{
      const b=button(label,()=>{ state.member=key;update('member'); },state.member===key);
      const dot=document.createElement('b');
      dot.setAttribute('aria-hidden','true');
      dot.textContent=index?Array.from(label)[0].toUpperCase():'Σ';
      dot.style.setProperty('--dot',['#cd9cff','#b2baff','#87e2ca','#ffc89b'][index%4]);
      b.prepend(dot);
      people.append(b);
    });
  }
  for (const k of ['merge','bot']) {
    if(!$(k))continue;
    $(k).hidden=!view[k+'s'];
    $(k).setAttribute('aria-checked',String(view[k]));
    $(k).onclick=()=>{state.temp[k]=!view[k];update(k)};
  }
  for (const [k,choices] of Object.entries(periods)) {
    $(k).replaceChildren(...choices.map(n=>button(k==='days'?n+'일':n===365?'최근 1년':n/7+'주',
      ()=>{ state.temp[k]=n; update(k); },view[k]===n)));
  }
}

export function renderBoard(data,v,current,onChange) {
  const focus=document.activeElement;
  const parent=focus?.parentElement;
  const pos=parent ? Array.from(parent.children).indexOf(focus) : -1;
  state=current;view=v;update=onChange;
  if (!view.people || !data.series.some(s=>s.key===state.member && s.key!=='bot')) state.member='all';
  clampDates(state,view);
  rows=dateRows(data.today,data.series,view,state.member);
  hideTip();
  controls(data);
  $('graph').hidden=!view.graph;
  $('heatmap').hidden=!view.heatmap;
  const range=rows.slice(state.end,state.end+view.days);
  const shift=Math.max(0,state.selected+1-view.heatDays);
  const d=stats(range), h=stats(rows.slice(shift,shift+view.heatDays));
  text('sum',fmt(d.total));
  text('range',range.at(-1).stamp+' – '+range[0].stamp);
  text('exclusion',view.days+'일'+(view.merges?' · '+mergeLabel(d.merges):''));
  text('activity',fmt(h.total)+'개 커밋 · 활동일 '+h.active+'일'+(shift?' · '+rows[shift].stamp+' 기준':''));
  text('source',(view.audience==='public'?'팀 전체':(data.projectName||'RepoTiles')+'  ·  가상 프로젝트')+'  ·  '+data.today.replaceAll('-','.')+' '+(data.timezone==='Asia/Seoul'?'KST':data.timezone));
  text('policy','고유 커밋 기준'+(view.merges?' · 머지 '+(view.merge?'포함':'제외'):'')+(view.bots&&view.bot?' · 봇 포함':''));
  $('recent').hidden=!state.end;
  $('recent').onclick=()=>{state.end=state.selected=0;update('date')};
  $('quiet').hidden=d.total!==0;
  const last=rows.findIndex(r=>r.count);
  $('jump').hidden=last<0 || last>=365;
  if (!$('jump').hidden) {
    text('jump','마지막 활동 '+rows[last].stamp+' 보기');
    $('jump').onclick=()=>{
      if (last>=view.heatDays) state.temp.heatDays=last<182?182:365;
      state.end=state.selected=last;
      update('date');
    };
  }
  cells={}; items={}; shown=null;
  if(view.heatmap) drawGrid(shift);
  drawLine();
  if(!view.graph) highlight(state.selected);
  if (['people','days','heatDays'].includes(parent?.id)) parent.children[pos]?.focus({preventScroll:true});
  return {selected:rows[state.selected].iso,end:rows[state.end].iso};
}

Array.from($('legend').children).forEach((el,i)=>el.style.setProperty('--level',levels[i]+'%'));
new ResizeObserver(()=>drawLine()).observe($('plot'));
