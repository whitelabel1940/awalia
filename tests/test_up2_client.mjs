import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';

const require=createRequire(import.meta.url),{JSDOM}=require('../.tmp/m9b_dom/node_modules/jsdom');
const dom=new JSDOM('<main id="screen"></main><p id="error" hidden></p>',{url:'http://127.0.0.1/wizard'});
for(const key of ['window','document','location','localStorage','sessionStorage','history'])globalThis[key]=dom.window[key];
window.scrollTo=()=>{};
const root=document.querySelector('#screen'),requests=[],audio=[];
globalThis.Audio=class {
  constructor(url){this.url=url;this.paused=true;audio.push(this);}
  async play(){this.paused=false;}
  pause(){this.paused=true;}
};
const manifest=JSON.parse(readFileSync(new URL('../cbs/voices/presets/presets.json',import.meta.url),'utf8'));
const presets=manifest.presets.map(({id,group,label})=>({id,group,label,preview_url:`/api/voice/presets/${id}/preview`}));
const blankVoice={mode:'design',description:'',sample_reference:'',external_voice:'alloy',preset:''};
const cfg={tts:{enabled:true,autoplay:true,autoplay_proactive:false,engine:'speech.cpp',local_model:'auto',styles:{external:{mode:'none'}}},
  models:{},stt:{device:'auto'},llm:{mode:'simple'}};
let device,ready,voice,updates=[];
function reset(nextDevice,nextReady,initial=blankVoice){
  device=nextDevice;ready=nextReady;voice={...initial};requests.length=0;root.replaceChildren();
}
globalThis.fetch=async (url,options={})=>{
  const path=new URL(url,location.href).pathname,body=options.body?JSON.parse(options.body):null;
  requests.push({path,body,ready});
  let data;
  if(path==='/api/settings')data=cfg;
  else if(path==='/api/look')data={expressions:[]};
  else if(path.startsWith('/api/onboarding/'))data={text:'# テスト'};
  else if(path==='/api/voice')data={voice,references:[],presets,preview_text:'テストです。',
    capabilities:{device:ready?device:'unknown',design:!ready||device!=='cpu',model:ready&&device==='cpu'?'irodori-tts-v5-mf':'irodori-tts-v5'}};
  else if(path==='/api/voice/download/plan')data={token:'offline'};
  else if(path==='/api/voice/download'){
    if(body)ready=true;
    data={status:ready?'ready':'missing',model:device==='cpu'?'q4_k':'q8_0',total:1120000000,
      engine_update:false,reason:'CPU で速く動く高速モデル（v5-MF / q4）を選びました。'};
  }else if(path==='/api/engines')data={items:[],updates};
  else throw Error('Unexpected endpoint '+path);
  return new Response(JSON.stringify(data));
};

const {stopVoice,voiceQuickSettings}=await import('../cbs/web/static/voice.js');
const {checkEngineUpdateNotice}=await import('../cbs/web/static/engines.js');
const {onboardingFinishing}=await import('../cbs/web/static/onboarding-finishing.js');
const title=()=>root.querySelector('h2')?.textContent;
function button(text,scope=root){
  const result=[...scope.querySelectorAll('button')].find(b=>b.textContent===text&&!b.closest('[hidden]'));
  assert(result,`Missing ${text}`);return result;
}
const next=()=>button('次へ').onclick();
const methodInputs=()=>[...root.querySelectorAll('fieldset input[type=radio]')].filter(input=>!input.closest('[hidden]'));
const choices=()=>methodInputs().map(input=>input.value);

reset('gpu',true);
let flow=await onboardingFinishing(root,{name:'ユキ'});
await flow.go('voice-method');
assert.deepEqual(choices(),['preset','design','clone']);
assert.equal(methodInputs().find(input=>input.checked)?.value,'preset');
assert(root.textContent.includes('まずは用意された 12 種類の声から選ぶのが手軽です。'));
await next();
assert.equal(title(),'用意された声から選ぶ');
assert.deepEqual([...root.querySelectorAll('.voice-preset-grid')].map(grid=>grid.children.length),[6,6]);
assert.deepEqual([...root.querySelectorAll('.voice-presets h3')].map(h=>h.textContent),['女性','男性']);
await next();
assert.equal(title(),'用意された声から選ぶ');
assert([...root.querySelectorAll('[role=status]')].some(e=>!e.closest('[hidden]')&&e.textContent==='用意された声を選んでください。'));
const radios=[...root.querySelectorAll('.voice-preset-choice input')];
assert.deepEqual(radios.map(input=>input.value),presets.map(item=>item.id));
radios[1].focus();assert.equal(document.activeElement,radios[1]);radios[1].click();assert(radios[1].checked);
const slider=root.querySelector('input[type=range]');slider.value='30';slider.dispatchEvent(new window.Event('input'));
const [first,second]=[...root.querySelectorAll('.voice-preset-play')];
await first.onclick();assert.equal(audio.at(-1).url,presets[0].preview_url);assert.equal(audio.at(-1).volume,.3);
assert.equal(first.textContent,'■ 止める');assert.equal(first.getAttribute('aria-pressed'),'true');
const firstAudio=audio.at(-1);
await second.onclick();assert(firstAudio.paused);assert.equal(first.textContent,'▶ 聞く');
assert.equal(audio.at(-1).url,presets[1].preview_url);
stopVoice();assert(audio.at(-1).paused);assert.equal(second.getAttribute('aria-pressed'),'false');
await second.onclick();const activePreview=audio.at(-1);
slider.value='55';slider.dispatchEvent(new window.Event('input'));assert.equal(activePreview.volume,.55);
await next();assert(activePreview.paused);assert.equal(title(),'声を確かめる');
await button('戻る').onclick();assert.equal(root.querySelector('.voice-presets input:checked').value,'f2');
await button('▶ 聞く').onclick();window.dispatchEvent(new window.Event('pagehide'));assert(audio.at(-1).paused);

reset('cpu',false);
flow=await onboardingFinishing(root,{name:'ユキ'});
await flow.go('voice-engine');await next();assert.equal(title(),'声に必要なものを取得する');
assert(requests.some(r=>r.path==='/api/voice'&&!r.ready));
await button('取得する').onclick();
await new Promise(resolve=>setTimeout(resolve,800));
await next();assert.equal(title(),'声の作り方');
const acquired=requests.findIndex(r=>r.path==='/api/voice/download'&&r.body);
assert(acquired>=0&&requests.slice(acquired+1).some(r=>r.path==='/api/voice'&&r.ready));
assert.deepEqual(choices(),['preset','clone']);
assert.equal(methodInputs().find(input=>input.checked)?.value,'preset');
assert(root.textContent.includes('この PC では高速に動く CPU 向けモデルを使うため'));
assert(!root.textContent.includes('まずは用意された 12 種類'));

reset('cpu',true,{...blankVoice,description:'以前作った声',sample_reference:'saved.wav'});
flow=await onboardingFinishing(root,{name:'ユキ'});
await flow.go('voice-method');
assert.deepEqual(choices(),['preset','clone']);
assert(!methodInputs().some(input=>input.checked));
await next();assert.equal(title(),'声を確かめる');

reset('cpu',true,{...blankVoice,mode:'preset',preset:'m4'});
flow=await onboardingFinishing(root,{name:'ユキ',settingsEntry:'voice'});
const method=[...root.querySelectorAll('.summary-row')].find(row=>row.firstChild.textContent==='声の作り方');
const chosen=[...root.querySelectorAll('.summary-row')].find(row=>row.firstChild.textContent==='選んだ声');
const label=presets.find(item=>item.id==='m4').label;
assert(method.textContent.includes('用意された声'));assert(chosen.textContent.includes(label));
await chosen.querySelector('button').onclick();assert.equal(title(),'用意された声から選ぶ');
assert.equal(root.querySelector('.voice-presets input:checked').value,'m4');
await next();assert.equal(title(),'声を確かめる');
root.replaceChildren();await voiceQuickSettings(root,cfg,'ユキ');
assert(root.querySelector('.voice-current').textContent.includes(`用意された声（${label}）`));

const modelUpdate={id:'tts_model',installed_version:'irodori-tts',target_version:'irodori-tts-v5-mf',
  action_href:'#settings/look',message:'声のモデルを Irodori-TTS v5 に更新できます。今の声はそのまま引き継ぎます。'};
reset('cpu',false);
updates=[modelUpdate];
await voiceQuickSettings(root,cfg,'ユキ');
const downloadCard=button('音声モデルを取得する').closest('.card');
assert.match(downloadCard.querySelector('[role="status"]').textContent,/未取得.*v5-MF/);
assert.equal(requests.filter(r=>r.path==='/api/voice/download').length,1);

const composer=document.createElement('form');
composer.append(document.createElement('textarea'));
root.replaceChildren(composer);
const banner=()=>composer.querySelector('.engine-update-banner');
await checkEngineUpdateNotice(composer,{active:()=>false});
assert.equal(banner(),null);
let fakeNow=1_700_000_000_000;
await checkEngineUpdateNotice(composer,{active:()=>true,now:()=>fakeNow});
const shown=banner();
assert.equal(shown,composer.firstElementChild);
assert.equal(shown.tagName,'ASIDE');
assert.equal(shown.getAttribute('role'),'status');
assert.equal(shown.querySelector('p').textContent,modelUpdate.message);
assert.equal(shown.querySelector('a').textContent,'更新する');
assert.equal(shown.querySelector('a').getAttribute('href'),'#settings/look');
await checkEngineUpdateNotice(composer,{now:()=>fakeNow});
assert.equal(composer.querySelectorAll('.engine-update-banner').length,1);
assert.equal(banner(),shown);
const later=button('あとで',shown);
assert.equal(later.type,'button');
later.click();
assert.equal(banner(),null);
const snooze=JSON.parse(localStorage.getItem('cbs.engineUpdateDismissed'));
assert.deepEqual(snooze,{key:'tts_model:irodori-tts->irodori-tts-v5-mf',until:fakeNow+3*24*60*60*1000});
await checkEngineUpdateNotice(composer,{now:()=>fakeNow+2*24*60*60*1000});
assert.equal(banner(),null);
await checkEngineUpdateNotice(composer,{now:()=>fakeNow+3*24*60*60*1000});
assert.equal(banner().querySelector('p').textContent,modelUpdate.message);
button('あとで',banner()).click();
assert.equal(banner(),null);

updates=[{...modelUpdate,target_version:'irodori-tts-v6',message:'声のモデルを更新できます。'}];
await checkEngineUpdateNotice(composer,{now:()=>fakeNow});
assert.equal(banner().querySelector('p').textContent,updates[0].message);
updates=[];
await checkEngineUpdateNotice(composer);
assert.equal(banner(),null);

updates=[{...modelUpdate,target_version:'irodori-tts-v6'}];
await checkEngineUpdateNotice(composer);
document.documentElement.setAttribute('data-remote-client','');
requests.length=0;
await checkEngineUpdateNotice(composer);
assert.equal(banner(),null);
assert.equal(requests.length,0);

const css=readFileSync(new URL('../cbs/web/static/screens.css',import.meta.url),'utf8');
assert.match(css,/\.voice-preset-grid\s*\{[^}]*grid-template-columns:repeat\(2,minmax\(0,1fr\)\)/);
assert.match(css,/@media\(max-width:600px\)\{\.voice-preset-grid\{grid-template-columns:minmax\(0,1fr\)/);
assert.match(css,/\.voice-preset-choice\s*\{[^}]*min-height:44px/);
assert.match(css,/\.voice-preset-play\s*\{[^}]*min-width:44px;min-height:44px/);
assert.match(css,/\.voice-preset-choice:has\(input:focus-visible\),\.voice-preset-play:focus-visible\s*\{outline:/);
assert.match(css,/\.engine-update-banner\s*\{[^}]*flex-wrap:wrap/);
assert.match(css,/\.engine-update-actions \.btn\s*\{[^}]*min-width:44px;min-height:44px/);
assert.match(css,/\.engine-update-actions \.btn:focus-visible\s*\{outline:/);
dom.window.close();
console.log('PASS UP2: GPU/CPU choices, presets, voice model updates and conversation banner');
