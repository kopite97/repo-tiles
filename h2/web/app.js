const $ = id => document.getElementById(id);
const root=$('main'), modal=$('dialog');
const esc=text=>String(text).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const button=(id,text,cls='')=>`<button type="button" data-do="${id}" class="${cls}">${text}</button>`;
const tag=value=>`<span class="tag">${value==='private'?'비공개':'공개'}</span>`;
const roles={admin:'관리자',invited:'초대 대기',suspended:'권한 보류'};
const actions={register:'저장소 등록',consent:'연결 동의',history:'이력 수집 동의',withdraw:'회원 탈퇴',invite:'초대',accept:'초대 수락',remove:'관리 권한 해제',
  widget_create:'위젯 생성',widget_publish:'위젯 게시',widget_draft:'초안 저장',widget_defaults:'기본값 변경',
  widget_pause:'게시 중지',widget_resume:'게시 재개',widget_rotate:'주소 교체',widget_duplicate:'위젯 복제',
  widget_archive:'위젯 보관',widget_restore:'초안 복원',widget_revert:'이전 게시본 불러오기',
  revoked:'사용자 권한 철회',scope:'접근 범위 변경',installation:'설치 권한 변경',repository:'저장소 제외',
  disconnect:'연결 해제',restore:'권한 재확인',defaults:'기본값 변경',suspend:'관리자 보류',hold:'연결 보류'};
const selected=(key,value)=>key===value?' selected':'';
let session, repos=[], active, installs=[], candidates=[], timer, busy=false, continuation;
let preferred=location.hash.match(/^#installed-([0-9]+)$/)?.[1];
function toast(message){
  clearTimeout(timer);
  $('toast').hidden=false;
  $('toast').textContent=message;
  timer=setTimeout(()=>$('toast').hidden=true,4500);
}
async function api(path, body, method='POST'){
  const options=body===undefined?{}:{method, headers:{'Content-Type':'application/json','X-CSRF-Token':session.csrf},
    body:JSON.stringify(body)};
  const res=await fetch('/api/'+path,options);
  const result=await res.json();
  if(!res.ok){
    if(res.status===401){ modal.close(); signIn('로그인이 만료되었습니다.'); }
    throw new Error(result.detail||'요청을 처리할 수 없습니다.');
  }
  return result;
}
function signIn(warning=''){
  active=undefined;
  repos=[];
  candidates=[];
  if(session)session={local:session.local,open_signup:session.open_signup,login:session.login,ingestion:session.ingestion,public_origin:session.public_origin,user:null};
  modal.replaceChildren();
  $('account').replaceChildren();
  const invited=session?.login==='invited';
  root.innerHTML=`<section class="hero">
    <div><div class="kicker">저장소 관리</div>
      <h1>${invited?'내 저장소의<br><em>커밋 기록</em>':session?.public_origin?'팀 커밋 활동을<br><em>나만의 위젯으로</em>':'내 저장소와<br>관리자를 <em>한곳에서</em>'}</h1>
      <p>${invited?'초대받은 GitHub 계정으로 로그인해<br>내 개인 저장소를 연결하세요.':session?.public_origin?'저장소별로 위젯을 만들고<br>노션에 넣을 주소를 복사해 보세요.':'GitHub에서 직접 관리하는 저장소를 등록하고<br>팀원에게 관리 권한을 나눠 주세요.'}</p>
      ${session?.login==='off'?'<p>현재 로그인을 받지 않습니다.</p>':`<a class="btn primary large" href="/auth/github">${session?.open_signup?'GitHub로 시작하기':'GitHub로 로그인'} <span>→</span></a>`}
      ${session?.public_origin&&session.local?'<a class="btn large" href="/notion">노션 모의 페이지 ↗</a>':''}
      ${session?.open_signup?`<small>${invited?'초대받은 계정만 사용할 수 있습니다.':session.login==='operators'?'지정 운영자 시험 중입니다.':session.login==='public'?'초대 없이 가입할 수 있습니다.':''} 처음 로그인하면 GitHub 숫자 ID와 사용자명을 저장합니다. 가입만으로 저장소를 수집하지 않습니다.</small>
        <details><summary>개인정보와 보관 안내</summary>
        <p>선택 설치한 저장소의 메타데이터와 코드 읽기 권한을 요청합니다. 파일은 복제하지 않습니다. 수집에 동의하면 모든 브랜치의 과거 이력과 이후 사라진 이력도 보관합니다.</p>
        <p>웹훅을 사용하는 동안 미연결 저장소의 이벤트도 도착할 수 있습니다. 원문은 저장하지 않고 중복 확인 기록은 최대 4,096건까지 보관하며 다음 접수 때 3일이 지난 기록을 정리합니다.</p>
        <p>저장소에서 연결을 해제하거나 계정에서 탈퇴할 수 있습니다. 감사 기록과 암호화 백업, 이력은 자동 삭제되지 않습니다. 운영자에게 GitHub 숫자 ID와 삭제할 범위를 알려 삭제를 요청하세요.</p></details>`:''}
      ${session?.local?'<small>가상 계정으로 진행합니다. 실제 GitHub에는 연결하지 않습니다.</small>':session?.open_signup?'':'<small>초대받은 GitHub 계정으로 로그인하세요.</small>'}
      ${warning?`<p class="warning">${esc(warning)}</p>`:''}
    </div>
    <div class="card intro">
      <h2>저장소 연결 순서</h2>
      ${[['GitHub 계정 확인',invited?'초대받은 계정에 앱을 선택 설치합니다.':'개인 계정과 조직에 설치한 앱을 확인합니다.'],
         ['저장소 선택','선택한 저장소의 관리자 권한을 확인합니다.'],
         invited?['연결 동의','연결할 개인 저장소만 직접 선택합니다.']:session?.public_origin?['위젯 편집과 게시','공개할 기간과 디자인을 정하고 전용 주소를 발급합니다.']:['공동 관리자 초대','초대받은 팀원도 권한 확인 후 직접 수락합니다.']]
        .map(([t,b],i)=>`<div class="step row"><span>${i+1}</span><div><b>${t}</b><p>${b}</p></div></div>`).join('')}
      <small>${session?.open_signup?'연결, 이력 수집, 공개는 각각 동의한 범위에서만 진행합니다.':session?.public_origin?'등록만으로 위젯이 게시되지는 않습니다.':session?.ingestion?'등록한 저장소마다 이력을 수집하고 검산합니다. 위젯은 게시되지 않습니다.':'이 단계에서는 커밋을 수집하거나 위젯을 게시하지 않습니다.'}</small>
    </div></section>`;
}

function options(names,current){
  return Object.entries(names).map(([id,label])=>`<option value="${id}"${selected(id,String(current))}>${label}</option>`).join('');
}
const stages={collecting:'이력 수집 중',ready:'검산 완료',empty:'첫 커밋 대기',held:'권한 확인 필요',
  offline:'수집기 대기',stale:'대조 지연',delayed:'작업 지연',retry:'재시도 대기',failed:'수집 중단',limited:'호출 한도 대기'};
const timeText=t=>new Date(t*1000).toLocaleString('ko-KR',{timeZone:'Asia/Seoul',hour12:false});
function collection(r){
  const c=r.collection;
  if(!c)return '';
  const bars=c.recent||[], max=Math.max(1,...bars);
  const state=c.pending&&bars.length?'동기화 중':stages[c.state];
  const preview=bars.length?`<div class="series">
    <div><small>최근 365일 · 팀 커밋</small><strong>${c.total.toLocaleString('ko-KR')}건</strong></div>
    <div><svg viewBox="0 0 222 52" role="img" aria-label="최근 14일의 일별 커밋 수 ${bars.join(', ')}">
      ${bars.map((v,i)=>{const h=v?Math.max(4,50*v/max):2;
        return `<rect x="${i*16}" y="${51-h}" width="12" height="${h}" rx="2" fill="${v?'#7551d0':'#ddd6f3'}"><title>${v}건</title></rect>`;
      }).join('')}</svg><small>최근 14일 · ${bars.reduce((n,v)=>n+v,0)}건</small></div></div>`:'';
  return `<section class="sync"><div class="row"><h3>수집 현황</h3><span class="tag push">${state}</span></div>
    ${preview}<small>${c.retry_at?'다음 재시도 '+timeText(c.retry_at):c.checked?'마지막 확인 '+timeText(c.checked)+' (한국 시간)':'검산이 끝나면 합계가 표시됩니다.'}</small>
    ${/* local-only */session.local?`<div class="row tools">${button('demo-push','모의 Push 추가')}
        ${button('demo-cycle','설치 제외 후 재추가')}${c.state==='failed'?button('demo-retry','재시도'):''}</div>`:/* end-local */''}
  </section>`;
}
function detail(r){
  if(!r&&session.discovery===false)return '<section class="card empty"><h2>가입 완료</h2><p>이 계정의 저장소 조회와 연결은 아직 열리지 않았습니다.</p></section>';
  if(!r && unavailableCount)return `<section class="card empty"><img src="/assets/tiles.svg" alt="">
    <h2>관리 권한을 확인해 주세요</h2><p>저장소 관리 권한과 앱 설치 범위를 확인한 뒤 다시 시도하세요.</p>
    ${button('refresh','권한 다시 확인','primary')}</section>`;
  if(!r)return `<section class="card empty"><img src="/assets/tiles.svg" alt="">
    <h2>${session.registration===false?'설치를 확인하세요':'첫 저장소를 등록하세요'}</h2><p>계정이나 조직에서 관리하는 저장소를 선택합니다.</p>
    ${button('add','저장소 선택','primary')}</section>`;
  const heading=`<div class="row title"><h2>${esc(r.name)}</h2>${tag(r.visibility)}</div>`;
  if(r.role!=='admin'){
    const invite=r.role==='invited';
    return `<section class="card">${heading}
      <p>${invite?'관리자로 초대받았습니다. 수락 시 GitHub 관리 권한을 다시 확인합니다.':
        'GitHub 관리 권한이 다시 확인되었습니다. 기존 역할을 복구할 수 있습니다.'}</p>
      ${button(invite?'accept':'restore',invite?'초대 수락':'관리 권한 복구','primary')}</section>`;
  }
  const defaults=r.defaults;
  return `<section class="card">
      ${heading}
      <p class="meta">${r.collection?'등록 완료':'등록 완료 · 수집 시작 전'}　<span>연결 세대 ${r.generation} · 버전 ${r.version}</span></p>
      <div id="summary">${collection(r)}</div>
      ${session.history_control&&session.ingestion&&!r.collecting?button('history','이력 수집 동의하기','primary'):''}
      ${session.public_origin&&r.collecting!==false?`<div class="row studio-link"><b>위젯 ${r.widget_count}개 · 게시 중 ${r.published_count}개</b>
        <a class="btn primary push" href="/studio#${r.id}">${r.widget_count?'위젯 관리':'위젯 만들기'} →</a></div>`:''}
      ${session.login==='invited'?'':`<h3>관리자 <span class="count">${r.members.filter(m=>m.role==='admin').length}</span></h3>
      ${r.members.map(m=>`<div class="row member">
        <span class="avatar">${esc(m.login[0].toUpperCase())}</span>
        <div><b>@${esc(m.login)} ${session.user.id===m.id?'(나)':''}</b><small>GitHub ID ${m.id}</small></div>
        <span class="push">${roles[m.role]}</span>
        ${button('remove-'+m.id,m.role==='invited'?'초대 취소':m.id===session.user.id?'나가기':'해제','quiet')}</div>`).join('')}
      <form class="row invite" id="invite"><input aria-label="초대할 GitHub 숫자 ID" placeholder="초대할 GitHub 숫자 ID"
        inputmode="numeric" required pattern="[1-9][0-9]{0,18}" maxlength="19"><button>관리자 초대</button></form>
      <small>한 번 이상 로그인한 사용자를 초대할 수 있습니다. 초대는 7일간 유효합니다.</small>`}
    </section>
    <section class="card">
      <div class="row"><h3>새 위젯 기본값</h3>${button('save','기본값 저장','push')}</div>
      <div class="fields">
        <label>테마<select id="theme">${options({auto:'시스템',light:'라이트',dark:'다크'},defaults.theme)}</select></label>
        <label>강조색<select id="color">${options({purple:'보라',blue:'파랑',mint:'민트',orange:'주황'},defaults.color)}</select></label>
        <label>그래프 기간<select id="days">${options({7:'7일',14:'14일',30:'30일'},defaults.days)}</select></label>
      </div><small>저장소별로 보관합니다. 기존 위젯에는 영향을 주지 않습니다.</small>
    </section>
    <section class="card row">${button('audit','권한 변경 기록 보기')}${button('disconnect','저장소 연결 해제','push warn')}</section>`;
}
function show(unavailable){
  const user=session.user;
  $('account').innerHTML=`<b>@${esc(user.login)} <span>· ${user.id}</span></b>${session.manage_invites?button('access','초대 관리'):session.open_signup?button('withdraw','탈퇴','quiet'):''}${button('logout','로그아웃')}`;
  root.innerHTML=`<div class="row pagehead"><h1>저장소 관리</h1>${button('refresh','다시 확인','push')}${session.discovery===false?'':button('add',session.registration===false?'설치 확인':'＋ 저장소 등록','primary')}</div>
    ${unavailable?`<p class="notice">${unavailable}개 저장소의 관리자 권한을 확인하지 못해 숨겼습니다. 권한 복구 후 다시 확인하세요.</p>`:''}
    <div class="work"><div class="sidebar">
      <section class="card list"><h3>내 저장소 <span class="count">${repos.length}</span></h3>
        ${repos.map(r=>`<button class="item ${active===r?'selected':''}" data-do="select-${r.id}">
          <small>${esc(r.name.split('/')[0])} · ${roles[r.role]}</small><b>${esc(r.name.split('/')[1])}</b>
          ${r.collection?`<small>${stages[r.collection.state]}${r.collection.total!=null?' · '+r.collection.total+'건':''}</small>`:''}</button>`).join('')||'<p>현재 표시할 저장소가 없습니다.</p>'}
      </section>
      ${/* local-only */session.local?`<section class="card example">
        <b>권한 변경 체험</b>
        <p>두 계정으로 한 번씩 로그인하세요. 한 계정으로 PixelCrew의 tile-engine을 등록한 뒤 다른 계정을 초대해 보세요.</p>
        ${button('toggle','내 GitHub 관리 권한 전환')}
        <small>가상 tile-engine에만 적용됩니다.</small></section>`:/* end-local */''}
    </div><div class="content">${detail(active)}</div></div>`;
}
let unavailableCount=0;
async function reload(rid=active?.id){
  const snapshot=await api('repositories');
  repos=snapshot.items;
  unavailableCount=snapshot.unavailable;
  active=repos.find(r=>r.id===rid)||repos[0];
  show(unavailableCount);
}
function openDialog(heading,body,footer='',action){
  continuation=action;
  modal.innerHTML=`<div class="row"><h2 id="modal-title">${esc(heading)}</h2>${button('close','닫기','push quiet')}</div>
    ${body}<div id="error" class="warning" role="alert"></div>${footer?`<footer class="row">${footer}</footer>`:''}`;
  if(!modal.open)modal.showModal();
}
function confirmAction(label,description,command){
  openDialog(label,`<p><b>${esc(active.name)}</b></p><p>${esc(description)}</p>`,
    button('confirm',label,'push primary'),command);
}
let page=0;
async function loadCandidates(more=false){
  const iid=$('install').value;
  if(!more){
    candidates=[];
    page=0;
    $('catalog').textContent='목록 확인 중…';
  }
  if($('more')){
    $('more').disabled=true;
    if(!more)$('more').hidden=true;
    $('selection').textContent='';
    $('consent').disabled=true;
  }
  if($('consent'))$('consent').checked=false;
  if($('history'))$('history').checked=false;
  $('error').textContent='';
  $('link').disabled=true;
  $('install').disabled=true;
  $('search').value='';
  $('search').disabled=true;
  $('noResults').hidden=true;
  try{
    const batch=await api('github/installations/'+iid+'/repositories'+(session.open_signup?'?page='+(page+1):''));
    const checked=new Set([...modal.querySelectorAll('[name=repo]:checked')].map(el=>el.value));
    if(session.open_signup){
      page++;
      candidates=[...new Map([...candidates,...batch.items].map(r=>[r.id,r])).values()];
      $('more').hidden=!batch.more;
    }else candidates=batch;
    $('catalog').innerHTML=candidates.map(r=>{
      const linked=repos.find(row=>row.id===r.id);
      const state=linked?(linked.role==='admin'?'등록됨':roles[linked.role]):
        r.admin_hint===false?'읽기 전용 · 관리자만 등록 가능':session.open_signup?'GitHub 관리자 확인 완료':'등록할 때 관리 권한을 확인합니다';
      return `<label class="row candidate"><input type="checkbox" name="repo" value="${r.id}" ${session.registration===false||linked||r.admin_hint===false?'disabled':''} ${checked.has(r.id)?'checked':''}>
        <span><b>${esc(r.name)}</b><small>${state}</small></span><span class="push">${tag(r.visibility)}</span></label>`;
    }).join('')||(batch.more?'<p>여기까지 확인한 저장소에는 관리자 권한이 없습니다.</p>':'<p>연결할 수 있는 저장소가 없습니다. 앱 설치 범위와 관리 권한을 확인하세요.</p>');
    $('search').disabled=!candidates.length;
    updateSelection();
  } catch(error){
    if(!more)$('catalog').textContent='목록을 가져오지 못했습니다. 다시 열어 주세요.';
    else updateSelection();
    throw error;
  } finally {
    if($('install'))$('install').disabled=false;
    if($('more'))$('more').disabled=false;
  }
}
function updateSelection(){
  const ids=new Set([...modal.querySelectorAll('[name=repo]:checked')].map(i=>i.value));
  const count=ids.size;
  if($('consent')){
    $('consent').disabled=!count;
    if($('history'))$('history').disabled=!count;
    $('selection').textContent=count?'선택한 저장소 · '+candidates.filter(r=>ids.has(r.id)).map(r=>r.name).join(', '):'';
  }
  $('link').hidden=session.registration===false;
  $('link').disabled=!count||(session.open_signup&&!$('consent').checked);
  $('link').textContent=count?`선택한 ${count}개 등록`:'선택한 저장소 등록';
}
async function picker(){
  installs=await api('github/installations');
  openDialog('저장소 등록',`<p>${session.open_signup?'앱 설치 시 Only select repositories를 선택하세요. 설치가 승인되고 GitHub 관리자 권한이 확인된 저장소만 표시합니다.':'GitHub에서 허용한 저장소 중 관리할 항목을 선택하세요.'}</p>
    ${installs.length?`<select aria-label="설치 계정" id="install">${installs.map(i=>
      `<option value="${i.id}"${selected(i.id,preferred)}>${esc(i.owner)} · ${i.type==='User'?'개인':'조직'}</option>`).join('')}</select>
      <input type="search" id="search" aria-label="저장소 검색" placeholder="저장소 검색">
      <div id="catalog"></div><p hidden id="noResults">검색 결과가 없습니다.</p>
      ${session.open_signup?'<button type="button" id="more" data-do="more" hidden>다음 저장소 확인</button>':''}`:'<p>선택한 저장소에만 접근하는 앱 설치가 필요합니다.</p>'}
    ${session.install?`<a class="inline" target="_blank" rel="noopener noreferrer" href="${esc(session.install)}">GitHub에서 앱 설치 또는 저장소 추가 ↗</a><small>${session.login==='invited'?'개인 계정에 선택 설치한 뒤 목록을 다시 여세요.':'조직 승인 후 창을 닫고 목록을 다시 여세요.'}</small>`:''}
    <small>${session.ingestion?'선택한 저장소의 모든 브랜치에서 커밋 이력을 수집합니다. 브랜치에서 사라진 이력도 보관합니다. 위젯은 별도로 게시해야 공개됩니다.':'연결 정보만 저장합니다. 커밋 수집과 외부 공개는 시작되지 않습니다.'}</small>
    ${session.open_signup&&installs.length?`<small>설치 범위 전체의 메타데이터와 선택 저장소의 Contents 읽기 권한을 사용합니다. ${session.registration===false?'지금은 설치 확인만 가능합니다.':''}</small>
      <small id="selection" aria-live="polite"></small><label class="row consent" ${session.registration===false?'hidden':''}><input id="consent" type="checkbox" disabled>선택한 저장소 연결에 동의합니다.</label>
      ${session.ingestion&&session.registration!==false?'<label class="row consent"><input id="history" type="checkbox" disabled>커밋 이력 수집에도 동의합니다. (선택)</label>':''}`:''}`,
    installs.length?'<button class="push primary" id="link" data-do="register" disabled>선택한 저장소 등록</button>':'');
  if(installs.length)await loadCandidates();
}

async function register(){
  const ids=[...modal.querySelectorAll('[name=repo]:checked')].map(i=>i.value);
  if(!ids.length||(session.open_signup&&!$('consent').checked))return;
  const consent=session.open_signup?{consent:true,history:!!$('history')?.checked}:{};
  const iid=$('install').value;
  let chosen;
  const errors=[];
  for(const id of ids){
    try {
      await api('repositories',{installation_id:iid,repository_id:id,...consent});
      chosen??=id;
    }catch(e){
      if(!modal.open)throw e;
      errors.push(candidates.find(c=>c.id===id).name+' · '+e.message);
    }
  }
  if(chosen) await reload(chosen);
  if(errors.length){
    openDialog('등록 결과',`<p>${ids.length-errors.length}개 등록 완료</p>${errors.map(m=>`<p>${esc(m)}</p>`).join('')}`);
  }else{
    modal.close();
    toast(`저장소 ${ids.length}개를 등록했습니다.`);
  }
}
async function change(action,extra={},message='변경 사항을 저장했습니다.'){
  try{
    await api('repositories/'+active.id+'/'+action,{version:active.version,...extra},
      action==='defaults'?'PATCH':'POST');
    modal.close();
    await reload();
    toast(message);
  }catch(e){
    modal.close();
    await reload();
    throw e;
  }
}

async function run(task){
  if(busy)return;
  busy=true;
  try{await task();}
  catch(e){
    if(modal.open)$('error').textContent=e.message;
    else toast(e.message);
  }finally{busy=false;}
}
async function accessList(){
  const people=await api('invitations');
  openDialog('초대 관리',`<p>개인 계정의 GitHub 사용자명을 확인한 뒤 가입을 허용합니다. 별도 알림은 보내지 않습니다.</p>
    <div class="row invite"><input id="guest" maxlength="100" placeholder="GitHub 사용자명" aria-label="GitHub 사용자명" autocomplete="off">
    ${button('lookup-user','계정 확인','primary')}</div>
    <small>초대받은 분에게 이 주소를 공유하세요.</small><p>${esc(location.origin)}/start</p>
    <h3>초대한 계정 · ${people.length}</h3>
    ${people.map(u=>`<div class="row member"><div><b>@${esc(u.login)}</b><small>GitHub ID ${esc(u.id)} · ${u.joined?'가입 완료':'가입 전'}</small></div>
    ${button('revoke-access-'+u.id,'초대 철회','push quiet')}</div>`).join('')||'<small>아직 초대한 계정이 없습니다.</small>'}`);
}
async function act(action){
  if(action==='access')return accessList();
  if(action==='lookup-user'){
    const login=$('guest').value.trim().replace(/^@/,'');
    if(!login)throw new Error('GitHub 사용자명을 입력하세요.');
    const u=await api('invitations',{login});
    return openDialog('초대할 계정 확인',`<p><b>@${esc(u.login)}</b> · GitHub ID ${esc(u.id)}</p>
      <p>이 계정은 자신의 개인 저장소만 연결할 수 있습니다.</p>`,button('confirm','초대 허용','primary push'),
      async()=>{await api('invitations',{login:u.login,user_id:u.id});await accessList();});
  }
  if(action.startsWith('revoke-access-')){
    const user_id=action.slice('revoke-access-'.length);
    const u=(await api('invitations')).find(item=>item.id===user_id);
    if(!u)return accessList();
    return openDialog('초대 철회',`<p>@${esc(u.login)} 계정의 로그인, 저장소 연결, 수집과 게시를 중단합니다. 기존 이력과 백업은 유지됩니다.</p>`,
      button('confirm','철회하기','push warn'),async()=>{await api('invitations/revoke',{user_id});await accessList();});
  }
  if(action==='close')return modal.close();
  if(action==='confirm')return continuation();
  if(action==='add')return picker();
  if(action==='more')return loadCandidates(true);
  if(action==='register')return register();
  if(action==='history')return confirmAction('이력 수집 시작','설치 전체의 메타데이터를 조회하고 이 저장소의 모든 브랜치와 과거 커밋을 수집합니다. 브랜치에서 사라진 이력도 보관합니다.',
    ()=>change('history',{consent:true},'수집에 동의했습니다.'));
  if(action==='withdraw')return openDialog('회원 탈퇴','<p>모든 세션과 내 관리 권한을 종료합니다. 마지막 관리자라면 해당 저장소 연결과 게시가 중단됩니다. 다른 관리자가 있는 연결은 유지됩니다. GitHub 앱 설치와 기존 이력, 감사 기록, 백업은 자동 삭제되지 않습니다.</p>',
    button('confirm','탈퇴 확인','push warn'),async()=>{await api('withdraw',{confirm:true});location.replace('/');});
  /* local-only */
  if(action.startsWith('demo-')){
    const simulate=async()=>{
      await api('demo/repositories/'+active.id+'/'+action.slice(5),{});
      modal.close();
      await reload();
      toast(action==='demo-cycle'?'설치에 다시 추가했습니다. 권한을 직접 복구하세요.':'수집 작업을 접수했습니다.');
    };
    if(action==='demo-cycle')return confirmAction('설치 제외 후 재추가',
      '이 가상 저장소의 관리자 권한을 모두 보류하고 대기 중인 초대를 취소합니다. 재추가 후 직접 권한을 복구해야 합니다.',simulate);
    return simulate();
  }
  /* end-local */
  if(action==='refresh')return reload();
  if(action==='logout'){await api('logout',{});location.replace('/');return;}
  /* local-only */
  if(action==='toggle'){
    const {granted}=await api('demo/toggle',{});
    await reload();
    toast(granted?'가상 관리자 권한이 복구되었습니다.':'가상 관리자 권한이 해제되었습니다.');
    return;
  }
  /* end-local */
  if(action.startsWith('select-')){
    active=repos.find(r=>r.id===action.slice(7));
    return show(unavailableCount);
  }
  if(action==='save')return change('defaults',{defaults:{
    theme:$('theme').value,color:$('color').value,days:Number($('days').value)}});
  if(action==='audit'){
    const events=await api('repositories/'+active.id+'/audit');
    return openDialog('권한 변경 기록',`<p>${esc(active.name)} · 최근 50건</p>${events.map(ev=>
      `<div class="event"><b>${esc(actions[ev.action]||ev.action)} · ${ev.result<300?'완료':'거부'}</b>
        <small>${new Date(ev.occurred*1000).toLocaleString('ko-KR')} · ${ev.actor?'사용자 '+ev.actor:'GitHub 연동'}${ev.subject?' → '+ev.subject:''}</small></div>`).join('')}`);
  }
  if(action==='accept')return change('accept',{},'관리자 초대를 수락했습니다.');
  if(action==='restore')return change('restore',{},'관리 권한을 복구했습니다.');
  if(action==='disconnect'&&session.public_origin){
    const list=await api('repositories/'+active.id+'/widgets');
    const affected=list.widgets.filter(w=>!w.archived), links=affected.filter(w=>w.key);
    active.version=list.version;
    return openDialog('저장소 연결 해제',`<p><b>${esc(active.name)}</b>의 수집을 중단하고 관리자와 초대를 해제합니다.</p>
      <p>위젯 ${affected.length}개가 보관되고 주소 ${links.length}개가 영구 폐기됩니다. GitHub 저장소는 유지됩니다.</p>
      ${links.map(w=>`<b>${esc(w.draft.name)}</b><p>${esc(session.public_origin)}/embed/w/${w.key}</p>`).join('')}`,
      button('confirm','연결 해제','push warn'),()=>change('disconnect',{},'연결을 해제했습니다.'));
  }
  if(action==='disconnect')return confirmAction('연결 해제',
    '이 관리 화면에서 연결과 모든 관리자·초대를 해제합니다. GitHub의 저장소와 설치에는 영향을 주지 않습니다.',
    ()=>change('disconnect',{},'연결을 해제했습니다.'));
  if(action.startsWith('remove-')){
    const user_id=action.slice(7);
    const m=active.members.find(m=>m.id===user_id);
    return confirmAction(m.role==='invited'?'초대 취소':'관리 권한 해제',
      `@${m.login} 계정의 RepoTiles 관리 권한 또는 대기 중인 초대를 해제합니다.`,
      ()=>change('members/remove',{user_id}));
  }
}
document.addEventListener('click',e=>{
  const button=e.target.closest('[data-do]');
  if(button)run(()=>act(button.dataset.do));
});
document.addEventListener('change',e=>{
  if(e.target.id==='install')run(loadCandidates);
  if(e.target.name==='repo'&&$('consent'))$('consent').checked=false;
  if(e.target.name==='repo'&&$('history'))$('history').checked=false;
  if(e.target.name==='repo'||e.target.id==='consent')updateSelection();
});
document.addEventListener('input',e=>{
  if(e.target.id!=='search')return;
  const term=e.target.value.trim().toLowerCase();
  const labels=[...modal.querySelectorAll('.candidate')];
  for(const label of labels)label.hidden=!label.querySelector('b').textContent.toLowerCase().includes(term);
  $('noResults').hidden=labels.some(label=>!label.hidden);
});
document.addEventListener('submit',e=>{
  e.preventDefault();
  if(e.target.id==='invite')run(()=>change('members/invite',{user_id:e.target.querySelector('input').value},
    '초대를 등록했습니다. 해당 계정으로 로그인해 수락할 수 있습니다.'));
});
async function boot(){
  const result=location.hash;
  if(result)history.replaceState(null,'',location.pathname);
  try{
    session=await api('session');
    $('mode').textContent=session.local?(session.open_signup?'공개 가입 체험':session.public_origin?'H4 로컬 데모':session.ingestion?'H3 로컬 데모':'H2 로컬 데모'):'저장소 관리';
    if(!session.user){
      signIn(result?(session.login==='invited'?'초대받은 GitHub 계정인지 확인하고 다시 로그인하세요.':'로그인 또는 설치 정보를 확인할 수 없습니다. 다시 시도하세요.'):'');
      return;
    }
    await reload();
    if(preferred&&session.discovery!==false)await picker();
    if(result==='#pilot-pending')toast('설치를 확인했습니다. 운영자가 시험 대상을 승인하면 저장소를 연결할 수 있습니다.');
    if(result==='#pending')toast('조직 관리자 승인을 기다리고 있습니다.');
    if(result.endsWith('-error'))toast('로그인 또는 설치 권한을 확인하세요.');
  }catch(e){
    if(!session?.user)signIn(e.message);
    else{root.innerHTML='<p>관리 정보를 다시 확인해야 합니다. <a href="/">새로고침</a></p>';toast(e.message);}
  }
}
boot();
// Only the offline demo polls here. Never keep a real login alive in the background.
setInterval(()=>{
  if(!session?.local||!session.ingestion||!session.user||busy||modal.open||document.hidden||!repos.length)return;
  run(async()=>{
    const snap=await api('repositories');
    if(snap.items.length!==repos.length||snap.items.some((r,i)=>r.id!==repos[i].id||r.version!==repos[i].version)){
      return reload();
    }
    snap.items.forEach((r,i)=>{
      if(!r.collection||JSON.stringify(r.collection)===JSON.stringify(repos[i].collection))return;
      repos[i].collection=r.collection;
      if(active===repos[i])$('summary').innerHTML=collection(active);
      const line=document.querySelector(`[data-do="select-${r.id}"] small:last-child`);
      if(line)line.textContent=stages[r.collection.state]+(r.collection.total!=null?' · '+r.collection.total+'건':'');
    });
  });
},2500);
