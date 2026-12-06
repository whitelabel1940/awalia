import {action,api,card,field,node,select} from './ui.js';
import {aiQuestionChoices,beingWarnings,contactChoices} from './setting-choices.js';

const path='/api/partner/existence';

export async function existenceSettings(parent,{onChanged}={}){
  const box=card(parent,'存在と暮らしの距離');
  box.id='partner-existence';
  const panel=node('div',undefined,'set'),status=node('p','','small muted');
  status.setAttribute('role','status');
  box.append(panel,status);
  let state,busy=false;

  async function run(work){
    if(busy)return;
    busy=true;panel.inert=true;box.setAttribute('aria-busy','true');
    try{await work();}
    catch(error){
      status.textContent=error.message;
      status.className='small warn';
      action(status,'読み直す',load).classList.add('quiet');
    }
    finally{busy=false;panel.inert=false;box.removeAttribute('aria-busy');}
  }

  function announce(message){
    status.className='small muted';
    status.textContent=message;
  }

  function load(){
    return run(async()=>{state=await api(path);render();onChanged?.(state);announce('');});
  }

  function render(){
    panel.replaceChildren();
    const current=node('p',[state.being,contactChoices[state.contact],aiQuestionChoices[state.ai_question]].filter(Boolean).join(' · '));
    const info=state.updated_at
      ? new Date(state.updated_at).toLocaleString('ja-JP')+' · '+(state.source==='undo'?'一つ前に戻しました':'設定で変更')
      : '初期設定';
    panel.append(current,node('p',info,'small muted'));
    const draft=node('div',undefined,'set'),quick=node('div',undefined,'row');
    const caution=node('p','','small warn'),activity=node('p','','small muted');
    const proposal=node('div',undefined,'set'),buttons=node('div',undefined,'row');
    panel.append(draft,caution,activity,buttons,proposal);
    draft.append(quick);
    let mode=null;
    const being=field(draft,'存在の種類',state.being,()=>{mode=null;changed();});
    being.maxLength=200;being.required=true;
    const choices=[
      ['world_being',action(quick,'人間',()=>{mode='world_being';being.value='人間';changed();})],
      ['ai',action(quick,'AI',()=>{mode='ai';being.value='AI';changed();})],
    ];
    const contact=select(draft,'あなたとの接点',contactChoices,state.contact,changed);
    const answer=select(draft,'「AI なの？」への答え方',aiQuestionChoices,state.ai_question,changed);
    contact.addEventListener('change',changed);
    answer.addEventListener('change',changed);
    function changed(){
      proposal.replaceChildren();announce('');
      for(const [key,button] of choices)button.setAttribute('aria-pressed',String(key===mode));
      caution.textContent=beingWarnings(mode,answer.value,contact.value);
      caution.hidden=!caution.textContent;
      activity.hidden=(contact.value==='C')===(state.contact==='C');
      activity.textContent='接点が変わると、自主活動で参照する世界も変わります。';
    }
    changed();
    const version={version:state.version,fingerprint:state.fingerprint};
    async function save(pathSuffix,body,method,message){
      const updated=await api(path+pathSuffix,body,method);
      state=updated;render();onChanged?.(updated);announce(message);
    }
    action(buttons,'変更案をつくる',()=>{
      if(!being.reportValidity()||!being.value.trim()){announce('存在の種類を入力してください。');return;}
      return run(async()=>{
        const target={being:being.value.trim(),contact:contact.value,ai_question:answer.value};
        announce('変更案をつくっています。');
        const preview=await api(path+'/preview',target);
        announce('');
        renderPreview(proposal,preview,announce,edits=>run(()=>save('',{...version,...target,...edits},'PUT','存在と暮らしの設定を保存しました。')));
      });
    },true);
    const undo=action(buttons,'一つ前に戻す',()=>run(()=>save('/undo',version,'POST','一つ前の設定に戻しました。')));
    undo.disabled=!state.can_undo;
  }

  await load();
  return box;
}

function renderPreview(parent,preview,announce,save){
  parent.replaceChildren(node('h4','変更案'));
  const edit=(label,value,limit=1000)=>{
    const input=field(parent,label,value,()=>{},'textarea');
    input.maxLength=limit;
    return input;
  };
  const contact=edit('接点の説明',preview.contact_note);
  const form=edit('存在のかたち',preview.existence.form);
  const dailyLife=edit('暮らしの説明',preview.existence.daily_life);
  const summary=edit('人物像の要約（1行ずつ）',preview.summary.join('\n'),4009);
  const revisionInputs={revised_items:[],revised_current_life:[]};
  for(const [key,label,description] of [
    ['revised_items','設定文からの項目','パートナーを迎えた時の設定文から抜き出していた項目です。上の欄と食い違わないよう必要に応じて書き直せます。'],
    ['revised_current_life','今の暮らし','パートナーを迎えた時に設定していた今の暮らしの項目です。必要に応じて書き直せます。'],
  ]){
    if(!preview[key].length)continue;
    parent.append(node('h4',label),node('p',description,'small muted'));
    for(const row of preview[key]){
      const item=node('div',undefined,'settings-note set');
      item.append(node('p','変更前','small muted'),node('p',row.before));
      const input=field(item,'変更後',row.after,()=>{},'textarea');
      input.maxLength=1000;
      input.required=true;
      input.dataset.revisionKey=key;
      input.dataset.ref=row.ref;
      revisionInputs[key].push(input);
      parent.append(item);
    }
  }
  const selected=new Map();
  if(preview.conflicting_canon.length){
    const records=node('fieldset',undefined,'set');
    records.append(node('legend','新しい設定とぶつかりそうな記録'),
      node('p','選んだ項目は以後使わなくなります。過去の会話や日記は消えません。','small muted'));
    for(const {id,content,provenance,reason} of preview.conflicting_canon){
      const label=node('label',undefined,'switch'),check=node('input'),words=node('span');
      check.type='checkbox';check.checked=true;selected.set(id,check);
      const source=({daily_life_foundation:'暮らしの土台',daily_life:'暮らしの細部',ai_generated:'会話の記録',seed:'パートナーを迎えた時の記憶'})[provenance];
      words.append(node('span',content),node('span',[source,reason].filter(Boolean).join(' · '),'small muted'));
      label.append(check,words);records.append(label);
    }
    parent.append(records);
  }
  action(parent,'この内容で保存する',()=>{
    for(const input of Object.values(revisionInputs).flat()){
      if(!input.reportValidity()||!input.value.trim()){
        input.focus();
        announce('変更後の内容を入力してください。');
        return;
      }
    }
    const edits=inputs=>inputs.map(input=>({ref:input.dataset.ref,content:input.value}));
    return save({
      contact_note:contact.value,
      existence:{form:form.value,daily_life:dailyLife.value},
      summary:summary.value.split(/\r?\n/).map(line=>line.trim()).filter(Boolean),
      revised_items:edits(revisionInputs.revised_items),
      revised_current_life:edits(revisionInputs.revised_current_life),
      deactivate_canon_ids:[...selected].filter(([,input])=>input.checked).map(([id])=>id),
    });
  },true);
}
