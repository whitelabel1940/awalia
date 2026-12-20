import {newsEntries,refreshNews,newsScreen} from './news.js';
import {partnerTimeline} from './note-timeline.js';
import {lifeDetails} from './note-life.js';
import {noteAspects} from './note-aspects.js';
import {focusNoteTarget,partnerNote} from './partner-note.js';
import {dayNotice} from './days.js';
import {startShareNotice} from './share.js';
import {checkEngineUpdateNotice} from './engines.js';
import {microphone} from './stt.js';
import {showCostNotice, checkCostNotice} from './costs.js';
import {showFailures, refreshFailures} from './failures.js';
import {photoComposer, photoHistory, sendingPhotos} from './photos.js';
import {requestNotice} from './requests.js';
import {api, apiError, scoped, $, node, face, icon, chatBand, shell, report, partnerId, selectPartner, setLookVersion, lookAsset, displayDefaults, replyBubbles, typingIndicator, waitingPresentation} from './ui.js';
import {settingsScreen, connectionGate, settingsRoute} from './settings.js';
import {leaveSettings,clearSettingsNavigation,settingsHash} from './settings-navigation.js';
import {configureVoice, stopVoice, voiceButton, autoplayTurn, voiceAutoplayToggle} from './voice.js';
import {knowingScreen, checkMentionNotice} from './knowing.js';
import {diaryScreen} from './diary.js';
import {partnerHeader} from './note-header.js';
import {startResident, notifyResident, markResidentReady, isRemoteClient} from './resident.js';
import {remoteApproval,remoteClientSettings} from './remote.js';
let band;
let display={...displayDefaults}, bubbleCancels=[];
let partner, look, session, history=[], busy=false, ready=false, viewVersion=0, lastDay, waiting, openingWait, sendSequence=0, notifyForming=true, pendingResidentTurn=new URLSearchParams(location.search).get('resident_turn'),pendingResidentFocus=false,navigating=false;
let syncInFlight, lastSync=-Infinity, activeSends=0, bandRequest=0, preloadedLook=false;
let remoteAuthVersion=0, remoteCheck;
const attachments=photoComposer({composer:$('composer'),input:$('message'),button:$('photo-add'),picker:$('photo-files'),previews:$('photo-previews'),status:$('photo-status'),onError:report,onAdjusting:updateSendButton,active:()=>ready&&(location.hash||'#talk')==='#talk'});
const mic=microphone({button:$('mic'),status:$('mic-status'),input:$('message'),composer:$('composer'),stopVoice,onError:report,active:()=>ready&&!busy&&(location.hash||'#talk')==='#talk',onLock:updateSendButton,openTalk:async()=>{if(!ready)return false;if(location.hash!=='#talk'){window.history.replaceState(null,'','#talk');await view();}return true;}});
function clock(time){return new Date(time).toLocaleTimeString('ja-JP',{hour:'2-digit',minute:'2-digit'});}
function dateKey(time){const d=new Date(time);return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;}
function separator(time) {
  if(lastDay&&dateKey(lastDay)===dateKey(time))return;
  const text=new Date(time).toLocaleDateString('ja-JP',{month:'long',day:'numeric',weekday:'long'});
  const previous=lastDay?new Date(lastDay):null,current=new Date(time);
  const gap=previous?Math.round((Date.UTC(current.getFullYear(),current.getMonth(),current.getDate())-Date.UTC(previous.getFullYear(),previous.getMonth(),previous.getDate()))/86400000):0;
  $('messages').append(node('div',text+(gap>1?` · ${gap}日ぶりの会話`:''),'sep'));lastDay=time;
}
function formingNotice(article,target) {
  if(!notifyForming||!article)return;
  let link=article.querySelector('.forming-notice a');
  if(!link){
    const line=node('p',`${partner.name}のことを、またひとつ知りました。 `,'small muted forming-notice');
    link=node('a','ノートで見る');line.append(link);article.lastElementChild.append(line);
  }
  link.href=target||'#note/forming';
}
function message(text,time,{user=false,expression='neutral',proactive=false,thinking=false,animate=false,turnId,autoplay=false,pending=false,selfForming=false,selfFormingTarget,requestNotices=[],dayNotices=[],live=false,greeting=false}={}) {
  const article=node('article',undefined,`${user?'mine':'msg'}${thinking?' thinking':''}${animate?' arrive':''}`), body=node('div'), who=node('div',undefined,'who');
  who.append(node('b',user?'あなた':partner.name,'sr-only'));
  const meta=node('div',undefined,'message-meta');
  if(proactive)who.append(node('span',`${partner.name}から`,'badge'));
  if(!thinking){const t=node('time',clock(time));t.dateTime=time;meta.append(t);}
  const content=node('div',text,'text');body.append(who,content,meta);article.append(...(user?[]:[face(partner.name,expression,look.expressions)]),body);
  if(thinking){article.setAttribute('aria-live','off');typingIndicator(content,partner.name);}
  else if(!user){const cancel=replyBubbles(content,text,display,{animate:live,onAppend:previousHeight=>{if(previousHeight-window.innerHeight-window.scrollY<180)scrollEnd();}});if(live)bubbleCancels.push(cancel);}
  if(turnId)article.dataset.turnId=turnId;
  if(!user&&!thinking)band?.expression(expression);
  $('messages').append(article);
  // The first greeting uses the autoplay choice made in onboarding for new replies.
  if(!user&&!thinking)voiceButton(meta,turnId,{autoplay:autoplay&&!mic.active,pending,proactive:proactive&&!greeting});
  if(selfForming)formingNotice(article,selfFormingTarget);requestNotice(article,requestNotices);dayNotice(article,dayNotices);return {article,content};
}
function openingGreeting(){
  for(const key of ['awalia.opening_greeted','awalia.opening_pending']){
    try{
      const saved=JSON.parse(window.sessionStorage?.getItem(key));
      if(saved?.partner===partner?.id&&Number.isFinite(saved.at)&&Date.now()-saved.at<5*60*1000)return {...saved,key};
    }catch{}
  }
}
function takeOpeningGreeting(turn,saved,first){
  if(turn.kind!=='proactive'||!saved)return false;
  if(saved.turn_id!==turn.id&&!(saved.turn_id==null&&first&&saved.session_id===turn.session_id))return false;
  try{window.sessionStorage.removeItem(saved.key);return true;}catch{return false;}
}
function renderHistory() {
  for(const cancel of bubbleCancels)cancel();bubbleCancels=[];
  $('screen').replaceChildren(node('div',undefined,'messages'));$('screen').firstChild.id='messages';lastDay=null;
  $('content').querySelector('.chat-band')?.remove();band=null;
  $('messages').setAttribute('role','log');$('messages').setAttribute('aria-live','polite');$('messages').setAttribute('aria-relevant','additions');
  const greeting=openingGreeting(),completed=history.filter(t=>t.status==='completed');
  for(const turn of completed){
    if(turn.user_text||turn.photos?.length){separator(turn.created_at);const shown=message(turn.user_text,turn.created_at,{user:true});readReceipt(shown);photoHistory(shown.content.parentNode,turn.photos,async id=>{turn.photos=turn.photos.filter(p=>p.id!==id);});}
    if(turn.assistant_text){
      const firstGreeting=takeOpeningGreeting(turn,greeting,turn===completed[0]);
      separator(turn.assistant_at||turn.created_at);
      message(turn.assistant_text,turn.assistant_at||turn.created_at,{expression:turn.expression||'neutral',proactive:turn.kind==='proactive',turnId:turn.id,selfForming:turn.self_forming,selfFormingTarget:turn.self_forming_target,requestNotices:turn.request_notices,dayNotices:turn.day_notices,animate:firstGreeting,live:firstGreeting,autoplay:firstGreeting,greeting:firstGreeting});
    }
  }
  band=chatBand($('content'),partner.name,look.expressions,latestExpression()||'neutral',voiceAutoplayToggle());if(!isRemoteClient())newsEntries('talk');
  if(!completed.length){separator(new Date().toISOString());}
  if(!completed.some(t=>t.user_text))$('screen').append(node('p','今日のことでも、ふと思ったことでも。ひとことから話してみてください。','hint'));
}
const isTouch=()=>Boolean(window.matchMedia?.('(pointer: coarse)').matches);
const onTalk=()=>(location.hash||'#talk')==='#talk';
const nearTalkEnd=()=>document.documentElement.scrollHeight-window.innerHeight-window.scrollY<180;
function scrollResidentTurn(){
  if(pendingResidentTurn==null)return false;
  const target=[...document.querySelectorAll('[data-turn-id]')].find(e=>e.dataset.turnId===String(pendingResidentTurn));
  if(!target)return false;
  pendingResidentTurn=null;target.scrollIntoView?.({block:'center'});return true;
}
function scrollEnd(){
  if(!onTalk()||scrollResidentTurn())return;
  window.scrollTo({top:document.documentElement.scrollHeight,behavior:'instant'});
}
window.visualViewport?.addEventListener('resize',()=>{if((location.hash||'#talk')==='#talk'&&document.documentElement.scrollHeight-window.innerHeight-window.scrollY<220)scrollEnd();});
function refreshShareInvite(){
  if(isRemoteClient())return;
  const version=viewVersion,cid=partner?.id;
  void startShareNotice($('composer'),{active:()=>version===viewVersion&&cid===partner?.id&&(location.hash||'#talk')==='#talk'});
}
function updateSendButton(){$('send').disabled=busy||mic.active||attachments.adjusting;}
function setBusy(value){busy=value;attachments.setBusy(value);mic.setBusy(value);updateSendButton();$('message').disabled=value;$('send-status').textContent=value?'':'Enter で送る · Shift + Enter で改行';}
async function loadConversation(signal) {
  const sessions=await api('/api/sessions',undefined,'GET',signal);
  const histories=await Promise.all(sessions.map(s=>api(`/api/sessions/${s.id}/turns`,undefined,'GET',signal)));
  return {history:histories.flat().sort((a,b)=>a.created_at.localeCompare(b.created_at)||a.id-b.id),
    session:sessions[0]||await api('/api/sessions',{},'POST',signal)};
}
const latestExpression=()=>history.findLast(t=>t.assistant_text&&t.status==='completed')?.expression;
const historySignature=turns=>JSON.stringify(turns.map(t=>[
  t.id,t.status,t.kind,t.user_text,t.assistant_text,t.created_at,t.assistant_at,t.expression,
  (t.photos||[]).map(p=>[p.id,p.width,p.height,p.description]),!!t.self_forming,t.self_forming_target||'',t.request_notices||[],t.day_notices||[],
]));
async function refreshTalkBand(){
  if(!band||!onTalk())return;
  const ownBand=band,request=++bandRequest;
  const note=await api('/api/note');
  if(band!==ownBand||request!==bandRequest||!onTalk())return;
  ownBand.summary(note.status_line);
  if(!latestExpression())ownBand.expression(note.current_expression||'neutral');
}
// The input unlocks on the reply event. Late stream events still update that reply.
const canSyncTalk=()=>ready&&!busy&&!activeSends&&!mic.active&&!openingWait&&onTalk();
function syncTalk({force=false}={}){
  if(!canSyncTalk())return;
  if(syncInFlight){
    const {version,promise}=syncInFlight;
    return force&&version!==viewVersion?promise.then(()=>syncTalk({force})):promise;
  }
  const now=performance.now();
  if(!force&&now-lastSync<2000)return;
  lastSync=now;
  const version=viewVersion, sequence=sendSequence, before=historySignature(history);
  const current=()=>version===viewVersion&&sequence===sendSequence&&canSyncTalk();
  const promise=loadConversation().then(latest=>{
    if(!current()||before!==historySignature(history))return;
    session=latest.session;
    if(before===historySignature(latest.history))return;
    const follow=nearTalkEnd();
    history=latest.history;renderHistory();
    if(follow)scrollEnd();
  }).catch(()=>{}).then(()=>{
    if(current())return refreshTalkBand().catch(()=>{});
  }).finally(()=>{syncInFlight=null;});
  syncInFlight={version,promise};
  return promise;
}
async function resumeResidentTalk({scrollOnMissing=false}={}){
  if(location.hash&&location.hash!=='#talk'){location.hash='#talk';return;}
  if(pendingResidentFocus){pendingResidentFocus=false;$('message').focus();}
  await syncTalk({force:true});
  if(onTalk()&&pendingResidentTurn!=null&&!scrollResidentTurn()&&scrollOnMissing)scrollEnd();
}
function preloadLook(){
  if(preloadedLook||typeof Image!=='function')return;
  preloadedLook=true;
  for(const slot of (look.expressions||[]).slice(0,8)){
    const img=new Image();img.decoding='async';img.fetchPriority='low';img.src=lookAsset(slot,partner.id);
  }
}
function readReceipt(shown,{animate=false}={}){
  if(!shown||shown.article.querySelector('.read-receipt'))return;
  shown.article.querySelector('.message-meta').append(node('small','既読',animate?'read-receipt arrive':'read-receipt'));
}
function paintWaiting(own,state){
  const follow=document.documentElement.scrollHeight-window.innerHeight-window.scrollY<180;
  if(own.shownUser){own.shownUser.article.hidden=!state.user;if(state.read)readReceipt(own.shownUser,{animate:true});}
  if(state.typing&&!state.done&&$('messages')){
    if(!own.pending?.article.isConnected)own.pending=message('',new Date().toISOString(),{thinking:true,expression:'thinking'});
  }else own.pending?.article.remove();
  if(follow)scrollEnd();
}
function beginWaiting(own,cfg=display){own.presentation=waitingPresentation(cfg,{paint:state=>paintWaiting(own,state)});}
async function opening(background=false) {
  if(busy||sendSequence>0)return;
  const own={text:`${partner.name}が考えています…`,sequence:sendSequence};openingWait=own;
  let refreshGreeting=false;
  beginWaiting(own,{...display,delay_user:false});
  try {
    const result=await api('/api/proactive/opening',{session_id:session.id,after_turn_id:Math.max(0,...history.map(t=>t.id)),...(background?{background:true}:{})});
    own.presentation.finish();
    if(openingWait!==own||own.sequence!==sendSequence)return;
    const greeting=openingGreeting();
    if(result.speak){
      const firstGreeting=onTalk()&&takeOpeningGreeting({kind:'proactive',id:result.turn_id,session_id:session.id},greeting,!history.length);
      await proactiveReply(result,{notify:background,greeting:firstGreeting});
    }else{
      // A greeting may have committed between reading history and requesting our opening.
      refreshGreeting=!history.length&&!!greeting&&(greeting.turn_id!=null||greeting.session_id===session.id);
    }
    return result;
  }catch(e){own.presentation.finish();if(openingWait===own)report(e);}finally{
    void refreshFailures();if(openingWait===own)openingWait=null;
    if(refreshGreeting)void syncTalk({force:true});
    scrollEnd();
  }
}
async function proactiveReply(result,{notify=true,greeting=false}={}){
  const turn={...result,id:result.turn_id,session_id:session.id,created_at:result.assistant_at,kind:'proactive',status:'completed',user_text:''};
  if(history.some(t=>t.id===turn.id))return;
  history.push(turn);
  if($('messages')){separator(result.assistant_at);message(result.assistant_text,result.assistant_at,{expression:result.expression,proactive:true,animate:true,turnId:result.turn_id,autoplay:true,live:true,greeting});scrollEnd();}
  void refreshTalkBand().catch(()=>{});
  if(notify)await notifyResident(partner,result,session.id);
}
function waitForRecoveryWake(includeNetwork=false){
  return new Promise(resolve=>{
    function wake(event){
      if(document.visibilityState==='hidden'&&event.type!=='awalia-remote-auth-required')return;
      document.removeEventListener('visibilitychange',wake);
      window.removeEventListener('online',wake);
      window.removeEventListener('focus',wake);
      window.removeEventListener('awalia-remote-auth-required',wake);
      resolve();
    }
    document.addEventListener('visibilitychange',wake);
    window.addEventListener('awalia-remote-auth-required',wake);
    if(includeNetwork){window.addEventListener('online',wake);window.addEventListener('focus',wake);}
  });
}
const recoveryWindow=90000;
async function recoverSend(requestSession,requestId,authVersion){
  const path=`/api/sessions/${encodeURIComponent(requestSession)}/requests/${encodeURIComponent(requestId)}`;
  let deadline=performance.now()+recoveryWindow,completed=false;
  while(authVersion===remoteAuthVersion){
    if(document.visibilityState==='hidden'){
      await waitForRecoveryWake();
      deadline=performance.now()+recoveryWindow;
    }
    if(authVersion!==remoteAuthVersion)return;
    try{
      const signal=AbortSignal.timeout(Math.max(1,Math.min(5000,Math.ceil(deadline-performance.now()))));
      if(!completed){
        const result=await api(path,undefined,'GET',signal);
        if(result.status==='failed'||result.status==='unknown')return result;
        completed=result.status==='completed';
      }
      if(completed&&document.visibilityState!=='hidden')return {status:'completed',...await loadConversation(signal)};
    }catch{/* The phone may still be reconnecting to the host. */}
    if(authVersion!==remoteAuthVersion)return;
    const remaining=deadline-performance.now();
    if(remaining>0)await new Promise(resolve=>setTimeout(resolve,Math.min(1500,remaining)));
    if(performance.now()>=deadline){
      // Leave an unconfirmed send pending and stop polling until the connection or view resumes.
      await waitForRecoveryWake(true);
      deadline=performance.now()+recoveryWindow;
    }
  }
}
async function send(e) {
  e.preventDefault();if(!ready||busy||mic.active||attachments.adjusting||!session)return;const text=$('message').value.trim();if(!text&&!attachments.count)return;
  openingWait?.presentation.finish();openingWait=null;
  stopVoice();$('error').hidden=true;const at=new Date().toISOString();separator(at);const shownUser=message(text,at,{user:true,animate:true});$('screen').querySelector('.hint')?.remove();$('message').value='';resizeMessage();if(isTouch())$('message').blur();
  // Text and photos leave the input together and appear in your bubble together; a failure puts both back.
  const taken=attachments.take(),sending=sendingPhotos(shownUser.content.parentNode,taken);setBusy(true);
  const requestStarted=performance.now(), requestSession=session.id, requestPartner=partner.id, requestSequence=++sendSequence;
  const authVersion=remoteAuthVersion;
  const requestId=Array.from(crypto.getRandomValues(new Uint8Array(16)),byte=>byte.toString(16).padStart(2,'0')).join('');
  activeSends++;
  const ownWaiting={userText:text,userAt:at,shownUser};waiting=ownWaiting;beginWaiting(ownWaiting);scrollEnd();
  let reply=false,submitted=false,serverError=false,reader;
  try{
    const photos=await attachments.payload(taken);
    if(authVersion!==remoteAuthVersion)return;
    submitted=true;
    const response=await fetch(scoped(`/api/sessions/${requestSession}/messages/stream`),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({content:text,request_id:requestId,...(photos.length?{photos}:{})})});
    if(!response.ok){serverError=true;throw apiError(await response.json().catch(()=>({})));}
    reader=response.body.getReader();const decoder=new TextDecoder();let buffer='';
    function event(frame){
      if(authVersion!==remoteAuthVersion||session?.id!==requestSession||partner.id!==requestPartner)return;
      const follow=document.documentElement.scrollHeight-window.innerHeight-window.scrollY<180;
      const lines=frame.split('\n'),type=lines.find(line=>line.startsWith('event:'))?.slice(6).trim();
      if(type==='error')serverError=true;
      const data=JSON.parse(lines.filter(line=>line.startsWith('data:')).map(line=>line.slice(5).trimStart()).join('\n'));
      // Only a checked reply event may supply visible assistant text.
      if(type==='error')throw apiError(data);
      if(type==='llm_failures')showFailures(data.notices);
      if(type==='reply'){reply=true;ownWaiting.replied=true;ownWaiting.presentation.finish(true);const turn={...data,id:data.turn_id,user_text:text,created_at:at,status:'completed',kind:'conversation'};history.push(turn);sending?.remove();attachments.release(taken);photoHistory(ownWaiting.shownUser.content.parentNode,data.photos,async id=>{turn.photos=turn.photos.filter(p=>p.id!==id);});if($('messages')){separator(data.assistant_at);message(data.assistant_text,data.assistant_at,{expression:data.expression,animate:true,turnId:data.turn_id,autoplay:true,live:true,pending:data.expression_pending});}}
      if(type==='reply'){const shown=performance.now()-requestStarted;setBusy(false);if(waiting===ownWaiting)waiting=null;window.cbsLatency??=new Map();window.cbsLatency.set(data.turn_id,{reply_shown_ms:shown,input_enabled_ms:performance.now()-requestStarted});try{window.sessionStorage.setItem(`cbs.latency.${data.turn_id}`,JSON.stringify(window.cbsLatency.get(data.turn_id)));}catch{/* Optional telemetry must not interrupt the reply stream. */}if(!$('composer').hidden&&!isTouch())$('message').focus();}
      if(type==='expression'){
        const turn=history.find(t=>t.id===data.turn_id),wasPending=turn?.expression_pending;if(turn){turn.expression=data.expression;turn.expression_pending=false;}
        const article=[...document.querySelectorAll('[data-turn-id]')].find(e=>e.dataset.turnId===String(data.turn_id));
        article?.querySelector('.face')?.replaceWith(face(partner.name,data.expression,look.expressions));
        if(history.filter(t=>t.assistant_text&&t.status==='completed').at(-1)?.id===data.turn_id)band?.expression(data.expression);
        if(wasPending&&requestSequence===sendSequence&&!mic.active)autoplayTurn(data.turn_id);
      }
      if(type==='important_days'){
        const turn=history.find(t=>t.id===data.turn_id);if(turn)turn.day_notices=data.notices;
        dayNotice([...document.querySelectorAll('[data-turn-id]')].find(e=>e.dataset.turnId===String(data.turn_id)),data.notices);
      }
      if(type==='partner_requests'){
        const turn=history.find(t=>t.id===data.turn_id);if(turn)turn.request_notices=data.notices;
        requestNotice([...document.querySelectorAll('[data-turn-id]')].find(e=>e.dataset.turnId===String(data.turn_id)),data.notices);
      }
      if(type==='self_forming'){
        const turn=history.find(t=>t.id===data.turn_id);if(turn){turn.self_forming=true;turn.self_forming_target=data.target;}
        formingNotice([...document.querySelectorAll('[data-turn-id]')].find(e=>e.dataset.turnId===String(data.turn_id)),data.target);
      }
      if(type==='cost_notice'&&!isRemoteClient())showCostNotice($('messages')||$('screen'),data);
      if(follow)scrollEnd();
    }
    while(true){const {value,done}=await reader.read();buffer+=decoder.decode(value||new Uint8Array(),{stream:!done}).replaceAll('\r\n','\n');let split;while((split=buffer.indexOf('\n\n'))!==-1){const frame=buffer.slice(0,split);buffer=buffer.slice(split+2);if(frame.startsWith('event:'))event(frame);}if(done)break;}
    if(!reply)throw new Error('接続が途切れました。会話を読み直してください。');
  }catch(error){
    void reader?.cancel().catch(()=>{});
    if(authVersion!==remoteAuthVersion)return;
    if(!reply&&submitted&&!serverError){
      const recovered=await recoverSend(requestSession,requestId,authVersion);
      if(authVersion!==remoteAuthVersion)return;
      if(recovered.status==='completed'){
        reply=ownWaiting.replied=true;
        ownWaiting.presentation.finish(true);
        sending?.remove();attachments.release(taken);
        if(partner?.id===requestPartner){({history,session}=recovered);if(onTalk())renderHistory();}
        return;
      }
      error=recovered.status==='failed'
        ? apiError(recovered.error||{})
        : new Error('接続が途切れました。会話を読み直してください。');
    }
    ownWaiting.presentation.finish(reply);
    if(requestSequence===sendSequence)report(error);
    if(!reply){ownWaiting.shownUser?.article.remove();$('message').value=text;resizeMessage();sending?.remove();attachments.restore(taken);}
  }
  finally{
    if(authVersion!==remoteAuthVersion){if(!reply)attachments.release(taken);}
    else{
      void refreshFailures();
      if(reply)refreshShareInvite();
      if(waiting===ownWaiting){waiting=null;setBusy(false);}
      if(!reply){
        try{
          const latest=await loadConversation();
          if(authVersion===remoteAuthVersion){({history,session}=latest);if(onTalk()){refreshShareInvite();renderHistory();}}
        }catch(error){report(error);}
      }
      if(authVersion===remoteAuthVersion){
        activeSends--;
        void refreshTalkBand().catch(()=>{});
        scrollEnd();
        if(!$('composer').hidden&&!isTouch())$('message').focus();
      }
    }
  }
}
const NOTE_TIME_SUFFIX='の時間';
const noteHashes=['#note','#note/partner','#note/diary','#note/user'];
const isNoteTarget=hash=>/^#note\/(?:scene-\d+|trait-.+|forming)$/.test(hash);
const noteTabIndex=hash=>isNoteTarget(hash)?1:Math.max(0,noteHashes.indexOf(hash));
const noteTitles=name=>[`${name}${NOTE_TIME_SUFFIX}`,`${name}のこと`,'ふたりのこと','あなたのこと'];
const noteSubtitles=name=>[`${name}がひとりで過ごした時間や、ふとこぼれたこと。`,
  `${name||'あなたのパートナー'}を知っていく、ひとつの手帖。`,'話したことも、交わした言葉も、ふたりのあわいに。',`${name}が話しながら分かってきた、あなたのこと。`];

async function noteScreen(parent,version) {
  const [note,noteLook]=await Promise.all([api('/api/note'),api('/api/look')]);
  if(version!==viewVersion)return;
  look=noteLook;setLookVersion(partner.id,look.version);
  const tabs=node('div',undefined,'row note-tabs');tabs.setAttribute('role','tablist');tabs.setAttribute('aria-label','ノートの種類');const content=node('div',undefined,'set');content.id='notebook-panel';content.setAttribute('role','tabpanel');parent.append(tabs,content);
  const buttons=[],factView={public:5,private:5,privateOpen:false},readOnly=isRemoteClient();
  let active,timelinePage;
  async function show(which){
    active=which;
    for(const [i,b]of buttons.entries()){b.setAttribute('aria-selected',String(i===which));b.tabIndex=i===which?0:-1;}
    content.setAttribute('aria-labelledby',`notebook-tab-${which}`);
    $('heading').textContent=noteTitles(note.name)[which];
    $('subtitle').textContent=noteSubtitles(note.name)[which];
    if(which===0){
      if(!timelinePage){timelinePage=node('div',undefined,'set');partnerTimeline(timelinePage,note,noteLook);}
      if(content.firstChild!==timelinePage)content.replaceChildren(timelinePage);
      return;
    }
    const page=node('div',undefined,'set');content.replaceChildren(page);
    const refresh=async()=>{
      Object.assign(note,await api('/api/note'));
      timelinePage=null;
      if(version===viewVersion&&active===which)await show(which);
    };
    if(which===1)haruNote(page,note,noteLook,refresh,{readOnly});
    else if(which===2)await diaryScreen(page,note,refresh,{readOnly});
    else await knowingScreen(page,note.knowing||{understandings:[],facts:[],stopped:false},note.name,refresh,{factView,readOnly});
  }
  function activate(which){
    if(location.hash!==noteHashes[which])window.history.pushState(null,'',noteHashes[which]);
    if(which!==active)return show(which);
  }
  for(const [i,title]of noteTitles(note.name).entries()){
    const button=node('button',title,'btn');button.type='button';button.id=`notebook-tab-${i}`;button.setAttribute('role','tab');button.setAttribute('aria-controls',content.id);button.onclick=()=>activate(i);
    button.onkeydown=e=>{
      if(!['ArrowLeft','ArrowRight','Home','End'].includes(e.key))return;
      e.preventDefault();
      const count=buttons.length,step=e.key==='ArrowRight'?1:-1;
      const next=e.key==='Home'?0:e.key==='End'?count-1:(i+step+count)%count;
      buttons[next].focus();
      void activate(next);
    };
    buttons.push(button);tabs.append(button);
  }
  await show(noteTabIndex(location.hash));
}
function haruNote(parent,note,look,refresh,{readOnly}) {
  partnerHeader(parent,note,look,{readOnly});
  parent.append(node('p','会話のなかで、ふと教えてくれたこと。自然な人となりを、少しずつ書き留めています。','muted'));
  const {books=[],interests=[],past=[]}=note;
  const empty=!note.life_details?.length&&!note.self_traits?.length&&!note.self_forming?.length&&!books.length&&!note.now_summary&&!interests.length&&!past.length&&!note.aspects?.beliefs?.length&&!note.aspects?.communication?.length;
  const showEmpty=isNoteTarget(location.hash);
  if(empty)parent.append(node('p',`まだ、白いページです。話していくうちに、${note.name||'あなたのパートナー'}のことが少しずつここに残っていきます。`,'note-closing'));
  if(empty&&!note.aspects&&!showEmpty)return;
  const list=node('div',undefined,'note-list');parent.append(list);
  lifeDetails(list,note.life_details,refresh,{readOnly});
  if(note.aspects)noteAspects(list,note.aspects,refresh,{readOnly});
  if(empty){partnerNote(list,note,{showEmpty});return;}
  if(note.now_summary){const c=node('section',undefined,'card');c.append(node('h3','今の様子'),node('p',note.now_summary));list.append(c);}
  if(books.length){const c=node('section',undefined,'card');c.append(node('h3','読んでいる本'));for(const b of books)c.append(node('p',`${b.title} / ${b.author}`),node('p',`${b.read_count} / ${b.chunk_count} 区切り${b.finished_at?'・読了':''}`,'small muted'));list.append(c);}
  if(interests.length){const c=node('section',undefined,'card');c.append(node('h3','好きなこと、気になること'));const items=node('ul',undefined,'interest-list');c.append(items);for(const i of interests){const item=node('li');item.append(node('span',i.topic));if(i.new)item.append(node('span','NEW','badge note-new'));if(i.detail&&i.detail!==i.topic)item.append(node('p',i.detail,'small muted'));items.append(item);}list.append(c);}
  partnerNote(list,note,{showEmpty});
  if(past.length){const c=node('section',undefined,'card');c.append(node('h3','教えてくれた昔の話'));for(const text of past)c.append(node('p',text));list.append(c);}
  parent.append(node('p',note.has_undisclosed_past?'まだ知らないことも、きっと。話していくうちに、少しずつ。':'この先も、少しずつページが増えていきます。','note-closing'));
}
async function view() {
  if(navigating)return;
  navigating=true;
  const targetHash=location.hash,previousHash=settingsHash();
  try{if(previousHash&&previousHash!==targetHash){window.history.replaceState(null,'',previousHash);if(!await leaveSettings())return;window.history.replaceState(null,'',targetHash);}}finally{navigating=false;}
  clearSettingsNavigation();
  if(!ready)return;for(const cancel of bubbleCancels)cancel();bubbleCancels=[];mic.cancel();stopVoice();
  const version=++viewVersion,remote=isRemoteClient();let tab=(location.hash.slice(1)||'talk').split('/')[0];
  if(remote&&tab==='news'){window.history.replaceState(null,'','#talk');tab='talk';}
  if(!['talk','note','settings','news'].includes(tab))tab='talk';
  shell(tab,partner.name);if(!remote){newsEntries(tab);void refreshNews();}
  $('content').querySelector('.chat-band')?.remove();band=null;const heading=$('heading').closest('header');if(heading)heading.hidden=tab==='talk';
  const noteTab=noteTabIndex(location.hash);
  $('heading').textContent=tab==='talk'?`${partner.name}と話す`:tab==='note'?noteTitles(partner.name)[noteTab]:tab==='news'?'お知らせ':remote?'この端末の設定':'設定';$('subtitle').textContent=tab==='talk'?'日々のことを、気兼ねなく。':tab==='note'?noteSubtitles(partner.name)[noteTab]:'';
  $('composer').hidden=tab!=='talk';$('content').classList.toggle('chat-col',tab==='talk');
  if(tab!=='talk'||remote)$('composer').querySelector('.engine-update-banner')?.remove();
  // In a long chat the page top is far away; keep failure text beside the input instead.
  if(tab==='talk')$('composer').prepend($('llm-failures'),$('error'));else $('screen').before($('llm-failures'),$('error'));$('screen').replaceChildren();$('error').hidden=true;if($('llm-failures'))$('llm-failures').hidden=true;void refreshFailures();
  if(tab==='talk'){
    const cfg=await api(remote?'/api/remote/client-config':'/api/settings');if(version!==viewVersion)return;
    display={...displayDefaults,...cfg.display};configureVoice(cfg.tts);attachments.configure(cfg.photos);mic.configure(cfg.stt_status);notifyForming=cfg.early?.notify??true;
    preloadLook();refreshShareInvite();renderHistory();
    void refreshTalkBand().catch(()=>{});
    if(!remote){
      void checkEngineUpdateNotice($('composer'),{active:()=>version===viewVersion&&onTalk()});
      void checkCostNotice($('messages'),cfg);void checkMentionNotice(partner?.name);
    }
    if(busy&&waiting&&!waiting.replied){
      if(waiting.shownUser){separator(waiting.userAt);waiting.shownUser=message(waiting.userText,waiting.userAt,{user:true});if(waiting.presentation.state.read)readReceipt(waiting.shownUser);$('screen').querySelector('.hint')?.remove();}
      waiting.presentation.paint();
    }
    if(openingWait)openingWait.presentation.paint();
    if(pendingResidentTurn==null)scrollEnd();
    if(pendingResidentTurn!=null||pendingResidentFocus)void resumeResidentTalk({scrollOnMissing:true});
    return;
  }
  const detached=node('div',undefined,'set');
  try{
    if(tab==='settings'&&remote){remoteClientSettings(detached,requestRemoteAccess);$('screen').append(detached);window.scrollTo(0,0);return;}
    const markRead=await (tab==='news'?newsScreen(detached):tab==='note'?noteScreen(detached,version):settingsScreen(detached,partner.name));
    if(version!==viewVersion)return;
    $('screen').append(detached);
    if(tab==='news')await markRead();
    if(tab==='settings'&&settingsRoute(location.hash)==='relationship'){
      const target=$(/days/.test(location.hash)?'partner-days':'partner-requests');target?.focus({preventScroll:true});target?.scrollIntoView?.({block:'start'});
      return;
    }
    if(tab==='note'&&focusNoteTarget(location.hash))return;
  }catch(e){if(version===viewVersion)report(e);}
  if(version===viewVersion)window.scrollTo(0,0);
}
for(const [id,label,symbol]of [['photo-add','写真を添える','photo'],['mic','マイクで話す','mic'],['send','送る','send']]){const b=$(id);b.setAttribute('aria-label',label);b.classList.add('icon-button');b.replaceChildren(icon(symbol));}
function resizeMessage(){const e=$('message');e.style.height='auto';const line=parseFloat(window.getComputedStyle(e).lineHeight)||30;e.style.height=`${Math.min(e.scrollHeight,line*6+16)}px`;}
$('message').addEventListener('input',resizeMessage);
window.addEventListener('resize',resizeMessage);
$('composer').addEventListener('submit',send);
$('message').addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing&&e.keyCode!==229&&!isTouch()){e.preventDefault();$('composer').requestSubmit();}});
window.addEventListener('hashchange',()=>{void view().catch(report);});
// Failure text in the dock makes it taller; keep the last message clear of it.
if(window.ResizeObserver)new ResizeObserver(()=>{
  const end=document.documentElement.scrollHeight-window.innerHeight-window.scrollY<180;
  // Measure from the dock's top so a phone's bottom tab bar is included.
  $('content').style.paddingBottom=$('composer').hidden?'':`${window.innerHeight-$('composer').getBoundingClientRect().top+40}px`;
  if(end)window.scrollTo(0,document.documentElement.scrollHeight);
}).observe($('composer'));
const failurePoll=setInterval(()=>{if(ready&&!document.hidden)void refreshFailures();},10000);
failurePoll.unref?.();
window.addEventListener('focus',()=>{if(ready){void refreshFailures();if(!isRemoteClient())void refreshNews();void syncTalk();}});
document.addEventListener('visibilitychange',()=>{if(!document.hidden&&ready)void syncTalk();});
const newsPoll=setInterval(()=>{if(ready&&!document.hidden&&!isRemoteClient())void refreshNews();},60000);newsPoll.unref?.();
// The one-time restore notice waits for the chat screen: after a restore without keys the
// 「はじめに」 setup comes first, and its "open settings" link would not lead anywhere there.
let restoreNoticePending=true;
async function restoreNoticeOnTalk(){
  const tab=(location.hash.slice(1)||'talk').split('/')[0];
  if(isRemoteClient()||!restoreNoticePending||!ready||['note','settings','news'].includes(tab))return;
  restoreNoticePending=false;
  const {showRestoreNotice}=await import('./restore.js');await showRestoreNotice();
}
window.addEventListener('hashchange',()=>{void restoreNoticeOnTalk().catch(()=>{});});
function lockRemote(){
  ready=false;remoteAuthVersion++;viewVersion++;
  clearSettingsNavigation();
  for(const dialog of document.querySelectorAll('dialog[open]'))dialog.dispatchEvent(new window.Event('cancel',{cancelable:true}));
  for(const cancel of bubbleCancels)cancel();bubbleCancels=[];
  waiting?.presentation.finish();waiting=null;
  stopVoice();mic.cancel();attachments.configure();setBusy(false);
  activeSends=0;history=[];session=partner=look=band=null;preloadedLook=false;
  $('menu').hidden=true;$('menu').replaceChildren();$('composer').hidden=true;
  $('composer').querySelector('.engine-update-banner')?.remove();
  $('message').value='';$('message').placeholder='';resizeMessage();
  $('content').querySelector('.chat-band')?.remove();$('content').classList.remove('chat-col');
  $('content').closest('.app').classList.add('remote-locked');
  $('heading').closest('header').hidden=true;$('heading').textContent='';$('subtitle').textContent='';
  for(const id of ['error','llm-failures']){$(id).replaceChildren();$(id).hidden=true;}
}
async function requestRemoteAccess(){
  if(remoteCheck)return;
  lockRemote();
  const version=remoteAuthVersion;
  const connect=()=>{window.history.replaceState(null,'','#talk');return requestRemoteAccess();};
  remoteApproval($('screen'),{checking:true},requestRemoteAccess,connect);
  remoteCheck=api('/api/remote/status').catch(()=>null);
  const state=await remoteCheck;remoteCheck=null;
  if(state?.approved===true){
    try{await openApp(version);return;}
    catch(error){
      if(version!==remoteAuthVersion)return;
      lockRemote();
      remoteApproval($('screen'),{error:error.message},requestRemoteAccess,connect);return;
    }
  }
  remoteApproval($('screen'),state,requestRemoteAccess,connect);
}
window.addEventListener('awalia-remote-auth-required',()=>{
  document.documentElement.setAttribute('data-remote-client','');
  void requestRemoteAccess();
});

async function openApp(authVersion=remoteAuthVersion){
  const remote=isRemoteClient();
  let selected=(await api('/api/partner')).partner;
  if(authVersion!==remoteAuthVersion)return;
  if(!selected&&partnerId){selectPartner('');selected=(await api('/api/partner')).partner;}
  if(authVersion!==remoteAuthVersion)return;
  if(!selected){
    if(remote)throw new Error('PC の Awalia でパートナーを迎えてから、もう一度お試しください。');
    selectPartner('');location.replace('/wizard'+location.search);return;
  }
  partner=selected;
  if(!remote&&!location.hash.startsWith('#settings')&&await connectionGate($('screen'))){shell('settings',partner.name);$('composer').hidden=true;return;}
  selectPartner(partner.id);
  const nextLook=await api('/api/look');
  if(authVersion!==remoteAuthVersion)return;
  const conversation=await loadConversation();
  if(authVersion!==remoteAuthVersion)return;
  look=nextLook;({history,session}=conversation);
  setLookVersion(partner.id,look.version);$('message').placeholder=`${partner.name}に話しかける…`;
  $('content').closest('.app').classList.remove('remote-locked');$('menu').hidden=false;
  ready=true;await view();
  if(remote)return;
  void restoreNoticeOnTalk().catch(()=>{});await markResidentReady();
  await startResident({opening,settings:()=>api('/api/settings'),busy:()=>busy||mic.active||!!openingWait,
    habit:()=>api('/api/proactive/habit',{session_id:session.id,after_turn_id:Math.max(0,...history.map(t=>t.id))}),
    idle:()=>api('/api/proactive/idle',{session_id:session.id,after_turn_id:Math.max(0,...history.map(t=>t.id))}),
    onReply:proactiveReply,
    onOpen:async target=>{
      if(target.characterId!==partner.id)return;
      pendingResidentTurn=target.turnId;
      await resumeResidentTalk();
    },onFocus:async()=>{
      pendingResidentFocus=true;
      await resumeResidentTalk();
    },onError:report});
}
if(isRemoteClient())void requestRemoteAccess();
else void openApp().catch(report);
