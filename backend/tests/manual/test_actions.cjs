'use strict';
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

test('服务端动作控制必要播放恢复、主动重播、上传与提交', async () => {
 const elements = new Map(), cache = new Map(), requests = [];
 const document = {
  createElement: () => ({}),
  getElementById(id) {
   if (!elements.has(id)) elements.set(id, {
    options: [], removeAttribute() {}, addEventListener(_, fn) { this.click = fn; },
    replaceChildren(...items) { this.options = items; }
   });
   return elements.get(id);
  }
 };
 const localStorage = {
  getItem: k => cache.get(k) || null,
  setItem: (k,v) => cache.set(k,v), removeItem: k => cache.delete(k)
 };
 const task = {session_task_id:'t', attempt_id:'a', task_type:'qa', allowed_actions:[]};
 const plays = [{kind:'USER_REPLAY', status:'FAILED', playback_id:'old'}];
 const diagnostic = {mode:'qwen', frozen_task:{}, jobs:[], paid_enabled:true};
 const fetch = async (url,opts) => {
  if(opts.method==='POST') requests.push([url,JSON.parse(opts.body)]);
  const json = url.endsWith('/attempt') ? {playbacks:plays}
   : url.endsWith('/recordings') ? [{recording_id:'r',status:'STARTED'}]
   : url.includes('/diagnostics') ? diagnostic
   : url.endsWith('/content') ? {} : {tasks:[task]};
  return {ok:url!='/auth/me', status:401, text:async()=>JSON.stringify(json)};
 };
 const ctx = vm.createContext({document,localStorage,fetch,requests,crypto});
 vm.runInContext(fs.readFileSync(path.join(__dirname,'app.js'),'utf8'),ctx);
 await new Promise(resolve=>setImmediate(resolve));
 vm.runInContext("sid='s';token='test';play=async(...args)=>requests.push([...args])",ctx);
 const show = async (...actions) => {
  task.allowed_actions=actions;
  await vm.runInContext('refresh()',ctx);
 };
 const el = id=>elements.get(id);
 for (const kind of ['GUIDE','INITIAL_PROMPT']) {
  plays.push({kind, status:'FAILED', playback_id:kind});
  await show('START_'+kind,'RETRY_PLAYBACK');
  assert.equal(el('retry').disabled,false);
  assert.equal(el('useFile').disabled,true);
  await el('retry').click();
  assert.equal(requests.at(-1).join(','),'TECHNICAL_RETRY,'+kind);
 }
 await show('FINISH_PLAYBACK');
 assert.equal(el('recoverPlay').disabled,false);
 await show('START_USER_REPLAY','START_RECORDING','SUBMIT_QA');
 assert.equal(el('retry').disabled,true);
 assert.equal(el('recoverPlay').disabled,true);
 assert.equal(el('submit').disabled,false);
 assert.equal(el('authorizePaid').disabled,true);
 await el('replay').click();
 assert.equal(requests.at(-1).join(','),'USER_REPLAY');
 vm.runInContext("pending.set(pendingKey(),{id:'r',blob:{}})",ctx);
 await show('UPLOAD_RECORDING','CANCEL_RECORDING');
 for(const id of ['upload','useFile','cancel']) assert.equal(el(id).disabled,false);
 diagnostic.submission={status:'ACCEPTED'};
 await show('REDO_ATTEMPT');
 for(const id of ['record','upload','useFile','cancel','submit','replay','runPaid']) assert.equal(el(id).disabled,true);
 assert.equal(el('authorizePaid').disabled,false);
 diagnostic.authorization={asr:true};
 await show('REDO_ATTEMPT');
 assert.equal(el('runPaid').disabled,false);
 task.task_type='dialogue';
 task.dialogue={turn_id:'one',operation:{media_id:'failed'}};
 await show('RETRY_PLAYBACK');
 await el('retry').click();
 assert.equal(requests.at(-1).join(','),'TECHNICAL_RETRY,failed');
 const first=vm.runInContext("pending.set(pendingKey(),{id:'r',blob:{}}); remember('recording')",ctx);
 task.dialogue={turn_id:'two',operation:{step:'PROCESSING_ASR',stopped:false}};
 await show('REDO_ATTEMPT');
 assert.equal(vm.runInContext('blob',ctx),null);
 assert.notEqual(vm.runInContext("remember('recording')",ctx),first);
 assert.equal(el('advance').disabled,false);
 assert.equal(el('submit').disabled,true);
 task.dialogue.operation=null;
 await show('FINISH_DIALOGUE');
 assert.equal(el('advance').disabled,true);
 assert.equal(el('submit').disabled,false);
 await el('submit').click();
 assert.match(requests.at(-1)[0],/submissions\/dialogue$/);
 assert.deepEqual(Object.keys(requests.at(-1)[1]).sort(),['attempt_id','finish_request_id']);
});

test('自然结束、暂停、播放错误只回执一次，丢失的成功回执按原身份恢复',async()=>{
 const elements=new Map(), cache=new Map(), receipts=[];
 const document={getElementById(id){
  if(!elements.has(id)) elements.set(id,{addEventListener(_,fn){this.click=fn;}});
  return elements.get(id);
 }};
 const localStorage={getItem:k=>cache.get(k)||null,setItem:(k,v)=>cache.set(k,v),removeItem:k=>cache.delete(k)};
 let event='onended',lost=false;
 class Audio {
  async play(){this[event]();}
 }
 const fetch=async(url,opts)=>{
  if(url==='/auth/me')return {ok:false,status:401,text:async()=>'{}'};
  if(url.endsWith('/playbacks')){
   return {ok:true,text:async()=>JSON.stringify({attempt_id:'a',playback_id:'p',audio_url:'/sound'})};
  }
  if(url.endsWith('/playbacks/p/finish')){
   const body=JSON.parse(opts.body);
   assert.equal(body.attempt_id,'a');
   receipts.push(body.completed);
   if(lost)throw Error('lost');
   return {ok:true,text:async()=>'{}'};
  }
  if(url==='/sound'){
   assert.equal(opts.headers.Authorization,'Bearer test');
   return {ok:true,blob:async()=>new Blob(['test'])};
  }
  throw Error('unexpected request');
 };
 const ctx=vm.createContext({Audio,URL,document,localStorage,crypto,fetch});
 vm.runInContext(fs.readFileSync(path.join(__dirname,'app.js'),'utf8'),ctx);
 await new Promise(resolve=>setImmediate(resolve));
 vm.runInContext("sid='s';token='test';task={session_task_id:'t'};attempt='a';refresh=async()=>{}",ctx);
 const run=()=>vm.runInContext("play('USER_REPLAY')",ctx);
 await run();
 event='onpause';
 await run();
 event='onerror';
 await assert.rejects(run(),/播放失败/);
 event='onended';
 lost=true;
 await assert.rejects(run(),/lost/);
 assert.deepEqual(receipts,[true,false,false,true]);
 lost=false;
 vm.runInContext("plays=[{status:'STARTED',playback_id:'p',attempt_id:'a'}]",ctx);
 await elements.get('recoverPlay').click();
 assert.deepEqual(receipts,[true,false,false,true,true]);
 assert.equal(cache.size,0);
});
