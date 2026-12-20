import {api,node,action,card,field,select,confirmDialog} from './ui.js';
import {preference,remember,applyTheme,applyAccent,accents} from './theme.js';
import {localAutoplayEnabled,setLocalAutoplay} from './voice.js';

const endpoint='/api/remote';
const retryLabel='状態を再確認する';
const localTime=value=>new Date(value).toLocaleString('ja-JP',{dateStyle:'medium',timeStyle:'short'});

function remoteSwitch(parent,title,checked,change){
  const label=node('label',undefined,'switch'),input=node('input');
  input.type='checkbox';input.checked=checked;input.onchange=()=>change(input.checked);
  label.append(input,node('span',title));parent.append(label);
  return input;
}

export async function remoteDeviceSettings(parent){
  const box=card(parent,'スマホからの接続');
  const status=node('p',undefined,'status');status.setAttribute('role','status');
  const summary=node('div',undefined,'set'),controls=node('div',undefined,'set remote-devices');
  box.append(summary,controls,status);
  let cfg,code,busy=false,timer,revision=0;

  async function refresh(){
    const request=++revision;
    const state=await api(endpoint+'/devices');
    if(request!==revision)return false;
    if(code?.expires_at!==state.pairing.expires_at)code=null;
    cfg=state;
    return true;
  }
  function schedule(){
    clearTimeout(timer);
    if(busy||!cfg?.pairing.active)return;
    timer=setTimeout(async()=>{
      if(!box.isConnected||busy)return;
      const previous=cfg.pairing.expires_at;
      try{
        if(await refresh()&&previous!==cfg.pairing.expires_at){
          const focused=controls.contains(document.activeElement);
          paint();if(focused)pairingControl('button')?.focus();
        }
        schedule();
      }catch(error){status.textContent=error.message;schedule();}
    },2000);
    timer.unref?.();
  }
  async function update(operation,focus){
    if(busy)return;
    busy=true;revision++;clearTimeout(timer);summary.inert=controls.inert=true;status.textContent='';
    try{await operation();await refresh();paint();}
    catch(error){status.textContent=error.message;paint();}
    finally{busy=false;summary.inert=controls.inert=false;focus?.()?.focus();schedule();}
  }
  function paint(){
    summary.replaceChildren();controls.replaceChildren();
    if(!cfg)return;
    if(cfg.trial){
      summary.append(node('p','お試しではスマホからの接続は使えません。','small muted'));
      return;
    }
    remoteSwitch(summary,'スマホからの接続を許可する',cfg.enabled,enabled=>update(
      ()=>api(endpoint+'/enabled',{enabled},'PUT'),()=>summary.querySelector('input')));
    summary.append(node('p','オンにすると、承認した端末から会話・写真・ノート・声の再生を使えます。API キーやバックアップ・設定の変更は PC からだけ行えます。','small muted'));
    if(!cfg.enabled)return;

    const pairing=node('div',undefined,'set');controls.append(pairing);
    action(pairing,'新しい端末を承認する',()=>update(async()=>{
      code=await api(endpoint+'/pair-code',{});
    },()=>pairingControl('[data-remote-code]')));
    if(cfg.pairing.active){
      if(code){
        const shown=node('strong',code.code,'remote-code');shown.tabIndex=-1;shown.dataset.remoteCode='';
        pairing.append(shown,node('p','スマホで Awalia を開いて、このコードを入力してください。','small'));
      }
      const expires=node('time',localTime(cfg.pairing.expires_at));expires.dateTime=cfg.pairing.expires_at;
      const deadline=node('p','承認コードの有効期限は 5 分です。期限 ','small muted');deadline.append(expires);pairing.append(deadline);
      action(pairing,'取り消す',()=>update(()=>api(endpoint+'/pair-code',{},'DELETE'),()=>pairingControl('button')));
    }
    controls.append(node('h4','承認済みの端末'));
    if(!cfg.devices.length)controls.append(node('p','承認済みの端末はありません。','small muted'));
    for(const device of cfg.devices){
      const row=node('div',undefined,'remote-device row'),info=node('div');
      const value=device.last_seen_at||device.created_at,label=device.last_seen_at?'最終接続':'承認';
      const stamp=node('p',label+' ','small muted'),time=node('time',localTime(value));time.dateTime=value;stamp.append(time);
      info.append(node('p',device.name),stamp);row.append(info);controls.append(row);
      const revoke=action(row,'解除する',()=>update(()=>api(endpoint+'/devices/'+encodeURIComponent(device.id),{},'DELETE'),()=>pairingControl('button')));
      revoke.setAttribute('aria-label',device.name+'の接続を解除する');
    }
    if(cfg.devices.length)action(controls,'すべての端末を解除する',async()=>{
      if(await confirmDialog('承認済みの端末をすべて解除しますか？','すべて解除する')){
        await update(()=>api(endpoint+'/devices',{},'DELETE'),()=>pairingControl('button'));
      }
    });
  }
  const pairingControl=selector=>controls.firstElementChild?.querySelector(selector);
  try{await refresh();paint();schedule();}
  catch(error){status.textContent=error.message;}
}

function suggestedName(){
  const ua=window.navigator.userAgent;
  return /iPhone/.test(ua)?'iPhone':/iPad/.test(ua)?'iPad':/Android/.test(ua)?'Android':'スマートフォン';
}

export function remoteApproval(parent,state,retry,connect){
  parent.replaceChildren();
  const box=card(parent);box.classList.add('remote-approval');
  const heading=node('h1','スマホから接続する');heading.tabIndex=-1;box.append(heading);
  const message=node('p',undefined,'status');message.setAttribute('role','status');
  if(state?.checking){
    message.textContent='接続の状態を確認しています…';box.append(message);
    return;
  }
  if(state?.trial||state?.enabled===false){
    box.append(node('p','いまは PC 側でスマホからの接続がオフになっています。PC の Awalia で「設定 → 画面と入力 → スマホからの接続」をオンにしてから、この画面を開き直してください。'));
    action(box,retryLabel,retry);
  }else if(!state||state.error){
    box.append(node('p',state?.error||'PC の Awalia に接続できませんでした。接続を確かめてから、もう一度お試しください。'));
    action(box,retryLabel,retry);
  }else{
    box.append(node('p','PC の Awalia で「新しい端末を承認する」を押して、表示された承認コードを入力してください。'));
    const form=node('form',undefined,'set');
    const name=field(form,'端末名',suggestedName(),()=>{});name.maxLength=40;
    const code=field(form,'承認コード','',()=>{});code.required=true;code.placeholder='XXXX-XXXX';
    code.setAttribute('autocapitalize','characters');code.autocomplete='one-time-code';code.spellcheck=false;
    const submit=node('button','この端末を承認する','btn primary');submit.type='submit';form.append(submit);
    form.onsubmit=async event=>{
      event.preventDefault();
      if(submit.disabled)return;
      submit.disabled=true;message.textContent='';
      try{await api(endpoint+'/pair',{code:code.value,device_name:name.value});await connect();}
      catch(error){message.textContent=error.message;code.focus();code.select();}
      finally{submit.disabled=false;}
    };
    box.append(form);
  }
  box.append(message);heading.focus();
}

export function remoteClientSettings(parent,disconnected){
  const voice=card(parent,'声');
  remoteSwitch(voice,'この端末で自動で読み上げる',localAutoplayEnabled(),setLocalAutoplay);
  const appearance=card(parent,'画面の見た目');
  select(appearance,'外観',{system:'端末に合わせる',light:'生成りの紙（ライト）',dark:'夜更けのインク（ダーク）'},
    preference('theme','system'),value=>{remember('theme',value);applyTheme(value);});
  select(appearance,'差し色',Object.entries(accents).map(([key,[label]])=>[key,label]),
    document.documentElement.dataset.accent,value=>{remember('accent',value);applyAccent(value);});
  const connection=card(parent,'この端末の接続');
  action(connection,'この端末の接続を解除する',async()=>{
    if(!await confirmDialog('この端末の接続を解除しますか？','接続を解除する'))return;
    await api(endpoint+'/logout',{});await disconnected();
  });
  connection.append(node('p','パートナー・AI・バックアップなどの設定は PC の Awalia から変更できます。','small muted'));
}
