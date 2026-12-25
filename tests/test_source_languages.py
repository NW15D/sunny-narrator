"""Issue #284: SOURCE_LANG is a closed allow-list validated in Config.__init__.

Tier A (SOURCE_LANGUAGES) is the 23 languages with an official spaCy pipeline;
the 10 registry languages of SOURCE_LANG_NO_GO have none and would fall back to
the uncovered multilingual xx_ent_wiki_sm model, so Config() raises ValueError
before the nermodel is resolved and before any network or LLM call. An unknown
code or name (serbian, bg, a typo) is refused as well.
"""
import pytest

from src.config import (
    LANG_CODE_MAP,
    SOURCE_LANGUAGES,
    SOURCE_LANG_NO_GO,
    Config,
    validate_source_language,
)

TIER_A = ('en', 'ru', 'fr', 'de', 'es', 'it', 'pt', 'pl', 'uk', 'ca', 'da',
          'fi', 'sv', 'nl', 'ro', 'el', 'lt', 'mk', 'sl', 'hr', 'ja', 'zh', 'ko')
NO_GO = ('ar', 'cs', 'he', 'hi', 'hu', 'id', 'ms', 'th', 'tr', 'vi')
UNKNOWN = ('sr', 'bg', 'sk', 'fa', 'nb')
NAME_BY_CODE = {code: name for name, code in LANG_CODE_MAP.items()}


def _lists_all_tier_a(message):
    return all(code in message for code in SOURCE_LANGUAGES)


def test_the_allow_list_is_tier_a_of_23_codes():
    assert SOURCE_LANGUAGES == frozenset(TIER_A)
    assert len(SOURCE_LANGUAGES) == 23


def test_the_no_go_list_has_the_10_languages_without_a_pipeline():
    assert SOURCE_LANG_NO_GO == frozenset(NO_GO)
    assert len(SOURCE_LANG_NO_GO) == 10
    assert not (SOURCE_LANGUAGES & SOURCE_LANG_NO_GO)


@pytest.mark.parametrize('code', TIER_A)
def test_every_tier_a_code_passes_as_code_and_as_name(code):
    """Both forms SOURCE_LANG accepts: the ISO code and the language name."""
    assert validate_source_language(code) == code
    assert validate_source_language(NAME_BY_CODE[code]) == code


def test_every_tier_a_language_builds_a_config(monkeypatch):
    for code in TIER_A:
        monkeypatch.setenv('SOURCE_LANG', code)
        cfg = Config()
        assert cfg.source_lang == code


def test_name_form_builds_a_config(monkeypatch):
    monkeypatch.setenv('SOURCE_LANG', 'russian')
    assert Config().source_lang == 'russian'


@pytest.mark.parametrize('code', NO_GO)
def test_no_go_codes_are_rejected_with_the_spacy_message(monkeypatch, code):
    with pytest.raises(ValueError) as exc:
        validate_source_language(code)
    message = str(exc.value)
    assert f'no official spaCy pipeline for {code}' in message
    assert 'NER would fall back to xx_ent_wiki_sm, which is not covered' in message
    assert _lists_all_tier_a(message)

    monkeypatch.setenv('SOURCE_LANG', code)
    with pytest.raises(ValueError, match='no official spaCy pipeline'):
        Config()


@pytest.mark.parametrize('name', ['arabic', 'hungarian', 'turkish', 'vietnamese'])
def test_no_go_language_names_are_rejected(monkeypatch, name):
    monkeypatch.setenv('SOURCE_LANG', name)
    with pytest.raises(ValueError, match='no official spaCy pipeline'):
        Config()


@pytest.mark.parametrize('code', UNKNOWN)
def test_unknown_codes_are_rejected_with_the_tier_a_list(monkeypatch, code):
    with pytest.raises(ValueError) as exc:
        validate_source_language(code)
    message = str(exc.value)
    assert 'no official spaCy pipeline' not in message
    assert _lists_all_tier_a(message)

    monkeypatch.setenv('SOURCE_LANG', code)
    with pytest.raises(ValueError) as exc:
        Config()
    assert _lists_all_tier_a(str(exc.value))


@pytest.mark.parametrize('raw', ['klingon', 'engilsh'])
def test_unknown_names_and_typos_are_rejected(raw):
    with pytest.raises(ValueError) as exc:
        validate_source_language(raw)
    assert _lists_all_tier_a(str(exc.value))


def test_source_lang_unset_defaults_to_english(monkeypatch):
    monkeypatch.delenv('SOURCE_LANG', raising=False)
    cfg = Config()
    assert cfg.source_lang == 'english'
    assert validate_source_language('') == 'en'
    assert validate_source_language('  ') == 'en'


def test_no_go_is_refused_even_when_nermodel_is_pinned(monkeypatch):
    """The gate runs before the nermodel resolution: a pinned NERMODEL does not
    let a language without an official pipeline through."""
    monkeypatch.setenv('SOURCE_LANG', 'turkish')
    monkeypatch.setenv('NERMODEL', 'xx_ent_wiki_sm')
    with pytest.raises(ValueError, match='no official spaCy pipeline for tr'):
        Config()
