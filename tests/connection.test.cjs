const {test}=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('src/mopu/web/connection.js','utf8');
function setup(fetch,stored){
 const timers=new Map(),storage=new Map(stored?[['mopu-session-refresh',String(stored)]]:[]);let next=0,reloads=0;
 const context={window:{PHONE_TOKEN:'test-session'},fetch,Response,AbortController,Date,Error,
  setTimeout(fn,ms){const id=++next;timers.set(id,{fn,ms});return id;},clearTimeout(id){timers.delete(id);},
  location:{reload(){reloads++;}},sessionStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)}};
 vm.runInNewContext(source,context);
 return {request:context.window.PhoneConnection.request,timers,reloads:()=>reloads,fire(ms){const item=[...timers].find(([,t])=>t.ms===ms);assert.ok(item);timers.delete(item[0]);item[1].fn();}};
}
test('rotated session reloads once for concurrent 403s; never repeats POST',async()=>{
 const calls=[];const x=setup(async(path,options)=>{calls.push({path,options});return new Response('Unauthorized local client',{status:403});});
 await Promise.all([assert.rejects(x.request('/api/state'),/自动恢复/),assert.rejects(x.request('/api/control',{method:'POST',body:'one input'}),/自动恢复/)]);
 assert.equal(calls.length,2);assert.equal(x.timers.size,1);x.fire(0);assert.equal(x.reloads(),1);
 assert.equal(calls.filter(c=>c.options.method==='POST').length,1);
 assert.equal(calls[0].options.headers['X-Phone-Token'],'test-session');
});
test('repeated authorization failure is rate limited across page loads',async()=>{
 const x=setup(async()=>new Response('',{status:403}),Date.now());
 await assert.rejects(x.request('/api/state'));const delay=[...x.timers.values()][0].ms;
 assert.ok(delay>14000&&delay<=15000);assert.equal(x.reloads(),0);
});
test('hung GET aborts so polling can continue and next read succeeds',async()=>{
 let count=0;const x=setup(async(_,options)=>{
  if(++count===2)return new Response('{"owner":"human"}',{headers:{'Content-Type':'application/json'}});
  return new Promise((_,reject)=>options.signal.addEventListener('abort',()=>reject(Object.assign(new Error(),{name:'AbortError'}))));
 });
 const pending=x.request('/api/state');const failed=assert.rejects(pending,/超时/);x.fire(5000);await failed;
 assert.equal((await(await x.request('/api/state')).json()).owner,'human');assert.equal(x.reloads(),0);
});
test('deadline covers body stalled after headers and does not replay mutation',async()=>{
 let calls=0;const x=setup(async(_,options)=>{calls++;return {ok:true,status:200,arrayBuffer:()=>new Promise((_,reject)=>options.signal.addEventListener('abort',()=>reject(Object.assign(new Error(),{name:'AbortError'}))))};});
 const pending=x.request('/api/control',{method:'POST',body:'{}'});await new Promise(setImmediate);const failed=assert.rejects(pending,/未自动重放/);x.fire(30000);await failed;assert.equal(calls,1);
});
test('409 is a business error, not a new session; binary frames survive buffering',async()=>{
 let count=0;const x=setup(async()=>++count===1?new Response('{"error":"held by user"}',{status:409}):new Response(new Uint8Array([0,128,255]),{headers:{'X-Primary-Frame':'frame-1'}}));
 await assert.rejects(x.request('/api/control',{method:'POST'}),/held by user/);assert.equal(x.timers.size,0);
 const frame=await x.request('/api/multiscreen/job/frame/0');assert.equal(frame.headers.get('X-Primary-Frame'),'frame-1');assert.deepEqual([...new Uint8Array(await frame.arrayBuffer())],[0,128,255]);
});
test('offline poll clears stale owner and disables inputs before next read succeeds',async()=>{
 const src=fs.readFileSync('src/mopu/web/app.js','utf8');const start=src.indexOf('async function poll(){'),end=src.indexOf('function resetDecoder()',start);
 const nodes=new Map();const $=id=>{if(!nodes.has(id))nodes.set(id,{});return nodes.get(id);};let fail=true,renders=[];
 const ctx={$ ,state:{owner:'agent',device:{connected:true}},pointer:7,stateReceivedAt:10,actionOverlay:{clear(){}},canvas:{classList:{remove(){}}},performance:{now:()=>100},setTimeout(){},api:async()=>{if(fail)throw Error('offline');return {owner:'human',device:{connected:true}};},render(){renders.push([ctx.state.owner,ctx.state.device.connected]);}};
 vm.runInNewContext(src.slice(start,end),ctx);await ctx.poll();assert.deepEqual(renders[0],['paused',false]);assert.equal(ctx.pointer,null);assert.equal($('ownerTitle').textContent,'控制台正在重新连接');
 fail=false;await ctx.poll();assert.deepEqual(renders[1],['human',true]);
});
