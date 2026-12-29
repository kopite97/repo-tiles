import {localFetch,navigation} from './session.js';
const $=id=>document.getElementById(id);
const labels={none:'접근 없음',viewer:'팀 열람자',admin:'관리자'};
const events={
  'session.login':'로그인','session.logout':'로그아웃','accounts.created':'모의 계정 발급',
  'membership.change':'권한 변경','membership.admin':'관리자 지정','membership.viewer':'열람자 지정','membership.none':'권한 회수',
  'access.admin':'관리 영역 접근','access.widget':'위젯 접근','access.origin':'요청 출처 확인','access.csrf':'세션 확인',
  'widget.create':'위젯 생성','widget.duplicate':'위젯 복제','widget.publish':'위젯 게시','widget.save':'위젯 저장',
  'widget.rotate':'주소 재발급','widget.retire':'위젯 폐기','widget.pause':'위젯 중지','widget.resume':'위젯 재개',
  'collection.run':'전체 수집','collection.pause':'수집 중단','collection.sync':'수집 동기화',
  'collection.reconcile':'수동 대조','rules.save':'규칙 재집계','rules.restore':'규칙 복원','job.retry':'작업 재개',
  'limit.login':'로그인 요청 제한','limit.hook':'웹훅 요청 제한','limit.write':'변경 요청 제한','limit.read':'조회 요청 제한',
  'limit.admin':'관리 조회 제한',hook:'웹훅 확인','backup.manual':'수동 백업',
  'recovery.restore':'격리 복원','recovery.checked':'복원 대조 완료','recovery.isolated':'복원본 접근 차단'
};
let who, page, timer;
function notice(message){
  clearTimeout(timer);$('notice').textContent=message;
  timer=setTimeout(()=>$('notice').textContent='',4500);
}
function el(tag,text,cls=''){
  const node=document.createElement(tag);
  node.className=cls;
  if(text!=null)node.textContent=text;
  return node;
}
function endpoint(){return '/api/v1/admin/projects/'+$('project').value+'/access'}
async function api(query='',body=null){
  const r=await localFetch(endpoint()+query,body?{method:'POST',body:JSON.stringify(body)}:{});
  const result=await r.json();
  if(!r.ok)throw new Error(result.detail);
  return result;
}
function memberRow(user){
  const row=el('div',null,'member');
  const self=user.username===who.user;
  const name=el('strong',user.username+(self?' · 나':''));
  const pick=el('select');
  pick.setAttribute('aria-label',user.username+' 권한');
  for(const [value,title] of Object.entries(labels))pick.add(new Option(title,value));
  pick.value=user.role;
  pick.disabled=self;
  const button=el('button','적용');
  button.disabled=true;
  pick.onchange=()=>{button.disabled=pick.value===user.role};
  button.onclick=async()=>{
    if(!confirm($('project').selectedOptions[0].text+'에서 '+user.username+' 계정의 권한을 ‘'+labels[pick.value]+'’으로 변경할까요?'))return;
    $('page').inert=true;
    try{
      await api('',{username:user.username,role:pick.value,version:user.version});
      await load();
      notice('프로젝트 권한을 변경했습니다.');
    }catch(e){notice(e.message)}
    finally{$('page').inert=false}
  };
  const action=el('div',null,'actions');action.append(button);
  row.append(name,el('span',labels[user.role],'badge '+user.role),pick,action);
  return row;
}
function logRows(){
  const allow=$('filter').value;
  const shown=page.events.filter(e=>allow==='all'||(allow==='ok')===(e.result<400));
  $('events').replaceChildren(...shown.map(e=>{
    const row=el('div',null,'entry');
    const ok=e.result<400;
    const title=events[e.action]||(e.action.startsWith('simulate.')?'모의 실행 · '+e.action.slice(9):e.action);
    const time=new Date(e.occurred).toLocaleString('ko-KR',{timeZone:'Asia/Seoul',hour12:false});
    row.append(el('span',time,'sub'),el('b',e.actor==='guest'?'비로그인':e.actor),el('span',title),
      el('span',e.target||(e.repo?'프로젝트':'공통'),'sub'),el('span',(ok?'성공 ':'거부 ')+e.result,'badge '+(ok?'good':'bad')));
    return row;
  }));
  if(!shown.length)$('events').append(el('p','이 페이지에 해당 기록이 없습니다.'));
}
async function load(before){
  $('page').inert=true;
  $('users').replaceChildren();
  $('events').replaceChildren();
  $('count').textContent='';
  $('older').disabled=$('newest').disabled=$('filter').disabled=true;
  try{
    page=await api(before?'?before='+before:'');
    $('count').textContent='접근 가능 '+page.members.filter(m=>m.role!=='none').length+'명';
    $('users').replaceChildren(...page.members.map(memberRow));
    $('older').disabled=page.events.length<40;
    $('newest').disabled=!before;
    $('filter').disabled=false;
    logRows();
  }catch(e){notice(e.message)}
  finally{$('page').inert=false}
}
try{
  who=await navigation();
  const managed=who.projects.filter(p=>p.role==='admin');
  $('project').replaceChildren(...managed.map(p=>new Option(p.name,p.repo)));
  $('scope').textContent=(managed.length===2?'선택한 프로젝트와 공통 로그인 기록':'선택한 프로젝트 기록')+'을 최신순으로 표시합니다. 결과 필터는 현재 페이지에 적용됩니다.';
  $('project').onchange=$('reload').onclick=$('newest').onclick=()=>load();
  $('older').onclick=()=>load(page.events.at(-1).id);
  $('filter').onchange=logRows;
  await load();
}catch(e){notice(e.message)}
