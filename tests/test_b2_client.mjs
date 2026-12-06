import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {readFileSync} from 'node:fs';

const require=createRequire(import.meta.url),{JSDOM}=require('../.tmp/m9b_dom/node_modules/jsdom');
const dom=new JSDOM('<nav id="menu"></nav><main id="screen"></main><p id="error"></p>',{url:'http://unit.invalid/wizard'});
for(const key of ['window','document','location','localStorage','sessionStorage','history'])globalThis[key]=dom.window[key];
window.scrollTo=()=>{};
const root=document.getElementById('screen');
const {selectPartner}=await import('../cbs/web/static/ui.js');
const {onboardingPartner,worlds}=await import('../cbs/web/static/onboarding-partner.js');
const {settingsShelves}=await import('../cbs/web/static/settings-shelves.js');
const untilPaint=async()=>{for(let i=0;i<8;i++)await new Promise(resolve=>setImmediate(resolve));};

async function click(parent,text){
  const button=[...parent.querySelectorAll('button')].find(e=>e.textContent===text);
  assert(button&&!button.disabled,text);
  await button.onclick();
  await untilPaint();
}
async function openItem(title){
  const row=[...root.querySelectorAll('.accordion-row')].find(e=>e.firstChild.textContent===title);
  assert(row,title);
  await row.onclick();
}
async function radio(value){
  const input=[...root.querySelectorAll('input[type=radio]')].find(e=>e.value===value);
  assert(input,value);
  input.checked=true;
  input.dispatchEvent(new window.Event('change'));
  await untilPaint();
}
function input(parent,label,value){
  const field=[...parent.querySelectorAll('label')].find(e=>e.firstChild?.textContent===label);
  const control=field?.querySelector('input,textarea,select');
  assert(control,label);
  control.value=value;
  control.dispatchEvent(new window.Event('input',{bubbles:true}));
}

const definition={value:'AI として開発',quote:'あなたは会話用に開発された AI パートナーです'};
const data={id:'fixture',basics:{name:'ユキ'},being_mode:null,world:{preset:'現代日本',contact:'B2'},
  persona:{ai_question:'immersive'},text:definition.quote,import_batch_ids:[],now:{likes:[],life:{}},
  adaptive_questions:[],conflict_resolutions:[],review_notes:{}};
const conflicts=[
  {setting:'world',quote:definition.quote},
  {setting:'persona.ai_question',quote:definition.quote},
  {setting:'world',quote:'他の世界の設定'},
];
const wizard=readFileSync(new URL('../cbs/web/static/wizard.js',import.meta.url),'utf8');
const source=(start,end)=>wizard.slice(wizard.indexOf(start),wizard.indexOf(end));
const core=new Function('data','jobs','worlds',[
  'let profileText,aiPromptDef=null,plan;',
  'const partnerBirthday={},prefilled=new WeakMap(),manualFields=new WeakMap(),autoLikes=new Set(),editedLikeTopics=new Set();',
  'const checkRecords=new Map(),asked=new Map(),prefillVoice=()=>{},dropStaleContactAnswers=()=>{},clearAdaptive=()=>{};',
  'const job=async path=>({result:jobs[path]});',
  source('function checkKey(', '\nfunction clearAdaptive('),
  source('function forgetSettingChecks(', '\n// Some questions'),
  source('async function readPlan(', '\nfunction prefillVoice('),
  'return {data,readProfile,readPlan,editWorld,textChanged,forgetSettingChecks,',
  'aiPromptDefinition:()=>aiPromptDef,checks:()=>[...checkRecords.values()]};',
].join('\n'))(data,{
  '/api/bootstrap/read':{reader:{profile:{ai_prompt_definition:definition,world:{}}}},
  '/api/bootstrap/plan':{reader:{setting_conflicts:conflicts},questions:[],confirmation_required:[]},
},worlds);

let state={being:'人間',contact:'A',ai_question:'immersive',version:0,fingerprint:'start',can_undo:false};
let savedBody;
const calls=[];
globalThis.fetch=async(url,options={})=>{
  const path=new URL(url,location.href).pathname,body=options.body?JSON.parse(options.body):null;
  calls.push([path,options.method||'GET',body]);
  let result;
  if(path==='/api/persona')result={ai_question:state.ai_question};
  else if(path==='/api/partner/requests')result={version:0,fields:{},lines:[],limits:{max_field_chars:100,max_lines:10,max_line_chars:100}};
  else if(path.endsWith('/augment'))result={questions:[]};
  else if(path==='/api/partner/existence/preview')result={
    contact_note:'提案された接点',existence:{form:'存在の案',daily_life:'暮らしの案'},summary:['要約の案'],
    revised_items:[{ref:'text:1',before:'設定の旧内容',after:'設定の新内容'}],
    revised_current_life:[{ref:'now:1',before:'暮らしの旧内容',after:'暮らしの新内容'}],
    conflicting_canon:[
      {id:1,content:'一人暮らし',provenance:'daily_life_foundation',reason:'同居と食い違う'},
      {id:2,content:'通勤',provenance:'daily_life',reason:'仕事の場所と食い違う'},
    ],
  };
  else if(path==='/api/partner/existence/undo'){
    assert.deepEqual(body,{version:1,fingerprint:'applied'});
    result=state={being:'人間',contact:'A',ai_question:'immersive',version:2,fingerprint:'undone',can_undo:false,source:'undo'};
  }else if(path==='/api/partner/existence'){
    if(options.method==='PUT'){
      savedBody=body;
      state={...body,version:1,fingerprint:'applied',can_undo:true,source:'settings'};
    }
    result=state;
  }else if(path.startsWith('/api/telemetry'))result={};
  else throw Error('Unexpected fake endpoint '+path);
  return new Response(JSON.stringify(result));
};

await core.readProfile();
const flow=await onboardingPartner(root,{...core,setRender(){},policy(){}});
await flow.go('partner-fields');
const titles=[...root.querySelectorAll('.accordion-row')].map(e=>e.firstChild.textContent);
assert.deepEqual(titles.slice(titles.indexOf('世界観'),titles.indexOf('世界観')+3),['世界観','地域','時代']);
assert.deepEqual(titles.slice(titles.indexOf('種族・存在'),titles.indexOf('種族・存在')+3),
  ['種族・存在','「AI なの？」と聞かれたら','あなたとの接点']);
assert(root.textContent.includes('設定文に AI としての定義があります'));
const required=[...root.querySelectorAll('.accordion-row:has(.required-badge)')];
assert.deepEqual(required.map(row=>row.firstElementChild.textContent),['名前','種族・存在']);
assert.equal(required[1].querySelector('.accordion-summary').textContent,'未入力');
await openItem('あなたとの接点');
const contactCards=[...root.querySelectorAll('fieldset.qcard .choice')].filter(row=>row.closest('fieldset').querySelector('legend')?.textContent==='あなたとの接点');
assert.deepEqual(contactCards.map(row=>row.firstElementChild.value),['A','B1','B2','C']);
for(const row of contactCards){
  const [radio,illustration,copy]=row.children;
  assert.equal(radio.type,'radio');
  assert(illustration.matches('svg.choice-illustration[aria-hidden=true][focusable=false]'));
  assert.equal(illustration.getAttribute('viewBox'),'0 0 44 44');
  assert(copy.querySelector('strong')&&copy.querySelector('.choice-description'));
}
assert.equal(new Set(contactCards.map(row=>row.querySelector('.diagram-ink').innerHTML)).size,4);
assert(!contactCards[0].closest('fieldset').querySelector('figure'));
await openItem('種族・存在');
assert.equal(root.querySelector('blockquote').textContent,definition.quote);
assert(root.querySelector('input[value=world_being]')&&root.querySelector('input[value=ai]'));
await radio('ai');
assert.equal(data.being_mode,'ai');
assert.equal(data.world.being,'AI');
assert(root.querySelector('[role=status].warn').textContent.includes('同じ家に住みます'));
core.editWorld('contact','A');
assert.equal(data.being_mode,'ai');
await radio('world_being');
assert.equal(data.world.being,'人間');
await openItem('「AI なの？」と聞かれたら');
await radio('honest');
assert(root.querySelector('[role=status].warn').textContent.includes('AI だと答えます'));
await click(root,'次へ');
assert(root.textContent.includes('あなたについて'),'the warning is non-blocking');
await flow.go('summary');
assert(root.querySelector('[role=status].warn').textContent.includes('AI だと答えます'));
await core.readPlan();
assert.deepEqual(core.checks().map(c=>c.setting),['persona.ai_question','world']);
data.persona.ai_question='playful';
core.forgetSettingChecks();
await core.readPlan();
assert.deepEqual(core.checks().map(c=>c.quote),['他の世界の設定']);
await flow.go('profile');
input(root,'設定文（任意）','設定文を編集');
assert.equal(data.being_mode,null);
assert.equal(core.aiPromptDefinition(),null);

location.hash='#settings/relationship';
selectPartner('fixture');
root.replaceChildren();
await settingsShelves(root,'ユキ',{days:{}});
assert(!calls.some(([path])=>path==='/api/partner/existence'));
root.replaceChildren();
await settingsShelves(root,'ユキ',{days:{},partner_existence_available:true});
const section=root.querySelector('#partner-existence');
assert.equal(section.previousElementSibling.id,'partner-requests');
assert(section.textContent.includes('存在と暮らしの距離'));
assert([...section.querySelectorAll('button')].find(e=>e.textContent==='一つ前に戻す').disabled);
await click(section,'AI');
input(section,'あなたとの接点','C');
assert(section.textContent.includes('自主活動で参照する世界も変わります'));
input(section,'「AI なの？」への答え方','honest');
await click(section,'変更案をつくる');
assert.deepEqual(calls.find(([path])=>path.endsWith('/preview'))[2],{being:'AI',contact:'C',ai_question:'honest'});
assert(section.textContent.includes('設定の旧内容')&&section.textContent.includes('暮らしの旧内容'));
const revisedItem=section.querySelector('textarea[data-revision-key="revised_items"][data-ref="text:1"]');
const revisedLife=section.querySelector('textarea[data-revision-key="revised_current_life"][data-ref="now:1"]');
assert.equal(revisedItem.value,'設定の新内容');
assert.equal(revisedLife.value,'暮らしの新内容');
const checks=section.querySelectorAll('input[type=checkbox]');
assert([...checks].every(e=>e.checked));
checks[0].checked=false;
input(section,'接点の説明','手直しした接点');
input(section,'存在のかたち','手直しした存在');
input(section,'暮らしの説明','手直しした暮らし');
input(section,'人物像の要約（1行ずつ）','一行目\n二行目');
revisedItem.value='手直しした設定';
revisedLife.value=' \n ';
await click(section,'この内容で保存する');
assert(!calls.some(([path,method])=>path==='/api/partner/existence'&&method==='PUT'));
assert.equal(section.querySelector('[role=status]').textContent,'変更後の内容を入力してください。');
assert.equal(document.activeElement,revisedLife);
revisedLife.value='手直しした暮らし';
await click(section,'この内容で保存する');
assert.deepEqual(savedBody,{
  version:0,fingerprint:'start',being:'AI',contact:'C',ai_question:'honest',
  contact_note:'手直しした接点',existence:{form:'手直しした存在',daily_life:'手直しした暮らし'},
  summary:['一行目','二行目'],revised_items:[{ref:'text:1',content:'手直しした設定'}],
  revised_current_life:[{ref:'now:1',content:'手直しした暮らし'}],deactivate_canon_ids:[2],
});
assert(root.querySelector('#partner-requests').textContent.includes('正直に答える'));
await click(section,'一つ前に戻す');
assert(section.textContent.includes('一つ前の設定に戻しました。'));
assert(root.querySelector('#partner-requests').textContent.includes('人として答える'));
assert([...section.querySelectorAll('button')].find(e=>e.textContent==='一つ前に戻す').disabled);
console.log('PASS B2 DOM: quoted onboarding choices, order and warnings, preview editing, selected conflicts, save and Undo');
