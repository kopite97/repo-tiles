const sky = document.querySelector('.sky');
if (sky) {
  // A skyline made out of contribution cells.
  for(let i=0; i<47*7; i++){
    const x=i%47, y=Math.floor(i/47);
    const height=3+1.8*Math.cos(x*.33)+Math.sin(x*.82);
    const block=document.createElement('i');
    block.style.opacity=Math.abs(23-x)<10 ? 0 :
      Math.max(.05,Math.min(.82,(y+height-5)*.17));
    sky.append(block);
  }
} else {
  const address=document.querySelector('input'), frame=document.querySelector('iframe');
  const info=document.querySelector('#feedback');
  const start=location.origin+'/embed/start';
  const key=location.origin+'/embed/w/';
  function set(url) {
    const intro=url===start;
    if (!intro && !(url.startsWith(key) && /^[a-f0-9]{32}$/.test(url.slice(key.length)))) {
      info.textContent='이 데모의 공통 주소 또는 게시한 위젯의 전용 주소를 입력하세요.';
      return;
    }
    address.value=url;
    frame.height=intro?365:700;
    frame.src=url;
    sessionStorage.setItem('h1-mock-frame',url);
    info.textContent=intro?'이 PC에서만 열리는 연습용 주소입니다. 실제 노션 페이지는 변경되지 않습니다.':
      '이 탭의 임베드 주소를 교체했습니다. 실제 노션 페이지는 변경되지 않습니다.';
  }
  address.value=start;
  if (sessionStorage.getItem('h1-mock-frame')) set(sessionStorage.getItem('h1-mock-frame'));
  document.querySelector('form').onsubmit=e=>{e.preventDefault();set(address.value.trim());};
  document.querySelector('#reset').onclick=()=>set(start);
  addEventListener('message',e=>{
    if(e.source===frame.contentWindow && e.origin===location.origin && e.data?.type==='h1-height')
      frame.height=Math.min(1200,Math.max(220,Math.ceil(e.data.height)+12));
  });
}
