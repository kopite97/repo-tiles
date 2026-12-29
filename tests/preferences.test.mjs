import test from 'node:test';
import assert from 'node:assert/strict';
import {preferenceStore} from '../web/preferences.js';
function browser() {
  const values=new Map();
  return {getItem:k=>values.get(k)??null, setItem:(k,v)=>values.set(k,v),removeItem:k=>values.delete(k)};
}
test('다른 브라우저와 다른 위젯에서 개인 변경분이 분리된다',()=>{
  const profile=browser(), other=browser();
  const a=preferenceStore(()=>profile), b=preferenceStore(()=>other);
  a.save('widget1',{color:'mint'});
  assert.deepEqual(preferenceStore(()=>profile).read('widget1'),{color:'mint'});
  assert.deepEqual(a.read('widget2'),{});
  assert.deepEqual(b.read('widget1'),{});
  a.save('widget1',{});
  assert.equal(profile.getItem('widget1'),null);
});
test('저장소 접근 차단과 쓰기 실패 시 현재 화면에서만 동작한다',()=>{
  const deny=()=>{throw new Error('blocked')};
  for(const provider of [deny,()=>({...browser(),setItem:deny})]){
    const a=preferenceStore(provider);
    assert.deepEqual(a.read('key'),{});
    a.save('key',{color:'blue'});
    assert.equal(a.blocked,true);
    assert.deepEqual(a.read('key'),{color:'blue'});
    assert.deepEqual(preferenceStore(provider).read('key'),{});
  }
});
