import assert from 'node:assert/strict';
import {createRequire} from 'node:module';

const require=createRequire(import.meta.url);
const {JSDOM}=require('../.tmp/m9b_dom/node_modules/jsdom');
const dom=new JSDOM('<main id="root"></main><div id="error" hidden></div>',{url:'https://unit.invalid/#settings'});
for(const key of ['window','document','location','localStorage','history'])globalThis[key]=dom.window[key];
const {settingsShelves}=await import('../cbs/web/static/settings-shelves.js');
const root=document.getElementById('root');
const retired='openrouter/vendor/retired';
const candidate={model:'openrouter/vendor/next',label:'標準モデル'};
const alternate={model:'gemini/gemini-next',label:'詳細設定の候補'};
const judge='openrouter/vendor/custom-judge';
const embedding='openrouter/vendor/embedding';
const text='提供が終わったか、このキーでは使えない状態です。';
const failure=(model,label,action_kind,suggestions=[],embedding_reindex_note=false)=>({
  model,role_labels:[label],message:`設定しているモデルは、${text}`,
  action_kind,suggestions,embedding_reindex_note
});
const cfg={
  llm:{mode:'simple'},keys:{openrouter:'set'},models:{actor:retired,judge,embedding},simple:{actor:retired,judge},
  backup:{frequency:'monthly'},autonomy:{opening:'off'},stt_status:{enabled:true},
  unavailable_models:[
    failure(retired,'会話','switch_simple_actor',[candidate,alternate]),
    failure(judge,'返事の確認','reset_simple_defaults'),
    failure(embedding,'記憶の検索','wizard',[],true),
    failure('openrouter/vendor/default-steward','記憶の整理','update_or_wizard'),
  ]
};
const writes=[];
globalThis.fetch=async(path,options={})=>{
  assert.equal(path,'/api/settings');
  if(options.method==='PUT'){
    const body=JSON.parse(options.body);
    writes.push(body);
    if(body.simple.actor){
      cfg.models.actor=cfg.simple.actor=body.simple.actor;
      cfg.unavailable_models=cfg.unavailable_models.filter(row=>row.model!==retired);
    }else{
      assert.equal(body.simple.judge,null);
      cfg.models.judge=cfg.simple.judge='openrouter/vendor/default-judge';
      cfg.unavailable_models=cfg.unavailable_models.filter(row=>row.model!==judge);
    }
  }
  return new Response(JSON.stringify(cfg));
};

await settingsShelves(root,'ソラ');
const overview=root.querySelector('.settings-issues');
assert(overview.textContent.includes('確かめてほしいこと'));
const warnings=overview.querySelectorAll('a.warn[href="#settings/ai"]');
assert.equal(warnings.length,4);
assert(warnings[0].textContent.includes('会話のモデルを確認してください'));
assert(warnings[0].textContent.includes(text));
assert.deepEqual(writes,[]);

location.hash=warnings[0].getAttribute('href');
root.replaceChildren();
await settingsShelves(root,'ソラ');
const warning=model=>[...root.querySelectorAll('.warn')].find(row=>row.querySelector('strong')?.textContent.includes(model));
const actor=warning(retired),search=warning(embedding),steward=warning('default-steward');
assert(actor.textContent.includes('会話 · '+retired));
assert(actor.textContent.includes(text));
assert(actor.textContent.includes('詳細設定の候補'));
assert(actor.querySelector('a[href="/wizard?ai=1"]'));
assert(search.textContent.includes('記憶の検索 · '+embedding));
assert(search.textContent.includes('記憶の検索が止まっています。別のモデルに変えると記憶の索引の作り直しが必要です。'));
assert(search.querySelector('a[href="/wizard?ai=1"]'));
assert(steward.textContent.includes('アプリの更新で直る場合があります。'));
assert(steward.querySelector('a[href="/wizard?ai=1"]'));
assert.deepEqual(writes,[]);

const switchButton=actor.querySelector('button');
assert.equal(switchButton.textContent,'標準モデル に切り替える');
const inProgress=switchButton.onclick();
const pendingReset=warning(judge).querySelector('button');
assert(pendingReset.disabled);
pendingReset.click();
await inProgress;
assert.deepEqual(writes,[{simple:{actor:candidate.model}}]);
assert(!warning(retired) && warning(embedding));
const resetButton=warning(judge).querySelector('button');
assert.equal(resetButton.textContent,'おすすめの組み合わせに戻す');
await resetButton.onclick();
assert.deepEqual(writes,[{simple:{actor:candidate.model}},{simple:{judge:null}}]);
assert(!warning(judge) && warning(embedding));
console.log('PASS MD1 DOM: overview, AI warnings, click-only switches and reset, embedding note, wizard links');
dom.window.close();
