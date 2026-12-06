from copy import deepcopy
import json

from fastapi.testclient import TestClient
import pytest

from cbs import clock
from cbs.bootstrap import checked_reader, gap_questions, load_questionnaire, validate_package
from cbs.bootstrap_schema import BootstrapInput, CharacterPackage, ReaderOutput
from cbs.llm import FakeLLMClient
from test_bootstrap import bootstrap, minimal_input, package_data
from test_web_bootstrap import app_for, finish


QUICK_IDS = {'R1', 'R4', 'R5', 'R6', 'R8', 'R9', 'Q7', 'Q9', 'Q11'}
NOW_IDS = {f'L{i}now' for i in range(1, 5)}
LIFE_IDS = {f'Q{i}' for i in range(1, 8)}


def test_course_question_sets_and_legacy_default():
    data = minimal_input()
    assert data.course == 'detailed'
    detailed = {(q['group'], q['id']) for q in gap_questions(data, ReaderOutput())}
    detailed_ids = {f'R{i}' for i in range(1, 11)} | {'Q3', 'Q7', 'Q9', 'Q11', 'Q12'}
    common = {('now', q) for q in NOW_IDS}
    assert detailed == common | {('answers', q) for q in detailed_ids} | {('life', q) for q in LIFE_IDS}
    quick = data.model_copy(update={'course': 'quick'})
    assert {(q['group'], q['id']) for q in gap_questions(quick, ReaderOutput())} == common | {
        ('answers', q) for q in QUICK_IDS}


def test_reader_context_and_covered_questions_after_independent_review(tmp_path):
    data = minimal_input().model_copy(update={'text': '一人暮らし。子どもの頃は港町で育った。'})
    items = [
        {'id': 'text:1', 'category': 'now', 'quote': '一人暮らし', 'content': '一人暮らし', 'covers': ['now:L2now']},
        {'id': 'text:2', 'category': 'past', 'quote': '港町で育った', 'content': '港町で育った', 'covers': ['life:Q1']},
    ]
    client = FakeLLMClient(json_responses=[{'items': items}])
    plan = bootstrap(tmp_path, client).plan(data)
    for call in client.calls:
        context = json.loads(call['messages'][0]['content'])
        questions = {q['ref']: q for q in context['now_life_questions']}
        assert set(questions) == {f'now:{q}' for q in NOW_IDS} | {f'life:{q}' for q in LIFE_IDS}
        assert questions['now:L2now']['scene'] == '誰と暮らしている？'
        assert questions['now:L2now']['choices']['E'] == 'あなたと二人で暮らしている'
        assert all(q['scene'] and q['choices'] for q in questions.values())
    assert {f'{q["group"]}:{q["id"]}' for q in plan['questions']}.isdisjoint({'now:L2now', 'life:Q1'})


@pytest.mark.parametrize(('year', 'valid'), [(None, True), (2000, True), (2025, False), (10**100, False)])
def test_profile_quotes_and_calendar_validation(year, valid):
    original = '現代の日本で暮らす。24歳。女性。2月29日生まれ。紅茶が好き。'
    raw = {
        'age': {'value': '24歳', 'quote': '24歳'},
        'gender': {'value': '女性', 'quote': '女性'},
        'birthday': {'month': 2, 'day': 29, 'year': year, 'quote': '2月29日生まれ'},
        'world': {'preset': {'value': '現代日本', 'quote': '現代の日本で暮らす'}},
        'likes': [{'topic': '紅茶', 'quote': '紅茶が好き'}, {'topic': '地図', 'quote': '地図が好き'}],
    }
    reader = ReaderOutput(profile=raw)
    checked, problems = checked_reader(reader, original, load_questionnaire())
    assert checked.profile.age.value == '24歳'
    assert checked.profile.gender.value == '女性'
    assert checked.profile.world.preset.value == '現代日本'
    assert bool(checked.profile.birthday) == valid
    assert [item.topic for item in checked.profile.likes] == ['紅茶']
    assert len(reader.profile.likes) == 2
    assert ('profile.birthday: use a valid calendar date' in problems) == (not valid)
    assert 'profile.likes[1]: quote must occur in original text' in problems

    checked, problems = checked_reader(reader, '原文に該当箇所がない。', load_questionnaire())
    assert checked.profile.age is checked.profile.gender is checked.profile.birthday is checked.profile.world.preset is None
    assert not checked.profile.likes
    assert {problem.split(':')[0] for problem in problems} == {
        'profile.age', 'profile.gender', 'profile.birthday', 'profile.world.preset', 'profile.likes[0]', 'profile.likes[1]'}


def test_quick_create_preview_and_revise_with_fake_models(pipeline, tmp_path):
    app, _ = app_for(pipeline, tmp_path)
    data = BootstrapInput.model_validate({**minimal_input().model_dump(by_alias=True), 'course': 'quick'})
    first_package = package_data(data)
    event = {'id': 'event_1', 'kind': 'hobby', 'known': '昔、手帳に季節の花を描いていた。',
             'evidence': [], 'open': ['絵を描き始めたきっかけ'], 'major_unknowns': ['絵を描き始めたきっかけ']}
    secret = {'id': 'secret_1', 'life_ref': 'event_1', 'about': '絵を描き始めた頃の小さな思い出。',
              'unknowns': event['major_unknowns'], 'constraints': []}
    first_package['model']['life_history']['events'] = [event]
    first_package['reveal']['secrets'] = [secret]
    assert validate_package(CharacterPackage.model_validate(first_package), data, ReaderOutput(),
                            load_questionnaire(), clock.now().date()) == []
    revised_package = deepcopy(first_package)
    revised_event = revised_package['model']['life_history']['events'][0]
    revised_event['known'] = '昔、夕暮れの色を手帳に描いていた。'
    summary = {'introduction': '今の暮らしの紹介', 'open_now': []}
    pipeline.client = FakeLLMClient(json_responses=[first_package, {'problems': []}, summary,
                                                    revised_package, {'problems': []}, summary])
    body = data.model_dump(mode='json', by_alias=True)
    with TestClient(app) as client:
        copy = client.get('/api/onboarding/course').json()
        assert 'どちらを選んでも、パートナーを迎えたあとから追加の質問で補えます' in copy['text']
        adaptive = finish(client, client.post('/api/bootstrap/adaptive', json=body))
        assert adaptive['result'] == {'questions': [], 'parents': {}}
        assert not pipeline.client.calls
        created = finish(client, client.post('/api/bootstrap/create', json=body))
        assert created['status'] == 'done', created
        assert created['result']['course'] == 'quick'
        assert created['result']['life_preview'] == {'known': [event['known']], 'secrets': [secret['about']]}
        notes = {'life:auto': '花の絵を夕暮れの絵に変えてください。'}
        revised = finish(client, client.post(f"/api/bootstrap/jobs/{created['id']}/revise",
                                             json={**body, 'review_notes': notes}))
        assert revised['status'] == 'done', revised
        assert revised['result']['course'] == 'quick'
        assert revised['result']['life_preview']['known'] == [revised_event['known']]
        assert revised['result']['seed_memories'] == created['result']['seed_memories']
    builders = [call for call in pipeline.client.calls if call['schema']['title'] == 'CharacterPackage']
    assert len(builders) == 2
    context = json.loads(builders[1]['messages'][0]['content'])
    assert context['input']['review_notes'] == notes
    assert context['review_base']['model']['life_history']['events'][0]['known'] == event['known']
