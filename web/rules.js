import {localFetch,navigation} from './session.js';
const $=id=>document.getElementById(id);
const repo=location.pathname.split('/')[3];
const base='/api/v1/admin/projects/'+repo;
const num=n=>n.toLocaleString('ko-KR');
const stamp=iso=>new Date(iso).toLocaleString('ko-KR',{timeZone:'Asia/Seoul',hour12:false});
const reasons={
  same_tree:'단일 부모와 동일한 트리',empty_root:'빈 루트 트리',changed:'트리 변경',
  outside:'제외 범위 밖의 경로',all_paths:'변경 경로 전부 일치',merge_same_tree:'첫 부모와 같은 머지',
  tree_outside:'하위 트리에서 변경 확인',tree_paths:'하위 트리 전부 일치',
  missing_parent:'부모 트리 미확인',incomplete_files:'파일 목록 미완료'
};
const causes={collection:'수집',initial:'최초 집계',manual:'수동 집계',restore:'규칙 복원'};
const states={ready:'완료',building:'계산 중',incomplete:'판정 미완료',failed:'실패'};
const verdicts={include:'집계 대상',excluded:'경로 제외',empty:'빈 커밋',pending:'보류'};
let data, draft, assignments, page=1, pending=0, dirty=false, timer, searchTimer, busy=false;
const old=()=>data.version!==data.latest;
const locked=()=>old()||data.status==='building';
function el(tag,value,cls=''){
  const node=document.createElement(tag);
  if(value!==undefined)node.textContent=value;
  node.className=cls;
  return node;
}
function notify(message){
  clearTimeout(timer);
  $('notice').textContent=message;
  timer=setTimeout(()=>$('notice').textContent='',4800);
}
async function api(url,body){
  const r=await localFetch(url,body?{method:'POST',headers:{'Content-Type':'application/json','X-RepoTiles':'local'},body:JSON.stringify(body)}:{});
  const payload=await r.json();
  if(!r.ok)throw new Error(typeof payload.detail==='string'?payload.detail:'입력한 설정을 확인하세요.');
  return payload;
}
function changed(){
  dirty=true;
  $('save').textContent='변경 적용 및 재집계';
  $('message').textContent='저장 전 변경사항이 있습니다. 판정과 위젯 수치는 재집계를 마치면 갱신됩니다.';
}
function approveLoss(){
  return !dirty||confirm('저장하지 않은 변경을 취소하고 이동할까요?');
}
function render(dataIn){
  data=dataIn;
  draft=structuredClone(data.config);
  assignments=new Map(draft.assignments.map(a=>[a.sha,a.author]));
  dirty=false;
  $('content').hidden=false;
  $('eyebrow').textContent=data.name+'   /   LOCAL';
  $('badge').textContent='v'+data.version+' · '+states[data.status];
  $('badge').classList.toggle('warn',data.status!=='ready');
  $('save').textContent='저장 및 재집계';
  $('save').disabled=locked();
  $('restore').disabled=!old()||data.history[0].status==='building'||data.status!=='ready';
  const current=data.history.find(h=>h.version===data.version);
  const warning=data.blocked?'새 규칙을 확인할 때까지 위젯 제공을 보류합니다.':
    data.status!=='ready'?'위젯은 직전 완료 집계를 유지합니다.':'';
  $('message').classList.toggle('warn',!!warning);
  $('message').textContent=[
    old()?'과거 설정을 검토 중입니다. 복원하려면 아래 집계 이력에서 선택하세요.':'',
    data.active?'위젯 적용 버전 v'+data.active:'완료된 집계가 없습니다.',
    (current.finished?'집계 시각 '+stamp(current.finished)+' KST':'집계 진행 중'),
    warning||'설정은 이 프로젝트의 모든 위젯에 적용됩니다.'
  ].filter(Boolean).join(' · ');
  const c=data.counts;
  $('totals').replaceChildren(...[['전체 커밋',c.total],['기본 집계',c.ordinary],['머지',c.merges],
    ['봇',c.bots],['빈 커밋',c.empty],['경로 제외',c.excluded]].map(([label,n],i)=>{
      const box=el('div',label,i===1?'accent':'');
      box.append(el('b',data.status==='ready'?num(n):'—'));
      return box;
    }));
  $('details').textContent='전체 이력 기준 · 기본 집계는 머지, 봇, 빈 커밋과 제외 경로를 뺀 고유 커밋입니다.';
  $('evidence').textContent='판정 보류 '+num(c.pending)+'건 · 파일 '+num(data.filePages)+'페이지 · 트리 '+num(data.treeReads)+'회';
  $('unlinked').textContent='미확인 '+num(c.unknown)+'건 보기';
  $('zone').value=draft.timezone;
  $('patterns').value=draft.exclusions.join('\n');
  for(const id of ['zone','patterns','example'])$(id).disabled=locked();
  $('history').replaceChildren(...data.history.map(h=>new Option(
    'v'+h.version+' · '+causes[h.cause]+(h.restored_from?' v'+h.restored_from:'')+' · '+states[h.status]+
    ' · '+stamp(h.created)+' KST'+(h.version===data.active?' · 적용 중':''),h.version)));
  $('history').value=data.version;
  renderAuthors();
}
function renderAuthors(){
  const list=$('peopleList');
  list.replaceChildren();
  for(const author of draft.authors){
    const item=el('div',undefined,'person');
    const proof=data.evidence.find(a=>a.id===author.id);
    const id=el('div','#'+author.id);
    id.append(el('span',proof.detectedBot?'봇 계정':'일반 계정','sub'));
    const alias=el('input');
    alias.value=author.alias;alias.maxLength=32;alias.disabled=locked();
    alias.setAttribute('aria-label','계정 '+author.id+' 별칭');
    alias.oninput=()=>{author.alias=alias.value;changed()};
    alias.onchange=()=>loadPage(page);
    const bot=el('select');
    bot.setAttribute('aria-label','계정 '+author.id+' 봇 판정');
    for(const [v,label] of [['auto','자동'],['human','사람'],['bot','봇']])bot.add(new Option(label,v));
    bot.value=author.bot;bot.disabled=locked();
    bot.onchange=()=>{author.bot=bot.value;changed()};
    item.append(id,alias,bot,el('span',num(proof.amount)));
    list.append(item);
  }
  if(!list.childElementCount)list.append(el('p','연결된 작성자가 없습니다.'));
}
function decision(row){
  const node=el('div',undefined,'decision');
  const sha=el('div',row.day);
  const code=el('code',row.sha.slice(-8),'sub');
  sha.title=row.authored_utc;code.title=row.sha;
  sha.append(code);
  const name=id=>id?'#'+id+' '+(draft.authors.find(a=>a.id===id)?.alias||''):'미확인';
  const origin=el('div',name(row.original));
  origin.append(el('span',row.corrected?'교정 → '+name(row.author):row.original?'작성자 ID 기준':'연결 ID 없음','sub'));
  const status=el('div');
  status.append(el('span',[verdicts[row.verdict],row.is_merge?'머지':'',row.is_bot?'봇':''].filter(Boolean).join(' · '),
    'pill '+(row.verdict==='include'?'ok':row.verdict==='pending'?'warn':'')),el('span',reasons[row.reason],'sub'));
  const assign=el('select');
  assign.setAttribute('aria-label',row.sha.slice(-8)+' 귀속 교정');
  assign.add(new Option('원본 유지',''));
  assign.add(new Option('미확인','0'));
  for(const a of draft.authors)assign.add(new Option(name(a.id),a.id));
  assign.value=assignments.get(row.sha)??'';
  assign.disabled=locked();
  assign.onchange=()=>{
    if(assign.value==='')assignments.delete(row.sha);
    else assignments.set(row.sha,Number(assign.value));
    changed();
  };
  node.append(sha,origin,status,assign);
  return node;
}
async function loadPage(number=1){
  const id=++pending;
  const query=new URLSearchParams({version:data.version,category:$('category').value,search:$('search').value.trim(),page:number});
  try {
    if(!/^[0-9a-f]*$/i.test(query.get('search')))throw new Error('SHA에는 0~9, a~f만 사용할 수 있습니다.');
    const result=await api(base+'/classifications?'+query);
    if(id!==pending)return;
    page=result.page;
    $('rows').replaceChildren(...result.items.map(decision));
    if(!result.total)$('rows').append(el('p',data.status==='building'?'판정 중입니다.':'조건에 맞는 판정이 없습니다.'));
    $('resultCount').textContent='판정 '+num(result.total)+'건';
    $('currentPage').textContent=page+' / '+Math.max(result.pages,1);
    $('prev').disabled=page===1;
    $('next').disabled=page>=result.pages;
  }catch(e){
    if(id!==pending)return;
    $('rows').replaceChildren(el('p',e.message));
    $('resultCount').textContent=$('currentPage').textContent='';
    $('prev').disabled=$('next').disabled=true;
  }
}
async function load(version,body){
  if(busy)return;
  busy=true;pending++;
  $('page').inert=true;
  if(body)$('message').textContent='새 버전의 작성자, 날짜, 경로와 일별 합계를 확인하는 중입니다.';
  try{
    const result=await api(base+'/rules'+(version?'?version='+version:''),body);
    render(result);
    await loadPage();
    if(body)notify(result.status==='ready'?'집계 v'+result.version+'을 적용했습니다.':'판정 보류 항목을 확인하세요.');
  }catch(e){
    $('message').textContent=e.message;
    $('message').classList.add('warn');
    if(data)$('history').value=data.version;
    notify(e.message);
  }finally{busy=false;$('page').inert=false}
}
$('reset').onclick=()=>{if(approveLoss())load()};
$('zone').onchange=$('patterns').oninput=changed;
$('example').onclick=()=>{
  const list=$('patterns').value.trim().split('\n').filter(Boolean);
  if(!list.includes('Docs/Plans/**'))list.push('Docs/Plans/**');
  $('patterns').value=list.join('\n');changed();
};
$('unlinked').onclick=()=>{
  $('category').value='unknown';$('search').value='';
  loadPage();$('review').scrollIntoView({block:'start'});
};
$('category').onchange=()=>loadPage();
$('search').oninput=()=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>loadPage(),200)};
$('prev').onclick=()=>loadPage(page-1);
$('next').onclick=()=>loadPage(page+1);
$('history').onchange=()=>{
  if(!approveLoss()){$('history').value=data.version;return}
  load($('history').value);
};
$('restore').onclick=()=>load(null,{base:data.latest,restore:data.version});
$('save').onclick=()=>{
  draft.exclusions=$('patterns').value.split('\n').map(p=>p.trim()).filter(Boolean);
  draft.timezone=$('zone').value;
  draft.assignments=[...assignments].map(([sha,author])=>({sha,author}));
  load(null,{base:data.latest,config:draft});
};
window.addEventListener('beforeunload',e=>{if(dirty&&!document.body.dataset.locked){e.preventDefault();e.returnValue=''}});
try{
  const zones=await api('/api/v1/admin/timezones');
  const common=['Asia/Seoul','UTC','Asia/Tokyo','America/Los_Angeles','America/New_York','Europe/London'];
  for(const z of new Set([...common,...zones]))$('zone').add(new Option(z,z));
  await load();
}catch(e){$('message').textContent=e.message}
navigation().catch(e=>notify(e.message));
