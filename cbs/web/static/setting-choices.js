// Only wording and explicit input assignments live here. The Reader finds conflicts.
export const aiQuestionChoices={immersive:'人として答える',playful:'はっきりさせずにかわす',honest:'正直に答える'};
export const contactChoices={A:'同じ世界で、離れて暮らす',B1:'近くに住んでいる',B2:'一緒に暮らす',C:'別の世界から画面越しに'};
export const simpleDecisionDefault='openrouter/google/gemini-decision-1';
export const simpleDecisionLabel='返事の速さと費用（場面の読み取り）';
export const simpleDecisionChoices=[
  [simpleDecisionDefault,'速さ優先（おすすめ） — 専用モデル（Gemini Decision 1）'],
  ['','費用おさえめ — 返事の確認と同じ AI（約 3 割安く、返事は 2〜3 秒ゆっくり）'],
];
export const simpleDecisionZdrNote='※「会話を保存しない提供元だけを使う」がオンの間は、専用モデルを使わず「返事の確認と同じ AI」で動きます。';
export function beingWarnings(mode,aiQuestion,contact){
  const notes=[];
  if(mode==='ai'&&aiQuestion==='immersive')notes.push('AI として暮らす設定で、「AI なの？」と聞かれたら人として答えます。');
  if(mode==='ai'&&contact==='B2')notes.push('AI として暮らす設定で、あなたと同じ家に住みます。');
  if(mode==='world_being'&&aiQuestion==='honest')notes.push('この世界の存在として暮らす設定で、「AI なの？」と真剣に聞かれたら AI だと答えます。');
  return notes.join('');
}
export function aiQuestionConflict(value,quote,imported=false){return `パートナーの設定で「${aiQuestionChoices[value]}」を選びましたが、${imported?'設定文や前の会話':'設定文'}には「${quote}」とあります。`;}
export const settingTemplates={
  source:{question:'設定文と前の会話、どちらに合わせる？',choices:{setting:'設定文に合わせる',conversation:'前の会話に合わせる'}},
  ai:{question:'「AI なの？」と聞かれたら、どう答える？',choices:aiQuestionChoices},
  appearance:{question:'この見た目を、どう扱う？',choices:{literal:'物語の中で本当にある',expression:'見た目の表現（耳飾りなど）'}},
  world:{question:'設定文の内容を、この世界でどう扱う？',choices:{literal:'この世界で実際にあることとして扱う',expression:'たとえや演出として扱う'}},
  answer:{question:'どちらの内容でパートナーを迎える？',choices:{text:'設定文のとおり',answer:'質問の回答のとおり'}},
};

export const openStyleChoices=name=>[['hinted',`答えた性格をもとに、${name}らしく振る舞う`,'答えた性格に沿った反応になりやすく、思いがけない一面は少なめです。'],['free','性格に寄せすぎず、その場で決める','思いがけない一面が出やすい一方、答えた性格と違って見える反応が出ることもあります。']];
