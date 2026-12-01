import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {execFileSync} from 'node:child_process';
const require=createRequire(import.meta.url),{JSDOM}=require('../.tmp/m9b_dom/node_modules/jsdom');
const dom=new JSDOM('<main id="screen"></main><p id="error"></p>',{url:'https://unit.invalid/?character=fixture#settings/pace'});
for(const k of ['window','document','location','localStorage','sessionStorage','history'])globalThis[k]=dom.window[k];
dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
dom.window.HTMLDialogElement.prototype.close=function(){this.open=false;this.dispatchEvent(new window.Event('close'));};
const root=document.getElementById('screen'),tick=async()=>{for(let i=0;i<15;i++)await new Promise(r=>setImmediate(r));};
const base=JSON.parse(execFileSync('.venv/Scripts/python.exe',['-c',"import json;from pathlib import Path;from cbs.config import load_config;print(json.dumps(load_config(data_dir=Path('.tmp/dl1_config')).model_dump()))"],{encoding:'utf8'}));
const cfg={...base,keys:{openrouter:'set'},stt_status:{enabled:true},backup_status:{jobs:[]}},writes=[];
let details=[{id:1,content:'住宅街で暮らしている。',provenance:'daily_life_foundation'}];
globalThis.fetch=async(url,options={})=>{
  const path=new URL(url,location.href).pathname,body=options.body?JSON.parse(options.body):null;if(options.method&&options.method!=='GET')writes.push({path,body,method:options.method});
  let value={};
  if(path==='/api/settings')value=cfg;
  else if(path==='/api/partner/days')value={version:1,days:[],habits:[]};
  else if(path==='/api/sources')value=[];
  else if(path.startsWith('/api/note/life-details/')){if(options.method==='PUT')details[0].content=body.content;else details=[];value={saved:true};}
  return new Response(JSON.stringify(value));
};
const {settingsShelves}=await import('../cbs/web/static/settings-shelves.js');
await settingsShelves(root,'ソラ');
const life=root.querySelector('fieldset[aria-label="暮らしの時間"]');assert(life);
const labels=[...life.querySelectorAll('label')],toggle=label=>labels.find(e=>e.textContent.startsWith(label)).querySelector('input');
const events=toggle('暮らしの出来事'),reflection=toggle('考え事の時間'),count=life.querySelector('select');
assert(events.checked&&reflection.checked);assert.equal(count.value,'3');assert.equal(count.options.length,5);
events.click();await tick();assert.equal(writes.at(-1).body.autonomy.daily_life.enabled,false);assert(count.disabled);
events.click();await tick();assert(!count.disabled);
for(const n of [1,2,3,4,5]){count.value=String(n);count.dispatchEvent(new window.Event('change'));await tick();assert.equal(writes.at(-1).body.autonomy.daily_life.hours.length,n);}
reflection.click();await tick();assert.equal(writes.at(-1).body.autonomy.daily_life.reflection,false);
const freq=[...root.querySelectorAll('label')].find(e=>e.textContent.startsWith('自主活動の頻度')).querySelector('select');freq.value='off';freq.dispatchEvent(new window.Event('change'));await tick();assert(life.disabled);

const {lifeDetails}=await import('../cbs/web/static/note-life.js'),{recentActivities}=await import('../cbs/web/static/note-activities.js');
const render=()=>{root.replaceChildren();lifeDetails(root,details,render);};render();
const button=text=>[...root.querySelectorAll('button')].find(b=>b.textContent===text);
await button('直す').onclick();const edit=root.querySelector('textarea');assert.equal(edit.value,'住宅街で暮らしている。');
edit.value='川の近くで暮らしている。';edit.dispatchEvent(new window.Event('input'));await button('保存する').onclick();assert(root.textContent.includes('川の近く'));assert.equal(writes.at(-1).method,'PUT');
const deleting=button('消す').onclick();await tick();const dialog=document.querySelector('dialog');[...dialog.querySelectorAll('button')].find(b=>b.textContent==='消す').click();await deleting;assert.equal(writes.at(-1).method,'DELETE');assert.equal(root.children.length,0);
recentActivities(root,[{date:'2026-11-24',kind:'daily_life',title:'散歩',summary:'歩いた。',impression:'落ち着いた。',sources:[]},{date:'2026-11-24',kind:'self_reflection',title:'今日',summary:'考えた。',impression:'穏やか。',sources:[]}]);
assert.deepEqual([...root.querySelectorAll('.note-entry>.badge')].map(e=>e.textContent),['暮らし','考え事']);
console.log('PASS DL1 DOM: settings switches/count, notebook edits/deletion and activity labels');process.exit(0);
