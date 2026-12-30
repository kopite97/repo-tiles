// Explicitly allow only presentation overrides. Never accept layout, data limits or titles.
export function allowed(style,input){
  if(!style.personal)return {};
  const values={theme:['light','dark','auto'],color:['purple','mint','blue','orange']};
  if(style.layout!=='heatmap')values.days=[7,14,30];
  if(style.layout!=='graph')values.heatDays=[91,182,365].filter(n=>n<=style.limit);
  return Object.fromEntries(Object.entries(values).filter(([key,choices])=>choices.includes(input?.[key]))
    .map(([key])=>[key,input[key]]));
}
export function preferences(key,provider=()=>window.localStorage){
  const name='repotiles:h4:'+key;
  let memory={},limited=false;
  function put(style,input){
    memory=allowed(style,input);
    try{
      if(Object.keys(memory).length)provider().setItem(name,JSON.stringify(memory));
      else provider().removeItem(name);
      limited=false;
    }catch{limited=true;}
    return memory;
  }
  function get(style){
    if(!limited){
      try{memory=JSON.parse(provider().getItem(name)||'{}');}
      catch{limited=true;}
    }
    const safe=allowed(style,memory);
    if(JSON.stringify(safe)!==JSON.stringify(memory))return put(style,safe);
    memory=safe;
    return safe;
  }
  return {get,put,temporary:()=>limited};
}
