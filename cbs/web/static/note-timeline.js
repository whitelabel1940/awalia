import {api,face,node,plainMarkdown} from './ui.js';

function dateLabel(date){
  const [,month,day]=date.split('-').map(Number);
  return `${month}月${day}日`;
}

function monday(date){
  const day=new Date(`${date}T00:00:00Z`);
  day.setUTCDate(day.getUTCDate()-(day.getUTCDay()+6)%7);
  return day.toISOString().slice(0,10);
}

function timelineCard(card,kind){
  const attachment=node('div',undefined,'timeline-card');
  attachment.append(node('p',plainMarkdown(card.title),'timeline-card-title'),node('p',plainMarkdown(card.summary)));
  const sources=card.sources.filter(source=>source.title).map(source=>{
    const title=plainMarkdown(source.title);
    return source.observed_at?`${title}（検索結果を見た日 ${source.observed_at.slice(0,10)}）`:title;
  });
  if(sources.length){
    const label=card.in_world?'世界内の出典':kind==='read_book'?'読んだ本':'出典';
    attachment.append(node('p',`${label}：${sources.join('、')}`,'timeline-sources'));
  }
  return attachment;
}

function timelinePost(entry,name,expressions){
  const post=node('article',undefined,'timeline-post');
  const body=node('div',undefined,'timeline-body'),meta=node('div',undefined,'timeline-meta');
  const time=node('time',entry.time);
  time.dateTime=entry.created_at;
  meta.append(node('strong',name),time);
  body.append(meta);
  if(entry.text)body.append(node('p',plainMarkdown(entry.text),'timeline-text'));
  if(entry.card)body.append(timelineCard(entry.card,entry.kind));
  post.append(face(name,entry.expression,expressions),body);
  return post;
}

function renderWeek(week,entries,name,expressions){
  const days=new Map();
  for(const entry of entries){
    if(!days.has(entry.date))days.set(entry.date,[]);
    days.get(entry.date).push(entry);
  }
  for(const [index,[date,items]] of [...days].entries()){
    const weekday='日月火水木金土'[new Date(`${date}T00:00:00Z`).getUTCDay()];
    const day=node('details',undefined,'timeline-day');
    day.open=index===0;
    day.append(node('summary',`${dateLabel(date)}（${weekday}） · ${items.length}件`,'timeline-day-head'));
    const feed=node('div',undefined,'timeline-feed');
    for(const entry of items)feed.append(timelinePost(entry,name,expressions));
    day.append(feed);
    week.append(day);
  }
}

export function partnerTimeline(parent,note,look){
  const weeks=note.timeline_weeks??[];
  if(!weeks.length){
    parent.append(node('p','ひとりで過ごした時間や、ふとこぼれたひとことが、ここに少しずつ残ります。','note-closing'));
    return;
  }
  const recent=new Map();
  for(const entry of note.timeline??[]){
    const key=monday(entry.date);
    if(!recent.has(key))recent.set(key,[]);
    recent.get(key).push(entry);
  }
  const archive=node('div',undefined,'timeline');
  parent.append(archive);
  for(const [index,{week_start:key,count,loaded}] of weeks.entries()){
    const week=node('details',undefined,'timeline-week');
    const heading=node('summary',`${dateLabel(key)}の週（${count}件）`);
    week.open=index===0;
    week.dataset.week=key;
    week.append(heading);
    archive.append(week);

    const feedback=node('div',undefined,'timeline-feedback');
    const status=node('p');
    status.setAttribute('role','status');
    const retry=node('button','もう一度読み込む','btn quiet');
    retry.type='button';
    feedback.append(status,retry);
    let entries=loaded?(recent.get(key)??[]):null;
    let loading=false,rendered=false;
    async function load(){
      if(!week.open||loading||rendered)return;
      if(entries===null){
        loading=true;
        if(document.activeElement===retry)heading.focus();
        retry.hidden=true;
        status.textContent='読み込んでいます…';
        week.append(feedback);
        try{
          ({timeline:entries}=await api(`/api/note/timeline?week=${encodeURIComponent(key)}`));
        }catch{
          status.textContent='読み込めませんでした。';
          retry.hidden=false;
          return;
        }finally{loading=false;}
        feedback.remove();
      }
      renderWeek(week,entries,note.name,look?.expressions??[]);
      rendered=true;
    }
    retry.onclick=load;
    week.addEventListener('toggle',load);
    if(week.open)void load();
  }
}
