const {test}=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
function setup(recorded=true){
 const nodes=[];let sent;
 function element(tag,cls,text){const e={tag,children:[],textContent:text||'',value:'',append(...xs){for(const x of xs){this.children.push(x);x.parentElement=this;}},addEventListener(){},showModal(){},close(){},remove(){}};nodes.push(e);return e;}
 const sandbox={element,Intl,Date,Number,Array,state:{generation:7},document:{body:element('body')},api:async(_,data)=>{sent=data;return{};},render(){},toast(){}};
 const src=fs.readFileSync('src/mopu/web/app.js','utf8');vm.runInNewContext(src.slice(src.indexOf('function openContinuationReview(task){')),sandbox);
 sandbox.openContinuationReview({id:'synthetic',title:'synthetic',continuation:{total_calls:4112,version:'digest'},reviews:[{kind:'whole_task',ceiling:20000,max_deliveries:250}],...(recorded?{deliveries:new Array(72)}:{})});
 return {nodes,sent:()=>sent,field:label=>nodes.find(n=>n.tag==='label'&&n.textContent.startsWith(label)).children[0]};
}
test('whole task form sends absolute caps and deadline, never stage budgets',async()=>{
 const x=setup();assert.equal(x.field('续接方式').value,'whole_task');
 assert.equal(x.field('累计调用').value,20000);assert.equal(x.field('累计发送').value,250);
 x.field('截止时间').value='2026-11-03T23:00';x.field('我已检查已有').checked=true;x.field('我已检查最后').checked=true;
 await x.nodes.find(n=>n.tag==='form').onsubmit({preventDefault(){}});
 assert.equal(x.sent().mode,'whole_task');assert.equal(x.sent().total_max_calls,20000);
 assert.equal(x.sent().total_max_deliveries,250);assert.equal(x.sent().budget,undefined);
 assert.equal(x.sent().expires_at,new Date('2026-11-03T23:00').getTime()/1000);
});
test('legacy unknown history offers stage only and disables whole task fields',()=>{
 const x=setup(false);assert.equal(x.field('续接方式').value,'stage');
 assert.equal(x.field('累计调用').disabled,true);assert.equal(x.field('本阶段调用').disabled,false);
});
