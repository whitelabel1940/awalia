import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {readFileSync} from 'node:fs';

const require=createRequire(import.meta.url),{JSDOM}=require('../.tmp/m9b_dom/node_modules/jsdom');
const dom=new JSDOM(readFileSync(new URL('../cbs/web/static/index.html',import.meta.url),'utf8'),{
  url:'http://localhost/#note',runScripts:'outside-only',
});
for(const key of ['window','document','location','history','localStorage'])globalThis[key]=dom.window[key];
let topScrolls=0;
window.scrollTo=()=>{topScrolls++;};
const settle=()=>new Promise(resolve=>setTimeout(resolve,25));
const html='<img src=x onerror=alert(1)><script>悪い文</script>';
const card=(title,sources=[],in_world=false)=>({title,summary:`# 要約\n- **ひとこと**\n${html}`,sources,in_world});
let id=0;
const entry=(date,time,kind,text,attachment=null,expression='neutral',source='activity')=>({
  id:`entry:${++id}`,source,kind,date,time,created_at:`${date}T${time}:00+09:00`,expression,text,card:attachment,
});
const latest='2026-11-25',earlier='2026-11-24',old='2026-10-26';
const note={name:'ソラ',today_haru:'旧画面の文',activities:[{title:'旧画面の活動'}],
  timeline:[
    entry(latest,'15:00','daily_life',`**散歩は気持ちよかった。** ${html}`,null,'smile'),
    entry(latest,'14:00','research','あとで話してみようかな。',card(`**調べたこと** ${html}`,[{title:`*資料* ${html}`}])),
    entry(latest,'13:00','read_book','つづきが楽しみ。',card('物語（2 / 7）',[{title:'物語'}])),
    entry(latest,'12:00','world_activity','窓の灯りがきれいだった。',card('夜の図書室',[{title:'月の地図'}],true)),
    entry(latest,'11:00',null,'なんだかほっとした。',null,'thinking','conversation'),
    entry(earlier,'22:00','browse_shopping','こんな形もあるんだ。',card('かばん',[{title:'布のかばん',observed_at:`${earlier}T22:00:00+09:00`,uri:'javascript:alert(1)'}])),
    entry(earlier,'21:00','research',null,card('カードだけの調べもの',[{title:'参考資料'}])),
    entry('2026-11-16','09:00',null,'先週の独り言',null,'neutral','gap'),
  ],
  timeline_weeks:[{week_start:'2026-11-23',count:7,loaded:true},{week_start:'2026-11-16',count:1,loaded:true},{week_start:old,count:1,loaded:false}],
  life_details:[{id:1,content:'朝は窓を開ける。'}],now_summary:'調べものを始めた。',
  books:[{title:'物語',author:'作者',read_count:2,chunk_count:7}],interests:[{topic:'散歩'}],
  self_forming:[{label:'散歩について',summary:'歩くと気持ちが落ち着く。',scenes:[{id:7,text:'公園を歩くと落ち着く。',dates:[earlier],evidence:[]}]}],
  self_traits:[{id:'2:sig_walk:0',text:'歩くことを大事にするみたい。',scenes:[]}],
  past:['教えてくれた話'],diaries:[],knowing:{understandings:[],facts:[]},
};
const oldEntry=entry(old,'08:30','self_reflection','前に浮かんだこと。');
const weekCalls=[];
let requestCount=0,releaseWeek;
const weekGate=new Promise(resolve=>{releaseWeek=resolve;});
let empty=false;
let noticeTarget='#note/scene-7';
const json=(data,status=200)=>new Response(JSON.stringify(data),{status});
globalThis.fetch=async path=>{
  const {pathname,searchParams}=new URL(path,location.href);
  if(pathname==='/api/note/timeline'){
    weekCalls.push(Object.fromEntries(searchParams));
    if(++requestCount===1){await weekGate;return json({detail:'一時的なエラー'},503);}
    return json({timeline:[oldEntry]});
  }
  if(pathname==='/api/partner')return json({partner:{id:'fixture',name:note.name}});
  if(pathname==='/api/look')return json({expressions:['neutral','smile','thinking']});
  if(pathname==='/api/settings')return json({ai_ready:true,early:{notify:true}});
  if(pathname==='/api/sessions')return json([{id:'test'}]);
  if(pathname==='/api/sessions/test/turns')return json([{id:1,created_at:`${latest}T15:00:00+09:00`,assistant_text:'気づいたこと。',status:'completed',self_forming:true,self_forming_target:noticeTarget}]);
  if(pathname==='/api/note')return json(empty?{name:note.name,timeline:[],timeline_weeks:[]}:note);
  if(pathname==='/api/note/private-settings')return json({categories:{}});
  if(pathname==='/api/share/state')return json({show:false});
  throw new Error(`Unexpected offline request: ${path}`);
};

await import('../cbs/web/static/user.js');
await settle();
const tabs=()=>[...document.querySelectorAll('.note-tabs [role=tab]')];
const panel=()=>document.getElementById('notebook-panel');
function checkTab(index,hash,checkFocus=false){
  assert.equal(location.hash,hash);
  assert.equal(document.getElementById('heading').textContent,tabs()[index].textContent);
  assert.equal(panel().getAttribute('aria-labelledby'),tabs()[index].id);
  assert.deepEqual(tabs().map(tab=>tab.getAttribute('aria-selected')),tabs().map((_,i)=>String(i===index)));
  assert.deepEqual(tabs().map(tab=>tab.tabIndex),tabs().map((_,i)=>i===index?0:-1));
  if(checkFocus)assert.equal(document.activeElement,tabs()[index]);
}
assert.deepEqual(tabs().map(t=>t.textContent),['ソラの時間','ソラのこと','ふたりのこと','あなたのこと']);
checkTab(0,'#note');

const [current,preloaded,archive]=panel().querySelectorAll('.timeline-week');
assert(current.open&&!preloaded.open&&!archive.open);
const days=[...current.querySelectorAll('.timeline-day')];
assert.deepEqual(days.map(d=>[d.querySelector('.timeline-day-head').textContent,d.open]),[['11月25日（水） · 5件',true],['11月24日（火） · 2件',false]]);
const posts=[...current.querySelectorAll('.timeline-post')];
assert.equal(current.querySelectorAll('.timeline-kind').length,0);
assert.deepEqual(posts.map(post=>Boolean(post.querySelector('.timeline-card'))),[false,true,true,true,false,true,true]);
assert.equal(posts[6].querySelector('.timeline-text'),null);
assert.equal(posts[6].querySelector('.timeline-card-title').textContent,'カードだけの調べもの');
assert.match(posts[0].querySelector('.face img').src,/\/looks\/fixture\/smile\?/);
assert.match(posts[4].querySelector('.face img').src,/\/looks\/fixture\/thinking\?/);
assert.equal(posts[0].querySelector('.timeline-meta strong').textContent,'ソラ');
assert.equal(posts[0].querySelector('time').textContent,'15:00');
assert.equal(posts[0].querySelector('time').dateTime,`${latest}T15:00:00+09:00`);
assert.equal(posts[0].querySelector('.timeline-text').textContent,`散歩は気持ちよかった。 ${html}`);
assert.equal(posts[1].querySelector('.timeline-card-title').textContent,`調べたこと ${html}`);
assert.equal(posts[1].querySelector('.timeline-card p:nth-child(2)').textContent,`要約\nひとこと\n${html}`);
assert.equal(posts[1].querySelector('.timeline-sources').textContent,`出典：資料 ${html}`);
assert.equal(posts[2].querySelector('.timeline-sources').textContent,'読んだ本：物語');
assert.equal(posts[3].querySelector('.timeline-sources').textContent,'世界内の出典：月の地図');
assert.match(posts[5].querySelector('.timeline-sources').textContent,/検索結果を見た日 2026-11-24/);
assert.equal(current.querySelectorAll('.timeline-text img,.timeline-card img,script,a').length,0);

preloaded.open=true;
await settle();
assert(preloaded.textContent.includes('先週の独り言'));
assert.equal(weekCalls.length,0);
archive.open=true;
await settle();
assert.equal(archive.querySelector('[role=status]').textContent,'読み込んでいます…');
archive.open=false;
await settle();
archive.open=true;
await settle();
assert.equal(weekCalls.length,1);
releaseWeek();
await settle();
assert.equal(archive.querySelector('[role=status]').textContent,'読み込めませんでした。');
await archive.querySelector('button').onclick();
assert(archive.textContent.includes('前に浮かんだこと。'));
archive.open=false;
await settle();
archive.open=true;
await settle();
assert.deepEqual(weekCalls,[{week:old,character_id:'fixture'},{week:old,character_id:'fixture'}]);
assert.equal(archive.querySelectorAll('article').length,1);

async function key(from,key,index,hash){
  const event=new window.KeyboardEvent('keydown',{key,cancelable:true,bubbles:true});
  tabs()[from].dispatchEvent(event);
  assert(event.defaultPrevented);
  await settle();
  checkTab(index,hash,true);
}
await key(0,'ArrowLeft',3,'#note/user');
await key(3,'ArrowRight',0,'#note');
assert.equal(panel().querySelector(`[data-week="${old}"]`),archive);
await key(0,'ArrowRight',1,'#note/partner');
assert.deepEqual([...panel().querySelectorAll('h3')].map(h=>h.textContent),[
  '暮らしのこと','今の様子','読んでいる本','好きなこと、気になること','あなたが知ったソラのこと','教えてくれた昔の話',
]);
assert(panel().querySelector('.note-header'));
assert(!panel().textContent.includes('旧画面'));
assert(!panel().querySelector('.timeline,.recent-activities'));
await key(1,'ArrowRight',2,'#note/diary');
assert(panel().textContent.includes('ふたりの日記'));
await key(2,'Home',0,'#note');
await key(0,'End',3,'#note/user');

async function route(hash){
  location.hash=hash;
  await settle();
}
for(const [index,hash] of ['#note','#note/partner','#note/diary','#note/user'].entries()){
  await route(hash);
  checkTab(index,hash);
}
await route('#note/scene-7');
checkTab(1,'#note/scene-7');
assert(panel().querySelector('.scene-details').open);
assert.equal(document.activeElement.id,'note-scene-7');
await route('#talk');
const formingLink=()=>document.querySelector('.forming-notice a');
assert.equal(formingLink().hash,'#note/scene-7');
noticeTarget='#note/trait-2%3Asig_walk%3A0';
window.dispatchEvent(new window.Event('focus'));
await settle();
assert.equal(formingLink().hash,noticeTarget);
const beforeFocus=topScrolls;
formingLink().click();
await settle();
checkTab(1,noticeTarget);
assert.equal(document.activeElement.dataset.traitId,'2:sig_walk:0');
await route('#note/forming');
checkTab(1,'#note/forming');
assert.equal(document.activeElement.id,'note-forming');
await route('#note/scene-999');
checkTab(1,'#note/scene-999');
assert.equal(document.activeElement.id,'note-forming');
assert.equal(topScrolls,beforeFocus);
empty=true;
await route('#note/forming');
checkTab(1,'#note/forming');
assert.equal(document.activeElement.id,'note-forming');
await route('#note');
checkTab(0,'#note');
assert(panel().querySelector('.note-closing').textContent.includes('少しずつ残ります'));
assert(!panel().querySelector('article'));
console.log('PASS NT2 offline DOM: notebook tabs, deep links, safe timeline cards, week cache, and retry');
dom.window.close();
