import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';

const require=createRequire(import.meta.url),{JSDOM}=require('../.tmp/m9b_dom/node_modules/jsdom');
const html=readFileSync(new URL('../cbs/web/static/index.html',import.meta.url),'utf8');
const json=(data,status=200)=>new Response(JSON.stringify(data),{status});
const tick=async()=>{for(let i=0;i<12;i++)await new Promise(resolve=>setImmediate(resolve));};
function mount(markup,url){
  const dom=new JSDOM(markup,{url,pretendToBeVisual:true});
  for(const key of ['window','document','location','history','localStorage'])globalThis[key]=dom.window[key];
  window.scrollTo=()=>{};
  window.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
  window.HTMLDialogElement.prototype.close=function(){this.open=false;};
  return dom;
}
function button(text,root=document){
  const matched=[...root.querySelectorAll('button')].find(item=>item.textContent===text&&!item.closest('[hidden]'));
  assert(matched,text);
  return matched;
}
const submit=form=>form.onsubmit({preventDefault(){}});
const expires='2026-12-14T12:05:00+09:00';
const pc=mount(html,'http://localhost/#settings/screen'),calls=[];
let enabled=false,approved=false,pairing=false,trial=false;
let devices=[{id:'device1',name:'<Pixel 9>',created_at:expires,last_seen_at:expires},
  {id:'device2',name:'iPhone',created_at:expires}];
const note={name:'ソラ',current_expression:'neutral',status_line:'お茶を飲んでいる',nearby_days:[{name:'記念日',date:'2026-12-14',in_days:0}],
  life_details:[{id:1,content:'朝は紅茶'}],aspects:{beliefs:[{id:2,content:'ゆっくり話す'}]},
  knowing:{understandings:[
    {id:1,kind:'interest',text:'本が好き',stage:'likely',stage_label:'もう少しで',evidence:[],counterevidence:[]},
    {id:2,kind:'shared',text:'本を貸し合う',stage:'likely',evidence:[],counterevidence:[]},
  ],facts:[{id:1,content:'図書館に行った'}]},
  diaries:[{day:'2026-12-14',summary:'本を読んだ日',partner_comment:'また本を貸すね'}]};
const cfg={display:{},tts:{enabled:true,autoplay:true},photos:{enabled:true},stt_status:{enabled:true}};
let revoked=false;
globalThis.fetch=async(path,options={})=>{
  const route=new URL(path,location.href).pathname,method=options.method||'GET';
  const body=options.body?JSON.parse(options.body):null;
  calls.push({route,method,body});
  if(route==='/api/remote/status')return json({remote:true,trial,enabled,approved,pairing_open:pairing});
  if(route==='/api/remote/devices'&&method==='GET')return json({trial,enabled,devices,pairing:{active:pairing,expires_at:pairing?expires:null}});
  if(route==='/api/remote/devices'&&method==='DELETE'){devices=[];pairing=false;return json({revoked:true});}
  if(route.startsWith('/api/remote/devices/')&&method==='DELETE'){
    devices=devices.filter(device=>device.id!==route.split('/').at(-1));return json({revoked:true});
  }
  if(route==='/api/remote/enabled'&&method==='PUT'){enabled=body.enabled;return json({enabled});}
  if(route==='/api/remote/pair-code'&&method==='POST'){pairing=true;return json({code:'ABCD-2345',expires_at:expires,ttl_seconds:300});}
  if(route==='/api/remote/pair-code'&&method==='DELETE'){pairing=false;return json({cancelled:true});}
  if(route==='/api/remote/pair'){
    if(body.code!=='ABCD-2345')return json({detail:'承認コードが一致しないか、有効期限が切れています。'},401);
    revoked=false;approved=true;return json({approved});
  }
  if(route==='/api/remote/logout'){approved=false;return json({logged_out:true});}
  if(revoked)return json({detail:'この端末は承認されていません。',remote_auth_required:true},401);
  if(route==='/api/partner')return json({partner:{id:'fixture',name:'ソラ'}});
  if(route==='/api/look')return json({expressions:[]});
  if(route==='/api/sessions')return json([{id:'session'}]);
  if(route==='/api/sessions/session/turns')return json([]);
  if(route==='/api/remote/client-config'||route==='/api/settings')return json(cfg);
  if(route==='/api/note')return json(note);
  if(route==='/api/llm/failures')return json({notices:[]});
  if(route==='/api/note/diaries/2026-12-14/comment'&&method==='PUT')return json({saved:true});
  throw Error('Unexpected offline endpoint '+method+' '+route);
};

const {settingsShelves}=await import('../cbs/web/static/settings-shelves.js');
const screen=()=>document.getElementById('screen');
await settingsShelves(screen(),'ソラ',cfg);
const card=[...document.querySelectorAll('.card')].find(box=>box.querySelector('h3')?.textContent==='スマホからの接続');
assert(card);
assert.equal(card.querySelector('input').checked,false);
assert.equal(card.querySelector('button'),null);
card.querySelector('input').checked=true;
await card.querySelector('input').onchange();
assert.deepEqual(calls.find(call=>call.route==='/api/remote/enabled'),{route:'/api/remote/enabled',method:'PUT',body:{enabled:true}});
await button('新しい端末を承認する',card).onclick();
assert.equal(card.querySelector('.remote-code').textContent,'ABCD-2345');
assert(card.textContent.includes('5 分'));
assert(card.textContent.includes('<Pixel 9>'));
await button('取り消す',card).onclick();
assert(!card.querySelector('.remote-code'));
await button('解除する',card).onclick();
assert(!card.textContent.includes('<Pixel 9>'));
const revokeAll=button('すべての端末を解除する',card).onclick();
await button('すべて解除する',document.querySelector('dialog')).onclick();
await revokeAll;
assert(card.textContent.includes('承認済みの端末はありません。'));
trial=true;screen().replaceChildren();await settingsShelves(screen(),'ソラ',cfg);
assert(screen().textContent.includes('お試しではスマホからの接続は使えません。'));
pc.window.close();

// A forwarded request can reach the app with a loopback browser hostname.
const phone=mount(html.replace('<html lang="ja">','<html lang="ja" data-remote-client>'),'http://localhost/#talk');
trial=false;enabled=false;calls.length=0;
localStorage.setItem('cbs.dev','true');
const {applyTheme,applyAccent}=await import('../cbs/web/static/theme.js');
applyTheme();applyAccent();
await import('../cbs/web/static/user.js');await tick();
const element=id=>document.getElementById(id);
assert.deepEqual(calls.map(c=>c.route),['/api/remote/status']);
assert(element('menu').hidden&&element('composer').hidden);
assert(screen().textContent.includes('PC 側でスマホからの接続がオフ'));
enabled=true;
await button('状態を再確認する').onclick();
let form=screen().querySelector('form');
const code=form.querySelector('[autocomplete="one-time-code"]');
assert.equal(code.getAttribute('autocapitalize'),'characters');
code.value='WRONG';await submit(form);
assert(screen().textContent.includes('承認コードが一致しない'));
code.value='ABCD-2345';form.querySelector('input').value='Pixel';
await submit(form);await tick();
assert(calls.some(c=>c.route==='/api/remote/pair'&&c.body.device_name==='Pixel'));
assert(calls.some(c=>c.route==='/api/remote/client-config'));
assert(!element('menu').hidden&&!element('composer').hidden);
assert(!document.querySelector('.dev-link,[data-news-link]'));
assert(document.querySelector('.chat-band').textContent.includes('ソラ'));

async function navigate(hash){
  history.replaceState(null,'',hash);
  window.dispatchEvent(new window.Event('hashchange'));
  await tick();
}
await navigate('#settings');
assert.equal(element('heading').textContent,'この端末の設定');
const autoplay=screen().querySelector('input[type=checkbox]');
assert.equal(autoplay.checked,false);
autoplay.checked=true;autoplay.onchange();
assert.equal(localStorage.getItem('cbs.voiceLocalAutoplay'),'on');
const [theme,accent]=screen().querySelectorAll('select');
theme.value='dark';theme.dispatchEvent(new window.Event('input'));
accent.value='evergreen';accent.dispatchEvent(new window.Event('input'));
assert.equal(localStorage.getItem('cbs.theme'),'dark');
assert.equal(localStorage.getItem('cbs.accent'),'evergreen');

await navigate('#note/user');
assert(screen().textContent.includes('図書館に行った'));
assert(screen().textContent.includes('本が好き'));
assert(screen().textContent.includes('プライベートなことや記録の編集は PC の Awalia から行えます'));
await navigate('#note/partner');
assert(screen().textContent.includes('朝は紅茶'));
assert(screen().textContent.includes('ゆっくり話す'));
assert(![...screen().querySelectorAll('button')].some(b=>/^(直す|消す|書き足す|設定や会話から見つける)$/.test(b.textContent)));
assert(screen().querySelector('.note-cover-hint').hidden);
await navigate('#note/diary');
assert(![...screen().querySelectorAll('button')].some(b=>/^(シェア|違う|忘れて)$/.test(b.textContent)));
const comment=screen().querySelector('textarea');
comment.value='また明日';comment.dispatchEvent(new window.Event('input'));
await button('コメントを保存').onclick();
assert(calls.some(c=>c.route==='/api/note/diaries/2026-12-14/comment'&&c.method==='PUT'&&c.body.comment==='また明日'));
assert(screen().querySelector('.diary-comment-text').textContent==='また明日');
assert(!calls.some(c=>/^\/api\/(?:settings|restore\/notice|news|costs\/notice|share\/|note\/private|proactive\/)/.test(c.route)));

await navigate('#settings');
const logout=button('この端末の接続を解除する').onclick();
await button('接続を解除する',document.querySelector('dialog')).onclick();
await logout;
assert(screen().querySelector('form'));
assert(element('menu').hidden&&element('composer').hidden);
form=screen().querySelector('form');form.querySelector('[autocomplete="one-time-code"]').value='ABCD-2345';
await submit(form);
assert.equal(location.hash,'#talk');

await navigate('#settings');
const interruptedLogout=button('この端末の接続を解除する').onclick();
const {api}=await import('../cbs/web/static/ui.js');
approved=false;revoked=true;
await assert.rejects(api('/api/note'),{remoteAuthRequired:true});
await interruptedLogout;await tick();
assert(!document.querySelector('dialog[open]'));
form=screen().querySelector('form');form.querySelector('[autocomplete="one-time-code"]').value='ABCD-2345';
await submit(form);

// The send path parses SSE itself. Its 401 must also erase the protected screen.
element('message').value='続きの会話';approved=false;revoked=true;
element('composer').dispatchEvent(new window.Event('submit',{cancelable:true}));
await tick();
assert(calls.some(c=>c.route.endsWith('/messages/stream')));
assert(screen().querySelector('form'));
assert(element('menu').hidden&&element('composer').hidden);
assert.equal(element('message').value,'');
assert(!screen().textContent.includes('続きの会話'));
assert.equal(document.activeElement.textContent,'スマホから接続する');
phone.window.close();
console.log('PASS MB2 offline DOM: PC approval and revocation, remote access gate and logout, local settings, note permissions and revoked send');
