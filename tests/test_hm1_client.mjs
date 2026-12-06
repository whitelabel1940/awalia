import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {readFileSync} from 'node:fs';

const require=createRequire(import.meta.url),{JSDOM}=require('../.tmp/m9b_dom/node_modules/jsdom');
const dom=new JSDOM(readFileSync(new URL('../cbs/web/static/index.html',import.meta.url),'utf8'),{
  url:'https://unit.invalid/#note/partner',runScripts:'outside-only',
});
for(const key of ['window','document','location','localStorage','history'])globalThis[key]=dom.window[key];
window.scrollTo=()=>{};
dom.window.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
dom.window.HTMLDialogElement.prototype.close=function(){this.open=false;};

const route='/api/note/aspects';
const note={name:'ソラ',aspects:{beliefs:[],communication:[],limits:{belief:4,communication:3}}};
const html='<img src=x onerror=alert(1)>';
const draft={beliefs:[{content:`事情を比べる ${html}`,based_on:`実際の相談 ${html}`},
  {content:'採らない考え',based_on:'別の相談'}],communication:[{content:'先に気持ちを聞く',based_on:'自分から尋ねた'}]};
let next=0;
const writes=[];
function add({kind,content},origin){
  const key=kind==='belief'?'beliefs':'communication';
  note.aspects[key].push({id:++next,kind,content,origin});
}
globalThis.fetch=async(path,options={})=>{
  const url=new URL(path,location.href);
  const body=options.body?JSON.parse(options.body):undefined;
  let value;
  if(url.pathname==='/api/partner')value={partner:{id:'fixture',name:'ソラ'}};
  else if(url.pathname==='/api/settings')value={ai_ready:true,tts:{enabled:false}};
  else if(url.pathname==='/api/sessions')value=[];
  else if(url.pathname==='/api/look')value={expressions:[]};
  else if(url.pathname==='/api/note')value=note;
  else if(url.pathname.startsWith(route)){
    assert.equal(url.searchParams.get('character_id'),'fixture');
    writes.push({path:url.pathname,method:options.method,body});
    if(url.pathname===`${route}/draft`)value=draft;
    else if(url.pathname===route){add(body,'user');value={saved:true};}
    else if(url.pathname===`${route}/draft/apply`){for(const item of body.items)add(item,'draft');value={saved:true};}
    else{
      const id=Number(url.pathname.split('/').at(-1));
      const items=Object.values(note.aspects).filter(Array.isArray).find(list=>list.some(item=>item.id===id));
      const index=items.findIndex(item=>item.id===id);
      if(options.method==='PUT')items[index].content=body.content;
      else if(options.method==='DELETE')items.splice(index,1);
      else assert.fail(options.method);
      value={saved:true};
    }
  }else throw Error(`Unexpected offline request ${url.pathname}`);
  return new Response(JSON.stringify(value));
};

const tick=async()=>{for(let i=0;i<15;i++)await new Promise(r=>setImmediate(r));};
const button=(text,parent=document)=>[...parent.querySelectorAll('button')].find(b=>b.textContent===text);
const enter=(input,text)=>{input.value=text;input.dispatchEvent(new window.Event('input',{bubbles:true}));};
const panel=()=>document.getElementById('notebook-panel');
const card=()=>[...panel().querySelectorAll('section.card')].find(e=>e.querySelector('h3')?.textContent==='考え方と話し方のくせ');

await import('../cbs/web/static/user.js');await tick();
assert(card());
assert.deepEqual([...card().querySelectorAll('h4')].map(e=>e.textContent),['大事にしている考え方','話の進め方のくせ']);
assert(panel().textContent.includes('まだ、白いページです。'));
assert(!button('設定や会話から見つける',card()).disabled);

const group=()=>card().querySelector('section');
await button('書き足す',group()).onclick();
assert(button('保存する',group()).disabled);
enter(group().querySelector('textarea'),'  事情を聞いてから決める  ');
await button('保存する',group()).onclick();
assert.deepEqual(writes.at(-1),{path:route,method:'POST',body:{kind:'belief',content:'事情を聞いてから決める'}});
assert(group().textContent.includes('事情を聞いてから決める'));
assert(!panel().textContent.includes('まだ、白いページです。'));
await button('直す',group()).onclick();
assert.equal(group().querySelector('textarea').value,'事情を聞いてから決める');
enter(group().querySelector('textarea'),`気持ちも聞いてから決める ${html}`);
await button('保存する',group()).onclick();
assert.equal(writes.at(-1).method,'PUT');
assert(group().textContent.includes(html));
assert.equal(group().querySelectorAll('img').length,0);

const deletion=button('消す',group()).onclick();await tick();
await button('消す',document.querySelector('dialog')).onclick();await deletion;
assert.equal(writes.at(-1).method,'DELETE');
assert(panel().textContent.includes('まだ、白いページです。'));

await button('設定や会話から見つける',card()).onclick();
assert.equal(writes.at(-1).path,`${route}/draft`);
assert(!card().textContent.includes('実際の相談'));
assert.equal(card().querySelectorAll('img').length,0);
assert(button('選んだ内容を保存',card()).disabled);
let [first,second,third]=card().querySelectorAll('input[type=checkbox]');
first.click();second.click();second.click();third.click();
const [input]=card().querySelectorAll('textarea');
assert.equal(input.value,draft.beliefs[0].content);assert.equal(input.maxLength,140);
enter(input,'  ');assert(button('選んだ内容を保存',card()).disabled);
enter(input,'事情を比べて考える');await button('選んだ内容を保存',card()).onclick();
assert.deepEqual(writes.at(-1),{path:`${route}/draft/apply`,method:'POST',body:{items:[
  {kind:'belief',content:'事情を比べて考える',based_on:draft.beliefs[0].based_on},
  {kind:'communication',content:draft.communication[0].content,based_on:draft.communication[0].based_on},
]}});
assert(card().textContent.includes('事情を比べて考える')&&card().textContent.includes('先に気持ちを聞く'));
assert(!card().textContent.includes('採らない考え'));
await button('設定や会話から見つける',card()).onclick();
const count=writes.length;
await button('閉じる',card()).onclick();
assert.equal(writes.length,count);
assert.equal(card().querySelectorAll('textarea').length,0);
assert.equal(document.activeElement,button('設定や会話から見つける',card()));

for(let n=0;n<3;n++){
  await button('書き足す',group()).onclick();
  enter(group().querySelector('textarea'),`手で加えた考え ${n}`);
  await button('保存する',group()).onclick();
}
assert(button('書き足す',group()).disabled);
await button('設定や会話から見つける',card()).onclick();
assert([...card().querySelectorAll('input[type=checkbox]')].slice(0,2).every(checkbox=>checkbox.disabled));

console.log('PASS HM1 DOM: zero-state notebook, scoped edits, safe draft text and selected adoption');
process.exit(0);
