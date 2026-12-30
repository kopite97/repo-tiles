import {brand,icon,esc} from './icons.js';

const $=id=>document.getElementById(id);
const colors={purple:'보라',blue:'파랑',mint:'민트',orange:'주황'};
const labels={
  layout:['표시 구성',[['both','전체'],['graph','그래프'],['heatmap','히트맵']]],
  theme:['테마',[['auto','시스템'],['light','라이트'],['dark','다크']]],
  days:['그래프 기간',[[7,'7일'],[14,'14일'],[30,'30일']]],
  weeks:['히트맵 기간',[[0,'자동'],[13,'13주'],[26,'26주'],[52,'1년']]],
  limit:['공개할 데이터 범위',[[30,'30일'],[91,'91일'],[182,'182일'],[365,'365일']]]
};
const status=w=>w?.archived?'보관됨':!w?.key?'비공개 초안':w.paused?'중지':'게시 중';
const url=w=>session.public_origin+'/embed/w/'+w.key;
function options(key){
  const [label,items]=labels[key];
  return `<div class="field" id="field-${key}"><label>${label}</label>
    <div class="options" role="group" aria-label="${label}">${items.map(([value,text])=>
    `<button type="button" data-field="${key}" data-value="${value}">${text}</button>`).join('')}</div></div>`;
}
function config(draft){
  return `<aside class="config card"><h2 class="line">${icon('tune')} 위젯 설정</h2>
    <div class="field"><label for="name">관리용 이름</label>
      <input id="name" maxlength="48" value="${esc(draft.name)}" required></div>
    <div class="field"><label for="title">공개 제목 <span>선택</span></label>
      <input id="title" maxlength="48" value="${esc(draft.title)}" placeholder="비워 두면 제목을 숨깁니다"></div>
    ${options('layout')}${options('days')}${options('weeks')}${options('limit')}
    <div class="divider"></div>${options('theme')}
    <div class="line colorline"><span>강조색</span><div class="swatches right">${Object.entries(colors).map(([key,label])=>
      `<button type="button" data-field="color" data-value="${key}" title="${label}" aria-label="${label}">${icon('check')}</button>`).join('')}</div></div>
    <label class="line clear"><input type="checkbox" id="transparent">배경 투명하게</label>
    <div class="divider"></div>
    <label class="line clear"><input type="checkbox" id="personal">방문자 내 화면 설정 허용</label>
    <small>테마와 색상, 기간을 방문자의 브라우저에만 저장합니다.</small>
    <div class="divider"></div><div class="line defaults">${btnDefaults()}</div></aside>`;
}
function btnDefaults(){
  return '<button data-do="reset-style">기본값 불러오기</button><button class="right" data-do="defaults">저장소 기본값으로 저장</button>';
}


const app=$('app'), dialog=$('modal'), toast=$('toast');
const btn=(action,label,svg='',cls='')=>`<button type="button" class="btn ${cls}" data-do="${action}">${svg?icon(svg):''}${label}</button>`;
const ridPath=()=>`repositories/${repo.id}`;
const widPath=()=>`widgets/${widget.id}`;
const requestID=()=>crypto.randomUUID().replaceAll('-','');
let session,repos,repo,list,widget,draft,baseline,busy=false,confirmFn,previewTimer,toastTimer;
let sequence=0, ready=false, mobile=false, frameHeight=700, previewKey='',validUntil=0;
const dirty=()=>draft&&JSON.stringify(draft)!==baseline;
function notify(message){
  clearTimeout(toastTimer);
  toast.textContent=message;
  toast.hidden=false;
  toastTimer=setTimeout(()=>toast.hidden=true,4000);
}
async function api(path,body,method='POST'){
  const options=body?{method,headers:{'Content-Type':'application/json','X-CSRF-Token':session.csrf},body:JSON.stringify(body)}:{};
  let res;
  for(let i=0;i<2;i++){
    try{res=await fetch('/api/'+path,options);break;}
    catch(e){if(!body?.request_id||i)throw new Error('연결을 확인하고 다시 시도하세요.');}
  }
  if(res.status===401){baseline=null;draft=null;location.replace('/');throw new Error('로그인이 만료되었습니다.');}
  if(!res.ok){
    const e=new Error((await res.json()).detail||'요청을 처리하지 못했습니다.');
    e.status=res.status;
    throw e;
  }
  return res.json();
}
function modal(title,body,submit,fn,risk=false){
  confirmFn=fn;
  dialog.innerHTML=`<div class="line"><h2 id="modal-title">${esc(title)}</h2>
    <button aria-label="닫기" class="iconbutton right" data-do="cancel">${icon('close')}</button></div>
    <div class="explain">${body}</div>${submit?`<footer class="line">${btn('cancel','취소','','right')}${btn('confirm',submit,'',risk?'danger':'primary')}</footer>`:''}
    <div class="error" role="alert"></div>`;
  if(!dialog.open)dialog.showModal();
}
async function copy(value){
  try{await navigator.clipboard.writeText(value);notify('클립보드에 복사했습니다.');}
  catch{modal('직접 복사하기',`<p>선택된 내용을 복사하세요.</p><textarea readonly>${esc(value)}</textarea>`);dialog.querySelector('textarea').select();}
}
function sidebar(){
  return `<aside class="sidebar">
    <div class="sideheader line">저장소 <span>${repos.length}</span><a href="/" class="iconbutton right" aria-label="저장소 관리">${icon('plus')}</a></div>
    <div class="sidestack">${repos.map(r=>{
      const [owner,name]=r.name.split('/');
      return `<button class="sidelink ${r.id===repo.id?'selected':''}" data-do="repo-${r.id}">
        ${icon('repo')}<span><small>${esc(owner)}</small><b>${esc(name)}</b></span></button>`;
    }).join('')}</div><div class="divider"></div>
    <div class="sideheader line">위젯 <span>${list.widgets.filter(w=>!w.archived).length}</span></div>
    <div class="sidestack">${list.widgets.map(w=>`<button class="sidelink ${w.id===widget?.id?'selected':''} ${w.archived?'saved':''}" data-do="widget-${w.id}">
      ${icon('grid')}<span><b>${esc(w.draft.name)}</b><small>${status(w)}</small></span></button>`).join('')}
      <button class="sidelink ${widget?'':'selected'}" data-do="new">${icon('plus')}새 위젯</button></div></aside>`;
}
function links(){
  const w=widget;
  return `<section class="card linkbox"><div class="line"><h2 class="line">${icon('link')} 임베드 주소</h2>
    ${w?.key&&!w.paused?`<a class="line right" href="${url(w)}" target="_blank" rel="noopener noreferrer">열기 ${icon('upRight')}</a>`:''}</div>
    ${w?.key?`<div class="line url"><input readonly aria-label="위젯 주소" value="${url(w)}">${btn('copy','노션 주소 복사','copy','primary')}</div>
      <small>${w.paused?'지금은 중지된 주소입니다.':`게시본 · 최근 ${w.published.style.limit}일 공개`}${session.local?' · 이 PC 전용':''}</small>
      <div class="actions">${btn('html','iframe 복사','code')}${btn(w.paused?'resume':'pause',w.paused?'게시 재개':'게시 중지')}${btn('rotate','주소 교체')}</div>`:
      '<p>게시를 확정하면 전용 주소가 발급됩니다.</p>'}
    ${w?`<div class="actions">${btn('history','게시 이력')}${btn('archive','위젯 보관','','warn right')}</div>`:''}
    </section>`;
}
function render(){
  ready=false;
  previewKey='';
  clearTimeout(previewTimer);
  sequence++;
  const saved=widget?.draft||{name:'팀 커밋 활동'+(list.widgets.length?' '+(list.widgets.length+1):''),title:'',style:list.defaults};
  draft=structuredClone(saved);
  baseline=JSON.stringify(saved);
  if(widget?.archived){
    app.innerHTML=sidebar()+`<div class="work"><section class="card restore"><h1>${esc(draft.name)}</h1>
      <p>보관된 위젯입니다. 이전 주소는 폐기되었으며 복원 후에는 비공개 초안으로 돌아갑니다.</p>
      ${btn('restore','초안으로 복원','','primary')}</section></div>`;
    return;
  }
  app.innerHTML=sidebar()+`<div class="work">
    <div class="workhead"><div class="names">
      <div class="line breadcrumb">${icon(repo.visibility==='private'?'locks':'repo')}${esc(repo.name)} <span class="pulse"></span>${session.local?'모의 수집':'팀 합계'}</div>
      <div class="line"><h1 id="heading"></h1><span class="badge ${widget?.key&&!widget.paused?'active':''}">${status(widget)}</span>
      <small id="dirty"></small></div></div>
      <div class="actions">${widget?.key?btn('show-link','주소','link'):''}${widget?btn('duplicate','복제','copy'):''}
      ${btn('save','초안 저장')}${btn('publish',widget?.key?'변경 게시':'게시하기','upRight','primary')}</div></div>
    <div class="workspace"><div class="previewcol">
      <section class="card canvas"><div class="line"><h2 class="line">${icon('eye')} 미리보기</h2><small id="dimensions"></small>
        <div class="options right sizes"><button data-size="desktop" aria-label="전체 너비">${icon('desktop')}</button>
        <button data-size="phone" aria-label="좁은 화면">${icon('phone')}</button></div></div>
        <div class="stage"><div id="hint" role="status">검산된 집계를 확인하고 있습니다.</div>
          <iframe id="preview" title="설정 미리보기" src="/preview" height="600" hidden></iframe></div>
        <small id="publish-note"></small><small id="height-note"></small></section>
      ${links()}</div>${config(draft)}</div></div>`;
  $('name').oninput=e=>{draft.name=e.target.value;sync();};
  $('title').oninput=e=>{draft.title=e.target.value;sync();};
  for(const id of ['transparent','personal'])$(id).onchange=e=>{draft.style[id]=e.target.checked;sync();};
  sync();
}
async function load(rid,wid,expected){
  const next=rid?repos.find(r=>r.id===rid):repos[0];
  if(!next)throw new Error('저장소 접근 권한을 확인하세요.');
  const state=await api(`repositories/${next.id}/widgets`);
  const target=wid===undefined?state.widgets.find(w=>!w.archived):state.widgets.find(w=>w.id===wid);
  if(wid&&!target)throw new Error('이 위젯을 찾을 수 없습니다. 저장소 관리에서 다시 열어 주세요.');
  // A second editor may have saved after this tab wrote its draft. Never
  // publish or duplicate their newer version on this user's confirmation.
  if(expected!==undefined&&target?.version!==expected){
    throw new Error('다른 탭에서 위젯을 변경했습니다. 새로고침 후 게시 내용을 다시 확인하세요.');
  }
  list=state;
  repo=next;
  widget=target;
  history.replaceState(null,'','#'+repo.id+(widget?'/'+widget.id:''));
  render();
}
function sync(){
  const s=draft.style;
  for(const b of app.querySelectorAll('[data-field]')){
    const {field,value}=b.dataset;
    b.setAttribute('aria-pressed',String(s[field])===value?'true':'false');
    b.disabled=(field==='weeks'&&(value==='52'?365:Number(value)*7)>s.limit)||
        (field==='limit'&&s.layout!=='graph'&&Number(value)<91);
  }
  $('field-weeks').hidden=s.layout==='graph';
  $('field-days').hidden=s.layout==='heatmap';
  $('transparent').checked=s.transparent;
  $('personal').checked=s.personal;
  $('heading').textContent=draft.name.trim()||'새 위젯';
  $('publish-note').textContent=`${s.layout==='heatmap'?'히트맵 단독':`그래프 기본 ${s.days}일`} · 게시 시 최근 ${s.limit}일의 일별 합계 제공`;
  $('dirty').textContent=dirty()?'저장 전':widget?.key&&JSON.stringify(widget.published)!==baseline?'미게시 변경 있음':'';
  $('preview').classList.toggle('mobile',mobile);
  for(const b of app.querySelectorAll('[data-size]'))b.setAttribute('aria-pressed',String(b.dataset.size===(mobile?'phone':'desktop')));
  clearTimeout(previewTimer);
  previewTimer=setTimeout(()=>preview().catch(()=>{}),180);
}
function showError(text){
  if($('preview')){
    $('preview').hidden=true;
    $('hint').hidden=false;
    $('hint').textContent=text;
    $('dimensions').textContent='';
    $('height-note').textContent='';
  }
  previewKey='';
}
async function preview(force=false){
  if(!ready||!$('preview'))return;
  clearTimeout(previewTimer);
  const key=JSON.stringify(draft);
  if(!force&&key===previewKey&&Date.now()<validUntil)return;
  const seq=++sequence;
  try{
    const response=await api(ridPath()+'/preview',{...draft,name:draft.name.trim()||'미리보기'});
    if(seq!==sequence||key!==JSON.stringify(draft))return;
    $('preview').hidden=false;
    $('hint').hidden=true;
    $('preview').contentWindow.postMessage({type:'h4-preview',payload:response},location.origin);
    previewKey=key;
    validUntil=Date.now()+55000;
  }catch(e){
    if(seq!==sequence||key!==JSON.stringify(draft))return;
    showError(e.message);
    if(e.status===503&&session.local){
      $('hint').textContent+=' 자동으로 다시 확인합니다.';
      previewTimer=setTimeout(refresh,3000);
    }
    if(e.status===401||e.status===403||e.status===404)deny();
    throw e;
  }
}
addEventListener('message',e=>{
  const frame=$('preview');
  if(!frame||e.origin!==location.origin||e.source!==frame.contentWindow)return;
  if(e.data?.type==='h4-ready'){ready=true;preview().catch(()=>{});}
  if(e.data?.type==='h4-height'&&Number.isFinite(e.data.height)&&!frame.hidden){
    frameHeight=Math.max(160,Math.min(1500,Math.ceil(e.data.height)+4));
    frame.height=frameHeight;
    $('dimensions').textContent=`${frame.clientWidth} × ${frameHeight} px`;
    $('height-note').textContent=`임베드 권장 높이 ${embedHeight()}px · 화면 너비에 따라 달라집니다.`;
  }
});

function embedHeight(){return Math.max(700,frameHeight+48);}
function docSummary(d){
  if(!d)return '아직 게시되지 않았습니다.';
  const s=d.style;
  const label=key=>labels[key][1].find(([v])=>v===s[key])[1];
  return [esc(d.title||'제목 없음'),`최근 ${s.limit}일 공개`,
    s.layout!=='heatmap'&&'그래프 '+label('days'),s.layout!=='graph'&&'히트맵 '+label('weeks'),
    label('theme'),colors[s.color],s.transparent?'투명 배경':'단색 배경',
    '개인 설정 '+(s.personal?'허용':'잠금')].filter(Boolean).join(' · ');
}
function discard(fn){
  if(!dirty())return fn();
  modal('저장하지 않은 변경 사항','<p>화면을 옮기면 저장 전 변경 사항이 사라집니다.</p>','변경 버리기',fn,true);
}
async function save(){
  const body={draft,request_id:requestID()};
  const result=widget?await api(widPath()+'/draft',{...body,version:widget.version},'PATCH'):
    await api(ridPath()+'/widgets',body);
  await load(repo.id,result.id,result.version);
}
async function operation(action,extra={},message){
  const r=await api(widPath()+'/'+action,{version:widget.version,request_id:requestID(),...extra});
  await load(repo.id,r.id);
  notify(message||'저장했습니다.');
  if(action==='publish'||action==='rotate')app.querySelector('.linkbox')?.scrollIntoView({block:'nearest'});
}
async function askPublish(){
  const old=widget?.published;
  const limit=draft.style.limit;
  const expands=old&&limit>old.style.limit;
  if(!ready)throw new Error('미리보기를 불러온 뒤 다시 시도하세요.');
  await preview(true);
  if(previewKey!==JSON.stringify(draft))throw new Error('최신 미리보기를 확인하세요.');
  modal('위젯 게시 확인',`<p><b>${esc(draft.name)}</b> · ${esc(repo.name)}</p>
    <div id="differences"><b>현재 게시본</b><span>${docSummary(old)}</span><b>새 게시본</b>
      <span>${docSummary(draft)}</span></div>
    <p>${session.local?'이 PC에서 ':''}주소를 아는 누구나 최근 <b>${limit}일</b>의 일별 팀 합계를 조회하고 복사할 수 있습니다. 이미 복사된 값은 회수할 수 없습니다. ${session.persistent?'게시를 중지하거나 권한이 만료될 때까지 이 주소가 유지됩니다.':''}</p>
    ${expands?`<label class="line warn"><input id="expand" type="checkbox">공개 범위를 ${old.style.limit}일에서 ${limit}일로 확대하는 데 동의합니다.</label>`:''}
    <small>${widget?.paused?'현재 중지 상태는 유지됩니다.':old?'현재 주소는 유지됩니다.':'새 전용 주소가 발급됩니다.'}</small>`,
    '게시 확정',async()=>{
      if(expands&&!$('expand').checked)throw new Error('공개 범위 확대에 동의해야 합니다.');
      if(!widget||dirty())await save();
      await operation('publish',{confirmed_limit:limit},widget?.paused?'게시본을 변경했습니다. 중지 상태를 유지합니다.':'게시했습니다. 주소를 복사해 보세요.');
    });
  if(expands)$('expand').onchange=()=>{dialog.querySelector('.error').textContent='';};
}
function deny(){
  sequence++;
  clearTimeout(previewTimer);
  ready=false;
  confirmFn=null;
  draft=widget=repo=list=null;
  repos=[];
  dialog.close();
  app.innerHTML='<section class="card blank"><h2>관리 권한을 다시 확인하세요.</h2><a href="/">저장소 관리로 이동 →</a></section>';
}
async function act(action){
  if(action==='cancel')return dialog.close();
  if(action==='confirm'){await confirmFn();dialog.close();return;}
  if(action==='new')return discard(()=>load(repo.id,null));
  if(action.startsWith('repo-'))return discard(()=>load(action.slice(5)));
  if(action.startsWith('widget-'))return discard(()=>load(repo.id,action.slice(7)));
  if(action==='reset-style'){draft.style=structuredClone(list.defaults);sync();return;}
  if(action==='defaults'){
    await api(ridPath()+'/widget-defaults',{version:list.version,style:draft.style,request_id:requestID()},'PATCH');
    list=await api(ridPath()+'/widgets');
    return notify('이 저장소에서 새로 만들 위젯의 기본값을 저장했습니다.');
  }
  if(action==='save'||action==='publish'){
    if(!draft.name.trim()){$('name').focus();return notify('관리용 이름을 입력하세요.');}
    if(action==='publish')return askPublish();
    await save();
    return notify('비공개 초안을 저장했습니다.');
  }
  if(action==='copy')return copy(url(widget));
  if(action==='html'){
    const height=embedHeight();
    return copy(`<iframe title="RepoTiles" src="${url(widget)}" width="100%" height="${height}" style="border:0" loading="lazy"></iframe>`);
  }
  if(action==='show-link')return app.querySelector('.linkbox').scrollIntoView({block:'center'});
  if(action==='duplicate'){
    if(dirty())await save();
    return operation('duplicate',{},'주소가 없는 새 초안으로 복제했습니다.');
  }
  if(action==='history'){
    const events=await api(widPath()+'/history');
    return modal('게시 이력',events.length?`<p>원하는 버전을 선택해 비공개 초안으로 불러옵니다.</p><div class="versions">${events.map(v=>
      `<button class="btn" data-do="revert-${v.revision}"><span><b>${esc(v.draft.title||'제목 없음')}</b><small>${v.draft.style.limit}일 · ${new Date(v.created*1000).toLocaleString('ko-KR')}</small></span>버전 ${v.revision}</button>`).join('')}</div>`:'<p>게시 이력이 없습니다.</p>');
  }
  if(action.startsWith('revert-')){
    const revision=Number(action.slice(7));
    return modal('이전 게시본 불러오기',`<p>버전 ${revision}의 설정으로 현재 초안을 덮어씁니다. 저장하지 않은 변경은 사라지며 현재 게시본은 유지됩니다.</p>`,'초안 교체',()=>operation('revert',{revision},'이전 게시본을 초안으로 불러왔습니다.'));
  }
  const tasks={
    pause:['게시 중지','기존 주소에서 위젯과 일별 합계를 볼 수 없게 됩니다.','게시를 중지했습니다.'],
    resume:['게시 재개','권한과 집계를 다시 확인하고 같은 주소에서 마지막 게시본을 표시합니다.','게시를 재개했습니다.'],
    rotate:['주소 교체','기존 주소가 영구 폐기됩니다. 임베드에 새 주소를 붙여 넣으세요.','새 주소를 발급했습니다.'],
    archive:['위젯 보관','관련 주소를 영구 폐기하고 저장한 초안을 보관합니다.','위젯을 보관했습니다.'],
    restore:['초안으로 복원','새로 게시하기 전까지 공개 주소는 없습니다.','비공개 초안으로 복원했습니다.']
  };
  if(tasks[action]){
    const [title,text,msg]=tasks[action];
    return modal(title,`<p><b>${esc(widget.draft.name)}</b></p>${widget.key?`<small>${url(widget)}</small>`:''}<p>${text}</p>
      ${dirty()?'<p class="warn">저장하지 않은 변경 사항은 사라집니다.</p>':''}`,title,()=>operation(action,{},msg),action!=='resume'&&action!=='restore');
  }
}
document.addEventListener('click',async e=>{
  const b=e.target.closest('button');
  if(!b||busy)return;
  if(b.dataset.size){mobile=b.dataset.size==='phone';sync();return;}
  if(b.dataset.field){
    const {field,value}=b.dataset,s=draft.style;
    if(String(s[field])===value)return;
    s[field]=typeof s[field]==='number'?Number(value):value;
    if(field==='layout'){
      if(value==='graph')s.limit=30;
      else if(s.limit<91)s.limit=91;
    }
    if((s.weeks===52?365:s.weeks*7)>s.limit)s.weeks=0;
    sync();
    return;
  }
  if(!b.dataset.do)return;
  busy=true;
  app.inert=true;
  try{await act(b.dataset.do);}
  catch(e){
    if(e.status===403||e.status===404)deny();
    if(dialog.open)dialog.querySelector('.error').textContent=e.message;
    else notify(e.message);
  }finally{busy=false;app.inert=false;}
});
async function boot(){
  session=await api('session');
  if(!session.user){location.replace('/');return;}
  $('nav').innerHTML=`<div class="navrow"><a href="/">${brand}</a><span class="badge demo">${session.local?'H4 로컬 데모':'위젯 편집기'}</span>
    <a href="/" class="right">저장소 관리</a>
    ${session.local?`<a href="/notion" class="guide line" target="_blank" rel="noopener">${icon('doc')}노션 모의 페이지 ${icon('upRight')}</a>`:''}</div>`;
  repos=(await api('repositories')).items.filter(r=>r.role==='admin');
  if(!repos.length)return deny();
  const [rid,wid]=location.hash.slice(1).split('/');
  await load(rid,wid);
}
window.addEventListener('beforeunload',e=>{if(dirty()){e.preventDefault();e.returnValue=true;}});
function refresh(){if(!document.hidden&&!busy&&ready)preview(true).catch(()=>{});}
document.addEventListener('visibilitychange',refresh);
setInterval(refresh,60000);
boot().catch(e=>{deny();notify(e.message);});
