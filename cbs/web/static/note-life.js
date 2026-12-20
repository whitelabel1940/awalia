import {api,node,action,field,confirmDialog} from './ui.js';

export function lifeDetails(parent,details,refresh,{readOnly=false}={}){
  if(!details?.length)return;
  const section=node('section',undefined,'card');section.append(node('h3','暮らしのこと'));parent.append(section);
  section.append(node('p','日々の暮らしの土台や、少しずつ増えたこと。'+(readOnly?'':'直したこと・消したことは、これからの暮らしや会話に反映されます。'),'small muted'));
  for(const detail of details){
    const row=node('div',undefined,'note-entry');row.append(node('p',detail.content));section.append(row);
    if(readOnly)continue;
    const controls=node('div',undefined,'row');row.append(controls);
    action(controls,'直す',()=>{
      const edit=node('div',undefined,'set');let content=detail.content;
      const input=field(edit,'暮らしのこと',content,v=>content=v,'textarea');input.maxLength=1000;
      action(edit,'保存する',async()=>{if(!content.trim())return;await api(`/api/note/life-details/${detail.id}`,{content},'PUT');await refresh();});
      action(edit,'戻る',()=>{edit.remove();controls.hidden=false;});row.append(edit);controls.hidden=true;input.focus();
    });
    action(controls,'消す',async()=>{if(await confirmDialog('この暮らしのことをノートから消しますか？','消す')){await api(`/api/note/life-details/${detail.id}`,{},'DELETE');await refresh();}});
  }
}
