import {isRemoteClient} from './resident.js';
import {action,api,card,confirmDialog,icon,node} from './ui.js';

export async function localEngines(){
  if(isRemoteClient())return null;
  try{return await api('/api/engines');}
  catch{return null;}
}

const updateDismissedKey='cbs.engineUpdateDismissed';
const updateSnoozeMs=3*24*60*60*1000;

export async function checkEngineUpdateNotice(parent,{active,now=Date.now}={}){
  if(isRemoteClient()){
    parent.querySelector('.engine-update-banner')?.remove();
    return;
  }
  const updates=(await localEngines())?.updates;
  if(active&&!active())return;
  const existing=parent.querySelector('.engine-update-banner');
  if(!updates?.length||isRemoteClient()){
    existing?.remove();
    return;
  }
  const key=updates.map(u=>`${u.id}:${u.installed_version}->${u.target_version}`).sort().join(',');
  let snoozed=false;
  try{
    const saved=JSON.parse(localStorage.getItem(updateDismissedKey)||'null');
    snoozed=saved?.key===key&&Number(saved.until)>now();
  }catch{}
  if(snoozed){existing?.remove();return;}

  const first=updates[0],banner=existing||node('aside',undefined,'engine-update-banner');
  banner.setAttribute('role','status');
  const link=node('a','更新する','btn');link.href=first.action_href;
  const later=node('button','あとで','btn quiet');later.type='button';
  later.onclick=()=>{
    try{localStorage.setItem(updateDismissedKey,JSON.stringify({key,until:now()+updateSnoozeMs}));}catch{}
    banner.remove();
  };
  const actions=node('div',undefined,'engine-update-actions');actions.append(link,later);
  banner.replaceChildren(node('p',first.message),actions);
  if(parent.firstElementChild!==banner)parent.prepend(banner);
}

export function engineUpdateLabel(state){
  if(!state.engine_update)return null;
  const {installed_version:installed,target_version:target}=state;
  return '音声エンジンを更新する'+(installed&&target?`（${installed} → ${target}）`:'');
}

const size=value=>value>=1e9?`${(value/1e9).toFixed(1)} GB`:value>=1e6?`${Number((value/1e6).toFixed(1))} MB`:`${Math.ceil(value/1e3)} KB`;

export async function engineSettings(parent){
  const inventory=await localEngines();
  if(!inventory?.items)return;
  const box=card(parent,'ローカルのエンジンとモデル'),body=node('div',undefined,'engine-inventory'),status=node('p','','status');
  status.setAttribute('role','status');box.append(body,status);

  function render(data){
    body.replaceChildren();
    const installed=data.items.filter(item=>item.status!=='not_installed');
    if(!installed.length)body.append(node('p','取得済みのエンジンやモデルはありません。','small muted'));
    for(const item of installed){
      const row=node('div',undefined,'engine-inventory-row');
      row.append(node('strong',item.label),node('span',`${item.summary} · ${size(item.size_bytes)}`,'small muted'));
      if(item.status==='update_available'){
        const link=node('a','更新する','btn settings-flow');link.href=item.update_href;link.append(icon('right'));row.append(link);
      }
      body.append(row);
    }
    const old=data.reclaimable.items;
    if(!old.length){body.append(node('p','整理できる古いファイルはありません。','small muted'));return;}
    body.append(node('p',`整理できる容量は約 ${size(data.reclaimable.total_bytes)} です。`));
    const list=node('ul',undefined,'small muted');
    for(const item of old)list.append(node('li',`${item.label} · ${size(item.size_bytes)}`));
    body.append(list);
    if(inventory.trial){body.append(node('p','お試しでは整理しません。','small muted'));return;}
    action(body,'古いエンジンとモデルを整理する',async()=>{
      try{
        if(!await confirmDialog(`一覧にある古いファイルを整理します。回収できる容量は約 ${size(data.reclaimable.total_bytes)} です。`,'整理する'))return;
        const result=await api('/api/engines/cleanup',{ids:old.map(item=>item.id)});
        status.textContent=[result.removed.length?`${result.removed.length} 件を整理しました（約 ${size(result.freed_bytes)}）。`:'',result.message].filter(Boolean).join(' ');
        render(result.inventory);
      }catch(error){status.textContent=error.message;}
    });
  }
  render(inventory);
}
