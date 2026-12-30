import {brand, icon, esc} from './icons.js';
import {studio} from './studio.js';

const nav=document.querySelector('#nav'), app=document.querySelector('#app');
const dialog=document.querySelector('#modal'), toast=document.querySelector('#toast');
const btn=(action,label,svg='',cls='')=>`<button type="button" class="btn ${cls}" data-do="${action}">${svg?icon(svg):''}${label}</button>`;
let data, timer, onConfirm, choices, search, owner, busy=false;
const fromNotion=location.pathname==='/start'||sessionStorage.getItem('h1-start')==='notion';
if(location.pathname==='/start') sessionStorage.setItem('h1-start','notion');
function notify(message){
  clearTimeout(timer);
  toast.hidden=false;
  toast.textContent=message;
  timer=setTimeout(()=>toast.hidden=true,3500);
}
async function api(path, body){
  const options=body?{method:'POST',headers:{'content-type':'application/json','x-repotiles-h1':'local'},
    body:JSON.stringify(body)}:{};
  const result=await fetch('/api/'+path, options);
  if (result.status===401) { location.replace('/');throw new Error('가상 계정을 다시 선택하세요.'); }
  if (!result.ok) throw new Error((await result.json()).detail||'요청을 처리할 수 없습니다.');
  return result.json();
}
function modal(title, body, footer='', confirm=null, cls=''){
  dialog.className=cls;
  onConfirm=confirm;
  dialog.innerHTML=`<div class="line"><h2 id="modal-title">${esc(title)}</h2>
    <button class="iconbutton right" aria-label="닫기" data-do="cancel">${icon('close')}</button></div>
    ${body}${footer?`<footer class="line">${footer}</footer>`:''}<div class="error" role="alert"></div>`;
  if(!dialog.open)dialog.showModal();
}
function confirmAction(title, body, label, action, risk=false){
  modal(title,`<div class="explain">${body}</div>`,
    btn('cancel','취소','','right')+btn('confirm',label,'',risk?'danger':'primary'), action);
}
async function copy(value){
  try {await navigator.clipboard.writeText(value);notify('클립보드에 복사했습니다.');}
  catch {
    modal('직접 복사하기',`<p>선택한 내용을 복사해 주세요.</p><textarea readonly>${esc(value)}</textarea>`);
    dialog.querySelector('textarea').select();
  }
}
function navbar(){
  const logged=data.account;
  nav.innerHTML=`<div class="navrow"><a href="/">${brand}</a><span class="badge demo">로컬 데모</span>
    <span class="right"></span><a class="guide line" href="/notion" target="_blank" rel="noopener">${icon('doc')}노션에서 시작${icon('upRight')}</a>
    ${logged?`<button class="account line" data-do="login"><span class="avatar">${data.users[logged][0]}</span>${data.users[logged]}</button>
    <button class="iconbutton" data-do="logout" aria-label="로그아웃" title="로그아웃">${icon('logout')}</button>`:
      btn('login','로그인','','small')}</div>`;
}
function landing(){
  app.className='landing';
  app.innerHTML=`<section class="intro">
    <div class="eyebrow">${icon('git')} GitHub 활동 위젯</div>
    <h1>커밋 기록을<br><em>노션 위젯</em>으로.</h1>
    <p>저장소를 연결하고 팀의 개발 활동을<br>그래프와 히트맵으로 공유하세요.</p>
    <div class="actions">${btn('login','GitHub로 시작하기','git','ink')}
    <a class="btn" href="/notion" target="_blank" rel="noopener">노션에서 시작하기 ${icon('upRight')}</a></div>
    <small>가상 계정을 사용합니다. 실제 GitHub에는 연결하지 않습니다.</small>
  </section>
  <section class="hero"><div class="line hero-label"><span class="pulse"></span>위젯 미리보기 <small class="right">가상 데이터</small></div>
    <iframe id="example" title="그래프와 히트맵 예시" src="/sample" height="620"></iframe></section>`;
}
addEventListener('message', e=>{
  const frame=document.querySelector('#example');
  if(frame&&e.source===frame.contentWindow&&e.origin===location.origin&&e.data?.type==='h1-height')
    frame.height=Math.min(850,Math.ceil(e.data.height)+2);
});
function login(){
  modal('가상 GitHub 계정 선택',
    `<p>실제 계정이나 비밀번호는 필요하지 않습니다.</p><div class="choices">${Object.entries(data.users).map(([id,name])=>
      `<button class="choice line" data-do="user-${id}"><span class="avatar">${name[0]}</span><span><b>${name} · @${id}</b>
      <small>${id==='hana'?'개인 및 조직 저장소 · 승인 대기 체험':'개인 저장소 · 조직 읽기 권한 체험'}</small></span>
      <span class="right">${icon(id===data.account?'check':'arrow')}</span></button>`).join('')}</div>`);
}
function list(){
  const container=dialog.querySelector('.catalog');
  const items=data.catalog.filter(r=>(!owner||r.owner===owner)&&
    (r.owner+'/'+r.name).toLowerCase().includes(search.trim().toLowerCase()));
  container.innerHTML=items.map(r=>{
    const linked=data.repos.some(repo=>r.id===repo.id);
    const disabled=linked||r.role!=='admin';
    const status=linked?'연결됨':r.role==='read'?'읽기 전용':r.role==='pending'?'승인 대기':'';
    return `<div class="catalogrow line"><label class="repoCheck line">
      <input type="checkbox" value="${r.id}" ${choices.has(r.id)?'checked':''} ${disabled?'disabled':''}>
      <span><b>${r.owner} / ${r.name}</b><small>${r.type} · ${r.visibility==='private'?'비공개':'공개'}${status?' · '+status:''}</small></span></label>
      ${r.role==='pending'?btn('approve-'+r.id,'승인 체험','','small'):''}</div>`;
  }).join('')||'<p>조건에 맞는 저장소가 없습니다.</p>';
  const connect=dialog.querySelector('[data-do="connect"]');
  connect.disabled=!choices.size;
  connect.textContent=choices.size?`${choices.size}개 연결하기`:'저장소 선택';
}
function picker(){
  choices=new Set();owner=search='';
  modal('저장소 추가',`<p>가상 GitHub 설치 목록에서 관리할 저장소를 선택하세요.</p>
    <div class="line filter"><select aria-label="계정 또는 조직"><option value="">전체 계정</option>
      ${[...new Set(data.catalog.map(r=>r.owner))].map(x=>`<option>${x}</option>`).join('')}</select>
      <input type="search" aria-label="저장소 검색" placeholder="저장소 검색"></div>
    <div class="catalog"></div>
    <small>연결하면 가상 커밋 이력이 준비됩니다. 위젯은 직접 게시하기 전까지 비공개입니다.</small>`,
    btn('cancel','취소','','right')+btn('connect','선택 연결','','primary'),null,'picker');
  dialog.querySelector('select').onchange=e=>{owner=e.target.value;list();};
  dialog.querySelector('[type=search]').oninput=e=>{search=e.target.value;list();};
  dialog.querySelector('.catalog').onchange=e=>{
    if(e.target.checked)choices.add(+e.target.value);
    else choices.delete(+e.target.value);
    list();
  };
  list();
}
const editor=studio({app,btn,api,notify,confirmAction,copy,fromNotion});
async function load(repo, wid){
  data=await api('state');
  app.setAttribute('aria-busy','false');
  navbar();
  if(!data.account){
    landing();
    if(location.pathname!=='/')login();
    return;
  }
  if(location.pathname!=='/studio')history.replaceState(null,'','/studio');
  if(data.repos.length) await editor.render(data,repo,wid);
  else{
    app.className='empty';
    app.innerHTML=`<section>${icon('repo')}<h1>첫 저장소를 연결하세요</h1>
      <p>위젯을 만들 가상 저장소를 선택하세요.</p>${btn('add','저장소 추가','plus','primary')}</section>`;
    picker();
  }
}
async function act(action){
  if (action==='cancel') return dialog.close();
  if (action==='login') return login();
  if (action==='add') return picker();
  if (action==='confirm') {
    const perform=onConfirm;
    dialog.close();
    return perform?.();
  }
  if (action==='logout') {
    await api('logout',{});
    sessionStorage.removeItem('h1-start');
    location.replace('/');
    return;
  }
  if (action.startsWith('user-')){
    const account=action.slice(5);
    dialog.close();
    if(account!==data.account){
      await api('mock/login',{account});
      return load();
    }
    return;
  }
  if(action.startsWith('approve-')){
    await api('mock/approve/'+action.slice(8),{});
    data=await api('state');
    list();
    return;
  }
  if(action==='connect'){
    const {ids}=await api('repositories',{ids:[...choices]});
    dialog.close();
    await load(ids[0]);
    window.scrollTo(0,0);
    notify(`저장소 ${ids.length}개를 연결했습니다.`);
    return;
  }
  return editor.act(action,load);
}
document.addEventListener('click',async e=>{
  const node=e.target.closest('button[data-do]');
  if(!node || busy || node.disabled)return;
  busy=true;
  try {await act(node.dataset.do);}
  catch(error){
    if(dialog.open)dialog.querySelector('.error').textContent=error.message;
    else notify(error.message);
  } finally {busy=false;}
});
load().catch(error=>{app.textContent='관리 화면을 불러오지 못했습니다. '+error.message;});
