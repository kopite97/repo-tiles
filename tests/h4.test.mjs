import test from 'node:test';
import assert from 'node:assert/strict';
import {allowed,preferences} from '../h4/web/preferences.js';
import {dateRows} from '../web/model.js';

const style={layout:'both',personal:true,limit:365};
const choice={theme:'dark',color:'mint',days:7,heatDays:365};
function storage(){
  const map=new Map();
  return ()=>({getItem:k=>map.get(k),setItem:(k,v)=>map.set(k,v),removeItem:k=>map.delete(k)});
}
test('공개 데이터 범위와 구성은 개인 설정에 포함할 수 없다',()=>{
  assert.deepEqual(allowed(style,{...choice,layout:'graph',title:'x',limit:91,personal:false}),choice);
  assert.deepEqual(allowed({...style,personal:false},choice),{});
  assert.deepEqual(allowed({...style,layout:'graph'},choice),{theme:'dark',color:'mint',days:7});
  assert.deepEqual(allowed({...style,layout:'heatmap',limit:91},choice),{theme:'dark',color:'mint'});
  assert.deepEqual(allowed(style,{theme:'invalid',days:'7',heatDays:900,color:1}),{});
});
test('주소별 설정을 분리하고 공개 축소나 관리자 잠금 후 이전 설정을 되살리지 않는다',()=>{
  const provider=storage();
  const one=preferences('one',provider),two=preferences('two',provider);
  one.put(style,choice);
  assert.deepEqual(two.get(style),{});
  assert.deepEqual(preferences('one',provider).get(style),choice);
  assert.equal(one.get({...style,limit:91}).heatDays,undefined);
  assert.equal(one.get(style).heatDays,undefined);
  one.get({...style,personal:false});
  assert.deepEqual(one.get(style),{});
});
test('저장소가 차단된 임베드에서도 현재 화면만 개인화할 수 있다',()=>{
  const p=preferences('one',()=>{throw new Error('Unavailable');});
  p.put(style,choice);
  assert.equal(p.temporary(),true);
  assert.deepEqual(p.get(style),choice);
  p.put(style,{});
  assert.deepEqual(p.get(style),{});
});
test('30일 데이터는 오늘부터 과거로 정확히 30개만 렌더링한다',()=>{
  const rows=dateRows('2026-12-30',[{key:'all',counts:Array.from({length:30},(_,i)=>i)}],{},'all');
  assert.equal(rows.length,30);
  assert.equal(rows[0].iso,'2026-12-30');
  assert.equal(rows[29].iso,'2026-12-01');
});
