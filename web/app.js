import {localFetch,navigation,lockScreen} from './session.js';
import {allowed, colors, defaults, difference, previewSeries, readSelection, resolve} from './model.js';
import {renderBoard} from './charts.js';
import {preferenceStore} from './preferences.js';

const $ = id=>document.getElementById(id);
const text=(id,value)=>$(id).textContent=value;
const hide=(id,flag=true)=>{if($(id))$(id).hidden=flag};
const [mode, routeKey, part]=location.pathname.slice(1).split('/');
const admin=mode==='admin', wide=mode==='view', embedded=mode==='embed';
const params=new URLSearchParams(location.search);
const narrow=matchMedia('(max-width:950px)'), light=matchMedia('(prefers-color-scheme: light)');
const icons={
  gear:'<circle cx="12" cy="12" r="3"/><path d="m10 2-.6 2.5-2 .9-2.2-1.2-2 3.5L5 9.5v4.8l-1.8 1.9 2 3.5 2.3-1.1 1.9.9.6 2.5h4l.6-2.5 1.9-.9 2.3 1.1 2-3.5-1.8-1.9V9.5l1.8-1.8-2-3.5-2.2 1.2-2-.9L14 2Z"/>',
  arrow:'<path d="M5 19 19 5M6 5h13v13"/>',
  calendar:'<rect x="3" y="5" width="18" height="16" rx="3"/><path d="M7 3v4M17 3v4M3 10h18M7 14h1m4 0h1m4 0h.1M7 17.5h1m4 0h1"/>',
  graph:'<path d="M3 3v18h18M6 15l5-6 4 3 6-8"/>',
  close:'<path d="m5 5 14 14M5 19 19 5"/>', plus:'<path d="M5 12h14M12 5v14"/>',
  link:'<path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.8 1.8M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.8-1.8"/>'
};
for(const icon of document.querySelectorAll('i[data-icon]'))
  icon.innerHTML=`<svg aria-hidden="true" viewBox="0 0 24 24">${icons[icon.dataset.icon]}</svg>`;

let data, current, common, draft, previous, state, prefs={}, key, busy=false;
let toastTimer;
const storage=preferenceStore();
const storeKey=()=> 'repotiles.v1.'+key;
const clean=()=>({temp:{}, member:'all', end:0, selected:0});
function notify(message) {
  text('toast',message);hide('toast',false);
  clearTimeout(toastTimer);
  toastTimer=setTimeout(()=>hide('toast'),3200);
}
async function request(url, body) {
  const res=await localFetch('/api/v1/'+url,body?{
    method:'POST',headers:{'Content-Type':'application/json','X-RepoTiles':'local'},body:JSON.stringify(body)
  }:{});
  const result=await res.json();
  if(!res.ok) {
    const e=new Error(typeof result.detail==='string'?result.detail:'입력한 설정을 확인해 주세요.');
    e.status=res.status;
    e.blocked=res.headers.get('X-RepoTiles-State')==='blocked';
    throw e;
  }
  return result;
}
function loadPrefs() {
  const saved=storage.read(storeKey());
  const filtered=allowed(common,saved);
  if(Object.keys(saved).some(k=>!(k in filtered)))storage.save(storeKey(),filtered);
  return filtered;
}
function savePrefs(values) {
  prefs=values;
  storage.save(storeKey(),values);
}
function setPanel(open) {
  hide('panel',!open);
  $('page').classList.toggle('editing',open);
  $('settings').setAttribute('aria-expanded',String(open));
  $('preview').inert=!admin && open && narrow.matches;
  if (open) document.querySelector('#panel .panelBody').scrollTop=0;
}
narrow.onchange=()=>{ $('preview').inert=!admin&&!!draft&&narrow.matches };
function panelValues() {
  const v=draft;
  $('theme').value=v.theme;
  $('background').value=v.background;
  $('period').value=v.days;
  $('weeks').value=v.heatDays;
  for(const b of $('colors').children) {
    const active=b.dataset.value===v.color;
    b.setAttribute('aria-pressed',String(active)); b.textContent=active?'✓':'';
  }
  $('showGraph').checked=v.graph;
  $('showHeat').checked=v.heatmap;
  hide('visibleFields',!admin&&(!common.graph||!common.heatmap||!!part));
  hide('graphPeriod',!admin&&(!common.graph||part==='heatmap'));
  hide('heatPeriod',!admin&&(!common.heatmap||part==='graph'));
  hide('personalFilters',admin||(!common.merges&&!common.bots));
  for(const [id,name] of [['withMerge','merge'],['withBot','bot']]){
    const el=$(id);
    if(el){el.parentElement.hidden=!common[name+'s'];el.checked=!!v[name]}
  }
  if (admin) {
    if($('title').value!==v.title) $('title').value=v.title;
    $('audience').value=v.audience;
    $('audience').disabled=current.status!=='draft';
    hide('allow',v.audience==='public');
    $('allowPeople').checked=v.people;
    $('allowMerge').checked=v.merges;
    $('allowBot').checked=v.bots;
    $('apply').disabled=!v.title.trim()||busy;
    text('apply',current.status==='draft'?'저장 및 게시':'공통 설정 저장');
    const fields=[v.people?'팀원별 활동':'',v.merges?'머지':'',v.bots?'봇':''].filter(Boolean);
    text('address',(v.audience==='public'?'로그인 없이 팀 합계와 제목만 표시':'로그인한 팀원 · 팀 합계'+(fields.length?' 및 '+fields.join(', '):''))+
      (current.status!=='draft'?' · 공개 범위 변경은 복제 후 가능합니다.':''));
    const code=document.createElement('code');
    code.textContent=current.status==='paused'?'비활성화됨':(current.status==='draft'?'게시 예정 · ':'')+'/embed/'+current.key;
    $('address').append(code);
  }
}
function previewData() {
  const base=admin ? data.projects?.[current.project] ?? data : data;
  if(base.sync==='blocked')return base;
  const scenario=$('scenario')?.value;
  if (!admin) return base;
  const preview=previewSeries(base,draft);
  if(!['empty','large'].includes(scenario))return preview;
  const series=preview.series.map((r,index)=>{
    const counts=r.counts.map(()=>0);
    if(!index&&scenario==='large') counts[0]=401;
    return {...r,counts,merges:[]};
  });
  return {...preview,series};
}
if(admin)$('scenario').onchange=()=>{state=clean();paint()};
function paint() {
  const config=admin?draft:common;
  const v=resolve(config,admin?{}:draft??prefs,state.temp,part);
  const isLight=v.theme==='light'||v.theme==='auto'&&light.matches;
  document.documentElement.classList.toggle('light',isLight);
  document.documentElement.style.setProperty('--a',colors[v.color][isLight?2:1]);
  document.body.classList.toggle('clear',v.background==='clear' && embedded);
  $('board').classList.toggle('transparent',v.background==='clear');
  document.querySelector('h1').textContent=(v.title||'새 위젯')+(admin?' · 위젯 편집':wide?' · 전체 화면':'');
  document.title='RepoTiles · '+v.title;
  const source=previewData();
  const name=(v.audience==='public'?'RepoTiles':source.projectName||'RepoTiles').toUpperCase();
  text('eyebrow',admin?name+'   /   ADMIN PREVIEW':name+'   /   TEAM ACTIVITY');
  if (draft) panelValues();
  hide('board',source.sync==='blocked');
  if(source.sync==='blocked'){
    hide('info',false);
    text('info','집계 확인 중입니다. 수집 관리에서 판정 결과를 확인하세요.');
    return;
  }
  const dates=renderBoard(source,v,state,paint);
  if (!admin) {
    const selection=new URLSearchParams({...allowed(config,v),...dates});
    if(config.people)selection.set('member',state.member);
    $('wide').href='/view/'+key+'#'+selection;
  }
  const info=admin?'가상 데이터로 편집 중입니다. 저장한 설정은 이 PC의 로컬 위젯에만 반영됩니다.':
    storage.blocked?'브라우저 저장소를 사용할 수 없어 이 화면에서만 설정을 유지합니다.':
    draft?'변경 결과를 확인한 뒤 적용하세요. 다른 팀원의 설정은 유지됩니다.':
    wide?'읽기 전용 화면입니다. 필터 변경은 이 화면에만 적용됩니다.':
    '가상 데이터로 만든 로컬 미리보기입니다. 개인 설정은 이 브라우저에만 저장됩니다.';
  const waiting=source.sync&&source.sync!=='complete';
  const error=waiting||admin&&$('scenario').value==='error';
  $('info').classList.toggle('error',error);
  const states={building:'재집계 중',incomplete:'판정 미완료',failed:'재집계 실패',delayed:'수집 지연'};
  text('info',waiting?states[source.sync]+' · 마지막 완료 집계 기준 '+new Date(source.snapshot).toLocaleString('ko-KR',{timeZone:'Asia/Seoul'})+' KST':
    error?'갱신 실패 시안 · 마지막으로 확인된 데이터를 표시합니다.':info);
  hide('info',!waiting&&embedded&&!storage.blocked&&!draft);
}
light.onchange=()=>{if(common)paint()};
function edit(k,value) {
  draft[k]=value;
  if(k==='audience'&&value==='public') Object.assign(draft,{people:false,merges:false,bots:false});
  if(!draft.graph&&!draft.heatmap) draft[k==='graph'?'heatmap':'graph']=true;
  if (['days','heatDays','merge','bot'].includes(k)) delete state.temp[k];
  if (!draft.merges) delete state.temp.merge;
  if (!draft.bots) delete state.temp.bot;
  paint();
}
for(const [key,[name,swatch]] of Object.entries(colors)) {
  const b=document.createElement('button');
  b.setAttribute('aria-label',name);b.dataset.value=key;
  b.style.background=swatch;b.onclick=()=>edit('color',key);
  $('colors').append(b);
}
for (const [id,k] of Object.entries({
  theme:'theme',background:'background',period:'days',weeks:'heatDays',
  showGraph:'graph',showHeat:'heatmap',allowPeople:'people',allowMerge:'merges',
  allowBot:'bots',audience:'audience',withMerge:'merge',withBot:'bot'
})) {
  const el=$(id);
  if(!el)continue;
  el.onchange=()=>edit(k,el.type==='checkbox'?el.checked:['days','heatDays'].includes(k)?+el.value:el.value);
}
if(admin)$('title').oninput=e=>edit('title',e.target.value);
function cancel() {
  state=previous;draft=null;
  setPanel(false);paint();
  $('settings').focus({preventScroll:true});
}
$('settings').onclick=()=>{
  if(draft) return cancel();
  previous=structuredClone(state);
  draft={...defaults(common),...prefs};
  setPanel(true);paint();
  $('close').focus({preventScroll:true});
};
$('close').onclick=cancel;
document.addEventListener('keydown',e=>{
  if(e.key==='Escape'&&draft&&!admin) cancel();
  if(e.key==='Tab'&&draft&&!admin&&narrow.matches) {
    if(e.shiftKey&&document.activeElement===$('close')){e.preventDefault();$('apply').focus()}
    else if(!e.shiftKey&&document.activeElement===$('apply')){e.preventDefault();$('close').focus()}
  }
});
$('reset').onclick=async()=>{
  if(!admin) {
    try {
      const fresh=await request('widgets/'+key+'/activity');
      if(!draft) return;
      data=fresh;common=fresh.config;
    } catch(e) {return fail(e)}
  }
  state=clean();draft=admin?{...common}:defaults(common);paint();
};
$('apply').onclick=async()=>{
  if (admin) return change(current.status==='draft'?'publish':'save');
  savePrefs(difference(common,draft));
  draft=null;setPanel(false);paint();
  $('settings').focus({preventScroll:true});
  notify(storage.blocked?'현재 화면에 적용했습니다.':'내 화면에 적용했습니다.');
};

const dirty=()=>JSON.stringify(draft)!==JSON.stringify(common);
function selectWidget(id) {
  current=data.items.find(w=>w.id===id)||data.items[0];
  key=current.key;
  $('scenario').value='normal';
  common=current.config;
  draft={...common};
  state=clean();
  history.replaceState(null,'','/admin?widget='+current.id);
  $('widgets').replaceChildren(...data.items.map(w=>new Option(w.config.title+
      ({active:'',draft:' · 초안',paused:' · 비활성'})[w.status],w.id)));
  $('widgets').value=current.id;
  $('embedLink').href=current.status==='active'?'/?widget='+key:'/';
  setPanel(true);paint();
}
if(admin)$('widgets').onchange=e=>{
  if(dirty()&&!confirm('저장하지 않은 변경을 취소하고 이동할까요?')) $('widgets').value=current.id;
  else selectWidget(e.target.value);
};
if(admin)$('new').onclick=()=>change('create');
async function change(action) {
  if (busy) return;
  const saving=['save','publish'].includes(action);
  if(!saving&&dirty()&&!confirm('저장하지 않은 변경을 취소할까요?')) return;
  const warning={
    rotate:'기존 주소가 즉시 비활성화됩니다. 새 주소를 발급할까요?',
    retire:'이 위젯과 주소를 폐기할까요? 되돌릴 수 없습니다.',
    pause:'이 위젯의 모든 열람 주소를 일시 중지할까요?'
  }[action];
  if(warning&&!confirm(warning)) return;
  if(saving&&draft.audience==='public'&&(common.audience!=='public'||action==='publish')&&
     !confirm('이 PC에서 로그인 없이 제목과 팀 합계가 보입니다. 제목에 민감한 정보가 없는지 확인하세요. 게시할까요?'))return;
  busy=true;
  $('panel').inert=true;
  try {
    const result=await request('admin/widgets',{action,id:current.id,version:current.version,config:saving?draft:undefined,
      project:action==='create'?current.project:undefined,confirmPublic:action==='publish'&&draft.audience==='public'});
    data=await request('admin/widgets');
    $('manage').close();
    if(!data.items.length){location.replace('/admin');return}
    selectWidget(result.id);
    notify(({save:'공통 설정을 저장했습니다.',publish:'로컬 위젯을 게시했습니다.',create:'새 초안을 만들었습니다.',
      duplicate:'비공개 초안으로 복제했습니다.',resume:'다시 활성화했습니다.',pause:'비활성화했습니다.',
      retire:'폐기했습니다.',rotate:'새 주소를 발급했습니다.'})[action]);
    if(['rotate','publish'].includes(action)) showLinks();
    if(['create','duplicate'].includes(action)) $('title').select();
  } catch (e) {
    if($('manage').open) text('shareNotice',e.message);
    else notify(e.message);
  } finally {busy=false;$('panel').inert=false;panelValues()}
}
function address() {
  const kind=$('kind').value;
  const url=location.origin+'/embed/'+key+(kind?'/'+kind:'');
  $('url').value=url;
  $('open').href=url;
  $('frame').href='/assets/frames.html?widget='+key+'&part='+kind;
}
function showLinks(){
  text('shareNotice','');
  const active=current.status==='active';
  hide('shareFields',!active);
  text('shareInfo',active?'저장된 설정의 로컬 주소입니다. 이 PC에서만 열립니다.':
    current.status==='paused'?'비활성화된 위젯입니다.':'게시 전인 비공개 초안입니다.');
  const options=[['','기본 위젯'],['graph','그래프 단독'],['heatmap','히트맵 단독']];
  $('kind').replaceChildren(...options.filter(([k])=>!k||common[k]).map(([k,v])=>new Option(v,k)));
  for(const el of document.querySelectorAll('[data-action]')) {
    const action=el.dataset.action;
    el.hidden=(action==='resume'&&current.status!=='paused') || (['rotate','pause'].includes(action)&&!active);
    el.onclick=()=>change(action);
  }
  address();
  $('manage').showModal();
}
if(admin)$('links').onclick=showLinks;
if(admin)$('kind').onchange=address;
if(admin)$('dismiss').onclick=()=>$('manage').close();
async function copy(html) {
  const height=$('kind').value==='heatmap'||!common.graph?495:$('kind').value==='graph'||!common.heatmap?570:845;
  const content=html?`<iframe src="${$('url').value}" width="100%" height="${height}" style="border:0" title="RepoTiles"></iframe>`:$('url').value;
  try {
    await navigator.clipboard.writeText(content);
    text('shareNotice',html?'iframe HTML을 복사했습니다.':'주소를 복사했습니다.');
  } catch {
    $('url').value=content;$('url').select();text('shareNotice','선택한 내용을 직접 복사해 주세요.');
    $('url').onblur=address;
  }
}
if(admin)$('copy').onclick=()=>copy(false);
if(admin)$('html').onclick=()=>copy(true);

function fail(e) {
  if([401,403,404].includes(e.status)){lockScreen();return}
  if(e.blocked){
    hide('workspace');hide('loading',false);
    text('loading',e.message);
    return;
  }
  if (common && e.status!==404) {
    hide('info',false);
    text('info','갱신하지 못했습니다. 마지막으로 확인된 데이터를 표시합니다.');
    return;
  }
  hide('workspace');hide('loading',false);
  text('loading',e.status===404?'위젯이 비활성화되었거나 주소가 변경되었습니다.':'화면을 불러오지 못했습니다. 로컬 실행 상태를 확인해 주세요.');
}
async function refresh(initial=false) {
  if(!key||(document.hidden&&initial!==true)||busy) return;
  busy=true;
  try {
    if(admin){
      const fresh=await request('admin/widgets');
      const latest=fresh.projects[current.project];
      const before=data.projects[current.project];
      if(!latest)throw Object.assign(new Error(),{status:404});
      if(latest.snapshot!==before.snapshot||latest.sync!==before.sync){
        data.projects=fresh.projects;
        paint();
      }
      return;
    }
    const fresh=await request('widgets/'+key+'/activity');
    if(part&&!fresh.config[part]) throw Object.assign(new Error(),{status:404});
    if(data&&['people','merges','bots'].some(k=>!!data.config[k]!==!!fresh.config[k]))return lockScreen();
    if(!data||data.version!==fresh.version||data.today!==fresh.today||data.snapshot!==fresh.snapshot||data.sync!==fresh.sync) {
      if(!data)state=wide?readSelection(location.hash,fresh.today):clean();
      if(draft&&data.version!==fresh.version){draft=null;state=previous;setPanel(false);notify('공통 설정이 변경되어 최신 설정을 불러왔습니다.')}
      data=fresh;common=fresh.config;
      prefs=loadPrefs();
      state.temp=allowed(common,state.temp);
      if(!common.people) state.member='all';
      hide('workspace',false);hide('loading');
      paint();
    }
    hide('workspace',false);hide('loading');
  }catch(e){fail(e)}finally{
    busy=false;
    if(admin&&draft)$('apply').disabled=!draft.title.trim();
  }
}
async function init(){
  document.querySelector('nav').hidden=embedded||wide;
  $('page').classList.toggle('embedded',embedded);
  $('page').classList.toggle('admin',admin);
  $('page').classList.toggle('wide',wide);
  $(admin?'adminLink':'embedLink').setAttribute('aria-current','page');
  hide('manager',!admin);hide('simulate',!admin);hide('tools',admin||wide);hide('close',admin);
  hide('projectsLink',!admin);
  for(const id of ['adminFields','address','allow'])hide(id,!admin);
  text('edTitle',admin?'공통 설정':'내 화면 설정');
  text('hint',admin?'이 위젯을 함께 쓰는 사람들의 기본값입니다. 저장 전에는 미리보기에만 반영됩니다.':
    '변경한 항목만 내 보기에 적용됩니다. 초기화하면 관리자가 정한 기본값을 따릅니다.');
  text('reset',admin?'변경 취소':'기본값으로');
  text('apply','내 화면에 적용');
  if(!embedded&&!wide)await navigation();
  if(admin) {
    data=await request('admin/widgets');
    if(!data.items.length) {
      text('loading','열 수 있는 위젯이 없습니다. 수집 관리에서 저장소를 확인하세요.');
      return;
    }
    hide('workspace',false);hide('loading');
    selectWidget(params.get('widget')||data.items.find(w=>w.key===params.get('key'))?.id);
  }else{
    key=routeKey||params.get('widget')||(await request('home')).key;
    if(!key||!/^[\w-]+$/.test(key)) throw Object.assign(new Error(),{status:404});
    if($('adminLink'))$('adminLink').href='/admin?key='+key;
    $('embedLink').href='/?widget='+key;
    await refresh(true);
    window.addEventListener('storage',e=>{
      if (common&&!draft&&e.key===storeKey()) {prefs=loadPrefs();paint()}
    });
  }
  setInterval(refresh,15000);
  document.addEventListener('visibilitychange',refresh);
  window.addEventListener('focus',refresh);
}
init().catch(e=>{console.error(e);fail(e)});
