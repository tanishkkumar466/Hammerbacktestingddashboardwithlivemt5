/* Browser controller regression checks without network or production credentials. */
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const assert = require('node:assert/strict');
const source = fs.readFileSync(path.join(__dirname,'../auth/server/static/admin.js'),'utf8');
class Node {
  constructor(){this.value='';this.textContent='';this.children=[];this.hidden=false;this.handlers={};this.message={value:''};this.closed={checked:false};}
  appendChild(node){this.children.push(node);}
  replaceChildren(){this.children=[];}
  addEventListener(event,callback){this.handlers[event]=callback;}
  reset(){this.message.value='';this.closed.checked=false;}
}
function setup() {
  const nodes=new Map(); const get=id=>{if(!nodes.has(id))nodes.set(id,new Node());return nodes.get(id);};
  get('support-filter').value='open';
  const state={calls:[],confirm:false,ready:null,handler:async()=>({}),storageToken:''};
  const context=vm.createContext({Node,URLSearchParams,Date,console,setTimeout,clearTimeout,clearInterval,
    document:{getElementById:get,createElement:()=>new Node(),addEventListener:(event,callback)=>state.ready=callback},
    sessionStorage:{getItem:()=>state.storageToken,removeItem(){},setItem(){}},confirm:()=>state.confirm,
    fetch:async(url,opts)=>{state.calls.push([url,opts]);return {ok:true,json:async()=>state.handler(url,opts)};}});
  vm.runInContext(source,context);
  return {get,state,run:code=>vm.runInContext(code,context)};
}
function detail(id=1,status='open',hidden=0){return {thread:{id,title:'Problem '+id,status,hidden},messages:[{sender:'user',message:'Original problem '+id,diagnostics:{preset:{pattern:'Engulfing'}}}]};}
(async()=>{
  const {get,state,run}=setup();
  run('token="test"; refresh=async()=>{}; supportRows=[{id:1,username:"alice",title:"Problem",status:"open",hidden:0},{id:2,username:"bob",title:"Other",status:"closed",hidden:1}];');
  state.handler=async()=>detail();
  await run('loadSupport(1)');
  assert.equal(get('support-report').textContent,'Original problem 1');
  assert.equal(get('support-download').hidden,false);
  assert.equal(get('support-actions').children.length,3);
  get('support-reply-form').message.value='Alice draft';
  state.handler=async()=>detail(2,'closed',1);
  await run('loadSupport(2)');
  assert.equal(get('support-reply-form').message.value,'');
  assert.equal(get('support-actions').children[0].textContent,'Reopen');
  assert.equal(get('support-actions').children[1].textContent,'Restore to inbox');
  get('support-reply-form').message.value='Bob draft';
  state.handler=async()=>detail(); await run('loadSupport(1)');
  assert.equal(get('support-reply-form').message.value,'Alice draft');
  await get('support-actions').children[0].handlers.click();
  assert.equal(JSON.parse(state.calls.at(-1)[1].body).action,'done');
  const count=state.calls.length; await get('support-actions').children[2].handlers.click();
  assert.equal(state.calls.length,count,'Cancelled delete must not mutate the server');
  state.confirm=true;await get('support-actions').children[2].handlers.click();
  assert.equal(state.calls.at(-1)[1].method,'DELETE');
  get('support-filter').value='hidden';assert.equal(run('filteredSupport().length'),1);

  const race=setup(); let resolve;
  race.run('token="old-session"; render=()=>{throw Error("Stale overview rendered")};');
  race.state.handler=()=>new Promise(r=>resolve=r);
  const pending=race.run('refresh()');
  await new Promise(r=>setTimeout(r,0));
  race.run('showLogin(""); token="new-session";');
  resolve({});
  await new Promise(r=>setTimeout(r,0));
  // refresh also requests support; neither response may render after an account switch.
  if(resolve)resolve({threads:[],total:0,counts:{open:0,closed:0,hidden:0}});
  await pending;

  const send=setup();send.state.ready();send.run('token="session"; supportThread=1; refresh=async()=>{};');
  let finish;send.state.handler=()=>new Promise(r=>finish=r);
  const form=send.get('support-reply-form');form.message.value='Sending';
  const handler=form.handlers.submit;
  const first=handler({preventDefault(){},target:form});
  await handler({preventDefault(){},target:form});
  assert.equal(send.state.calls.length,1,'Double click must not duplicate a reply');
  form.message.value='New text typed while sending';finish({});await first;
  assert.equal(form.message.value,'New text typed while sending');
  const expired=setup();
  expired.run('token="old"; globalThis.finishAuth=null; fetch=()=>new Promise(resolve=>{globalThis.finishAuth=resolve});');
  const oldRequest=expired.run('api("GET","/api/admin/support").catch(e=>e.message)');
  expired.run('token="new"; finishAuth({ok:false,status:401,json:async()=>({detail:{code:"not_admin",message:"Expired"}})});');
  await oldRequest;
  assert.equal(expired.run('token'),'new','An expired old request must not log out a new session');
  console.log('PASS: browser report rendering, isolated drafts, management actions, delete confirmation, hidden filter, stale-session responses and duplicate-send protection.');
})().catch(error=>{console.error(error);throw error;});
