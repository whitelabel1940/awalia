import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';

const require=createRequire(import.meta.url),{JSDOM}=require('../.tmp/m9b_dom/node_modules/jsdom');
const html=readFileSync(new URL('../cbs/web/static/index.html',import.meta.url),'utf8');
const dom=new JSDOM(html,{url:'https://awalia.example.ts.net/#talk',pretendToBeVisual:true});
for(const key of ['window','document','location','localStorage','FileReader'])globalThis[key]=dom.window[key];
window.scrollTo=()=>{};
const $=id=>document.getElementById(id);
const tick=async()=>{for(let i=0;i<20;i++)await new Promise(resolve=>setImmediate(resolve));};
const json=(body,status=200)=>new Response(JSON.stringify(body),{status,headers:{'Content-Type':'application/json'}});

const {isRemoteClient,startResident}=await import('../cbs/web/static/resident.js');
const originalLocation=globalThis.location;
for(const host of ['',undefined,'127.0.0.1','LOCALHOST','::1','[::1]']){
  globalThis.location={hostname:host};
  assert.equal(isRemoteClient(),false,String(host));
}
delete globalThis.location;
assert.equal(isRemoteClient(),false);
for(const host of ['awalia.example.ts.net','192.168.0.2','100.80.4.3','[fd7a:115c:a1e0::4]']){
  globalThis.location={hostname:host};
  assert.equal(isRemoteClient(),true,host);
}
globalThis.location=originalLocation;
window.__TAURI__={core:{invoke(){}}};
assert.equal(isRemoteClient(),false);
delete window.__TAURI__;

const timers=new Map(),realTimeout=globalThis.setTimeout,realClear=globalThis.clearTimeout;
globalThis.setTimeout=(fn,ms,...args)=>{
  if(ms!==1500&&ms!==180000)return realTimeout(fn,ms,...args);
  const id=Symbol();timers.set(id,{ms,run:()=>fn(...args)});return id;
};
globalThis.clearTimeout=id=>{if(!timers.delete(id))realClear(id);};
async function fire(ms){
  const next=[...timers].find(([,timer])=>timer.ms===ms);
  assert(next,`timer ${ms}`);
  timers.delete(next[0]);await next[1].run();await tick();
}

let openings=0,habits=0,settings=0;
const residentArgs={
  opening:async()=>{openings++;},settings:async()=>{settings++;return {days:{has_habits:true}};},
  habit:async()=>{habits++;return {speak:false};},busy:()=>false,onError:error=>{throw error;},
};
for(let i=0;i<2;i++)(await startResident(residentArgs))();
window.dispatchEvent(new window.Event('habits-changed'));
assert.deepEqual([openings,habits,settings,timers.size],[0,0,0,0]);
dom.reconfigure({url:'http://localhost/#talk'});
const stopLocal=await startResident(residentArgs);
assert.equal(openings,1);await fire(180000);assert.equal(habits,1);stopLocal();
assert.equal(timers.size,0);
dom.reconfigure({url:'https://awalia.example.ts.net/#talk'});

const calls=[],sounds=[],saved=[],statusPlan=[];
const cfg={ai_ready:true,connection_verified:true,tts:{enabled:true,autoplay:true,autoplay_proactive:true,engine:'external'},
  photos:{enabled:true,max_count:4,max_bytes:1024,notice_seen:false},days:{has_habits:true}};
let stream,postMode='stream',hidden=false;
Object.defineProperties(document,{
  hidden:{get:()=>hidden},
  visibilityState:{get:()=>hidden?'hidden':'visible'},
});
function setHidden(value){
  hidden=value;
  document.dispatchEvent(new window.Event('visibilitychange'));
}

globalThis.Audio=class{
  constructor(){sounds.push(this);}
  async play(){this.paused=false;}
  pause(){this.paused=true;}
};
globalThis.fetch=async(path,options={})=>{
  const url=new URL(path,location.href),route=url.pathname,body=options.body?JSON.parse(options.body):null;
  calls.push({route,body,character:url.searchParams.get('character_id'),method:options.method});
  if(route==='/api/partner')return json({partner:{id:'yuki',name:'ユキ'}});
  if(route==='/api/remote/status')return json({remote:true,enabled:true,approved:true});
  if(route==='/api/remote/client-config')return json(cfg);
  if(route==='/api/look')return json({expressions:[]});
  if(route==='/api/sessions')return json([{id:'session'}]);
  if(route==='/api/sessions/session/turns')return json(saved);
  if(route==='/api/note')return json({status_line:'ひと息ついているところ'});
  if(route==='/api/llm/failures')return json({notices:[]});
  if(route==='/api/voice')return json({voice:{mode:'design'}});
  if(route.endsWith('/audio/stream'))return new Response(new Blob(['wav'],{type:'audio/wav'}));
  if(route.endsWith('/messages/stream')){
    if(postMode==='offline')throw new TypeError('offline');
    if(postMode==='http-error')return json({detail:'明示的な HTTP エラー'},422);
    return new Response(new ReadableStream({start(controller){stream=controller;}}));
  }
  if(route.startsWith('/api/sessions/session/requests/')){
    const next=statusPlan.shift();
    assert(next,'unexpected recovery lookup');
    if(next instanceof Error)throw next;
    return json(next);
  }
  throw new Error(`Unexpected offline endpoint ${route}`);
};

const assets=new Map(),revoked=[];
let assetId=0;
URL.createObjectURL=file=>{const url=`blob:mb1-${++assetId}`;assets.set(url,file);return url;};
URL.revokeObjectURL=url=>revoked.push(url);
await import('../cbs/web/static/user.js');await tick();
assert(!calls.some(({route})=>route.startsWith('/api/proactive/')));
assert.equal($('photo-files').accept,'image/*');
assert.equal($('message').getAttribute('enterkeyhint'),'enter');
let coarse=true,submits=0;
window.matchMedia=query=>({matches:query==='(pointer: coarse)'?coarse:false});
const realRequestSubmit=$('composer').requestSubmit?.bind($('composer'));
$('composer').requestSubmit=()=>{submits++;};
let enter=new window.KeyboardEvent('keydown',{key:'Enter',cancelable:true});
$('message').dispatchEvent(enter);assert.equal(enter.defaultPrevented,false);assert.equal(submits,0,'touch Enter inserts newline');
coarse=false;
enter=new window.KeyboardEvent('keydown',{key:'Enter',shiftKey:true,cancelable:true});
$('message').dispatchEvent(enter);assert.equal(enter.defaultPrevented,false);assert.equal(submits,0);
enter=new window.KeyboardEvent('keydown',{key:'Enter',keyCode:229,cancelable:true});
$('message').dispatchEvent(enter);assert.equal(enter.defaultPrevented,false);assert.equal(submits,0);
enter=new window.KeyboardEvent('keydown',{key:'Enter',cancelable:true});
$('message').dispatchEvent(enter);assert.equal(enter.defaultPrevented,true);assert.equal(submits,1,'desktop Enter submits');
if(realRequestSubmit)$('composer').requestSubmit=realRequestSubmit;else delete $('composer').requestSubmit;
delete window.matchMedia;

// The upper band uses the existing icon controls and reflects the device setting.
const {configureVoice,localAutoplayEnabled,setLocalAutoplay,voiceButton,voiceAutoplayToggle,autoplayTurn,
  autoplayResidentTurn,voiceQuickSettings,stopVoice}=await import('../cbs/web/static/voice.js');
assert.equal(localAutoplayEnabled(),false);
dom.reconfigure({url:'http://127.0.0.1/#talk'});assert.equal(localAutoplayEnabled(),true);
dom.reconfigure({url:'https://awalia.example.ts.net/#talk'});
const toggle=document.querySelector('.chat-band button');
assert(toggle.matches('.btn.quiet.icon-button'));assert.equal(toggle.type,'button');assert.equal(toggle.tabIndex,0);
assert.equal(toggle.nextElementSibling.getAttribute('aria-label'),'ノートを開く');
assert.equal(toggle.getAttribute('aria-label'),'この端末で自動で読み上げる');
assert.equal(toggle.getAttribute('aria-pressed'),'false');assert(toggle.title);
const offPaths=toggle.querySelector('path').getAttribute('d');
const css=readFileSync(new URL('../cbs/web/static/screens.css',import.meta.url),'utf8');
assert.match(css,/\.icon-button\{[^}]*flex:none;width:40px;height:40px/);
assert.match(css,/\.chat-band-info\{flex:1;min-width:0\}/);
assert.match(css,/\.chat-band h2\{[^}]*overflow-wrap:anywhere/);

const article=document.createElement('article');article.dataset.turnId='11';document.body.append(article);
voiceButton(article,11,{autoplay:true});
autoplayTurn(11);autoplayResidentTurn(11);await tick();assert.equal(sounds.length,0);
await article.querySelector('button').onclick();assert.equal(sounds.length,1,'manual playback while local autoplay is off');
setLocalAutoplay(false);assert.equal(sounds[0].paused,false,'local toggle only stops automatic playback');
toggle.click();assert.equal(toggle.getAttribute('aria-pressed'),'true');assert.notEqual(toggle.querySelector('path').getAttribute('d'),offPaths);
assert.equal(localStorage.getItem('cbs.voiceLocalAutoplay'),'on');
const reloadedVoice=await import('../cbs/web/static/voice.js?mb1-reload');
assert.equal(reloadedVoice.localAutoplayEnabled(),true);
autoplayTurn(11);await tick();assert.equal(sounds.length,2);
toggle.click();assert(sounds[1].paused);assert.equal(localStorage.getItem('cbs.voiceLocalAutoplay'),'off');
assert.equal(reloadedVoice.localAutoplayEnabled(),false);
const settingsBox=document.createElement('section');document.body.append(settingsBox);await voiceQuickSettings(settingsBox,cfg,'ユキ');
const localSwitch=[...settingsBox.querySelectorAll('label')].find(label=>label.textContent===toggle.getAttribute('aria-label')).querySelector('input');
assert.equal(localSwitch.checked,false);localSwitch.click();assert.equal(localStorage.getItem('cbs.voiceLocalAutoplay'),'on');
assert(settingsBox.textContent.includes('音量と自動読み上げのオン／オフはこの端末にだけ、すぐ保存します'));
assert(!calls.some(call=>call.route==='/api/settings'&&call.method==='PUT'));
autoplayResidentTurn(11);await tick();assert.equal(sounds.length,3);
stopVoice();article.remove();settingsBox.remove();
configureVoice({enabled:false,autoplay:true});assert.equal(voiceAutoplayToggle(),undefined);
configureVoice({enabled:true,autoplay:false,autoplay_proactive:false});assert.equal(voiceAutoplayToggle(),undefined);
configureVoice({enabled:true,autoplay:false,autoplay_proactive:true});assert(voiceAutoplayToggle());
configureVoice(cfg.tts);

// Use real picker and composer DOM with deterministic decoders and encoder sizes.
const input=$('message'),picker=$('photo-files');
const file=(name,type,size)=>new window.File(['x'.repeat(size)],name,{type});
function pick(...files){
  Object.defineProperty(picker,'files',{configurable:true,value:files});
  picker.onchange();
}
const preview=()=>document.querySelector('.photo-pending img');
const resetPhoto=()=>document.querySelector('.photo-pending button')?.click();
let decoded=[],encodes=[],closed=0,releaseDecode,oversizedOutput=false;
globalThis.createImageBitmap=async image=>{
  decoded.push(image);
  if(image.name==='camera.jpg')await new Promise(resolve=>{releaseDecode=resolve;});
  if(image.name==='broken.heic'||image.name==='fallback.BMP')throw new Error('decoder failure');
  return {width:4000,height:2000,close(){closed++;}};
};
window.HTMLCanvasElement.prototype.getContext=()=>({fillRect(){},drawImage(){}});
window.HTMLCanvasElement.prototype.toBlob=function(done,type,quality){
  encodes.push({width:this.width,height:this.height,type,quality});
  const size=oversizedOutput||this.width>1120||quality>.5?2048:800;
  done(new window.Blob(['x'.repeat(size)],{type}));
};
const small=file('small.png','image/png',1024);
pick(small);await tick();assert.equal(assets.get(preview().src),small);assert.deepEqual(decoded,[]);resetPhoto();
pick(file('camera.jpg','image/jpeg',3000));assert.equal($('photo-status').textContent,'写真を調整しています…');
assert($('send').disabled&&$('photo-add').disabled);releaseDecode();await tick();
assert(!$('send').disabled);assert.equal(assets.get(preview().src).type,'image/jpeg');
assert.equal(assets.get(preview().src).size,800);
assert.equal(encodes[0].width,1600);assert.deepEqual(encodes.at(-1),{width:1120,height:560,type:'image/jpeg',quality:.5});
assert.equal(closed,1);resetPhoto();

globalThis.Image=class{
  get naturalWidth(){return 1600;}
  get naturalHeight(){return 800;}
  set src(url){queueMicrotask(()=>assets.get(url).name==='broken.heic'?this.onerror():this.onload());}
};
pick(file('fallback.BMP','',15));await tick();assert.equal(decoded.at(-1).name,'fallback.BMP');assert.equal(assets.get(preview().src).type,'image/jpeg');resetPhoto();
pick(file('broken.heic','image/heic',500));await tick();
assert.equal(preview(),null);assert.match($('error').textContent,/写真を読み込めませんでした/);
oversizedOutput=true;pick(file('large.avif','image/avif',500));await tick();
assert.equal(preview(),null);assert.match($('error').textContent,/容量の上限/);
oversizedOutput=false;delete globalThis.Image;delete globalThis.createImageBitmap;
pick(file('large.jpg','image/jpeg',3000));await tick();
assert.equal(preview(),null);assert.match($('error').textContent,/容量の上限内の PNG・JPEG・WebP/);

const count=predicate=>calls.filter(predicate).length;
const isLookup=call=>call.route.includes('/requests/');
const isPost=call=>call.route.endsWith('/messages/stream');
const ids=new Set();
async function send(text){
  stream=null;input.value=text;$('composer').dispatchEvent(new window.Event('submit',{cancelable:true}));await tick();
  const post=calls.findLast(isPost);
  assert.equal(post.body.content,text);assert.match(post.body.request_id,/^[0-9a-f]{32}$/);
  assert(!ids.has(post.body.request_id));ids.add(post.body.request_id);
  assert.equal(post.character,'yuki');
  return post.body.request_id;
}
pick(small);await tick();const sentPhoto=preview().src;
const requestId=await send('バックグラウンドに移る');
assert.equal(calls.findLast(isPost).body.photos.length,1);
setHidden(true);
stream.error(new TypeError('stream disconnected'));await tick();
assert.equal(count(isLookup),0);assert(input.disabled);assert.equal(input.value,'');assert($('error').hidden);
statusPlan.push(new TypeError('transient offline'),{status:'running'},{status:'completed',turn_id:21});
setHidden(false);await tick();assert.equal(count(isLookup),1);
await fire(1500);assert.equal(count(isLookup),2);assert(input.disabled);assert($('error').hidden);
assert.equal(count(isPost),1,'recovery never resends the message');
const at='2026-12-07T12:00:00+09:00',photo={id:'p',width:640,height:480,description:'写真'};
saved.push({id:21,user_text:'バックグラウンドに移る',assistant_text:'保存された返事',created_at:at,assistant_at:at,
  expression:'neutral',kind:'conversation',status:'completed',photos:[photo]});
await fire(1500);
assert.deepEqual(calls.filter(isLookup).map(c=>[c.route,c.character]),
  Array(3).fill([`/api/sessions/session/requests/${requestId}`,'yuki']));
assert.equal(document.querySelectorAll('[data-turn-id="21"]').length,1);
assert.match(document.querySelector('[data-turn-id="21"]').textContent,/保存された返事/);
assert(revoked.includes(sentPhoto));assert.equal(preview(),null);assert(!document.querySelector('.photo-sending'));
assert.equal(input.value,'');assert(!input.disabled);assert($('error').hidden);assert.equal(sounds.length,3);

for(const outcome of [
  {mode:'stream',status:{status:'failed',error:{message:'記録された失敗'}},message:/記録された失敗/},
  {mode:'offline',status:{status:'unknown'},message:/接続が途切れました/},
  {mode:'http-error',message:/明示的な HTTP エラー/},
  {mode:'stream',sseError:'明示的な SSE エラー',message:/明示的な SSE エラー/},
]){
  const prior=count(isLookup);
  postMode=outcome.mode;
  if(outcome.status)statusPlan.push(outcome.status);
  pick(small);await tick();const photoUrl=preview().src;
  const id=await send(`再入力 ${outcome.mode}`);
  if(outcome.mode==='stream'){
    if(outcome.sseError)stream.enqueue(new TextEncoder().encode(`event: error\ndata: ${JSON.stringify({message:outcome.sseError})}\n\n`));
    stream.close();await tick();
  }
  assert.equal(count(isLookup),prior+(outcome.status?1:0));
  if(outcome.status)assert(calls.filter(isLookup).at(-1).route.endsWith(id));
  assert(!$('error').hidden);assert.match($('error').textContent,outcome.message);
  assert.equal(input.value,`再入力 ${outcome.mode}`);assert(!input.disabled);
  assert.equal(preview().src,photoUrl);assert(!revoked.includes(photoUrl));
  resetPhoto();
}

// Exhausting the polling window keeps the send pending until the next wake.
const realPerformance=globalThis.performance;
let now=0;
globalThis.performance={now:()=>now};
const beforeTimeout=count(isLookup);
postMode='offline';statusPlan.push({status:'running'});
await send('照会の再開を待つ');
assert.equal(count(isLookup),beforeTimeout+1);
now=90000;await fire(1500);
assert.equal(count(isLookup),beforeTimeout+1);
assert(input.disabled&&$('error').hidden);assert.equal(input.value,'');
statusPlan.push({status:'failed',error:{message:'復帰後に結果を確認'}});
window.dispatchEvent(new window.Event('focus'));await tick();
assert.equal(count(isLookup),beforeTimeout+2);assert(!input.disabled);
assert.match($('error').textContent,/復帰後に結果を確認/);assert.equal(input.value,'照会の再開を待つ');
globalThis.performance=realPerformance;

assert.equal(statusPlan.length,0);
dom.window.close();
console.log('PASS MB1 offline DOM: remote client and opening, photo picker and jpeg conversion, device autoplay and chat controls, background send recovery and explicit errors');
