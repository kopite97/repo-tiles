import {localFetch,navigation} from './session.js';
const $ = id => document.getElementById(id);
const statuses = {new:'연결 전',complete:'수집 완료',paused:'일시 중지',running:'진행 중',failed:'수집 실패'};
const phases = {branches:'브랜치 목록',history:'커밋 이력',verify:'브랜치 재확인',done:'검증 완료'};
const number = n=>n.toLocaleString('ko-KR');
const time = iso=>new Date(iso).toLocaleString('ko-KR',{timeZone:'Asia/Seoul',hour12:false});
const element=(tag,text,cls='')=>{
  const el=document.createElement(tag);
  if(text!==undefined)el.textContent=text;
  el.className=cls;
  return el;
};
let timer, busy=false, lastReport='', polling=false;
const choices = new Map();
const jobs={queued:'대기',running:'수집 중',done:'완료',retry:'재시도 대기',failed:'실패'};
const triggers={push:'Push',manual:'수동 대조',poll:'정기 대조',create:'브랜치 생성',delete:'브랜치 삭제',force:'강제 Push'};
const hints={
  push:'lab/updates에 커밋 3건을 추가합니다. 실행한 변경은 이 PC의 모의 데이터에 남습니다.',
  examples:'미연결 작성자, 빈 커밋, 문서, 혼합 변경, 이름 변경, 바이너리, 봇, 머지 각 1건을 추가합니다.',
  duplicate:'커밋 3건을 추가하고 같은 전달 ID로 두 번 보냅니다. 작업은 하나만 생성됩니다.',
  reverse:'3건을 올린 뒤 강제로 1건을 올립니다. 최신 이벤트부터 보내고 이전 이력도 보존합니다.',
  missed:'커밋 3건만 추가합니다. 지금 대조를 누르거나 정기 대조를 기다리세요.',
  bulk:'이벤트에는 2,048건만 담습니다. 수집 결과는 2,051건이며 위젯 수치에도 반영됩니다.',
  create:'기존 main과 같은 SHA로 lab/updates를 만듭니다. 새 커밋은 없습니다.',
  delete:'모의 lab/updates만 삭제합니다. 이미 수집한 커밋은 보존합니다.',
  force:'main에서 새로 만든 커밋으로 lab/updates를 교체합니다. 기존 이력은 보존합니다.',
  tag:'태그 이벤트는 작업을 만들지 않습니다.',
  invalid:'본문과 서명이 다르면 이벤트가 거절됩니다. 저장소는 변경되지 않습니다.',
  rate:'커밋 3건을 추가하고 첫 요청에 HTTP 429를 반환합니다. 8초 뒤 자동 재시도합니다.',
  outage:'커밋 3건을 추가하고 HTTP 503을 5회 반환합니다. 최종 실패 후 작업 재개로 복구하세요.'
};
const clock=seconds=>new Date(seconds*1000).toLocaleTimeString('ko-KR',{timeZone:'Asia/Seoul',hour12:false});
function showQueue(get,project){
  const q=project.queue;
  if(!q)return;
  get('.pipeline').hidden=false;
  const health=get('.health'), select=get('select');
  const wait=q.oldest>=60?Math.floor(q.oldest/60)+'분':q.oldest+'초';
  health.textContent=['미완료 '+q.pending+'건', q.pending?'최장 대기 '+wait:'',
    q.failed?'실패 '+q.failed+'건':''].filter(Boolean).join(' · ');
  health.classList.add(q.failed?'warn':q.pending?'wait':'idle');
  get('.schedule').textContent=[
    q.lastCheck?'최근 대조 '+clock(q.lastCheck):'',
    '다음 대조 '+clock(q.nextPoll)+' KST',
    q.limitedUntil*1000>Date.now()?clock(q.limitedUntil)+'까지 호출 제한':'',
    ['ready','incomplete'].includes(project.aggregateStatus)?
      '판정 보류 '+number(project.unclassified)+'건 · 작성자 미확인 '+number(project.unmapped)+'건':'집계 상태 확인 필요',
    project.status==='complete'?'':'전체 수집 완료 후 작업 재개'
  ].filter(Boolean).join(' · ');
  select.value=choices.get(project.repo)||'push';
  select.onchange=()=>{
    choices.set(project.repo,select.value);
    get('.scenarioHint').textContent=hints[select.value];
  };
  select.onchange();
  get('.send').onclick=()=>handle(async()=>{
    const data=await api('projects/'+project.repo+'/simulate',{scenario:select.value});
    const labels={duplicate:'중복 전달 제외',missed:'웹훅 누락 재현 · 지금 대조로 확인하세요.',ignored:'태그 제외'};
    notify(data.deliveries.map(d=>labels[d.result]||'작업 #'+d.job+' 접수').join(' · '));
    await refresh();
  });
  get('.reconcile').onclick=()=>handle(async()=>{
    const {job}=await api('projects/'+project.repo+'/sync',{mode:'reconcile'});
    notify('대조 작업 #'+job+'을 확인합니다.');
    await refresh();
  });
  for(const j of q.jobs){
    const row=element('div',undefined,'row');
    const start=element('div',undefined,'flex'), end=element('div',undefined,'flex');
    const when=element('span',clock(j.updated));
    when.title=time(j.updated*1000);
    start.append(element('span',jobs[j.status],'jobState '+j.status),when,
      element('b','#'+j.id+' '+(triggers[j.action]||triggers[j.kind])));
    if(j.ref)start.append(element('span',j.ref));
    if(j.head&&!/^0+$/.test(j.head))start.append(element('code',j.head.slice(-8)));
    end.append(element('span','시도 '+j.attempts+'회'+(j.pages?' · 이력 '+j.pages+'페이지':'')));
    if(j.status==='done')end.append(element('b','+'+number(j.added)+'건'));
    if(j.status==='failed'){
      const retry=element('button','작업 재개');
      retry.onclick=()=>handle(async()=>{
        await api('jobs/'+j.id+'/retry',{});
        notify('작업 #'+j.id+'을 저장한 지점부터 재개합니다.');
        await refresh();
      });
      end.classList.add('actions');
      end.append(retry);
    }
    row.append(start,end);
    if(j.error)row.append(element('div',[j.error,
      j.next_page?'다음 페이지 '+j.next_page:'',
      j.status==='retry'?clock(j.next_run)+' 재시도':''].filter(Boolean).join(' · '),'jobError'));
    get('.jobs').append(row);
  }
}
function notify(message) {
  clearTimeout(timer);
  $('notice').textContent=message;
  timer=setTimeout(()=>$('notice').textContent='',4200);
}
async function api(path,body) {
  const response=await localFetch('/api/v1/admin/'+path,body?{
    method:'POST',headers:{'Content-Type':'application/json','X-RepoTiles':'local'},
    body:JSON.stringify(body)
  }:{});
  const data=await response.json();
  if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'요청을 처리할 수 없습니다.');
  return data;
}
function render(projects) {
  const fingerprint=JSON.stringify(projects);
  if(fingerprint===lastReport)return;
  lastReport=fingerprint;
  $('projects').replaceChildren(...projects.map(project=>{
    const card=$('project').content.firstElementChild.cloneNode(true);
    const get=selector=>card.querySelector(selector);
    const fresh=project.status==='new', done=project.status==='complete';
    card.dataset.state=project.status;
    get('h2').textContent=project.name;
    if(project.status==='revoked') {
      get('.badge').textContent='접근 철회';
      for(const el of card.querySelectorAll('.metrics,.refs,.summaryLine,footer'))el.hidden=true;
      get('.note').textContent='수집과 위젯 제공을 중지했습니다.';
      return card;
    }
    showQueue(get,project);
    get('.badge').textContent=statuses[project.status];
    get('.timestamp').textContent=project.lastSuccess?'마지막 반영 · '+time(project.lastSuccess)+' KST':'아직 완료된 수집이 없습니다.';
    for(const selector of ['.metrics','.refs','.summaryLine'])get(selector).hidden=fresh;
    get('.note').textContent='초기 수집을 시작하면 이 모의 저장소를 연결합니다. 중단 테스트는 첫 커밋 페이지를 저장한 뒤 멈춥니다.';
    if(!fresh) {
      const refs=project.branches;
      const heads=new Map();
      for(const [label,count] of [['브랜치',refs.length],['읽은 커밋',project.received],
        ['저장된 고유 커밋',project.total],['수집 완료 이력',project.published]]) {
        const box=element('div',label);
        box.append(element('b',number(count)));
        get('.metrics').append(box);
      }
      const labels=element('div');
      for(const title of ['브랜치 이름','최신 SHA 끝 8자','읽은 건수'])labels.append(element('span',title));
      get('.refs').append(labels);
      for(const {ref,head,next_page,received} of refs) {
        const row=element('div'), name=element('div',ref,'flex');
        if(ref===project.defaultBranch)name.append(element('span','기본','tag'));
        const code=element('code',head.slice(-8));
        code.title=head;
        const pending=project.status==='running'?'진행 중':'중단됨';
        const read=heads.has(head)?'동일 · '+heads.get(head):received==null?'확인 중':
          !received && next_page?'대기 중':next_page?number(received)+' · '+pending:number(received);
        row.append(name,code,element('span',read));
        get('.refs').append(row);
        if(!heads.has(head)) heads.set(head,ref);
      }
      get('.summaryLine').append(
        element('span',`고유한 브랜치 HEAD ${heads.size}개 · 커밋 ${project.historyPages}페이지 · 전체 ${project.pages}페이지 처리`),
        element('span',`이번 수집에서 추가된 커밋 ${number(project.added)}건`));
      get('.note').textContent=done?
        '최신 SHA가 같은 브랜치는 한 번만 조회합니다. 고유 커밋에는 머지와 봇, 차트 기간 밖의 이력도 포함됩니다.':
        [project.error,phases[project.phase]+' 단계에서 이어서 수집할 수 있습니다.',
         project.activeRun?'위젯에는 직전 완료 결과가 표시됩니다.':'완료 후에 위젯을 만들 수 있습니다.'].filter(Boolean).join(' ');
    }
    get('.run').textContent=fresh?'연결 및 초기 수집':done?'전체 다시 수집':'이어서 수집';
    get('.pause').hidden=!(fresh||done);
    get('.create').hidden=!project.activeRun;
    if(project.activeRun){
      const link=get('.rules');
      link.hidden=false;
      link.href='/admin/projects/'+project.repo+'/rules';
      const status={ready:'집계 완료',building:'재집계 중',incomplete:'판정 미완료',failed:'재집계 실패'};
      link.textContent='집계 관리 · '+(project.aggregateStatus==='ready'?'v'+project.activeVersion:status[project.aggregateStatus]);
      link.title=project.timezone;
    }
    get('.run').onclick=()=>handle(()=>sync(project,'run'));
    get('.pause').onclick=()=>handle(()=>sync(project,'pause'));
    get('.create').onclick=()=>handle(async()=>{
      const item=await api('widgets',{action:'create',project:project.repo});
      location.assign('/admin?widget='+encodeURIComponent(item.id));
    });
    return card;
  }));
}
async function sync(project,mode) {
  notify('모의 저장소에서 브랜치 이력을 수집하고 있습니다.');
  const updated=await api('projects/'+project.repo+'/sync',{mode});
  render(updated);
  const status=updated.find(p=>p.repo===project.repo).status;
  notify(status==='paused'?'페이지를 저장한 뒤 멈췄습니다. 새로고침해도 이어서 수집할 수 있습니다.':'모든 브랜치의 수집과 재확인을 마쳤습니다.');
}
async function operations(){
  try{
    const status=await api('operations');
    $('ready').textContent=status.ready?'제공 준비 완료':'상태 확인 필요';
    $('ready').className='health'+(status.ready?'':' warn');
    $('worker').textContent=status.worker?'수집 워커 정상':'수집 워커 응답 없음';
    $('schema').textContent='SQLite v'+status.schema;
    $('backup').hidden=!status.canBackup;
    $('lastBackup').classList.toggle('warn',!!status.backupError);
    $('lastBackup').textContent=!status.canBackup?'':status.backupError?'일일 백업 확인 필요':
      status.lastDaily?'일일 백업 · '+time(status.lastDaily)+' KST':'일일 백업 준비 중';
  }catch{
    $('ready').textContent='운영 상태 확인 실패';
    $('ready').className='health warn';
    for(const id of ['worker','schema','lastBackup'])$(id).textContent='';
    $('backup').hidden=true;
  }
}
async function refresh(){await operations();render(await api('projects'))}
async function handle(action){
  if(busy)return;
  busy=true;
  document.querySelectorAll('button,select').forEach(b=>b.disabled=true);
  try {await action()}
  catch(error) {
    notify(error.message);
    await refresh().catch(()=>{});
  } finally {
    document.querySelectorAll('button,select').forEach(b=>b.disabled=false);
    busy=false;
  }
}
$('refresh').onclick=()=>handle(refresh);
$('backup').onclick=()=>handle(async()=>{
  const result=await api('operations/backup',{});
  notify('모든 모의 프로젝트의 백업과 검증을 완료했습니다. '+time(result.created)+' KST');
});
handle(refresh);
setInterval(async()=>{
  if(busy||polling||document.hidden||document.activeElement?.matches('select'))return;
  polling=true;
  try {
    await operations();
    const state=await api('projects');
    if(!busy&&!document.activeElement?.matches('select'))render(state);
  }catch{
    notify('상태를 갱신하지 못했습니다. 로컬 앱을 확인하세요.');
  }finally{polling=false}
},3000);
navigation().catch(e=>notify(e.message));
