import {icon,esc} from './icons.js';

const $=id=>document.getElementById(id);
const colors={purple:'보라',blue:'파랑',mint:'민트',orange:'주황'};
const labels={
  layout:['표시 구성',[['both','전체'],['graph','그래프'],['heatmap','히트맵']]],
  theme:['테마',[['auto','시스템'],['light','라이트'],['dark','다크']]],
  days:['그래프 기간',[[7,'7일'],[14,'14일'],[30,'30일']]],
  weeks:['히트맵 기간',[[0,'자동'],[13,'13주'],[26,'26주'],[52,'1년']]],
  limit:['공개할 데이터 범위',[[30,'30일'],[91,'91일'],[182,'182일'],[365,'365일']]]
};
const status=w=>!w?.key?'초안':w.paused?'중지':'게시 중';
const url=w=>location.origin+'/embed/w/'+w.key;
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
    <div class="line defaults">${btnDefaults()}</div></aside>`;
}
function btnDefaults(){
  return '<button data-do="reset-style">기본값 불러오기</button><button class="right" data-do="defaults">저장소 기본값으로 저장</button>';
}

export function studio({app,btn,api,notify,confirmAction,copy,fromNotion}){
  let user, repo, widget, draft, sample, storage, ready=false, mobile=false;
  function selectionKey(){return 'h1-selection-'+user.account;}
  function side(){
    return `<aside class="sidebar">
      <div class="sideheader line">저장소 <span>${user.repos.length}</span>
        <button class="iconbutton right" title="저장소 추가" aria-label="저장소 추가" data-do="add">${icon('plus')}</button>
      </div>
      <div class="sidestack">${user.repos.map(r=>{
        const info=user.catalog.find(c=>c.id===r.id);
        return `<button class="sidelink ${r.id===repo.id?'selected':''}" data-do="repo-${r.id}">
          ${icon('repo')}<span><small>${info.owner}</small><b>${info.name}</b></span></button>`;
      }).join('')}</div>
      <button class="addrepo line" data-do="add">${icon('plus')}저장소 추가</button>
      <div class="divider"></div>
      <div class="sideheader line">위젯 <span>${repo.widgets.length}</span></div>
      <div class="sidestack">
      ${repo.widgets.map(w=>`<button class="sidelink ${w.id===widget?.id?'selected':''}" data-do="widget-${w.id}">
        ${icon('grid')}<span><b>${esc(w.draft.name)}</b><small>${status(w)}</small></span></button>`).join('')}
      <button class="sidelink ${widget?'':'selected'}" data-do="new">${icon('plus')} 새 위젯</button></div>
    </aside>`;
  }
  function links(){
    if(!widget?.key)return `<div class="linkbox card">
      <h2 class="line">${icon('link')} 임베드 주소</h2>
      <p>위젯을 게시하면 이 PC에서 시험할 수 있는 전용 주소가 생깁니다.</p></div>`;
    const link=url(widget);
    return `<section class="linkbox card">
      <div class="line"><h2 class="line">${icon('link')} 임베드 주소</h2>
      ${!widget.paused?`<a class="line right" href="${link}" target="_blank" rel="noopener">열기 ${icon('upRight')}</a>`:''}</div>
      <div class="line url"><input aria-label="위젯 주소" readonly value="${link}">${btn('copy','주소 복사','copy','primary')}</div>
      <small>${widget.paused?'중지된 주소입니다. 재개하면 같은 주소를 다시 쓸 수 있습니다.':
        '로컬 시험용 · 노션 모의 페이지에서 '+(fromNotion?'공통 주소를 이 주소로 바꾸세요.':'주소 교체를 체험할 수 있습니다.')}</small>
      <div class="actions links">
      ${btn('html','iframe 복사','code','small')}${btn(widget.paused?'resume':'pause',widget.paused?'게시 재개':'게시 중지','','small')}
      ${btn('rotate','주소 교체','','small')}${btn('archive','주소 폐기','','small warn')}</div></section>`;
  }

  function preview(){
    const frame=$('preview');
    if(!ready||!frame)return;
    frame.contentWindow.postMessage({type:'h1-preview',payload:{
      title:draft.title,style:draft.style,today:sample.today,
      counts:sample.counts.slice(0,draft.style.limit)
    }},location.origin);
  }
  addEventListener('message',e=>{
    const frame=$('preview');
    if(!frame||e.origin!==location.origin||e.source!==frame.contentWindow)return;
    if(e.data?.type==='h1-ready'){ ready=true; preview(); }
    if(e.data?.type==='h1-height'){
      const n=Math.min(1100,Math.max(150,Math.ceil(e.data.height)+2));
      frame.height=n;
      $('dimensions').textContent=`${frame.clientWidth} × ${n} px`;
    }
  });

  function sync(){
    const s=draft.style;
    for(const button of app.querySelectorAll('[data-field]')){
      const {field,value}=button.dataset;
      button.setAttribute('aria-pressed',String(s[field])===value?'true':'false');
      button.disabled=(field==='weeks'&&Number(value)*7>s.limit)||
        (field==='limit'&&s.layout!=='graph'&&Number(value)<91);
    }
    $('field-weeks').hidden=s.layout==='graph';
    $('field-days').hidden=s.layout==='heatmap';
    $('transparent').checked=s.transparent;
    $('heading').textContent=draft.name.trim()||'새 위젯';
    $('publish-note').textContent=`게시하면 이 주소에서 최근 ${s.limit}일의 일별 팀 합계를 볼 수 있습니다.`;
    const changed=JSON.stringify(draft)!==JSON.stringify(widget?.draft);
    $('dirty').textContent=changed?'저장 전':widget?.key&&
      JSON.stringify(widget.published)!==JSON.stringify(widget.draft)?'미게시 변경 있음':'';
    if(changed)sessionStorage.setItem(storage,JSON.stringify(draft));
    else sessionStorage.removeItem(storage);
    $('preview').classList.toggle('mobile',mobile);
    for(const b of app.querySelectorAll('[data-size]'))
      b.setAttribute('aria-pressed',b.dataset.size===(mobile?'phone':'desktop')?'true':'false');
    preview();
  }

  function bind(){
    $('name').oninput=e=>{ draft.name=e.target.value;sync(); };
    $('title').oninput=e=>{ draft.title=e.target.value;sync(); };
    $('transparent').onchange=e=>{ draft.style.transparent=e.target.checked;sync(); };
    app.onclick=e=>{
      const b=e.target.closest('button');
      if(!b)return;
      if(b.dataset.size){ mobile=b.dataset.size==='phone';sync();return; }
      if(!b.dataset.field)return;
      const {field,value}=b.dataset;
      const s=draft.style;
      if(s[field]===value||String(s[field])===value)return;
      s[field]=typeof s[field]==='number'?Number(value):value;
      if(field==='layout'){
        if(value==='graph')s.limit=30;
        else if(s.limit<91)s.limit=365;
      }
      if(s.weeks*7>s.limit)s.weeks=0;
      sync();
    };
  }

  async function render(state,rid,wid){
    user=state;
    const [lastRepo,lastWidget]=JSON.parse(sessionStorage.getItem(selectionKey())||'[]');
    repo=user.repos.find(r=>r.id===(rid??lastRepo))||user.repos[0];
    const wanted=wid!==undefined?wid:(repo.id===lastRepo?lastWidget:repo.widgets[0]?.id);
    widget=repo.widgets.find(w=>w.id===wanted);
    sessionStorage.setItem(selectionKey(),JSON.stringify([repo.id,widget?.id??null]));
    storage=selectionKey()+'-'+repo.id+'-'+(widget?widget.id+'v'+widget.version:'new');
    draft=JSON.parse(sessionStorage.getItem(storage)||'null')||
      structuredClone(widget?.draft||{name:'팀 커밋 활동'+(repo.widgets.length?' '+(repo.widgets.length+1):''),
        title:'',style:repo.defaults});
    const info=user.catalog.find(c=>c.id===repo.id);
    sample=await api('repositories/'+repo.id+'/sample');
    ready=false;
    app.className='studio';
    app.innerHTML=`${side()}
      <div class="work">
        <div class="workhead">
          <div class="names"><div class="line breadcrumb">${icon(info.visibility==='private'?'locks':'repo')}
            ${info.owner} / ${info.name} <span class="pulse"></span>가상 데이터</div>
            <div class="line"><h1 id="heading"></h1><span class="badge ${widget?.key&&!widget.paused?'active':''}">${status(widget)}</span>
            <small id="dirty"></small></div></div>
          <div class="actions">${widget?.key?btn('show-link','주소','link'):''}${widget?btn('duplicate','복제','copy'):''}${btn('save','초안 저장')}
            ${btn('publish',widget?.key?'변경 게시':'게시하기','upRight','primary')}</div>
        </div>
        <div class="workspace">
          <div class="previewcol">
            <section class="card canvas">
              <div class="line"><h2 class="line">${icon('eye')} 미리보기</h2><small id="dimensions"></small>
                <div class="options right sizes">
                <button data-size="desktop" aria-label="전체 너비" title="전체 너비">${icon('desktop')}</button>
                <button data-size="phone" aria-label="좁은 화면" title="좁은 화면">${icon('phone')}</button></div>
              </div>
              <div class="stage"><iframe id="preview" title="설정 미리보기" src="/preview" height="610"></iframe></div>
              <small id="publish-note"></small>
            </section>
            ${links()}
          </div>
          ${config(draft)}
        </div>
      </div>`;
    bind();
    sync();
  }
  async function act(action,reload){
    const base='repositories/'+repo.id;
    if(action.startsWith('repo-'))return render(user,+action.slice(5));
    if(action.startsWith('widget-'))return render(user,repo.id,+action.slice(7));
    if(action==='new')return render(user,repo.id,null);
    if(action==='reset-style'){
      draft.style=structuredClone(repo.defaults);sync();return;
    }
    if(action==='defaults')return confirmAction('저장소 기본값으로 저장',
      '이 저장소의 새 위젯에 현재 표시 설정과 공개 범위를 적용합니다. 기존 위젯과 제목은 그대로 유지됩니다.',
      '기본값 저장',async()=>{
        await api(base+'/defaults',draft.style);
        repo.defaults=structuredClone(draft.style);
        notify('이 저장소의 기본값을 저장했습니다.');
      });
    if(action==='show-link')return app.querySelector('.linkbox').scrollIntoView({block:'center'});
    if(action==='copy')return copy(url(widget));
    if(action==='html')return copy(`<iframe title="RepoTiles" src="${url(widget)}" width="100%" height="700" style="border:0"></iframe>`);
    async function write(kind,message){
      let wid=widget?.id,version=widget?.version;
      const editing=kind==='publish'||kind==='save';
      if(!wid&&editing){
        const created=await api(base+'/widgets',draft);
        wid=created.id;
        version=1;
        // Keep the saved draft addressable even if publication fails.
        if(kind==='publish'){
          sessionStorage.removeItem(storage);
          await reload(repo.id,wid);
        }
      } else if(kind==='save') {
        await api(`widgets/${wid}/save`,{draft,version});
      }
      if(kind!=='save'){
        const result=await api(`widgets/${wid}/${kind}`,editing?{version,draft}:{version});
        if(kind==='duplicate')wid=result.id;
      }
      if(kind!=='duplicate'){
        if(!editing && sessionStorage.getItem(storage))
          sessionStorage.setItem(selectionKey()+'-'+repo.id+'-'+wid+'v'+(version+1),JSON.stringify(draft));
        sessionStorage.removeItem(storage);
      }
      await reload(repo.id,wid);
      notify(message);
      if(kind==='publish')app.querySelector('.linkbox').scrollIntoView({block:'nearest'});
    }
    if(action==='save'||action==='publish'){
      if(!draft.name.trim()){ $('name').focus();return notify('관리용 이름을 입력하세요.'); }
      if(action==='save')return write('save','초안을 저장했습니다.');
      const range=draft.style.limit;
      const old=widget?.published?.style.limit;
      const warning=old&&range>old?`<p class="warn">공개 범위가 ${old}일에서 ${range}일로 늘어납니다.</p>`:'';
      return confirmAction('위젯 게시 확인',`<b>공개 제목 · ${esc(draft.title.trim()||'표시 안 함')}</b>
        <p>주소를 아는 이 PC의 사용자가 최근 ${range}일의 가상 일별 합계를 조회하고 복사할 수 있습니다.</p>
        ${warning}<small>${widget?.paused?'게시 중지 상태는 유지됩니다.':'실제 인터넷에 공개되지 않습니다.'}</small>`,
        '게시 확정',()=>write('publish','게시 설정을 저장했습니다.'));
    }
    if(action==='duplicate')return write('duplicate','저장된 초안을 새 위젯으로 복제했습니다.');
    const actions={
      pause:['게시 중지','이 주소에서 위젯과 데이터를 볼 수 없게 됩니다.','게시를 중지했습니다.'],
      resume:['게시 재개','기존 주소에서 마지막 게시본을 다시 표시합니다.','게시를 재개했습니다.'],
      rotate:['주소 교체','기존 주소는 다시 사용할 수 없습니다. 임베드에 새 주소를 붙여 넣으세요.','새 주소를 발급했습니다.'],
      archive:['주소 폐기','기존 주소를 영구 중단하고 저장한 초안만 남깁니다.','주소를 폐기했습니다.']
    };
    const entry=actions[action];
    if(entry)return confirmAction(entry[0],entry[1],entry[0],()=>write(action,entry[2]),action!=='resume');
  }
  return {render,act};
}
