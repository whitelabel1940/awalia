import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import {fileURLToPath} from 'node:url';

const mode=process.argv[2];
if(!mode){
  for(const scenario of ['saved','joining','committed','existing','failure','broken','expired','other-partner']){
    execFileSync(process.execPath,[fileURLToPath(import.meta.url),scenario],{stdio:'inherit'});
  }
  console.log('PASS opening handoff DOM: pending navigation, one generation, saved greeting, one autoplay, existing history, fallback, and invalid storage');
  process.exit(0);
}

const require=createRequire(import.meta.url),{JSDOM}=require('../.tmp/m9b_dom/node_modules/jsdom');
const html=name=>readFileSync(new URL(`../cbs/web/static/${name}.html`,import.meta.url),'utf8');
function mount(name,path){
  const dom=new JSDOM(html(name),{url:`http://localhost${path}`,pretendToBeVisual:true});
  for(const key of ['window','document','location','localStorage'])globalThis[key]=dom.window[key];
  window.scrollTo=()=>{};
  return dom;
}
const tick=async()=>{for(let i=0;i<15;i++)await new Promise(resolve=>setImmediate(resolve));};
const response=(value,status=200)=>new Response(JSON.stringify(value),{status});
const wizard=mount('wizard','/wizard');
let navigation,backCount=0;
globalThis.location={get search(){return window.location.search;},set href(value){navigation=value;}};

const key='awalia.opening_greeted',pendingKey='awalia.opening_pending',cid='sora',session={id:'first-session'};
const at=new Date().toISOString();
const result={speak:true,turn_id:1,assistant_text:'はじめまして。よろしくね。',assistant_at:at,expression:'neutral'};
const greeting={...result,id:result.turn_id,session_id:session.id,created_at:at,kind:'proactive',status:'completed',user_text:''};
const previous={id:2,session_id:'older',created_at:at,kind:'conversation',status:'completed',user_text:'こんにちは',assistant_text:'こんにちは。'};
const calls=[];
let stage='wizard',sessions=mode==='existing'?[session,{id:'older'}]:[],turns=mode==='existing'?[previous]:[],plays=0;
let finishOpening;
const opening=new Promise(resolve=>finishOpening=resolve);
globalThis.fetch=async(path,options={})=>{
  const url=new URL(path,'http://localhost'),route=url.pathname;
  const method=options.method||'GET',body=options.body?JSON.parse(options.body):undefined;
  calls.push({stage,route,method,body,partner:url.searchParams.get('character_id')});
  if(route==='/api/partner')return response({partner:{id:cid,name:'ソラ'}});
  if(route==='/api/settings')return response({ai_ready:true,tts:{enabled:true,autoplay:true,autoplay_proactive:false},autonomy:{opening:'normal'}});
  if(route==='/api/look')return response({expressions:[]});
  if(route.startsWith('/api/onboarding/'))return response({text:'# 準備ができました'});
  if(route==='/api/sessions'){
    if(method==='POST'){sessions=[session];return response(session,201);}
    return response(sessions);
  }
  const sessionTurns=route.match(/^\/api\/sessions\/([^/]+)\/turns$/);
  if(sessionTurns)return response(turns.filter(turn=>turn.session_id===sessionTurns[1]));
  if(route==='/api/proactive/opening'){
    if(stage==='wizard'){
      if(mode==='failure')return response({detail:'背景のエラー'},503);
      if(['joining','committed'].includes(mode))return new Promise(()=>{});
      return response(await opening);
    }
    if(mode==='joining')return response(await opening);
    if(mode==='committed')turns=[greeting];
    if(mode==='failure'){turns=[greeting];return response(result);}
    return response({speak:false});
  }
  if(route==='/api/turns/1/audio/stream'){
    return new Response(new Uint8Array([82,73,70,70]),{headers:{'Content-Type':'audio/wav'}});
  }
  throw Error(`Unexpected offline request ${route}`);
};
globalThis.Audio=class{async play(){plays++;}pause(){}};
URL.createObjectURL=()=> 'blob:offline';URL.revokeObjectURL=()=>{};

const {selectPartner}=await import('../cbs/web/static/ui.js');
const {onboardingFinishing}=await import('../cbs/web/static/onboarding-finishing.js');
selectPartner(cid);
const flow=await onboardingFinishing(document.getElementById('screen'),{name:'ソラ',course:'quick',onBack:()=>backCount++});
await tick();
assert(document.querySelector('.onboarding-done'));
assert(!document.querySelector('.done-actions .primary').disabled);
assert.equal(document.querySelector('[role=alert]:not([hidden])'),null);

await flow.go('look');
await [...document.querySelectorAll('.wizard-actions button')].find(button=>button.textContent==='戻る').onclick();
assert.equal(backCount,1);
await flow.go('done');
await tick();
const wizardCalls=route=>calls.filter(call=>call.stage==='wizard'&&call.route===route);
const requests=wizardCalls('/api/proactive/opening');
assert.equal(wizardCalls('/api/sessions').filter(call=>call.method==='GET').length,1);
if(mode==='existing'){
  assert.equal(requests.length,0);
  assert.equal(wizardCalls(`/api/sessions/${session.id}/turns`).length,1);
  assert.equal(wizardCalls('/api/sessions/older/turns').length,1);
  assert.equal(window.sessionStorage.getItem(key),null);
}else{
  assert.equal(requests.length,1);
  assert.deepEqual(requests[0].body,{session_id:session.id,after_turn_id:0});
  assert.equal(requests[0].partner,cid);
  assert.deepEqual(wizardCalls('/api/sessions').find(call=>call.method==='POST').body,{});
}

if(['saved','broken','expired','other-partner'].includes(mode)){
  turns=[greeting];finishOpening(result);await tick();
  const saved=JSON.parse(window.sessionStorage.getItem(key));
  assert.deepEqual(saved,{partner:cid,turn_id:1,at:saved.at});
  assert(Date.now()-saved.at<5000);
  if(mode==='broken')window.sessionStorage.setItem(key,'not JSON');
  if(mode==='expired')window.sessionStorage.setItem(key,JSON.stringify({...saved,at:Date.now()-5*60*1000}));
  if(mode==='other-partner')window.sessionStorage.setItem(key,JSON.stringify({...saved,partner:'someone-else'}));
}
if(mode==='failure'){
  assert.equal(window.sessionStorage.getItem(key),null);
  assert.equal(window.sessionStorage.getItem(pendingKey),null);
}
await document.querySelector('.done-actions .primary').onclick();
assert.equal(navigation,'/#talk');

const handoff=[key,pendingKey].map(name=>[name,window.sessionStorage.getItem(name)]);
stage='talk';
const talk=mount('index','/#talk');
for(const [name,value] of handoff)if(value)window.sessionStorage.setItem(name,value);
wizard.window.close();
await import('../cbs/web/static/user.js');
await tick();
if(mode==='joining'){
  assert(calls.some(call=>call.stage==='talk'&&call.route==='/api/proactive/opening'&&call.body.after_turn_id===0));
  // The old page is gone. The talk request receives the result of the same generation.
  turns=[greeting];finishOpening(result);await tick();
}
assert(document.getElementById('error').hidden);
const article=()=>document.querySelector('[data-turn-id="1"]');
const handoffExpected=['saved','joining','committed'].includes(mode);
if(mode==='existing')assert.equal(article(),null);
else assert.equal(article().classList.contains('arrive'),handoffExpected||mode==='failure');
assert.equal(plays,handoffExpected?1:0);
if(handoffExpected){
  assert.equal(window.sessionStorage.getItem(key),null);
  assert.equal(window.sessionStorage.getItem(pendingKey),null);
  window.dispatchEvent(new window.HashChangeEvent('hashchange'));
  await tick();
  assert(!article().classList.contains('arrive'));
  assert.equal(plays,1);
}
talk.window.close();
