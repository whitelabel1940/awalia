import assert from 'node:assert/strict';
import {createRequire} from 'node:module';

const require=createRequire(import.meta.url);
const {JSDOM}=require('../.tmp/m9b_dom/node_modules/jsdom');
const dom=new JSDOM('<main id="screen"></main><p id="error" hidden></p>',{url:'http://localhost/#settings'});
for(const key of ['window','document','location','localStorage','history'])globalThis[key]=dom.window[key];
window.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
window.HTMLDialogElement.prototype.close=function(){this.open=false;};

const cfg={llm:{mode:'simple'},models:{actor:'openrouter/test',stt:'local/haas-ja'},autonomy:{opening:'off'},
  backup:{frequency:'daily'},stt_status:{enabled:true},stt:{device:'auto'},tts:{enabled:true,engine:'speech.cpp',local_model:'auto'}};
const update={id:'speech',label:'音声エンジン（speech.cpp）',installed_version:'0.9.4',target_version:'0.18.0',
  action_href:'#settings/look',message:'0.9.4 から 0.18.0 に更新できます。今の声やモデルは引き継ぎます。'};
const speech={id:'speech',label:update.label,status:'update_available',summary:'0.9.4 を利用中',size_bytes:34e6,update_href:'#settings/look'};
const old={id:'embedding:repo:old',label:'古い記憶検索モデル',size_bytes:31e6};
const empty={items:[],total_bytes:0};
const versionLabel='音声エンジンを更新する（0.9.4 → 0.18.0）';
const download={status:'missing',model:'q8_0',reason:'音声エンジンを 0.18.0 に更新できます。',total:32e6,completed:0,
  download_bytes:32e6,engine_update:true,installed_version:'0.9.4',target_version:'0.18.0'};
let inventory={items:[speech],updates:[update],reclaimable:{items:[old],total_bytes:old.size_bytes}};
const requests=[];
globalThis.fetch=async(url,options={})=>{
  const path=new URL(url,location.href).pathname,body=options.body?JSON.parse(options.body):undefined;
  requests.push({path,body});
  let result;
  if(path==='/api/engines'){
    if(inventory===null)throw Error('Old client fixture has no engines endpoint');
    result=inventory;
  }else if(path==='/api/engines/cleanup'){
    inventory={...inventory,reclaimable:empty};
    result={removed:[old.id],skipped:[],freed_bytes:old.size_bytes,inventory};
  }else if(path==='/api/voice')result={voice:{mode:'design'}};
  else if(path==='/api/look')result={expressions:[]};
  else if(path==='/api/remote/devices')result={trial:true,pairing:{},devices:[]};
  else if(path.endsWith('/download/plan'))result={...download,token:'offline-token'};
  else if(path.endsWith('/download'))result=body?{...download,status:'ready',engine_update:false}:download;
  else if(path==='/api/telemetry')result=null;
  else throw Error('Unexpected endpoint '+path);
  return new Response(JSON.stringify(result));
};

const {settingsShelves}=await import('../cbs/web/static/settings-shelves.js');
const root=document.getElementById('screen');
async function show(tab=''){
  root.replaceChildren();
  history.replaceState(null,'','#settings'+tab);
  await settingsShelves(root,'テスト係',cfg);
}
const button=(text,parent=root)=>[...parent.querySelectorAll('button')].find(b=>b.textContent===text);

await show();
const notice=root.querySelector('.settings-issues a');
assert.equal(notice.getAttribute('href'),'#settings/look');
assert(notice.textContent.includes(update.message));
for(const status of ['not_installed','ready']){
  inventory={items:[{...speech,status}],updates:[],reclaimable:empty};
  await show();
  assert.equal(root.querySelector('.settings-issues'),null);
}
inventory=null;
await show();
assert.equal(root.querySelector('.settings-issues'),null);

inventory={items:[speech],updates:[update],reclaimable:{items:[old],total_bytes:old.size_bytes}};
await show('/data');
const box=[...root.querySelectorAll('.card')].find(card=>card.querySelector('h3').textContent==='ローカルのエンジンとモデル');
assert(box.textContent.includes('0.9.4 を利用中 · 34 MB'));
assert(box.textContent.includes('約 31 MB')&&box.textContent.includes(old.label));
assert.equal(box.querySelector('a').getAttribute('href'),'#settings/look');
const cleanup=button('古いエンジンとモデルを整理する',box);
let pending=cleanup.onclick();
await button('戻る',document.querySelector('dialog')).onclick();
await pending;
assert(!requests.some(r=>r.path==='/api/engines/cleanup'));
pending=cleanup.onclick();
await button('整理する',document.querySelector('dialog')).onclick();
await pending;
assert.deepEqual(requests.at(-1),{path:'/api/engines/cleanup',body:{ids:[old.id]}});
assert(box.textContent.includes('1 件を整理しました（約 31 MB）。'));
assert(box.textContent.includes('整理できる古いファイルはありません。'));

await show('/look');
assert(root.textContent.includes(download.reason));
await button(versionLabel).onclick();
assert(root.textContent.includes('これから最大 32.0 MB'));
await button('この容量で取得する').onclick();
assert.deepEqual(requests.at(-1),{path:'/api/voice/download',body:{token:'offline-token',confirmed:true}});
assert(!button(versionLabel));

await show('/screen');
assert(root.textContent.includes(download.reason));
pending=button(versionLabel).onclick();
for(let tries=0;tries<10&&!document.querySelector('dialog');tries++)await new Promise(resolve=>setImmediate(resolve));
await button('この容量で更新する',document.querySelector('dialog')).onclick();
await pending;
assert.deepEqual(requests.at(-1),{path:'/api/stt/download',body:{choice:'haas-ja',token:'offline-token',confirmed:true}});

document.documentElement.setAttribute('data-remote-client','');
requests.length=0;
await show();
await show('/data');
assert(!root.textContent.includes('ローカルのエンジンとモデル'));
assert(!requests.some(r=>r.path.startsWith('/api/engines')));
console.log('PASS UP1 settings inventory, cleanup confirmation, and local TTS/STT updates');
