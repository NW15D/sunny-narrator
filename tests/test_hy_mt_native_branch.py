"""The native Hy-MT prompt must be the one a Hy-MT translate slot actually gets.

Issue #204 wrote `initial_translation.user_hunyuan` to the card of Hy-MT3 and a
test for it — and the test had to force `json_mode=False` to reach the branch,
because the branch sat behind the JSON arm while `JSON_MODE` defaults to `true`.
So the contract existed in the repository and never once on the wire.

These tests are mock-based on purpose: what is pinned here is the routing, the
wire shape of the call and the recording of the arm.

Adapted for this branch: there is no mode_line(), no quality_metrics module and
no start_report_journal() — the arm is recorded through note_initial_prompt and
observed_initial_prompt only. The JSON payload keys of this branch carry no
`characters` field.
"""
import os
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import src.utils as u


HY = 'Hy-MT3-30B-A3B'

CHUNK = ('La flota llegó. [](sn-htmlref-0)\n\nEl Jain cantó ^[4](#calibre_link-2), '
         'y la flota partió.')
VOCAB = {'Jain': 'Джайны', 'flota': 'флот'}


@pytest.fixture
def calls(monkeypatch):
    """Record every llm_service.complete() call of the stage that runs."""
    seen = []

    def fake_complete(**kw):
        seen.append(kw)
        return "<ttext>Джайны пели.</ttext>", 7

    monkeypatch.setattr(u.llm_service, 'complete', fake_complete)
    monkeypatch.setattr(u.config, 'model_translate', HY)
    monkeypatch.setattr(u.config, 'json_mode', True)      # the production default
    u.reset_initial_prompt_notes()
    return seen


def _ctx(style='text'):
    return u.TranslationContext(source_text=CHUNK, source_lang='es', target_lang='ru',
                                country='Россия', vocab_dict=dict(VOCAB), style=style)


def _stage(calls, stage):
    return [c for c in calls if c.get('stage') == stage]


# --- the routing -------------------------------------------------------------

def test_the_native_arm_wins_over_json_at_production_defaults(calls):
    """`JSON_MODE=true` is the default and stays it: the stage that knows its
    model has no trained JSON habit opts out for itself."""
    u.TranslationPipeline().initial_translation(_ctx())

    call = _stage(calls, u.TranslationStage.INITIAL)[0]
    prompt = call['user_prompt']
    assert "Jain translates to Джайны" in prompt          # the card's glossary form
    assert "Jain = Джайны" not in prompt                  # the generic form is gone
    assert "Russian" in prompt                            # full language names


def test_the_system_rules_travel_in_the_user_turn_for_the_native_arm(calls):
    u.TranslationPipeline().initial_translation(_ctx())
    call = _stage(calls, u.TranslationStage.INITIAL)[0]

    assert call['json_mode'] is False, 'the model was trained to answer with the ' \
                                       'translation, not with a JSON envelope'
    assert call['sys_not_promt'] is True


def test_the_wire_shape_of_the_native_call(monkeypatch):
    """complete() itself: one user message, no response_format."""
    svc = u.LLMService()
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].finish_reason = 'stop'
    resp.choices[0].message.content = 'Джайны пели.'
    resp.choices[0].message.reasoning_content = None
    resp.usage = None
    resp.model = HY
    client = MagicMock()
    client.chat.completions.create.return_value = resp
    monkeypatch.setattr(svc, 'get_client', lambda role: (client, HY, 0.1))
    monkeypatch.setattr(u.config, 'model_translate', HY)
    monkeypatch.setattr(u.config, 'json_mode', True)

    svc.complete(u.LLMRole.TRANSLATE, 'RULES', 'PROMPT', max_tokens=64,
                 track_tokens=False, json_mode=False, sys_not_promt=True)

    kwargs = client.chat.completions.create.call_args.kwargs
    assert 'response_format' not in kwargs
    assert [m['role'] for m in kwargs['messages']] == ['user']
    assert kwargs['messages'][0]['content'].startswith('RULES')
    assert kwargs['messages'][0]['content'].endswith('PROMPT')


def test_the_override_does_not_leak_into_other_calls(monkeypatch):
    """`sys_not_promt=None` (every other call in the pipeline) must keep answering
    to S_PROMT_*."""
    svc = u.LLMService()
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].finish_reason = 'stop'
    resp.choices[0].message.content = 'Готово.'
    resp.choices[0].message.reasoning_content = None
    resp.usage = None
    resp.model = 'x'
    client = MagicMock()
    client.chat.completions.create.return_value = resp
    monkeypatch.setattr(svc, 'get_client', lambda role: (client, 'x', 0.1))
    monkeypatch.setattr(u.config, 'sys_not_promt_translate', False)

    svc.complete(u.LLMRole.TRANSLATE, 'RULES', 'PROMPT', max_tokens=64, track_tokens=False)

    kwargs = client.chat.completions.create.call_args.kwargs
    assert [m['role'] for m in kwargs['messages']] == ['system', 'user']


def test_the_other_stages_keep_json_on_a_hy_run(calls):
    """Only INITIAL moves: reflection and final edit keep their JSON answer."""
    pipeline = u.TranslationPipeline()
    ctx = _ctx()
    pipeline.initial_translation(ctx)
    pipeline.reflection(ctx, "Джайны пели.")
    pipeline.final_edit(ctx, "Джайны пели.")

    initial = _stage(calls, u.TranslationStage.INITIAL)[0]
    assert initial['json_mode'] is False and initial['sys_not_promt'] is True
    for stage in (u.TranslationStage.REFLECTION, u.TranslationStage.FINAL):
        for call in _stage(calls, stage):
            assert call['json_mode'] is True, stage
            assert call.get('sys_not_promt') is None, stage


# --- what must NOT change ----------------------------------------------------

def test_a_generalist_model_gets_the_json_arm(calls, monkeypatch):
    """Gemma4-26B with JSON_MODE=true: the JSON envelope, no override."""
    monkeypatch.setattr(u.config, 'model_translate', 'Gemma4-26B')
    u.TranslationPipeline().initial_translation(_ctx())
    gemma = _stage(calls, u.TranslationStage.INITIAL)[0]

    assert gemma['json_mode'] is True
    assert gemma.get('sys_not_promt') is None
    assert 'Reference the following translations:' not in gemma['user_prompt']
    assert '"vocabulary"' in gemma['user_prompt']


def test_the_json_payload_keys_are_unchanged(calls, monkeypatch):
    import json as _json
    monkeypatch.setattr(u.config, 'model_translate', 'Gemma4-26B')
    u.TranslationPipeline().initial_translation(_ctx())
    call = _stage(calls, u.TranslationStage.INITIAL)[0]

    blob = call['user_prompt'][call['user_prompt'].index('{'):]
    payload, _end = _json.JSONDecoder().raw_decode(blob)
    assert set(payload) == {'source', 'source_lang', 'target_lang', 'country',
                            'vocabulary', 'synopsis'}
    assert payload['target_lang'] == 'ru' and payload['vocabulary']['Jain'] == 'Джайны'
    assert call['system_prompt'] == u.config.get_prompt('initial_translation_json', 'system')


def test_fb2_at_the_default_gets_the_json_prompt_and_says_exactly_that(calls, caplog):
    """The routing function must describe the wire, not the wish."""
    import logging
    assert u.initial_prompt_arm('xml') == 'json'
    with caplog.at_level(logging.INFO, logger='src.utils'):
        u.TranslationPipeline().initial_translation(_ctx(style='xml'))

    call = _stage(calls, u.TranslationStage.INITIAL)[0]
    assert call['json_mode'] is True and call.get('sys_not_promt') is None
    assert '"vocabulary"' in call['user_prompt'], 'the JSON envelope, not user_xml'
    assert '<source lang=' not in call['user_prompt']
    warned = [r.message for r in caplog.records if 'Hy-MT family model' in r.message]
    assert warned and 'JSON_MODE=true' in warned[0], warned


def test_fb2_with_json_mode_off_gets_the_xml_template(calls, monkeypatch):
    monkeypatch.setattr(u.config, 'json_mode', False)
    assert u.initial_prompt_arm('xml') == 'xml'
    u.TranslationPipeline().initial_translation(_ctx(style='xml'))

    call = _stage(calls, u.TranslationStage.INITIAL)[0]
    assert call['json_mode'] is False
    assert '<source lang=' in call['user_prompt'] and '"vocabulary"' not in call['user_prompt']


# --- the arm is an artifact, not a guess ------------------------------------

def test_the_arm_is_recorded_once_per_run(calls, caplog):
    import logging
    pipeline = u.TranslationPipeline()
    with caplog.at_level(logging.INFO, logger='src.utils'):
        for _ in range(3):
            pipeline.initial_translation(_ctx())
    named = [r for r in caplog.records if 'INITIAL prompt:' in r.message]
    assert len(named) == 1, [r.message for r in named]

    caplog.clear()
    u.reset_initial_prompt_notes()
    with caplog.at_level(logging.INFO, logger='src.utils'):
        pipeline.initial_translation(_ctx())
    assert any('INITIAL prompt:' in r.message for r in caplog.records)


def test_the_observed_arm_is_reported(calls):
    assert u.observed_initial_prompt() == ''
    u.TranslationPipeline().initial_translation(_ctx())
    assert u.observed_initial_prompt() == 'hy-native'
    u.reset_initial_prompt_notes()
    assert u.observed_initial_prompt() == ''


def test_the_internal_retry_keeps_the_single_message_shape(monkeypatch):
    """The native call's own recovery path must stay native."""
    svc = u.LLMService()
    empty, full = MagicMock(), MagicMock()
    for resp, content in ((empty, ''), (full, 'Джайны пели.')):
        choice = MagicMock()
        choice.finish_reason = 'stop'
        choice.message.content = content
        choice.message.reasoning_content = None
        resp.choices = [choice]
        resp.usage = None
        resp.model = HY
    client = MagicMock()
    client.chat.completions.create.side_effect = [empty, full]
    monkeypatch.setattr(svc, 'get_client', lambda role: (client, HY, 0.1))
    monkeypatch.setattr(u.config, 'model_translate', HY)
    monkeypatch.setattr(u.config, 'sys_not_promt_translate', False)

    svc.complete(u.LLMRole.TRANSLATE, 'RULES', 'PROMPT', max_tokens=64,
                 track_tokens=False, json_mode=False, sys_not_promt=True)

    shapes = [c.kwargs['messages'] for c in client.chat.completions.create.call_args_list]
    assert len(shapes) == 2, shapes
    for messages in shapes:
        assert [m['role'] for m in messages] == ['user'], messages
