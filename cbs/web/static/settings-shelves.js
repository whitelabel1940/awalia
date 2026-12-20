import {telemetrySettings} from './telemetry.js';
import {researchSettings} from './research.js';
import {api,node,field,select,action,card,partnerId,face,setLookVersion,lookAsset,displayDefaults,shell,icon} from './ui.js';
import {preference,remember,applyTheme,applyAccent,accents} from './theme.js';
import {requestSettings} from './requests.js';
import {existenceSettings} from './existence.js';
import {daysSettings} from './days.js';
import {aiQuestionChoices,openStyleChoices,simpleDecisionDefault,simpleDecisionLabel,simpleDecisionChoices} from './setting-choices.js';
import {settingsNavigation} from './settings-navigation.js';
import {entryNotice,reindexAI} from './settings-entry.js';
import {saveOnEdit} from './settings-save.js';
import {costSettings} from './costs.js';
import {backupSettings,backupError} from './backup.js';
import {importSettings} from './import.js';
import {residentControls,isResident} from './resident.js';
import {voiceQuickSettings} from './voice.js';
import {lookFieldsEmpty} from './look-editor.js';
import {remoteDeviceSettings} from './remote.js';
import {engineSettings,localEngines} from './engines.js';
import {embeddingDownload} from './embedding-download.js';

export const shelves=[['','いまの設定'],['relationship','話し方と関係'],['pace','話しかけと過ごし方'],['look','見た目と声'],['screen','画面と入力'],['ai','AI と費用'],['data','記録とデータ']];
export function settingsRoute(hash){const raw=hash.replace(/^#settings\/?/,'').split('?')[0],aliases={partner:'relationship','partner/requests':'relationship','partner-requests':'relationship','partner/days':'relationship','partner-days':'relationship','partner/pace':'pace','partner/look':'look','partner/history':'data',other:'data'};return aliases[raw]??(shelves.some(([k])=>k===raw)?raw:'');}
const connectionLabel=cfg=>cfg.llm.mode==='simple'?'かんたん（OpenRouter と連携） · '+(cfg.keys.openrouter==='set'?'つながっています':'つながっていません'):cfg.advanced_presets?.some(p=>Object.entries(p.models).every(([k,v])=>(cfg.models[k]||'')===(v||'')))?'キーで設定 · '+({gemini:'Gemini',anthropic:'Claude（Anthropic）',openai:'OpenAI',openrouter:'OpenRouter'})[cfg.models.actor.split('/')[0]]:'詳細設定';
const help=(host,text)=>host.append(node('p',text,'small muted'));
const link=(host,text,href)=>{const a=node('a',text.replace(/ ›$/,''),'btn settings-flow');a.href=href;a.append(icon('right'));host.append(a);return a;};
const details=(host,title)=>{const d=node('details',undefined,'set');d.append(node('summary',title));host.append(d);return d;};
function toggle(host,title,value,change){const l=node('label',undefined,'switch'),e=node('input');e.type='checkbox';e.checked=!!value;e.onchange=()=>change?.(e.checked);l.append(e,node('span',title));host.append(l);return e;}
export async function settingsShelves(parent,name,savedSettings){
  const cfg=savedSettings??await api('/api/settings'),navigation=settingsNavigation(),active=settingsRoute(location.hash),form=node('form',undefined,'settings-layout'),tabs=node('div',undefined,'settings-tabs partner-tabs settings-shelves'),body=node('div',undefined,'set settings-content');form.noValidate=true;form.onsubmit=e=>e.preventDefault();parent.append(form);form.append(tabs,body);tabs.setAttribute('role','tablist');tabs.setAttribute('aria-label','設定の種類');
  async function move(key){if(key===active)return;if(!await navigation.leave())return;history.pushState(null,'',`#settings${key?'/'+key:''}`);parent.replaceChildren();await settingsShelves(parent,name);document.getElementById(`settings-tab-${key||'now'}`)?.focus();}
  const buttons=[];
  for(const [key,title]of shelves){if(key==='relationship'||key==='screen'){const rule=node('span',undefined,'shelf-divider');rule.setAttribute('role','separator');tabs.append(rule);}const b=action(tabs,title,()=>move(key));b.id=`settings-tab-${key||'now'}`;b.setAttribute('role','tab');b.setAttribute('aria-controls','settings-content');b.setAttribute('aria-selected',String(key===active));b.tabIndex=key===active?0:-1;buttons.push(b);b.onkeydown=e=>{if(!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown','Home','End'].includes(e.key))return;e.preventDefault();const i=buttons.indexOf(b),next=e.key==='Home'?0:e.key==='End'?shelves.length-1:(i+(['ArrowRight','ArrowDown'].includes(e.key)?1:-1)+shelves.length)%shelves.length;void move(shelves[next][0]);};}
  body.id='settings-content';body.setAttribute('role','tabpanel');body.setAttribute('aria-labelledby',`settings-tab-${active||'now'}`);
  const put=part=>api('/api/settings',part,'PUT');
  const bind=(input,read,part)=>saveOnEdit(input,v=>put(part(v)),{read});
  const check=(host,title,group,key)=>{const e=toggle(host,title,cfg[group]?.[key]);bind(e,()=>e.checked,v=>({[group]:{[key]:v}}));return e;};
  const choose=(host,title,options,value,part,convert=v=>v)=>{const e=select(host,title,options,value,()=>{});bind(e,()=>convert(e.value),part);return e;};
  const number=(host,title,value,min,max,part,step=1)=>{const e=field(host,title,value,()=>{});e.type='number';e.min=min;e.max=max;e.step=step;bind(e,()=>Number(e.value),part);return e;};
  let requests,days;
  if(active==='relationship'||active==='pace'){
    if(active==='relationship'&&partnerId){
      const persona=await api('/api/persona'),hasExistence=cfg.partner_existence_available===true;
      let answer;
      const paintAnswer=()=>{if(answer)answer.textContent='「AI なの？」への答え方 · '+aiQuestionChoices[persona.ai_question];};
      requests=await requestSettings(body,name,{extra:box=>{
        if(hasExistence){answer=node('p','','small muted');box.append(answer);paintAnswer();}
        else select(box,'「AI なの？」への答え方',aiQuestionChoices,persona.ai_question,v=>persona.ai_question=v);
        const options=Object.fromEntries(openStyleChoices(name).map(([v,l])=>[v,l])),legacy=!persona.open_style;
        if(legacy)options.legacy='パートナーを迎えた時に質問ごとに選んだとおり';
        const e=select(box,'決めなかった場面',options,persona.open_style||'legacy',()=>{}),note=node('p','','small muted');
        e.dataset.transient='true';box.append(note);
        const paint=()=>note.textContent=[openStyleChoices(name).find(([v])=>v===e.value)?.[2],legacy&&e.value==='hinted'?'パートナーを迎えた時に「任せる」を選んだ場面にはヒントがありません。':''].filter(Boolean).join('');
        paint();
        saveOnEdit(e,async v=>{
          const saved=await api('/api/persona',{...persona,open_style:v},'PUT');
          Object.assign(persona,saved);e.querySelector('option[value=legacy]')?.remove();paint();
        },{read:()=>e.value});
      },afterSave:hasExistence?undefined:()=>api('/api/persona',persona,'PUT')});
      if(hasExistence)await existenceSettings(body,{onChanged:state=>{persona.ai_question=state.ai_question;paintAnswer();}});
    }
    if(active==='relationship'){
      if(partnerId&&cfg.days?.has_habits!==undefined)days=await daysSettings(body,name,{habitsParent:node('div')});
      if(partnerId){const unanswered=await api(`/api/characters/${encodeURIComponent(partnerId)}/augment`);if(unanswered.questions.length){const q=card(body,'まだ答えていない質問');help(q,`${name}を迎えた時に答えなかった、性格や過去の場面についての質問です。答えると${name}の人となりに加わります。`);link(q,'追加の質問に答える',`/wizard?augment=${encodeURIComponent(partnerId)}`);}}
      const note=node('p','プライベートなことへの触れ方は、ノートの');const noteLink=node('a','「あなたのこと」');noteLink.href='#note/user';note.append(noteLink,document.createTextNode('で決められます。'));body.append(note);
    }
    if(active==='pace'){
      const greeting=card(body,'話しかけ'),a=cfg.autonomy;let pace=a.opening==='off'?'normal':a.opening;
      const talk=toggle(greeting,'自分から話しかける',a.opening!=='off',v=>frequency.disabled=!v),frequency=choose(greeting,'話しかける頻度',{many:'多め',normal:'ふつう',reserved:'控えめ'},pace,v=>{pace=v;return {autonomy:{opening:v,idle_nudge:true}};});frequency.disabled=!talk.checked;
      greeting.insertBefore(node('p','会いに来た時の挨拶と、間が空いた時の話しかけです。','small muted'),frequency.parentElement);bind(talk,()=>talk.checked,v=>({autonomy:{opening:v?pace:'off',idle_nudge:v}}));
      const quiet=node('div',undefined,'pair');greeting.append(quiet);const hours=Object.fromEntries(Array.from({length:24},(_,i)=>[i,`${String(i).padStart(2,'0')}:00`]));for(const [key,title]of [['quiet_start_hour','静かな時間の開始'],['quiet_end_hour','静かな時間の終了']])choose(quiet,title,hours,a[key],v=>({autonomy:{[key]:v}}),Number);
      help(greeting,'静かな時間は話しかけを控えます。');if(partnerId&&cfg.days?.has_habits!==undefined)days=await daysSettings(node('div'),name,{habitsParent:greeting});
      const sound=node('section',undefined,'set');if(isResident()){sound.append(node('h4','知らせる音'));greeting.append(sound);}
      const own=card(body,'自分の時間'),freq=choose(own,'自主活動の頻度',[['.5','30分ごと'],['1','1時間ごと'],['2','2時間ごと'],['4','4時間ごと'],['8','8時間ごと'],['off','しない']],a.inner_life?String(a.inner_life_interval_hours).replace('0.5','.5'):'off',v=>({autonomy:{inner_life:v!=='off',...(v!=='off'?{inner_life_interval_hours:Number(v)}:{})}}));
      help(own,`アプリが動いている間、この間隔で、自分の時間に何をするかを${name}が考えます。「しない」にすると、下のどれも行いません。`);
      const life=node('fieldset',undefined,'set');own.append(life);life.setAttribute('aria-label','暮らしの時間');
      const daily=a.daily_life||{enabled:true,hours:[12,18,22],reflection:true},schedules={1:[22],2:[12,22],3:[12,18,22],4:[9,12,18,22],5:[9,12,15,18,22]};
      const events=toggle(life,'暮らしの出来事',daily.enabled),eventCount=choose(life,'暮らしの出来事の1日の回数',{'1':'1回','2':'2回','3':'3回','4':'4回','5':'5回'},daily.hours.length,v=>({autonomy:{daily_life:{hours:schedules[v]}}}));
      const paintLife=()=>{eventCount.disabled=!events.checked;};events.addEventListener('change',paintLife);paintLife();bind(events,()=>events.checked,v=>({autonomy:{daily_life:{enabled:v}}}));
      const reflection=toggle(life,'考え事の時間',daily.reflection);bind(reflection,()=>reflection.checked,v=>({autonomy:{daily_life:{reflection:v}}}));
      help(life,'暮らしの出来事は、昼ごろ・夕方・夜など、1日の決まった時刻に残します。考え事は最後の出来事のあとに1回。下の活動の回数とは別に数えます。');
      const things=node('fieldset',undefined,'set activity-list');things.append(node('h4','すること'));things.setAttribute('aria-label','すること');own.append(things);help(things,'オンのものの中から、その時の気持ちで一つ選びます。調べたことや読んだものの話を、会話でしてくることがあります。');
      const limits=details(own,'回数の上限と対象'),grid=node('div',undefined,'settings-limit-grid');limits.append(grid);number(grid,'情報の活動の1日の上限',a.activities_daily_max??6,0,100,v=>({autonomy:{activities_daily_max:v}}));
      const status=cfg.autonomy_status;if(status&&!status.real_world)help(things,`${name}の世界は${status.world_activity?'現実と違う':'連絡の取り方が C の'}ため、調べ物・サイト・本・動画・Wikipedia・買い物は行わず、${status.world_activity?'世界の中で過ごします。':'世界の設定に沿って過ごします。'}`);
      let videoMinutes=a.tools?.watch_video?.max_minutes??20;const paints=[];
      for(const [tool,title,description,short]of [['research','調べ物をする','気になったことをウェブで調べる','調べ物'],['read_source','登録したサイトの記事を読む','下の「よく読むサイト」から選んで読む','サイトの記事'],['read_book','本を読む','青空文庫の本を少しずつ読み進める','本'],['watch_video','動画を観る','よく読むサイトの YouTube チャンネルと、調べ物で見つけた動画から1本観る','動画（本）'],['world_activity','世界の中で過ごす',`${name}の暮らす世界で、日常の用事や出来事を過ごす`,'世界の中で過ごす'],['read_wikipedia','Wikipedia を読む','ウェブで調べられない時の代わり','Wikipedia'],['browse_shopping','買い物の検索結果を眺める','眺めて感想を残すだけ。購入やログインはしない。','買い物の検索']]){
        if(status&&(tool==='world_activity'?!status.world_activity:!status.real_world))continue;
        const spec=a.tools?.[tool]||{enabled:true,daily_max:tool==='watch_video'||tool==='browse_shopping'?1:3},row=node('div',undefined,'set activity-row');things.append(row);const e=toggle(row,title,tool==='research'?a.research&&spec.enabled:spec.enabled),limit=node('span',undefined,'small muted');row.firstChild.append(limit);help(row,description);const availability=status?.tools?.[tool];if(availability?.reason){const note=node('p',availability.reason,availability.state==='unavailable'?'warn activity-status':'small muted activity-status');if(availability.fix)link(note,'AI のつなぎ方を変える ›',availability.fix);row.append(note);}const count=number(grid,short,tool==='research'?a.research_daily_max??spec.daily_max:spec.daily_max,0,100,v=>({autonomy:{tools:{[tool]:{daily_max:v}},...(tool==='research'?{research_daily_max:v}:{})}}));
        const paint=()=>limit.textContent=availability?.state==='unavailable'?'今は使えません':e.checked?`1日 ${count.value}${tool==='watch_video'?`本・${videoMinutes}分`:'回'}まで`:'オフ';paints.push(paint);e.onchange=paint;count.addEventListener('input',paint);paint();bind(e,()=>e.checked,v=>({autonomy:{tools:{[tool]:{enabled:v}},...(tool==='research'?{research:v}:{})}}));
      }
      help(things,'したことと感想は、ノートの「最近のこと」に残ります。');const videoLength=number(grid,'動画1本の長さ（分）',videoMinutes,1,120,v=>({autonomy:{tools:{watch_video:{max_minutes:v}}}}));videoLength.addEventListener('input',()=>{videoMinutes=Number(videoLength.value);for(const paint of paints)paint();});const domains=field(limits,'買い物の検索で見るサイト（カンマ区切り）',(a.tools?.browse_shopping?.domains||[]).join(', '),()=>{});bind(domains,()=>domains.value.split(',').map(s=>s.trim()).filter(Boolean),v=>({autonomy:{tools:{browse_shopping:{domains:v}}}}));help(limits,'それぞれの上限の合計が全体の上限を超えても、全体の上限で止まります。');
      const collapsed=node('p',undefined,'small muted activity-collapsed');own.insertBefore(collapsed,things);const enable=()=>{life.disabled=freq.value==='off';things.disabled=freq.value==='off';things.hidden=limits.hidden=things.disabled;limits.inert=things.disabled;collapsed.hidden=!things.disabled;collapsed.textContent=`すること ${things.querySelectorAll('.activity-row').length}件（オン ${[...things.querySelectorAll('input[type=checkbox]')].filter(e=>e.checked).length}件） · 頻度を選ぶと、ここで選べます`;};freq.addEventListener('change',enable);enable();await sourceSettings(body);
      if(isResident())await residentControls(node('div'),{notifications:sound,conversation:node('div'),autosave:true});
    }
    const guarded=active==='relationship'?[requests,days].filter(Boolean):[days?.habits].filter(Boolean),snap=box=>box.dirty?String(box.dirty()):JSON.stringify([...box.querySelectorAll('input,textarea,select')].map(e=>e.type==='checkbox'?e.checked:e.value)),baselines=new Map(guarded.map(box=>[box,snap(box)]));
    navigation.register(active,body,async()=>{for(const box of guarded)if(snap(box)!==baselines.get(box)&&await (box===days?.habits?box.saveHabits():box.save())===false)return false;},()=>JSON.stringify(guarded.map(box=>snap(box)!==baselines.get(box))));for(const box of guarded)box.onSaved=()=>baselines.set(box,box.dirty?'false':snap(box));
  }
  if(active==='look'){
    const box=card(body,`${name}の見た目`),look=await api('/api/look'),faces=node('div',undefined,'settings-faces'),names={neutral:'ふつう',smile:'笑顔',shy:'照れ',surprised:'驚き',sad:'悲しい',troubled:'困った',thinking:'考え中',pout:'すねる'};
    setLookVersion(partnerId,look.version);
    box.append(faces);for(const slot of look.expressions||[]){const item=node('div');item.append(face(name,slot,[slot]),node('span',names[slot]||slot));faces.append(item);}link(box,'顔と表情を整える ›','/wizard?look=1');if(look.expressions?.length&&lookFieldsEmpty(look)){help(box,`AI はまだ${name}の見た目を知りません。`);link(box,'画像から見た目を書き起こす','/wizard?look=1&describe=1');}box.append(node('h4','扉絵'));if(look.cover){const img=node('img',undefined,'settings-cover');img.src=lookAsset('cover');img.alt='扉絵';box.append(img);}else help(box,'まだありません');link(box,'扉絵を整える ›','/wizard?look=1&use=cover');help(box,'最初と同じように、一つずつ整えます。決めるまでは今の絵のままです。');await voiceQuickSettings(body,cfg,name);
  }
  if(active==='screen'){
    const appearance=card(body,'画面の見た目'),theme=select(appearance,'外観',{system:'端末に合わせる',light:'生成りの紙（ライト）',dark:'夜更けのインク（ダーク）'},preference('theme','system'),()=>{});saveOnEdit(theme,v=>{remember('theme',v);applyTheme(v);});const colours=node('fieldset',undefined,'accent-choices');colours.append(node('legend','差し色'));appearance.append(colours);for(const [key,[label,colour,dark]]of Object.entries(accents)){const option=node('label',undefined,'choice'),radio=node('input'),swatch=node('span',undefined,'swatch');radio.type='radio';radio.name='accent';radio.value=key;radio.checked=document.documentElement.dataset.accent===key;swatch.style.setProperty('--swatch-light',colour);swatch.style.setProperty('--swatch-dark',dark);swatch.setAttribute('aria-hidden','true');option.append(radio,swatch,node('span',label));colours.append(option);}const accentInput=colours.querySelector('input'),saveAccent=saveOnEdit(accentInput,key=>{remember('accent',key);applyAccent(key);},{read:()=>colours.querySelector('input:checked').value});colours.append(accentInput.closest('label').querySelector('[role=status]'));colours.addEventListener('change',saveAccent);help(appearance,'外観と差し色は、この端末にだけ保存します。');
    const display=card(body,'会話とノートの表示');cfg.display={...displayDefaults,...cfg.display};for(const [group,key,title,description]of [['display','split_replies','返答を分けて出す','長い返答を文の区切りでいくつかの吹き出しに分け、少しずつ表示します。'],['display','delay_user','自分の投稿を少し遅らせて出す','送った文の吹き出しを少し待ってから表示します。返答の処理はすぐに始まります。'],['early','notify',`${name}のことを新しく知った時に知らせる`,`会話を通じて${name}の新しい一面がノートに加わった時、会話画面で知らせます。`],['inner','show_monologue',`ノートに「今日の${name}」を表示する`,`${name}が自分の時間に考えた短い一言を、ノートに表示します。`]]){check(display,title,group,key);help(display,description);}
    const input=card(body,'声で入力する');if(!cfg.stt_status?.enabled){const warning=node('p',cfg.stt_status?.reason||'声で入力が使えません','warn');link(warning,'文字起こしの方法を変える ›','/wizard?input=1');input.append(warning);}choose(input,'話し終えた後',{review:'確かめてから送る',send:'自動で送る'},cfg.stt?.auto_send?'send':'review',v=>({stt:{auto_send:v==='send'}}));const length=details(input,'録音の長さ');number(length,'1回の録音の上限（秒）',cfg.stt?.max_seconds??60,1,120,v=>({stt:{max_seconds:v}}));number(length,'止めるまでの無音（秒）',cfg.stt?.silence_seconds??2,.5,10,v=>({stt:{silence_seconds:v}}),.5);link(input,'文字起こしの方法を変える ›','/wizard?input=1');
    if(isResident()){const resident=card(body,'常駐アプリ');help(resident,'PC の常駐アプリで開いた時だけ表示します。');await residentControls(resident,{notifications:node('div'),conversation:resident,ptt:input,autosave:true});}
    if(cfg.models?.stt?.startsWith('local/')){
      const engines=await localEngines();
      if(engines?.updates?.some(item=>item.id==='speech'))await embeddingDownload(body,()=>cfg.models.stt,{
        endpoint:'/api/stt',title:'音声エンジンの更新',label:'音声入力モデル',parameters:()=>({device:cfg.stt?.device||'auto'}),
      }).refresh();
    }
    await remoteDeviceSettings(body);
  }
  if(active==='ai'){
    const box=card(body,'使う AI'),status=node('p','','status');status.setAttribute('role','status');box.append(status);if(cfg.reindex_required)action(box,'記憶の索引を作り直す',()=>reindexAI(text=>status.textContent=text));for(const warning of cfg.warnings||[])box.append(node('p',warning,'warn'));
    unavailableModelWarnings(box,cfg.unavailable_models||[],async part=>{
      const updated=await put(part);
      if(form.parentNode===parent&&settingsRoute(location.hash)==='ai'){
        parent.replaceChildren();
        await settingsShelves(parent,name,updated);
      }
    });
    const connection=node('div',undefined,'settings-value-row');connection.append(node('span','つなぎ方','muted'),node('span',connectionLabel(cfg),'settings-value'));box.append(connection);
    const decisionSummary=node('p',undefined,'small muted');
    const showDecision=({models,llm})=>{
      const model=models.decision;
      const decision=llm.zdr_only&&model?.startsWith('openrouter/')&&model!==simpleDecisionDefault?'':model;
      decisionSummary.textContent=`場面の読み取り: ${decision||'返事の確認と同じ AI'}`;
    };
    if(cfg.llm.mode==='simple'){
      const current=cfg.simple?.actor||cfg.models.actor,candidates=cfg.model_candidates?.actor||[],options=candidates.filter(c=>c.status==='passed').map(c=>[c.model,`${c.label} — ${c.model.replace(/^openrouter\//,'')}`]);
      const model=select(box,'会話のモデル',[...options,['custom','一覧にないモデル名']],options.some(([id])=>id===current)?current:'custom',()=>{}),custom=field(box,'一覧にないモデル名',current.replace(/^openrouter\//,''),()=>{});
      custom.maxLength=245;custom.required=true;custom.parentElement.hidden=model.value!=='custom';model.onchange=()=>custom.parentElement.hidden=model.value!=='custom';
      saveOnEdit(model,v=>v==='custom'?false:put({simple:{actor:v}}));bind(custom,()=>`openrouter/${custom.value.trim().replace(/^openrouter\//,'')}`,v=>({simple:{actor:v}}));
      const decision=select(box,simpleDecisionLabel,simpleDecisionChoices,cfg.simple?.decision??simpleDecisionDefault,()=>{});
      saveOnEdit(decision,async v=>showDecision(await put({simple:{decision:v}})));
      const compare=details(box,'候補の比較と料金の目安'),table=node('table');const head=node('tr');for(const t of ['候補','説明','料金の目安（入力 / 出力）','確認'])head.append(node('th',t));table.append(head);for(const c of candidates){const row=node('tr');for(const t of [c.model,c.description,`$${c.input_usd} / $${c.output_usd}`,c.status==='failed'?'検証で問題あり・選択対象外':'確認済み'])row.append(node('td',t));table.append(row);}const wrapper=node('div',undefined,'model-candidates');wrapper.append(table);compare.append(wrapper);help(compare,'料金は100万トークンあたりの参考値です。実際の料金は OpenRouter で確認してください。一覧にないモデルは動作未確認です。');
    }else {help(box,`会話のモデル · ${cfg.models.actor}`);help(box,'詳細設定では「AI のつなぎ方を変える」で変えます。');}
    showDecision(cfg);box.append(decisionSummary);link(box,'AI のつなぎ方を変える ›','/wizard?ai=1');help(box,'会社・キー・役ごとのモデル・会話を保存しない提供元は、この手順で選び直し、つながるか確かめてから保存します。');await costSettings(body,cfg,structuredClone(cfg),body,{autosave:true});body.append(node('p','返事を出す前に別の AI が、作り話・食い違い・踏み込みすぎを確かめています（常に有効）。','settings-note small muted'));
  }
  if(active==='data'){
    await telemetrySettings(body);
    await engineSettings(body);
    if(cfg.backup_status)backupSettings(body,cfg,{autosave:true,name});const imports=card(body,'会話の取り込み'),flow=node('div');const importButton=action(imports,'ChatGPT や Claude の会話を取り込む',()=>{if(!flow.childNodes.length)importSettings(flow);flow.hidden=!flow.hidden;});importButton.classList.add('settings-flow');importButton.append(icon('right'));flow.hidden=true;imports.append(flow);help(imports,`${name}との以前の会話として、元の日付のまま覚えます。`);if(cfg.developer){const dev=card(body,'開発者モード'),e=toggle(dev,'開発者画面へのリンクを表示する',preference('dev')==='true');help(dev,'この端末にだけ保存します。');const a=link(dev,'開発者画面を開く',`/dev?character=${encodeURIComponent(partnerId)}`);a.hidden=!e.checked;saveOnEdit(e,v=>{remember('dev',String(v));a.hidden=!v;shell('settings',name);});await researchSettings(body,cfg);}
  }
  if(!active)await overview(body,cfg,name);
  entryNotice(body);navigation.activate(active);setTimeout(()=>buttons[shelves.findIndex(([k])=>k===active)].scrollIntoView?.({block:'nearest',inline:'nearest'}),0);
  if(active==='relationship'){const target=document.getElementById(/days/.test(location.hash)?'partner-days':'partner-requests');target?.focus({preventScroll:true});target?.scrollIntoView?.({block:'start'});}
}

function unavailableModelWarnings(parent,failures,save){
  const recoveryButtons=[];
  function recoveryAction(host,label,part){
    recoveryButtons.push(action(host,label,async()=>{
      for(const button of recoveryButtons)button.disabled=true;
      try{await save(part);}
      finally{for(const button of recoveryButtons)button.disabled=false;}
    }));
  }
  for(const failure of failures){
    const warning=node('div',undefined,'warn set');
    warning.append(node('strong',`${failure.role_labels.join('・')} · ${failure.model}`),node('p',failure.message));
    if(failure.embedding_reindex_note){
      warning.append(node('p','記憶の検索が止まっています。別のモデルに変えると記憶の索引の作り直しが必要です。'));
    }
    parent.append(warning);
    if(failure.action_kind==='reset_simple_defaults'){
      recoveryAction(warning,'おすすめの組み合わせに戻す',{simple:{judge:null}});
    }else if(failure.action_kind==='update_or_wizard'){
      warning.append(node('p','アプリの更新で直る場合があります。すぐ変えるには詳細設定から別のモデルを選んでください。'));
      link(warning,'AI のつなぎ方を変える ›','/wizard?ai=1');
    }else{
      let suggestions=failure.suggestions;
      if(failure.action_kind==='switch_simple_actor'){
        const buttons=node('div',undefined,'row');
        for(const candidate of suggestions.filter(c=>c.model.startsWith('openrouter/'))){
          recoveryAction(buttons,`${candidate.label} に切り替える`,{simple:{actor:candidate.model}});
        }
        if(buttons.childNodes.length)warning.append(buttons);
        suggestions=suggestions.filter(c=>!c.model.startsWith('openrouter/'));
        if(!suggestions.length&&buttons.childNodes.length)continue;
      }
      if(suggestions.length)warning.append(node('p','近い候補: '+suggestions.map(c=>c.label).join('、')));
      link(warning,'AI のつなぎ方を変える ›','/wizard?ai=1');
    }
  }
}

async function sourceSettings(parent){const box=card(parent,'よく読むサイト');help(box,'記事を読みに行くサイト・ブログ・YouTube チャンネルです。新しい記事は1日1回まで確かめます。');const list=node('div',undefined,'set');box.append(list);let sources=await api('/api/sources');function render(){list.replaceChildren();for(const source of sources){const row=node('div',undefined,'srow settings-source-row');list.append(row);const info=node('div',undefined,'settings-source-info'),controls=node('div',undefined,'row');row.append(info,controls);info.append(node('p',source.title),node('p',source.url,'small muted'));if(source.kind==='index')help(info,'記事の一覧として新着を確かめます');if(source.kind==='page'&&source.structure_checked&&!source.error)row.append(node('p','このページからは新しい記事を見つけられません。記事が一覧で並んでいるページや、RSS のあるページを登録すると、新しい記事を読めるようになります。','small muted settings-source-note'));const e=toggle(controls,'このサイトを読む',source.enabled);saveOnEdit(e,v=>api(`/api/sources/${source.id}`,{enabled:v},'PATCH'));if(source.error){row.append(node('p',source.error,'warn'));action(row,'もう一度確かめる',async()=>{await api(`/api/sources/${source.id}/test`,{});sources=await api('/api/sources');render();});}action(controls,'外す',async()=>{await api(`/api/sources/${source.id}`,{},'DELETE');sources=sources.filter(s=>s!==source);render();}).classList.add('quiet');}}render();const url=field(box,'サイトの URL','',()=>{});url.type='url';url.maxLength=2048;action(box,'サイトを追加する',async()=>{if(!url.value.trim()||!url.reportValidity())return;sources.push(await api('/api/sources',{url:url.value.trim()}));url.value='';render();});}

async function overview(parent,cfg,name){const [voice,engines]=await Promise.all([partnerId&&cfg.tts?api('/api/voice'):null,localEngines()]);const problems=[];
  for(const update of engines?.updates||[])problems.push([`${update.label}の更新`,update.message,settingsRoute(update.action_href)]);
  for(const failure of cfg.unavailable_models||[]){
    problems.push([`${failure.role_labels.join('・')}のモデルを確認してください`,failure.message,'ai']);
  }
  if(voice?.warning)problems.push(['声の準備に失敗しました',voice.warning.replace(/^声の準備に失敗しました。/,''),'look','声']);if(!cfg.stt_status?.enabled)problems.push(['声で入力が使えません',cfg.stt_status?.reason||'声で入力が使えません','screen','声で入力']);if(cfg.backup_status?.auto_error)problems.push(['この PC のバックアップに失敗しました',backupError(cfg.backup_status.auto_error).replace(/^バックアップに失敗しました。/,''),'data','バックアップ']);if(cfg.backup_status?.scheduled_error)problems.push(['別の場所へのバックアップに失敗しました',backupError(cfg.backup_status.scheduled_error).replace(/^バックアップに失敗しました。/,''),'data','バックアップ']);if(!cfg.backup?.frequency||cfg.backup.frequency==='off')problems.push(['別の場所へのバックアップはまだ設定していません','別の場所へのバックアップはまだ設定していません','data','バックアップ']);if(cfg.reindex_required)problems.push(['記憶の索引の作り直しが必要','記憶の索引の作り直しが必要','ai','AI']);if(cfg.costs?.monthly_guide_usd&&cfg.cost_summary?.month.usd>cfg.costs.monthly_guide_usd)problems.push(['月の目安額を超えました','月の目安額を超えました','ai','今月の費用']);if(problems.length){const issues=card(parent,'確かめてほしいこと');issues.classList.add('settings-issues');for(const [title,reason,target]of problems){const entry=node('a',undefined,'settings-overview-row warn');entry.href=`#settings/${target}`;const text=node('span',undefined,'settings-issue-text');text.append(node('span',title,'settings-issue-title'));if(reason&&reason!==title)text.append(node('span',reason,'settings-issue-detail'));entry.append(text,icon('right'));issues.append(entry);}}const model=cfg.llm.mode==='simple'?cfg.simple?.actor||cfg.models.actor:cfg.models.actor,partner=card(parent,name),app=card(parent,'アプリ'),row=(host,title,value,target,attention=false)=>{const a=node('a',undefined,'settings-overview-row');a.href=`#settings/${target}`;const text=node('span',value,'settings-value');if(attention){text.classList.add('settings-problem');text.prepend(icon('warning'));}a.append(node('span',title,'settings-label'),text,icon('right'));host.append(a);};const requests=partnerId?await api('/api/partner/requests'):null,days=partnerId&&cfg.days?.has_habits!==undefined?await api('/api/partner/days'):null,a=cfg.autonomy,freq={many:'多め',normal:'ふつう',reserved:'控えめ'},hour=v=>String(v).padStart(2,'0')+':00';const lines=requests?.lines||[],avoid=lines.filter(l=>l.kind==='avoid').length;
  const requestSummary=`お願い ${lines.length-avoid}件`+(avoid?`・NG ${avoid}件`:'');
  row(partner,'話し方',`一人称「${requests?.fields.first_person||''}」・呼び方「${requests?.fields.second_person||''}」・${requestSummary}`,'relationship');row(partner,'大切な日',days?.days.length?`誕生日・記念日 ${days.days.length}件`:'なし','relationship?focus=days');row(partner,'話しかけ',a.opening==='off'?'オフ':`${freq[a.opening]}・静かな時間 ${hour(a.quiet_start_hour)}〜${hour(a.quiet_end_hour)}`,'pace');row(partner,'自分の時間',(a.inner_life?`${a.inner_life_interval_hours===.5?'30分':a.inner_life_interval_hours+'時間'}ごと・${Object.entries(a.tools||{}).filter(([k,v])=>v.enabled&&(k!=='research'||a.research)).length}種類`:'しない')+unavailableNote(cfg),'pace');row(partner,'声',(cfg.tts?.enabled?`使う${cfg.tts.autoplay?'・新しい返答を読み上げる':''}`:'使わない')+(voice?.warning?' · 準備に失敗':''),'look',!!voice?.warning);row(app,'画面',`${{system:'端末に合わせる',light:'ライト',dark:'ダーク'}[preference('theme','system')]}・${accents[document.documentElement.dataset.accent]?.[0]||''}`,'screen');row(app,'声で入力',cfg.stt_status?.enabled?(cfg.stt?.auto_send?'自動で送る':'確かめてから送る'):cfg.stt_status?.reason||'使えません','screen',!cfg.stt_status?.enabled);row(app,'AI',`${cfg.llm.mode==='simple'?'かんたん（OpenRouter）':connectionLabel(cfg)} · ${(cfg.model_candidates?.actor||[]).find(c=>c.model===model)?.label||model.replace(/^openrouter\//,'')}`,'ai');row(app,'今月の費用',`$${Number(cfg.cost_summary?.month.usd||0).toFixed(2)} · ${cfg.costs?.monthly_guide_usd?`目安額 $${cfg.costs.monthly_guide_usd}`:'目安額なし'}`,'ai');row(app,'バックアップ',`この PC: ${cfg.backup_status?.auto_error?'失敗':cfg.backup_status?.auto_success?new Date(cfg.backup_status.auto_success).toLocaleString('ja-JP'):'まだありません'} · 別の場所: ${cfg.backup_status?.scheduled_error?'失敗':{daily:'毎日',weekly:'毎週'}[cfg.backup?.frequency]||'未設定'}`,'data',!!cfg.backup_status?.auto_error||!!cfg.backup_status?.scheduled_error||!cfg.backup?.frequency||cfg.backup.frequency==='off');}

function unavailableNote(cfg){const n=Object.entries(cfg.autonomy_status?.tools||{}).filter(([k,v])=>v.state==='unavailable'&&cfg.autonomy.tools?.[k]?.enabled&&(k!=='research'||cfg.autonomy.research)).length;return n?`（今は使えないもの ${n}件）`:'';}
