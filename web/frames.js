const query = new URLSearchParams(location.search);
const key = query.get('widget') || (await (await fetch('/api/v1/home')).json()).key;
const part = query.get('part');
const frame = document.querySelector('iframe');
if (key && /^[\w-]+$/.test(key)) {
  frame.src='/embed/'+key+(['graph','heatmap'].includes(part)?'/'+part:'');
}
for (const select of document.querySelectorAll('select')) {
  select.onchange=()=>{frame[select.id]=select.value};
}
