const address=document.querySelector('input'),frame=document.querySelector('iframe'),info=document.querySelector('#feedback');
async function boot(){
  const session=await (await fetch('/api/session')).json();
  const origin=session.public_origin;
  if(!origin)throw new Error();
  const start=origin+'/embed/start',prefix=origin+'/embed/w/';
  function set(url){
    const intro=url===start;
    if(!intro&&!(url.startsWith(prefix)&&/^[0-9a-f]{32}$/.test(url.slice(prefix.length)))){
      info.textContent='이 데모에서 발급받은 위젯 주소를 입력하세요.';
      return;
    }
    address.value=url;
    frame.height=intro?320:700;
    frame.src=url;
    try{sessionStorage.setItem('h4-notion',url);}catch{}
    info.textContent=intro?'이 PC에서만 열리는 체험 화면입니다. 실제 노션은 변경되지 않습니다.':'이 탭의 임베드 주소를 교체했습니다. 실제 노션은 변경되지 않습니다.';
  }
  let last;
  try{last=sessionStorage.getItem('h4-notion');}catch{}
  set(last||start);
  document.querySelector('form').onsubmit=e=>{e.preventDefault();set(address.value.trim());};
  document.querySelector('#reset').onclick=()=>set(start);
  addEventListener('message',e=>{
    if(e.source===frame.contentWindow&&e.origin===origin&&e.data?.type==='h4-height'&&Number.isFinite(e.data.height)){
      frame.height=Math.min(1600,Math.max(220,Math.ceil(e.data.height)+12));
    }
  });
}
boot().catch(()=>info.textContent='관리 화면을 다시 열어 주세요.');
