import {api,node,action,field,confirmDialog} from './ui.js';

const route='/api/note/aspects';
const groups=[
  {kind:'belief',key:'beliefs',label:'大事にしている考え方',limit:4},
  {kind:'communication',key:'communication',label:'話の進め方のくせ',limit:3},
];

function editor(parent,label,value,save,trigger){
  const form=node('div',undefined,'set');
  const input=field(form,label,value,()=>{},'textarea');
  input.maxLength=200;
  const controls=node('div',undefined,'row');
  const submit=action(controls,'保存する',()=>save(input.value.trim()),true);
  const update=()=>{submit.disabled=!input.value.trim();};
  input.addEventListener('input',update);
  update();
  action(controls,'戻る',()=>{form.remove();trigger.hidden=false;trigger.querySelector('button')?.focus();});
  form.append(controls);parent.append(form);trigger.hidden=true;input.focus();
}

function showPreview(parent,draft,available,refresh,trigger){
  const preview=node('div',undefined,'note-aspects-group set');
  const selected=[];
  for(const {kind,key,label} of groups){
    const candidates=draft[key]||[];
    if(!candidates.length)continue;
    const section=node('section',undefined,'set');
    section.append(node('h4',label));
    if(!available[kind])section.append(node('p','この欄は上限に達しています。','small muted'));
    for(const [index,item] of candidates.entries()){
      const row=node('div',undefined,'note-entry');
      const choice=node('label',undefined,'switch');
      const checked=node('input');checked.type='checkbox';checked.disabled=!available[kind];
      choice.append(checked,node('span',`候補 ${index+1} を選ぶ`));
      row.append(choice);
      const input=field(row,'候補の内容',item.content,()=>update(),'textarea');
      input.maxLength=140;
      checked.addEventListener('change',()=>update());
      selected.push({kind,checked,input,based_on:item.based_on});
      section.append(row);
    }
    preview.append(section);
  }
  if(!selected.length)preview.append(node('p','根拠のはっきりした候補は見つかりませんでした。','small muted'));
  const status=node('p',undefined,'small muted');status.setAttribute('role','status');status.hidden=true;
  const controls=node('div',undefined,'row');
  const checkedItems=()=>selected.filter(item=>item.checked.checked);
  const valid=items=>items.length&&items.every(item=>item.input.value.trim())&&
    groups.every(({kind})=>items.filter(item=>item.kind===kind).length<=available[kind]);
  const close=action(controls,'閉じる',()=>{preview.remove();trigger.hidden=false;trigger.focus();});
  let save;
  if(selected.length){
    save=action(controls,'選んだ内容を保存',async()=>{
      const items=checkedItems();
      if(!valid(items))return;
      await api(`${route}/draft/apply`,{items:items.map(({kind,input,based_on})=>({kind,content:input.value.trim(),based_on}))});
      await refresh();
    },true);
    controls.prepend(save);
  }
  function update(){
    const items=checkedItems();
    if(save)save.disabled=!valid(items);
    const overLimit=groups.some(({kind})=>items.filter(item=>item.kind===kind).length>available[kind]);
    status.hidden=!overLimit;
    status.textContent=overLimit?'保存できる件数まで選び直してください。':'';
  }
  update();
  preview.append(status,controls);parent.append(preview);
  (selected.find(item=>!item.checked.disabled)?.checked||close).focus();
}

export function noteAspects(parent,aspects,refresh,{readOnly=false}={}){
  const card=node('section',undefined,'card set');
  card.append(node('h3','考え方と話し方のくせ'));
  const available={};
  for(const {kind,key,label,limit} of groups){
    const section=node('section',undefined,'note-aspects-group set');
    section.append(node('h4',label));
    const items=aspects?.[key]||[];
    available[kind]=Math.max(0,(aspects?.limits?.[kind]??limit)-items.length);
    for(const item of items){
      const row=node('div',undefined,'note-entry');
      row.append(node('p',item.content));section.append(row);
      if(readOnly)continue;
      const controls=node('div',undefined,'row');row.append(controls);
      action(controls,'直す',()=>editor(row,label,item.content,async content=>{
        await api(`${route}/${item.id}`,{content},'PUT');await refresh();
      },controls));
      action(controls,'消す',async()=>{
        if(!await confirmDialog('この項目をノートから消しますか？','消す'))return;
        await api(`${route}/${item.id}`,{},'DELETE');await refresh();
      });
    }
    if(!readOnly){
      const controls=node('div',undefined,'row');section.append(controls);
      action(controls,'書き足す',()=>editor(section,label,'',async content=>{
        await api(route,{kind,content});await refresh();
      },controls)).disabled=!available[kind];
    }
    card.append(section);
  }
  parent.append(card);
  if(readOnly)return;
  const controls=node('div',undefined,'row');
  const pending=node('span','候補を探しています…','small muted');pending.setAttribute('role','status');pending.hidden=true;
  const trigger=action(controls,'設定や会話から見つける',async()=>{
    pending.hidden=false;
    try{
      const draft=await api(`${route}/draft`,{});
      trigger.hidden=true;
      showPreview(card,draft,available,refresh,trigger);
    }finally{pending.hidden=true;}
  });
  controls.append(pending);card.append(controls);
}
