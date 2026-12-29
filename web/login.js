import {session,localFetch,broadcast,watchSession} from './session.js';
const $=id=>document.getElementById(id);
const next=new URLSearchParams(location.search).get('next');
function destination(user){
  if(!next||!/^\/(?:admin(?:\/(?:projects(?:\/\d+\/rules)?|access))?|view\/[\w-]+|embed\/[\w-]+(?:\/(?:heatmap|graph))?)?(?:\?[^#\\]*)?$/.test(next))return user.admin?'/admin':'/';
  if(next.startsWith('/admin')&&!user.admin)return '/';
  return next;
}
async function show(){
  const user=await session();
  $('signedIn').hidden=!user.user;
  $('signIn').hidden=!!user.user;
  if(!user.user){
    $('heading').textContent='모의 계정 로그인';
    $('name').focus();return;
  }
  $('heading').textContent=user.user;
  watchSession(user);
  $('manage').hidden=!user.admin;
  $('roles').replaceChildren(...user.projects.map(p=>{
    const row=document.createElement('div');
    row.textContent=p.name;
    const role=document.createElement('span');
    role.textContent=p.role==='admin'?'관리자':'팀 열람자';
    row.append(role);return row;
  }));
}
$('signIn').onsubmit=async e=>{
  e.preventDefault();
  const button=e.currentTarget.querySelector('button');
  if(button.disabled)return;
  button.disabled=true;
  $('notice').textContent='';
  try{
    const result=await localFetch('/api/v1/session/login',{method:'POST',body:JSON.stringify({
      username:$('name').value.trim(),code:$('code').value.trim()})});
    const data=await result.json();
    if(!result.ok)throw new Error(data.detail);
    const user=await session();
    if(!user.user)throw new Error('세션 쿠키를 저장할 수 없습니다. 로컬 브라우저에서 쿠키 설정을 확인하세요.');
    broadcast();location.replace(destination(user));
  }catch(e){$('notice').textContent=e.message}
  finally{$('code').value='';button.disabled=false}
};
$('logout').onclick=async()=>{
  try{
    const result=await localFetch('/api/v1/session/logout',{method:'POST'});
    if(!result.ok&&result.status!==401)throw new Error((await result.json()).detail);
    broadcast();location.replace('/login');
  }catch(e){$('notice').textContent=e.message}
};
show().catch(e=>$('notice').textContent=e.message);
