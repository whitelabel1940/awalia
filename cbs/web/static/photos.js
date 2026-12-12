import {api, scoped, node, report} from './ui.js';

const imageTypes=['image/png','image/jpeg','image/webp'];
const imageName=/\.(?:jpe?g|png|webp|heic|heif|gif|bmp|avif)$/i;
const sizeError='容量の上限内の PNG・JPEG・WebP を選んでください。';
const decodeError='写真を読み込めませんでした。';
const jpegError='写真を JPEG に変換できませんでした。';

async function decodePhoto(file){
  if(typeof createImageBitmap==='function'){
    try{return await createImageBitmap(file);}catch{/* The standard image decoder may support other formats. */}
  }
  if(typeof Image!=='function')throw new Error(typeof createImageBitmap==='function'?decodeError:sizeError);
  const image=new Image(),url=URL.createObjectURL(file);
  try{
    await new Promise((resolve,reject)=>{
      image.onload=resolve;
      image.onerror=reject;
      image.src=url;
    });
    return image;
  }catch{throw new Error(decodeError);}
  finally{URL.revokeObjectURL(url);}
}

async function jpegWithinLimit(file,maxBytes){
  const image=await decodePhoto(file),canvas=document.createElement('canvas');
  try{
    const width=image.naturalWidth??image.width,height=image.naturalHeight??image.height,longest=Math.max(width,height);
    if(!longest)throw new Error(decodeError);
    if(typeof canvas.toBlob!=='function')throw new Error(sizeError);
    const ctx=canvas.getContext('2d');
    if(!ctx)throw new Error(sizeError);
    for(let edge=Math.min(longest,1600);;edge=Math.max(1,Math.floor(edge*.7))){
      canvas.width=Math.max(1,Math.round(width*edge/longest));
      canvas.height=Math.max(1,Math.round(height*edge/longest));
      ctx.fillStyle='#fff';ctx.fillRect(0,0,canvas.width,canvas.height);
      ctx.drawImage(image,0,0,canvas.width,canvas.height);
      for(const quality of [.88,.7,.5]){
        const jpeg=await new Promise(resolve=>canvas.toBlob(resolve,'image/jpeg',quality));
        if(jpeg?.type!=='image/jpeg')throw new Error(jpegError);
        if(jpeg.size<=maxBytes)return jpeg;
      }
      if(edge===1)throw new Error(sizeError);
    }
  }finally{
    image.close?.();
    canvas.width=canvas.height=0;
  }
}

export function photoHistory(parent, photos=[], onDelete=()=>{}) {
  if(!photos.length)return;
  const gallery=node('div',undefined,'photo-gallery');
  for(const photo of photos){
    const item=node('figure'),image=node('img');image.src=scoped(`/api/photos/${photo.id}`);image.alt='見せた写真';image.loading='lazy';image.width=photo.width;image.height=photo.height;
    const details=node('details');details.append(node('summary','写真の説明'),node('p',photo.description));
    const remove=node('button','写真と説明を削除','btn');remove.type='button';remove.onclick=async()=>{
      // This action is explicit and also forgets description-derived memory.
      remove.disabled=true;
      try{await api(`/api/photos/${photo.id}`,{},'DELETE');item.remove();await onDelete(photo.id);}catch(error){remove.disabled=false;report(error);}
    };
    item.append(image,details,remove);gallery.append(item);
  }
  if(parent.querySelector('.message-meta'))parent.querySelector('.text').before(gallery);else parent.append(gallery);
}

// Shown in your bubble right after sending, from the local copies, until the saved photos arrive.
export function sendingPhotos(parent, taken=[]) {
  if(!taken.length)return null;
  const gallery=node('div',undefined,'photo-gallery photo-sending');
  for(const file of taken){const item=node('figure'),image=node('img');image.src=file.preview;image.alt='見せた写真';item.append(image);gallery.append(item);}
  if(parent.querySelector('.message-meta'))parent.querySelector('.text').before(gallery);else parent.append(gallery);return gallery;
}

export function photoComposer({composer,input,button,picker,previews,status,onError,onAdjusting=()=>{},active=()=>true}) {
  let cfg={enabled:false,reason:'写真の設定を確認しています。'},files=[],busy=false,notice=false,adjusting=false;
  function render(){
    button.disabled=busy||adjusting||!cfg.enabled;button.title=cfg.reason||'写真を見せる';
    status.textContent=cfg.enabled?(adjusting?'写真を調整しています…':notice&&!cfg.notice_seen?'写真は画像を読むモデルの提供元に送られます':''):cfg.reason;
    previews.replaceChildren();
    for(const file of files){const item=node('span',undefined,'photo-pending'),image=node('img');image.src=file.preview;image.alt='送る写真';const remove=node('button','外す','btn');remove.type='button';remove.disabled=busy;remove.onclick=()=>{URL.revokeObjectURL(file.preview);files=files.filter(f=>f!==file);render();};item.append(image,remove);previews.append(item);}
    input.required=!files.length;
  }
  async function add(incoming){
    if(!active()||busy||adjusting)return;
    if(!cfg.enabled){onError(new Error(cfg.reason));return;}
    const images=[...incoming].filter(f=>f.type.startsWith('image/')||imageName.test(f.name||''));
    if(!images.length)return;
    if(files.length+images.length>cfg.max_count){onError(new Error(`写真は一度に${cfg.max_count}枚までです。`));return;}
    const maxBytes=cfg.max_bytes,passThrough=file=>imageTypes.includes(file.type)&&file.size<=maxBytes;
    const prepared=[];
    try{
      if(images.some(file=>!passThrough(file))){adjusting=true;onAdjusting();render();}
      for(const file of images)prepared.push(passThrough(file)?file:await jpegWithinLimit(file,maxBytes));
      if(cfg.enabled){
        files.push(...prepared.map(file=>({file,preview:URL.createObjectURL(file)})));
        notice=true;
      }
    }catch(error){
      const message=[sizeError,decodeError,jpegError].includes(error?.message)?error.message:jpegError;
      onError(new Error(message));
    }
    finally{
      if(adjusting){adjusting=false;onAdjusting();}
      render();
    }
  }
  button.onclick=()=>picker.click();picker.onchange=()=>{void add(picker.files);picker.value='';};
  input.addEventListener('paste',e=>{const images=[...(e.clipboardData?.files||[])];if(images.length){e.preventDefault();void add(images);}});
  const drop=e=>{if(!active()||![...(e.dataTransfer?.files||[])].length)return;e.preventDefault();void add(e.dataTransfer.files);};
  window.addEventListener('drop',drop);window.addEventListener('dragover',e=>{if(active()&&[...(e.dataTransfer?.types||[])].includes('Files'))e.preventDefault();});
  if(typeof ResizeObserver!=='undefined')new ResizeObserver(()=>{
    if(composer.offsetHeight)document.documentElement.style.setProperty('--composer-space',`${composer.offsetHeight+16}px`);
  }).observe(composer);
  render();
  return {
    configure(value){cfg=value||{enabled:false,reason:'写真を読むモデルが設定されていません。'};if(!cfg.enabled){for(const file of files)URL.revokeObjectURL(file.preview);files=[];}render();},
    setBusy(value){busy=value;render();},
    get count(){return files.length;},
    get adjusting(){return adjusting;},
    // Send-time hand-off: the input is emptied together with the text; restore() puts them back on failure.
    take(){const taken=[...files];files=[];render();return taken;},
    restore(taken){if(!taken?.length)return;files=[...taken,...files];render();},
    release(taken){for(const file of taken||[])URL.revokeObjectURL(file.preview);},
    async payload(selected=[...files]){
      const data=await Promise.all(selected.map(({file})=>new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(String(reader.result).split(',')[1]);reader.onerror=()=>reject(new Error('写真を読み込めませんでした。'));reader.readAsDataURL(file);})));
      if(data.length)cfg.notice_seen=true;
      return data;
    },
    clear(){for(const file of files)URL.revokeObjectURL(file.preview);files=[];render();},
  };
}
