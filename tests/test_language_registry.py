"""#224: the language registry — four new codes in, Norwegian out, and the
default locale of a split-norm language is named in the log."""
import json
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from src import config as config_module  # noqa: E402
from src.config import LANG_CODE_MAP, Config, default_country  # noqa: E402


def test_issue_224_joined_vi_th_hi_ms_and_dropped_norwegian():
    assert LANG_CODE_MAP['vietnamese'] == 'vi'
    assert LANG_CODE_MAP['thai'] == 'th'
    assert LANG_CODE_MAP['hindi'] == 'hi'
    assert LANG_CODE_MAP['malay'] == 'ms'
    for gone in ('norwegian', 'no', 'nb'):
        assert gone not in LANG_CODE_MAP, gone
    cfg = Config()
    assert 'norwegian' not in cfg.lang_model_map
    assert 'nb' not in cfg.lang_model_map
    assert 'vi' not in cfg.lang_model_map


def test_issue_224_default_countries_for_the_new_codes():
    assert default_country('spanish') == 'México'
    assert default_country('vietnamese') == 'Việt Nam'
    assert default_country('thai') == 'ไทย'
    assert default_country('hindi') == 'भारत'
    assert default_country('malay') == 'Malaysia'
    assert default_country('norwegian') == 'Norwegian-speaking countries'


def test_spanish_without_country_names_the_default_locale(monkeypatch, caplog):
    monkeypatch.setenv('TARGET_LANG', 'es')
    monkeypatch.delenv('COUNTRY', raising=False)
    monkeypatch.setattr(config_module, '_locale_warned', False)
    with caplog.at_level(logging.WARNING, logger='src.config'):
        cfg = Config()
    assert cfg.country == 'México'
    assert any('default locale Latin American (es)' in r.getMessage()
               for r in caplog.records)


def test_chosen_country_keeps_the_locale_note_quiet(monkeypatch, caplog):
    monkeypatch.setenv('TARGET_LANG', 'es')
    monkeypatch.setenv('COUNTRY', 'España')
    monkeypatch.setattr(config_module, '_locale_warned', False)
    with caplog.at_level(logging.WARNING, logger='src.config'):
        cfg = Config()
    assert cfg.country == 'España'
    assert not any('default locale' in r.getMessage() for r in caplog.records)
