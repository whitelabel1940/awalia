const svgNS='http://www.w3.org/2000/svg';

// The illustrations and their labels are bundled copy. Only these IDs can select a figure.
const drawings={
  laptop:'<rect x="7" y="8" width="34" height="24" rx="3"/><path d="M10 32 4 39h40l-6-7M20 35h8"/>',
  cloud:'<path d="M13 36a9 9 0 0 1-1-18 12 12 0 0 1 23 2 8 8 0 0 1-2 16Z"/><path d="M18 28h12m-6-6v12"/>',
  account:'<path d="M8 9h24a4 4 0 0 1 4 4v20H8a4 4 0 0 1-4-4V13a4 4 0 0 1 4-4Z"/><circle cx="15" cy="18" r="3"/><path d="M10 27c2-5 8-5 10 0m4-10h6m-6 6h6"/><circle cx="36" cy="33" r="8" class="diagram-paper"/><path d="M36 30v6m-3-3h6"/>',
  browser:'<rect x="5" y="8" width="38" height="31" rx="4"/><path d="M5 17h38m-31-5h1m5 0h1m-1 16 4 4 8-9"/>',
  connected:'<path d="M18 27l12-10m-13 3 5-5a7 7 0 0 1 10 10l-4 4M20 33l-4 4a7 7 0 0 1-10-10l5-5m26-12 4-4m-1 11 5-1M30 8l1-5"/>',
  message:'<path d="M8 9h24a4 4 0 0 1 4 4v14a4 4 0 0 1-4 4H20l-8 6v-6H8a4 4 0 0 1-4-4V13a4 4 0 0 1 4-4Z"/><path d="M14 19h12m-12 5h8m17-5a4 4 0 0 1 5 4v13a4 4 0 0 1-4 4h-3v5l-7-5h-8"/>',
  archive:'<path d="M8 8h28l5 5v26H8Zm28 0v6h5M20 8v5h4v4h-4v4h4v4h-4v5h5"/><rect x="20" y="30" width="7" height="5" rx="1"/>',
  page:'<path d="M10 5h18l9 9v29H10Zm18 0v10h9M16 22h15m-15 6h15m-15 6h10"/>',
  waveform:'<path d="M3 24h6l4-9 5 18 6-25 6 30 5-16 4 2h6"/>',
  disk:'<rect x="7" y="7" width="34" height="35" rx="4"/><path d="M7 32h34M15 34v4m5-4v4"/><circle cx="24" cy="19" r="7"/>',
  copy:'<rect x="16" y="13" width="24" height="28" rx="3"/><path d="M32 8H10a3 3 0 0 0-3 3v24m15-14h12m-12 6h12m-12 6h8"/>',
  picture:'<rect x="4" y="9" width="40" height="30" rx="3"/><circle cx="32" cy="18" r="3"/><path d="M4 34 16 23l8 8 7-5 13 12"/>',
  speaker:'<path d="M9 18h8l10-8v28l-10-8H9Z"/><path d="M32 18a8 8 0 0 1 0 12m4-16a13 13 0 0 1 0 20"/>',
  import:'<path d="M7 28v12h34V28M24 6v25m-8-8 8 8 8-8"/>'
};

function sketch(name,x,y,scale=1){
  return `<g class="diagram-ink" transform="translate(${x} ${y}) scale(${scale})">${drawings[name]}</g>`;
}
function label(x,y,copy,style='diagram-label'){
  return `<text x="${x}" y="${y}" class="${style}">${copy}</text>`;
}
function arrow(x,y,distance=24){
  return `<path class="diagram-ink" d="M${x} ${y}h${distance}m-5-5 5 5-5 5"/>`;
}
function panel(x,y,width,height,style='diagram-paper'){
  return `<rect class="${style}" x="${x}" y="${y}" width="${width}" height="${height}" rx="12"/>`;
}

function optionPanel(x,art,title,lines,style){
  const center=x+114;
  return `
    ${panel(x,16,228,166,style)}
    ${sketch(art,center-24,32)}
    ${label(center,103,title)}
    ${lines.map((line,i)=>label(center,134+23*i,line,'diagram-note')).join('')}
  `;
}
function comparison(title,left,right){
  return `
    ${label(260,36,title,'diagram-heading')}
    ${label(130,70,left,'diagram-note diagram-sub')}${label(390,70,right,'diagram-note diagram-sub')}
    <path class="diagram-wash" d="M32 82h196q12 0 12 12v60q0 12-12 12H62l-14 12v-12H32q-12 0-12-12V94q0-12 12-12Z"/>
    <path class="diagram-paper" d="M292 82h196q12 0 12 12v60q0 12-12 12h-16v12l-14-12H292q-12 0-12-12V94q0-12 12-12Z"/>
  `;
}

const diagrams={
  roadmap:{
    height:228,
    description:'準備の流れ。AI をつなぎ、パートナーを決めると会話を始められます。見た目、声、声で入力、バックアップはあとで設定できます。',
    art:`
      <rect class="diagram-dashed" x="16" y="16" width="252" height="196" rx="14"/>
      ${label(142,47,'ここまでで準備完了','diagram-accent-label')}
      ${panel(28,62,104,136)}
      ${panel(152,62,104,136)}
      ${sketch('connected',61,75,.8)}${sketch('message',185,75,.8)}
      ${label(44,86,'1','diagram-accent-label')}${label(168,86,'2','diagram-accent-label')}
      ${label(80,144,'AI をつなぐ','diagram-step')}
      ${label(204,133,'パートナーを','diagram-step')}
      ${label(204,154,'決める','diagram-step')}
      ${label(80,180,'接続を設定','diagram-note diagram-compact')}${label(204,180,'人物を作る','diagram-note diagram-compact')}
      ${arrow(136,125,12)}
      ${arrow(276,125,16)}
      ${panel(300,16,204,196,'diagram-wash')}
      <rect class="diagram-paper" x="336" y="30" width="132" height="28" rx="14"/>
      ${label(402,49,'あとからでも OK','diagram-accent-label')}
      ${label(402,86,'ゆっくり整える設定')}
      ${[['見た目',312,86],['声',406,86],['声で入力',312,86],['バックアップ',406,86]].map(([copy,x,width],i)=>{
        const y=i<2?105:155;
        return `<rect class="diagram-paper" x="${x}" y="${y}" width="${width}" height="36" rx="18"/>
          ${label(x+width/2,y+23,copy,'diagram-chip-label')}`;
      }).join('')}
    `
  },
  'ai-overview':{
    height:198,
    description:'あなたの PC に会話と記憶が保存され、作者には見えません。AI サービスは会話・返事の確認・記憶の整理などを担います。おすすめの組み合わせの目安は、1 日 30 往復で月 1,000〜2,000 円です。',
    art:`
      ${optionPanel(16,'laptop','あなたの PC',['会話・記憶を保存','作者には見えません'],'diagram-wash')}
      ${optionPanel(276,'cloud','AI サービス',['会話・返事の確認','記憶の整理など'])}
      ${arrow(249,90,22)}<path class="diagram-ink" d="M271 107h-22m5-5-5 5 5 5"/>
    `,
    caption:'おすすめの組み合わせで、1 日 30 往復なら月 1,000〜2,000 円が目安です。'
  },
  'oauth-steps':{
    height:182,
    description:'OpenRouter かんたん連携。まずアカウントを作り、少額のクレジットを購入します。次にブラウザで Authorize を押して許可すると、自動で接続が完了します。',
    art:`
      ${[[86,'account','登録と購入','少額クレジット'],[260,'browser','ブラウザで許可','Authorize'],[434,'connected','自動で完了','この画面へ戻る']].map(([x,art,title,note],i)=>`
        ${panel(x-70,16,140,150,i===1?'diagram-wash':'diagram-paper')}
        ${sketch(art,x-24,36)}
        ${label(x,112,`${i+1}. ${title}`,'diagram-step')}
        ${label(x,141,note,'diagram-note diagram-compact')}
      `).join('')}
      ${arrow(163,88,20)}${arrow(337,88,20)}
    `
  },
  'ai-zdr':{
    height:200,
    description:'Awalia から OpenRouter を経由して AI へつながります。この設定を有効にすると、送った内容を保存しないと申告している提供元だけを使います。',
    art:`
      ${panel(16,68,98,64)}
      ${panel(154,68,138,64,'diagram-wash')}
      ${panel(338,16,166,74,'diagram-positive')}
      ${panel(338,110,166,74)}
      ${label(65,106,'Awalia')}${label(223,106,'OpenRouter')}
      ${arrow(122,100,24)}
      <path class="diagram-ink" d="M300 100h13V53h17m-5-5 5 5-5 5"/>
      <path class="diagram-rule" stroke-dasharray="3 4" d="M313 100v47h17"/>
      ${label(421,48,'保存しない提供元','diagram-positive-label')}${label(421,71,'使う','diagram-note')}
      ${label(421,142,'その他の提供元')}${label(421,165,'対象外','diagram-note')}
    `
  },
  'policy-compare':{
    height:198,
    description:'「猫が好き」と書いた例。「膨らませてよい」なら「猫を見ると、つい足が止まる」など、矛盾しない細部を補います。「このまま」なら「猫が好き」と書いた範囲で扱います。',
    art:`
      ${comparison('「猫が好き」と書いたとき','膨らませてよい','このまま')}
      ${label(130,117,'猫を見ると、','diagram-speech')}${label(130,142,'つい足が止まる。','diagram-speech')}${label(390,130,'猫が好き。','diagram-speech')}
    `
  },
  'life-policy-compare':{
    height:230,
    description:'「会社などで働いている」を選んだ例。「膨らませてよい」なら「今日は仕事帰りに寄り道してきたよ。」など矛盾しない日々の細部を補います。「このまま」なら「会社などで働いている。」と選んだことだけを扱います。',
    art:`
      ${comparison('例：「会社などで働いている」を選んだとき','膨らませてよい','このまま')}
      ${label(130,117,'今日は仕事帰りに','diagram-speech')}${label(130,142,'寄り道してきたよ。','diagram-speech')}
      ${label(390,117,'会社などで','diagram-speech')}${label(390,142,'働いている。','diagram-speech')}
      ${label(130,206,'日々の細部も補う','diagram-note diagram-sub')}
      ${label(390,206,'選んだことだけ扱う','diagram-note diagram-sub')}
    `
  },
  'open-style-compare':{
    height:230,
    description:'しっかり者な性格を選び、休日の過ごし方を決めていない例。答えた性格に沿う場合は「午前中に用事を済ませておこうかな。」などイメージに近い反応になります。その場で自由に決める場合は「今日はなにもせずゴロゴロしたいな。」など、意外な一面が出ることもあります。',
    art:`
      ${comparison('例：「しっかり者」な性格で、休日の話をしたとき','答えた性格に沿う','その場で自由に決める')}
      ${label(130,117,'午前中に用事を','diagram-speech')}${label(130,142,'済ませておこうかな。','diagram-speech')}
      ${label(390,117,'今日はなにもせず','diagram-speech')}${label(390,142,'ゴロゴロしたいな。','diagram-speech')}
      ${label(130,206,'イメージに近い反応','diagram-note diagram-sub')}
      ${label(390,206,'意外な一面が出ることも','diagram-note diagram-sub')}
    `
  },
  'import-guides':{
    height:190,
    description:'ChatGPT と Claude は公式エクスポートの ZIP ファイルを取り込めます。Gemini は拡張機能 Gemini Exporter で書き出した Markdown または JSON を使います。',
    art:`
      ${['ChatGPT','Claude','Gemini'].map((name,i)=>{
        const x=92+i*168,extension=i===2;
        return `${panel(x-76,16,152,158,extension?'diagram-wash':'diagram-paper')}
          ${sketch(extension?'page':'archive',x-24,29)}
          ${label(x,97,name)}
          ${label(x,126,extension?'Gemini Exporter':'公式エクスポート','diagram-note diagram-compact')}
          ${label(x,149,extension?'Markdown / JSON':'ZIP ファイル','diagram-note diagram-compact')}`;
      }).join('')}
    `
  },
  'look-overview':{
    height:292,
    description:'丸いアイコンは会話に、横長の扉絵はノートに使います。見た目を選び、指示文をコピーして外部 AI で作成し、Awalia に取り込みます。',
    art:`
      ${panel(16,16,220,260)}
      ${panel(252,16,252,260)}
      ${label(126,49,'画像の使い道')}${label(378,49,'AI で作るときの流れ')}
      <circle class="diagram-wash" cx="68" cy="107" r="29"/>
      <path class="diagram-ink" d="M52 121c2-9 7-13 16-13s14 4 16 13m-7-22a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z"/>
      <rect class="diagram-wash" x="35" y="186" width="66" height="38" rx="6"/>
      <path class="diagram-ink" d="m39 218 15-14 11 9 12-14 19 18m-4-21a3 3 0 1 1-6 0 3 3 0 0 1 6 0Z"/>
      ${label(114,103,'会話','diagram-start')}${label(114,126,'丸アイコン','diagram-note diagram-start')}
      ${label(114,201,'ノート','diagram-start')}${label(114,224,'横長の扉絵','diagram-note diagram-start')}
      ${[['page','見た目を選ぶ'],['copy','指示文をコピー'],['picture','外部 AI で作成'],['import','取り込む']].map(([art,copy],i)=>{
        const y=68+i*50;
        return `${sketch(art,278,y,.72)}${label(331,y+23,copy,'diagram-start')}`;
      }).join('')}
      ${[105,155,205].map(y=>`
        <path class="diagram-ink" d="M295 ${y}v10m-3-3 3 3 3-3"/>
      `).join('')}
    `
  },
  'look-sheet-grid':{
    height:270,
    description:'表情シートは正方形を 4 列 2 行に並べ、顔と肩を中央に置きます。上段の左から、1. ふつう、2. 笑顔、3. 照れ、4. 驚き。下段の左から、5. 悲しい、6. 困った、7. 考え中、8. すねる。扉絵は 16 対 9、1600×900 前後が目安です。',
    art:`
      ${label(172,33,'表情シート')}${label(428,33,'扉絵')}
      ${['ふつう','笑顔','照れ','驚き','悲しい','困った','考え中','すねる'].map((copy,i)=>{
        const x=16+i%4*80,y=54+Math.floor(i/4)*80;
        return `<rect class="${i===0?'diagram-wash':'diagram-paper'}" x="${x}" y="${y}" width="72" height="72" rx="6"/>
          ${label(x+36,y+27,i+1,'diagram-accent-label')}${label(x+36,y+53,copy)}`;
      }).join('')}
      <rect class="diagram-wash" x="352" y="77" width="152" height="85.5" rx="8"/>
      <path class="diagram-ink" d="m359 152 38-34 23 19 25-34 52 49m-105-49a6 6 0 1 1-12 0 6 6 0 0 1 12 0Z"/>
      ${label(172,231,'正方形を 4 列 × 2 行','diagram-note')}
      ${label(172,252,'顔と肩を中央に','diagram-note')}
      ${label(428,192,'16 : 9')}${label(428,215,'1600×900 前後','diagram-note')}
    `
  },
  'voice-modes':{
    height:182,
    description:'声の決め方は三つ。用意された 12 種類の声から選ぶ方法、説明文から作る方法、利用する権利を持つ WAV の見本の声から作る方法があります。',
    art:`
      ${[[86,'speaker','用意された声','12 種類から選ぶ'],[260,'page','説明文で作る','言葉で伝える'],[434,'waveform','見本の声で作る','WAV を使う']].map(([x,art,title,note],i)=>`
        ${panel(x-70,16,140,150,i===0?'diagram-wash':'diagram-paper')}
        ${sketch(art,x-24,36)}
        ${label(x,112,title,'diagram-step')}
        ${label(x,141,note,'diagram-note diagram-compact')}
      `).join('')}
    `
  },
  'stt-modes':{
    height:198,
    description:'声で入力する方法は二つ。AI サービスはすぐ使え、使った分だけ費用がかかります。この PC のローカルモデルは初回に取得が必要で、利用は無料です。',
    art:`
      ${optionPanel(16,'cloud','AI サービス',['すぐに使える','使った分だけ支払う'])}
      ${optionPanel(276,'laptop','ローカルモデル',['初回にモデルを取得','この PC で無料で使う'],'diagram-wash')}
    `
  },
  'backup-flow':{
    height:198,
    description:'会話や設定をこの PC に毎日自動で保存します。OneDrive や Google ドライブなど、別の場所にもコピーできます。',
    art:`
      ${optionPanel(16,'disk','この PC の中',['会話や設定を','毎日自動で保存'],'diagram-wash')}
      ${arrow(249,100,22)}
      ${optionPanel(276,'cloud','別の場所にもコピー',['OneDrive や','Google ドライブなど'])}
    `
  }
};

const choiceIllustrations={
  'contact-A':'<rect x="7" y="10" width="12" height="18" rx="2"/><rect x="25" y="16" width="12" height="18" rx="2"/><path d="M11 24h4m14 6h4M22 12h8l-2-2m-6 22h-8l2 2"/>',
  'contact-B1':'<path d="m6 19 7-6 7 6m-12-1v9h10v-9m6-3 7-6 7 6m-12-1v9h10v-9m-6 9c0 7-17 3-17 12"/>',
  'contact-B2':'<path d="M7 20 22 9l15 11m-26-3v16h22V17M17 33v-6m10 6v-6"/><circle cx="17" cy="23" r="2"/><circle cx="27" cy="23" r="2"/>',
  'contact-C':'<rect x="8" y="8" width="28" height="28" rx="6"/><path d="m17 15 1.4 4.6L23 21l-4.6 1.4L17 27l-1.4-4.6L11 21l4.6-1.4ZM29 14a6 6 0 1 0 3 10 6 6 0 0 1-3-10Z"/>'
};

// Only bundled artwork passes through the SVG parser. Explanation text uses DOM text nodes.
function svg(attributes,art){
  const xml=`<svg xmlns="${svgNS}" ${attributes}>${art}</svg>`;
  const parsed=new document.defaultView.DOMParser().parseFromString(xml,'image/svg+xml');
  return document.importNode(parsed.documentElement,true);
}

export function onboardingChoiceIcon(id){
  if(!Object.hasOwn(choiceIllustrations,id))return null;
  return svg('viewBox="0 0 44 44" class="choice-illustration" aria-hidden="true" focusable="false"',`
    <rect class="diagram-wash" x="1" y="1" width="42" height="42" rx="13"/>
    <g class="diagram-ink">${choiceIllustrations[id]}</g>
  `);
}

export function onboardingDiagram(id){
  if(!Object.hasOwn(diagrams,id))return null;
  const {height,description,art,caption}=diagrams[id];
  const figure=document.createElement('figure');
  figure.className='onboarding-diagram';
  figure.dataset.diagram=id;
  figure.append(svg(`viewBox="0 0 520 ${height}" role="img" aria-label="${description}"`,art));
  if(caption){
    const text=document.createElement('figcaption');
    text.textContent=caption;figure.append(text);
  }
  return figure;
}
