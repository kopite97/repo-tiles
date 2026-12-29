let current;
let interacted=false;
for(const event of ['pointerdown','keydown','wheel']){
  window.addEventListener(event,()=>{interacted=true},{passive:true});
}
function readHeaders(headers=new Headers()){
  if(!interacted)headers.set('X-RepoTiles-Background','1');
  interacted=false;
  return headers;
}
const channel=typeof BroadcastChannel==='function'?new BroadcastChannel('repotiles-session'):null;
if(channel)channel.onmessage=()=>{
  if(location.pathname==='/login')location.reload();
  else lockScreen();
};

export function lockScreen(){
  if(document.body.dataset.locked)return;
  document.body.dataset.locked='true';
  document.title='RepoTiles';
  document.body.replaceChildren();
  location.reload();
}

export async function session(){
  const result=await fetch('/api/v1/session',{cache:'no-store',headers:readHeaders()});
  if(!result.ok)throw new Error('세션 상태를 확인할 수 없습니다.');
  return current=await result.json();
}
export async function localFetch(url, options={}){
  const headers=new Headers(options.headers);
  if(options.method==='POST'){
    headers.set('X-RepoTiles','local');
    headers.set('Content-Type','application/json');
    if(url!=='/api/v1/session/login'){
      const user=current||await session();
      headers.set('X-CSRF-Token',user.csrf||'');
    }
  }else readHeaders(headers);
  const res=await fetch(url,{...options,headers,cache:'no-store'});
  if(res.status===401&&url!=='/api/v1/session/login'&&location.pathname!=='/login')lockScreen();
  if(res.status===403&&url.startsWith('/api/v1/admin/'))lockScreen();
  return res;
}
export function broadcast(){
  channel?.postMessage('changed');
}
export function watchSession(who){
  if(!who.user)return;
  const check=async()=>{
    if(document.hidden)return;
    try{
      const next=await session();
      if(next.csrf!==who.csrf||JSON.stringify(next.projects)!==JSON.stringify(who.projects))lockScreen();
    }catch{ /* Retry at the next focus or interval. */ }
  };
  setInterval(check,15000);
  window.addEventListener('focus',check);
  document.addEventListener('visibilitychange',check);
}
export async function navigation(){
  const who=await session();
  watchSession(who);
  const tabs=document.querySelector('nav .tabs');
  if(!tabs)return who;
  for(const a of tabs.querySelectorAll('[href^="/admin"]'))a.hidden=!who.admin;
  if(who.admin&&!tabs.querySelector('[href^="/admin"]')){
    for(const [target,title] of [['/admin','관리자 화면'],['/admin/projects','수집 관리']]){
      const a=document.createElement('a');
      a.href=target;a.textContent=title;tabs.append(a);
    }
  }
  if(who.admin&&!tabs.querySelector('[href="/admin/access"]')){
    const a=document.createElement('a');
    a.textContent='접근 관리';a.href='/admin/access';tabs.append(a);
  }
  const account=document.createElement('a');
  account.textContent=who.user?who.user+' · 계정':'로그인';
  account.href='/login?next='+encodeURIComponent(location.pathname+location.search);
  account.className='accountLink';
  tabs.append(account);
  return who;
}
window.addEventListener('pageshow',e=>{if(e.persisted)lockScreen()});
