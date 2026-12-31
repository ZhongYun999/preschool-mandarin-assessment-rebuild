'use strict';
const $ = id => document.getElementById(id);
let sid = '', token = '', task = null, attempt = null, plays = [], recs = [], blob = null;
let player = null, activePlay = null, recorder = null, stream = null, jobs = [];
let selectedTask = '', capture = null, uploading = false, starting = false;
let providerState = null, csrf = '';
let currentMode = 'mock';
const pending = new Map();
const turnKey = () => task?.dialogue?.turn_id ? ':'+task.dialogue.turn_id : '';
const pendingKey = () => `${sid}:${task?.session_task_id}:${attempt}${turnKey()}`;
const taskQuery = () => `?task_id=${encodeURIComponent(task.session_task_id)}`;
const busy = () => Boolean(capture || uploading || starting || activePlay);
function lockControls() { for (const id of ['create','createTwo','open','tasks','start','guide','initial','replay','retry','recoverPlay','record','useFile','upload','cancel','submit','redo','run','authorizePaid','runPaid','retryJob','advance','retryStep']) $(id).disabled=true; }
const key = suffix => `qa-workbench:${sid}:${task?.session_task_id || ''}:${attempt || ''}${turnKey()}:${suffix}`;
const remember = name => { const k = key(name); let v = localStorage.getItem(k); if (!v) { v = crypto.randomUUID(); localStorage.setItem(k, v); } return v; };
const forget = name => localStorage.removeItem(key(name));
const api = async (path, options = {}) => {
  const headers = {...options.headers}; if (token && path.startsWith('/assessment/')) headers.Authorization = `Bearer ${token}`;
  if (csrf && !path.startsWith('/assessment/') && path !== '/auth/login' && !['GET','HEAD'].includes((options.method || 'GET').toUpperCase())) headers['X-CSRF-Token']=csrf;
  if (options.json !== undefined) {headers['Content-Type'] = 'application/json'; options.body = JSON.stringify(options.json); delete options.json;}
  const response = await fetch(path, {...options, headers}); const raw = await response.text();
  let data; try { data = JSON.parse(raw); } catch { data = raw; }
  if (!response.ok) throw Error(`${response.status}: ${typeof data === 'string' ? data : JSON.stringify(data.detail || data)}`);
  return data;
};
const post = (path, json) => api(path, {method:'POST', json});
const root = () => `/assessment/sessions/${sid}`;
const base = () => `${root()}/tasks/${task.session_task_id}`;
const inform = value => $('message').textContent = value;
const showError = async e => { inform(`操作未确认：${e.message}。请刷新状态后使用原操作重试。`); try { await refresh(); } catch (_) {} };
const bind = (id, handler) => $(id).addEventListener('click', () => Promise.resolve().then(handler).catch(showError));
async function providerStatus(){ providerState=await api('/teacher/llm-provider'); $('providerKey').value=''; $('providerStatus').textContent=providerState.configured ? `${providerState.available?'可用':'不可用'}：${providerState.provider} / ${providerState.model} / 修订 ${providerState.revision}` : '未配置；历史工作台凭据不会自动迁移'; if(providerState.region) $('region').value=providerState.region; if(providerState.workspace) $('workspace').value=providerState.workspace; if(providerState.provider) $('provider').value=providerState.provider; if(providerState.model) $('model').value=providerState.model; $('disableProvider').disabled=!providerState.credential_id; }
async function iseStatus(){ const state=await api('/dev/qa/ise-status'); $('iseStatus').textContent=JSON.stringify(state,null,2); }
async function signedIn(user){csrf=user.csrf_token; $('identity').textContent=`${user.display_name} (${user.role})`; if(user.role!=='admin') throw Error('工作台需要管理员账户'); await providerStatus(); await iseStatus(); await sessions(); for (const id of ['create','createTwo','open']) $(id).disabled=false;}
bind('login',async()=>{try {const user=await post('/auth/login',{username:$('username').value,password:$('password').value}); await signedIn(user);} finally {$('password').value='';}});
bind('logout',async()=>{await post('/auth/logout',{}); csrf=''; sid=''; token=''; lockControls(); $('identity').textContent='已退出';});
bind('saveProvider',async()=>{const secret=$('providerKey').value, retain=$('retainKey').checked, provider=$('provider').value; try { const body={provider,model:$('model').value,region:provider==='dashscope'?$('region').value:null,workspace:provider==='dashscope'?$('workspace').value:null,api_key:secret || null,credential_id:retain ? providerState?.credential_id : null}; await api('/teacher/llm-provider',{method:'PUT',json:body}); await providerStatus();} finally {$('providerKey').value='';} });
bind('disableProvider',async()=>{if(!providerState?.credential_id || !confirm('停用当前凭据？')) return; await post(`/teacher/llm-provider/credentials/${providerState.credential_id}/disable`,{}); await providerStatus();});
bind('saveSpeakingPolicy',async()=>{const minimum=Number($('speakingMinimum').value); if(!Number.isFinite(minimum)||minimum<=0) throw Error('请输入正数秒数'); const result=await api('/teacher/assessment/speaking-policy',{method:'PUT',json:{minimum_duration_seconds:minimum}}); $('speakingPolicyStatus').textContent=`最低累计录音 ${result.minimum_duration_seconds} 秒，政策版本 ${result.revision}`;});
async function sessions() { const rows = await api('/dev/qa/sessions'); $('sessions').replaceChildren(...rows.map(row => { const o=document.createElement('option'); o.value=row.session_id; o.textContent=`${row.session_id} (${row.status})`; return o; })); if (sid) $('sessions').value=sid; }
async function openSession(id) { if(busy()) throw Error('请先结束当前操作'); sid=id; $('file').value=''; $('timing').textContent=''; $('sessions').value=sid; selectedTask=localStorage.getItem(`qa-workbench:task:${sid}`) || ''; localStorage.setItem('qa-workbench:last-session',sid); token=(await post(`/dev/qa/sessions/${sid}/token`,{})).token; blob=null; $('preview').removeAttribute('src'); $('audioInfo').textContent=''; await refresh(); }
async function refresh() {
 if (!sid || !token) return;
 lockControls();
 const previous=pendingKey();
 const state=await api(root()); task=state.tasks.find(t=>t.session_task_id===selectedTask) || state.tasks[0]; selectedTask=task.session_task_id; attempt=task.attempt_id; localStorage.setItem(`qa-workbench:task:${sid}`,selectedTask);
 $('tasks').replaceChildren(...state.tasks.map(t=>{const o=document.createElement('option'); o.value=t.session_task_id; o.textContent=`第 ${t.position} 题：${t.submission_exists ? '已提交' : '未提交'}`; return o;})); $('tasks').value=selectedTask;
 if(previous!==pendingKey() && task.task_type==='dialogue'){
  $('preview').removeAttribute('src'); $('audioInfo').textContent=''; $('file').value='';
 }
 const savedPending=pending.get(pendingKey()); blob=savedPending?.blob || null;
 const content=await api(`${base()}/content`); const current=await api(`${base()}/attempt`); plays=current.playbacks;
 recs=attempt ? await api(`${base()}/recordings`) : [];
 if(task.dialogue){
  plays=plays.filter(p=>p.turn_id===task.dialogue.turn_id);
  recs=recs.filter(r=>r.turn_id===task.dialogue.turn_id);
 }
 $('session').textContent=`Session: ${sid} | ${state.status} | Attempt: ${attempt || '尚未开始'}`;
 $('state').textContent=JSON.stringify({task, recordings:recs.map(r=>({...r,browser_declared_mime:localStorage.getItem(key(`mime:${r.recording_id}`))})), playbacks:plays},null,2);
 $('prompt').textContent=task.dialogue?.question ?? content.prompt_text;
 const diagnostic=await api(`/dev/qa/sessions/${sid}/diagnostics${taskQuery()}`); jobs=diagnostic.jobs;
 const frozen=diagnostic.frozen_task; $('frozenTask').textContent=`题型：${frozen.task_type}\n冻结题干：${frozen.prompt_text}\n冻结参考文本：${frozen.reference_answer ?? '未设置'}\nISE group：${frozen.ise_group ?? '不适用'}\nISE grade：${frozen.ise_grade ?? '未设置'}`;
 if(task.task_type==='dialogue') $('frozenTask').textContent=JSON.stringify(frozen,null,2);
 currentMode=diagnostic.mode;
 if(currentMode==='dialogue-real') $('session').textContent+=' | 真实收费场次'+(diagnostic.paid_enabled?'（已授权）':'（服务端已关闭）');
 $('diagnostics').textContent=JSON.stringify(diagnostic,null,2);
 $('jobs').replaceChildren(...jobs.filter(j=>['FAILED','INVALID','UNKNOWN'].includes(j.status)).map(j=>{const o=document.createElement('option'); o.value=j.job_id; o.textContent=String(j.source)+'：'+j.status; return o;}));
 const allowed = action => task.allowed_actions.includes(action);
 const controls = {
  start:'START_ATTEMPT', guide:'START_GUIDE', initial:'START_INITIAL_PROMPT',
  replay:'START_USER_REPLAY', retry:'RETRY_PLAYBACK', recoverPlay:'FINISH_PLAYBACK',
  record:'START_RECORDING', cancel:'CANCEL_RECORDING', redo:'REDO_ATTEMPT',
  retryStep:'RETRY_DIALOGUE_STEP', submit:task.task_type==='dialogue'?'FINISH_DIALOGUE':task.task_type==='repetition'?'SUBMIT_REPETITION':'SUBMIT_QA'
 };
 for (const [id,action] of Object.entries(controls)) $(id).disabled=busy() || !allowed(action);
 const op=task.dialogue?.operation;
 $('advance').disabled=busy() || op?.stopped || !['PROCESSING_ASR','GENERATING_QUESTION','PREPARING_AUDIO'].includes(op?.step);
 $('useFile').disabled=busy() || !(allowed('START_RECORDING') || allowed('UPLOAD_RECORDING'));
 $('upload').disabled=busy() || !allowed('UPLOAD_RECORDING') || !blob || !savedPending ||
  !recs.some(r=>r.recording_id===savedPending.id && r.status==='STARTED');
 if(savedPending && recs.some(r=>r.recording_id===savedPending.id && r.status==='SAVED')) {localStorage.setItem(key('selected-recording'),savedPending.id); pending.delete(pendingKey()); blob=null;}
 for (const id of ['create','createTwo','open','tasks']) $(id).disabled=busy();
 const submitted=!busy() && diagnostic.submission?.status==='ACCEPTED';
 const paid=submitted && diagnostic.paid_enabled && ['qwen','ise'].includes(currentMode);
 $('run').disabled=!submitted || !['mock','mock-ise'].includes(currentMode);
 $('authorizePaid').disabled=!paid;
 $('runPaid').disabled=!paid || !Object.values(diagnostic.authorization || {}).some(Boolean);
 $('retryJob').disabled=!submitted || !$('jobs').options.length;
 $('stopPlay').disabled=!activePlay; $('stopRecord').disabled=!recorder || recorder.state!=='recording';
}
async function finishPlayback(play, completed) {
 const k=key(`receipt:${play.playback_id}`); localStorage.setItem(k,JSON.stringify({attempt_id:play.attempt_id,completed}));
 await post(`${base()}/playbacks/${play.playback_id}/finish`,{attempt_id:play.attempt_id,completed}); localStorage.removeItem(k);
}
async function play(kind, retryOf=null) {
 const operation=`play:${kind}:${retryOf || ''}`;
 const p=await post(`${base()}/playbacks`,{attempt_id:attempt,turn_id:task.dialogue?.turn_id,request_id:remember(operation),kind,retry_of_id:retryOf});
 forget(operation); activePlay=p;
 let complete=false, url;
 try {
  try {
   await refresh();
   const response=await fetch(p.audio_url,{headers:{Authorization:`Bearer ${token}`}});
   if(!response.ok) throw Error(`音频下载失败 ${response.status}`);
   url=URL.createObjectURL(await response.blob());
   player=new Audio(url);
   complete=await new Promise((resolve,reject)=>{
    player.onended=()=>resolve(true);
    player.onerror=()=>reject(Error('播放失败'));
    player.onpause=()=>{if(!player.ended) resolve(false);};
    player.play().catch(reject);
   });
  } finally {
   if(url) URL.revokeObjectURL(url);
   await finishPlayback(p,complete);
  }
  inform(complete?'播放完成已确认':'播放中断已记录');
 } finally {
  player=null;
  activePlay=null;
  await refresh();
 }
}
async function advance(){
 const result=await post(`/dev/qa/sessions/${sid}/dialogue/run${taskQuery()}`,{attempt_id:attempt,turn_id:task.dialogue.turn_id});
 $('timing').textContent=JSON.stringify(result,null,2);
}
bind('advance',async()=>{lockControls(); await advance(); await refresh();});
bind('retryStep',async()=>{
 const {operation,turn_id,error}=task.dialogue;
 const {step,generation,media_id}=operation;
 const unknown=error==='EXTERNAL_OUTCOME_UNKNOWN';
 if(unknown && !confirm('上次调用结果未知，可能已经收费。接受不确定性并重新调用？')) return;
 lockControls();
 await post(`${base()}/dialogue/retry`,{attempt_id:attempt,turn_id,step,generation,media_id,accept_unknown:unknown});
 if(step!=='SAVING_ANSWER') await advance();
 await refresh();
});
async function uploadPending() {
 const scope=pendingKey(), item=pending.get(scope);
 if(!item || !item.blob) throw Error('没有可重试的原始录音');
 if(uploading) return;
 uploading=true; lockControls(); inform('正在上传录音，请等待服务端确认…');
 try {
  localStorage.setItem(key(`mime:${item.id}`),item.blob.type);
  const result=await api(`${base()}/recordings/${item.id}/content`,{method:'POST',headers:{'X-Attempt-Id':item.attempt,'Content-Type':item.blob.type},body:item.blob});
  if(result.status!=='SAVED') throw Error('服务端尚未确认录音保存');
  pending.delete(scope);
  if(scope!==pendingKey()) return;
  localStorage.setItem(key('selected-recording'),item.id); blob=null; inform(`录音 SAVED：${result.recording_id}`);
  if(task.dialogue) await advance();
 } finally { uploading=false; await refresh(); }
}
async function startRecording() {
 starting=true; lockControls();
 let row;
 try {
  const request=remember('recording'); row=await post(`${base()}/recordings`,{attempt_id:attempt,turn_id:task.dialogue?.turn_id,request_id:request}); forget('recording');
  stream=await navigator.mediaDevices.getUserMedia({audio:true});
  const types=['audio/webm;codecs=opus','audio/ogg;codecs=opus','audio/mp4']; const type=types.find(t=>MediaRecorder.isTypeSupported(t));
  recorder=type ? new MediaRecorder(stream,{mimeType:type}) : new MediaRecorder(stream);
  const ctx={id:row.recording_id,attempt,scope:pendingKey(),chunks:[],requested:false,failed:false}; capture=ctx;
  recorder.ondataavailable=e=>{if(e.data.size) ctx.chunks.push(e.data);};
  recorder.onerror=()=>{ctx.failed=true; inform('录音发生异常，未自动上传。请取消录音后重试。');};
  stream.getTracks().forEach(track=>track.addEventListener('ended',()=>{if(!ctx.finished) ctx.failed=true;}));
  recorder.onstop=async()=>{
   const activeStream=stream; ctx.finished=true; stream=null; recorder=null; capture=null;
   activeStream.getTracks().forEach(t=>t.stop());
   if(ctx.scope!==pendingKey() || !ctx.requested || ctx.failed) {inform('录音异常或被中断，未上传；可取消服务端录音。'); await refresh().catch(showError); return;}
   blob=new Blob(ctx.chunks,{type:ctx.mime});
   if(!blob.size || !blob.type.startsWith('audio/')) {inform('录音为空或缺少音频格式，未上传。'); await refresh().catch(showError); return;}
   pending.set(pendingKey(),{id:ctx.id,attempt:ctx.attempt,blob});
   $('preview').src=URL.createObjectURL(blob); $('audioInfo').textContent=`浏览器录音 MIME: ${blob.type}, ${blob.size} 字节`;
   try { await uploadPending(); } catch(e) { await showError(e); }
  };
  ctx.mime=recorder.mimeType; recorder.start(); inform(`录音中：${row.recording_id}`);
 } catch(e) {
  if(stream) stream.getTracks().forEach(t=>t.stop()); stream=null; recorder=null; capture=null;
  if(row) await post(`${base()}/recordings/${row.recording_id}/cancel`,{attempt_id:attempt});
  throw e;
 } finally { starting=false; await refresh(); }
}
function creationBody(){const value={task_type:$('taskType').value}; if(value.task_type==='dialogue') return {...value,guide_text:$('guideText').value,prompt_text:$('testPrompt').value,target_rounds:Number($('rounds').value),ai_followup_scope:$('scope').value};
 const prompt=$('testPrompt').value.trim(), reference=$('testReference').value.trim(); if(prompt)value.prompt_text=prompt; if(reference)value.reference_answer=reference; if(value.task_type==='repetition'){value.group=$('iseGroup').value; value.grade=$('iseGrade').value || null;} return value;}
bind('create',async()=>{
 const body=creationBody(), mode=$('mode').value;
 if(mode==='dialogue-real'){
  if(body.task_type!=='dialogue') throw Error('请先选择对话题');
  if(!confirm('仅使用已授权成人录音。确认本场 E/F 合成、多轮 ASR、追问、语音合成及重做可能收费？如重复建场，接受上次未确认调用可能已收费。')) return;
  Object.assign(body,{request_id:crypto.randomUUID(),authorized_audio:true,confirm_paid:true});
 }
 $('create').disabled=true;
 try {
  const row=await post(`/dev/qa/sessions?mode=${encodeURIComponent(mode)}`,body);
  await sessions(); await openSession(row.session_id);
  if(row.fixed_ms!=null) $('timing').textContent=`固定音频准备 ${row.fixed_ms} ms`;
 } finally { $('create').disabled=busy(); }
});
bind('createTwo',async()=>{const row=await post(`/dev/qa/sessions?count=2&mode=${encodeURIComponent($('mode').value)}`,creationBody()); await sessions(); await openSession(row.session_id);});
$('tasks').addEventListener('change',()=>{if(busy()){ $('tasks').value=selectedTask; return; } selectedTask=$('tasks').value; $('preview').removeAttribute('src'); $('audioInfo').textContent=''; refresh().catch(showError);});
bind('open',()=>openSession($('sessions').value)); bind('refresh',refresh);
bind('start',async()=>{await post(`${base()}/attempt`,{}); await refresh();});
bind('guide',()=>play('GUIDE')); bind('initial',()=>play('INITIAL_PROMPT')); bind('replay',()=>play('USER_REPLAY'));
bind('retry',()=>{
 if(task.dialogue) return play('TECHNICAL_RETRY',task.dialogue.operation.media_id);
 const required=plays.find(p=>p.status==='FAILED' && ['GUIDE','INITIAL_PROMPT'].includes(p.kind)
  && task.allowed_actions.includes('START_'+p.kind));
 if(!task.allowed_actions.includes('RETRY_PLAYBACK') || !required) throw Error('没有可恢复的必要播放');
 return play('TECHNICAL_RETRY',required.playback_id);
});
bind('stopPlay',()=>{if(player) player.pause();});
bind('recoverPlay',async()=>{for(const p of plays.filter(p=>p.status==='STARTED')) {const stored=localStorage.getItem(key(`receipt:${p.playback_id}`)); const receipt=stored ? JSON.parse(stored) : {attempt_id:p.attempt_id,completed:false}; await finishPlayback(p,receipt.completed);} await refresh();});
bind('redo',async()=>{if(!confirm('确定整题重做？旧提交将退出当前候选。')) return; const k=`qa-workbench:${sid}:${task.session_task_id}:pending-redo`; let operation=JSON.parse(localStorage.getItem(k) || 'null'); if(!operation){operation={redo_request_id:crypto.randomUUID(),expected_attempt_id:attempt}; localStorage.setItem(k,JSON.stringify(operation));} try {await post(`${base()}/redo`,operation);} catch(e) {if(e.message.startsWith('409:')) localStorage.removeItem(k); throw e;} localStorage.removeItem(k); blob=null; await refresh();});
bind('record',startRecording); bind('stopRecord',()=>{if(!capture || !recorder || recorder.state!=='recording') return; capture.requested=true; lockControls(); recorder.stop();});
bind('useFile',async()=>{const f=$('file').files[0]; if(!f || !f.type.startsWith('audio/')) throw Error('请选择具有 audio MIME 类型的音频文件'); let row=recs.find(r=>r.status==='STARTED'); if(!row){row=await post(`${base()}/recordings`,{attempt_id:attempt,turn_id:task.dialogue?.turn_id,request_id:remember('recording')}); forget('recording');} blob=f; pending.set(pendingKey(),{id:row.recording_id,attempt,blob}); $('preview').src=URL.createObjectURL(blob); $('audioInfo').textContent=`文件 MIME: ${blob.type}, ${blob.size} 字节`; await refresh();});
bind('upload',uploadPending);
bind('cancel',async()=>{const row=recs.find(r=>r.status==='STARTED'); await post(`${base()}/recordings/${row.recording_id}/cancel`,{attempt_id:attempt}); pending.delete(pendingKey()); blob=null; await refresh();});
bind('submit',async()=>{
 if(task.task_type==='dialogue'){
  const result=await post(`${base()}/submissions/dialogue`,{attempt_id:attempt,finish_request_id:remember('finish')});
  inform(`正式提交：${result.submission_id}`); await refresh(); return;
 }
 const selected=localStorage.getItem(key('selected-recording')); const row=recs.find(r=>r.status==='SAVED' && r.recording_id===selected) || recs.find(r=>r.status==='SAVED'); if(!row) throw Error('没有已保存录音'); const id=remember(`submit:${row.recording_id}`); const result=await post(`${base()}/submissions/${task.task_type}`,{attempt_id:attempt,recording_id:row.recording_id,submit_request_id:id}); inform(`正式提交 ${result.status}：${result.submission_id}`); await refresh();});
bind('run',async()=>{await post(`/dev/qa/sessions/${sid}/run-offline${taskQuery()}`,{}); await refresh();});
bind('authorizePaid',async()=>{if(!confirm('确认录音已获授权且不是未经授权的儿童录音？')) return; if(!confirm(currentMode==='ise'?'确认本次最多一次 ISE 的可能收费调用？':'确认本次最多一次 ASR 和一次 LLM 的可能收费调用？')) return; await post(`/dev/qa/sessions/${sid}/authorize-paid${taskQuery()}`,{authorized_audio:true,confirm_paid:true}); await refresh();});
bind('runPaid',async()=>{await post(`/dev/qa/sessions/${sid}/run-candidate${taskQuery()}`,{}); await refresh(); await iseStatus();});
bind('retryJob',async()=>{const j=jobs.find(x=>x.job_id===$('jobs').value); if(!j) throw Error('请选择失败作业'); const unknown=j.status==='UNKNOWN'; if(!confirm(unknown?'结果未知；确认接受不确定性并授权重试？':'确认授权重试该作业？')) return; await post(`/dev/qa/sessions/${sid}/jobs/${j.job_id}/retry${taskQuery()}`,{accept_unknown:unknown}); await refresh();});
lockControls();
(async()=>{await signedIn(await api('/auth/me'));  const last=localStorage.getItem('qa-workbench:last-session'); if(last && [...$('sessions').options].some(o=>o.value===last)) await openSession(last);})().catch(showError);
