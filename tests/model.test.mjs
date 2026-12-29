import test from 'node:test';
import assert from 'node:assert/strict';
import {defaults,difference,resolve,readSelection,dateRows,stats,clampDates,tickFor,level,previewSeries} from '../web/model.js';

const common={days:7,heatDays:182,theme:'dark',color:'purple',merges:true,bots:false,graph:true,heatmap:true};
test('공개 초안 차트에는 팀 합계만 전달하고 팀 전용 전환도 허용한 분류만 전달한다',()=>{
  const sample={projectName:'Studio',series:[
    {key:'a',label:'mira',counts:[3,1],merges:[1,0]},
    {key:'b',label:'sori',counts:[2,0],merges:[0,2]},
    {key:'bot',label:'bot',counts:[5,8],merges:[1,2]}
  ]};
  const publicView=previewSeries(sample,{audience:'public',people:true,merges:true,bots:true});
  assert.deepEqual(publicView.series,[{key:'all',counts:[5,1]}]);
  assert.equal('projectName' in publicView,false);
  assert.deepEqual(previewSeries(sample,{merges:true,bots:true}).series,[
    {key:'all',counts:[5,1],merges:[1,2]},{key:'bot',counts:[5,8],merges:[1,2]}
  ]);
  const team=previewSeries(sample,{people:true});
  assert.equal(team.series.length,2);
  assert.equal(team.series[0].label,'mira');
  assert.equal('merges' in team.series[0],false);
  assert.equal(sample.series[0].merges[0],1);
});
test('개인 변경분만 저장하고 공통값과 임시 선택은 별도로 유지한다',()=>{
  const prefs=difference(common,{...defaults(common),color:'mint'});
  assert.deepEqual(prefs,{color:'mint'});
  const updated={...common,days:14};
  assert.deepEqual(resolve(updated,prefs,{}),{...defaults(updated),color:'mint'});
  assert.equal(resolve(updated,prefs,{days:30}).days,30);
  assert.equal(resolve(updated,{},{}).color,'purple');
});
test('제한된 차트와 필터는 개인 설정이나 주소로 켤 수 없다',()=>{
  const cfg={...common,graph:false,merges:false};
  const {temp}=readSelection('#days=999&graph=true&merge=true&bot=true&color=bogus','2026-04-22');
  assert.deepEqual(resolve(cfg,{heatmap:false},temp),defaults(cfg));
  assert.equal(resolve(common,{graph:false},{},'graph').graph,true);
  assert.equal(resolve(common,{},{},'heatmap').graph,false);
});
test('새 탭에서 선택일과 구간을 복원하고 가장 오래된 셀의 그래프도 선택할 수 있다',()=>{
  const s=readSelection('#end=2026-01-06&selected=2026-01-03&days=14&member=b','2026-01-10');
  assert.deepEqual(s,{member:'b',temp:{days:14},selected:7,end:4});
  const oldest={end:364,selected:393};
  clampDates(oldest,{days:30,heatDays:365});
  assert.equal(oldest.selected,393);
  clampDates(oldest,common);
  assert.equal(oldest.selected,0);
});
test('팀·팀원·머지·봇 필터는 일별 합계 및 활동일과 일치한다',()=>{
  const series=[{key:'a',counts:[0,3,2],merges:[1,1,0]},{key:'b',counts:[0,2,0]},{key:'bot',counts:[5,0,0]}];
  const result=(flags={},m='all')=>dateRows('2024-03-01',series,{...common,...flags},m);
  assert.equal(result()[1].iso,'2024-02-29');
  assert.deepEqual(stats(result()),{total:7,active:2,merges:2});
  assert.equal(stats(result({merge:true})).total,9);
  assert.equal(stats(result({bot:true,bots:true})).total,12);
  assert.equal(stats(result({},'a')).total + stats(result({},'b')).total,7);
  assert.equal(stats(result({},'none')).active,0);
});
test('빈 구간, 큰 값, 히트맵 5단계의 경계',()=>{
  for(const n of [0,1,41,400,401,9999,1234567]) {
    assert.ok(Number.isFinite(tickFor(n)) && tickFor(n)>0 && 4*tickFor(n)>=n);
  }
  assert.deepEqual([0,1,2,4,5,19,20].map(level),[0,1,2,2,3,3,4]);
});
