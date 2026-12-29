export const colors = {
  purple: ['보라','#c698ff','#8051c9'], blue:['파랑','#83b9ff','#236acf'],
  mint: ['민트','#64debb','#047f69'], orange:['주황','#ffb283','#bb510d']
};
export const periods = {days:[7,14,30], heatDays:[91,182,365]};
const fields = {
  ...periods, theme:['dark','light','auto'], color:Object.keys(colors),
  background:['solid','clear'], graph:[true,false], heatmap:[true,false],
  merge:[true,false], bot:[true,false]
};
export const defaults = config => ({merge:false, bot:false, ...config});

export function allowed(config, input) {
  const out = {};
  for (const [key, options] of Object.entries(fields)) {
    if (!options.includes(input?.[key])) continue;
    if (key === 'bot' && !config.bots || key === 'merge' && !config.merges) continue;
    if ((key === 'graph' || key === 'heatmap') && !config[key]) continue;
    out[key] = input[key];
  }
  return out;
}
export function difference(config, input) {
  const base = defaults(config);
  return Object.fromEntries(Object.entries(allowed(config,input)).filter(([k,v]) => base[k] !== v));
}
export function resolve(config, prefs, temp, part) {
  const v = {...defaults(config), ...allowed(config,prefs), ...allowed(config,temp)};
  if (part === 'graph' || part === 'heatmap') {
    v.graph = part === 'graph' && config.graph;
    v.heatmap = part === 'heatmap' && config.heatmap;
  } else if (!v.graph && !v.heatmap) {
    v.graph = config.graph;
    v.heatmap = config.heatmap;
  }
  return v;
}

// Keep the editor's chart input within the draft's reader permissions.
export function previewSeries(data, config) {
  const {today, timezone, snapshot, sync}=data;
  const limited=config.audience==='public';
  const preview={today,timezone,snapshot,sync,series:[]};
  if(!limited)preview.projectName=data.projectName;
  const people=!limited&&config.people;
  const fields=!limited&&config.merges?['counts','merges']:['counts'];
  if(!people){
    const total={key:'all'};
    for(const field of fields)total[field]=data.series[0].counts.map(()=>0);
    preview.series.push(total);
  }
  for(const row of data.series){
    if(row.key==='bot'&&(limited||!config.bots))continue;
    if(people||row.key==='bot'){
      const item={key:row.key};
      if(people&&row.label)item.label=row.label;
      for(const field of fields)item[field]=row[field];
      preview.series.push(item);
    }else{
      for(const field of fields)row[field]?.forEach((n,i)=>preview.series[0][field][i]+=n);
    }
  }
  if(!preview.series.length)preview.series.push({key:'all',counts:data.series[0].counts.map(()=>0)});
  return preview;
}

export function dateRows(today, series, view, member) {
  const end = Date.parse(today + 'T00:00:00Z');
  const selected = series.filter(s => {
    if (s.key === 'bot') return view.bots && view.bot && member === 'all';
    return member === 'all' || member === s.key;
  });
  return series[0].counts.map((_, i) => {
    const t = new Date(end - 86400000*i);
    const iso = t.toISOString().slice(0,10);
    const weekday = (t.getUTCDay()+6)%7;
    const day = '월화수목금토일'[weekday];
    const stamp = iso.slice(5).replace('-','/');
    const merges = view.merges ? selected.reduce((n,s)=> n+(s.merges?.[i] || 0),0) : 0;
    const count = selected.reduce((n,s)=>n+s.counts[i],0) + (view.merge ? merges : 0);
    return {i, iso, stamp, weekday, day, count, merges};
  });
}
export function stats(rows) {
  return rows.reduce((a,r)=>({
    total:a.total+r.count, active:a.active+(r.count>0), merges:a.merges+r.merges
  }), {total:0,active:0,merges:0});
}
export function clampDates(state, v) {
  if (state.end >= v.heatDays) state.end=state.selected=0;
  if (state.selected < state.end || state.selected >= state.end+v.days) state.selected=state.end;
}
export function level(n) {
  return n === 0 ? 0 : n === 1 ? 1 : n < 5 ? 2 : n < 20 ? 3 : 4;
}
export function tickFor(high) {
  const step = Math.max(1,high/4);
  const scale = 10 ** Math.floor(Math.log10(step));
  return [1,1.5,2,2.5,3,4,5,6,8,10].map(n=>Math.ceil(n*scale)).find(n=>n>=step);
}
export function readSelection(hash, today) {
  const p = new URLSearchParams(hash.replace(/^#/,''));
  const offset = key => {
    const n = (Date.parse(today)-Date.parse(p.get(key)))/86400000;
    return Number.isInteger(n) && n>=0 && n<(key==='end'?365:394) ? n : 0;
  };
  const temp = {};
  for (const key in fields) if (p.has(key)) {
    const value = p.get(key);
    temp[key] = key in periods ? +value : value==='true' ? true : value==='false' ? false : value;
  }
  return {member:p.get('member') || 'all', end:offset('end'), selected:offset('selected'), temp};
}
