const link=document.getElementById('signIn');
const route=location.pathname;
const destination=route.startsWith('/embed/')?'/view/'+route.split('/')[2]:route+location.search;
link.href='/login?next='+encodeURIComponent(destination);
