"""Markdown headings must survive translation and the Calibre post-processing.

Port of the portable core of ecbd330 (#202 / rv-001): the Calibre pipeline
translates a *Markdown* stream, but ``final_edit`` ran ``post_process_p_tags``
on it unchallenged. A Markdown chunk legitimately has no ``<p>`` tags, so the
"auto-structure" branch wrapped the whole chunk in ``<p>`` and turned every
blank line into ``</p><p>``: ``### ГЛАВА 1`` then sat *inside* a paragraph,
pandoc emitted no ``<h*>``, the EPUB shipped with a 1-item TOC and
``<title>Unknown</title>``.

The second loss is the one-way ratchet: pandoc writes a literal ``<p>### X</p>``
as ``\\#\\#\\# X``, and with the Cyrillic short-circuit of
``_detect_language_mismatch`` running before the word-share test, a ru->ru pass
over a produced file could never notice it was translating its own output.
"""
import inspect
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest  # noqa: E402

from src import utils as u  # noqa: E402
from src.p_tags_processor import post_process_p_tags  # noqa: E402

MARKDOWN_CHUNK = '# Глава 1\n\nТекст первой главы.\n\n### Сцена\n\nТекст сцены.'


# ---------------------------------------------------------------------------
# F1 — a Markdown chunk is not broken HTML
# ---------------------------------------------------------------------------

def test_post_process_accepts_markdown_keyword():
    params = inspect.signature(post_process_p_tags).parameters
    assert 'markdown' in params, (
        'post_process_p_tags() must accept markdown=... so a Markdown chunk is '
        'not HTML-wrapped'
    )


def test_markdown_chunk_not_wrapped_in_p():
    result = post_process_p_tags(MARKDOWN_CHUNK, markdown=True)
    assert '<p>' not in result, f'Markdown chunk was HTML-wrapped: {result!r}'
    assert '### Сцена' in result.split('\n'), (
        f'heading must still start a line, got {result!r}'
    )


def test_markdown_default_keeps_old_behaviour():
    """Keyword-only default: every existing call site keeps its behaviour."""
    result = post_process_p_tags('a\n\nb')
    assert result == '<p>a</p><p>b</p>', result


def test_html_chunk_still_balanced():
    """Section A (repair genuinely HTML chunks) must not regress."""
    result = post_process_p_tags('<p>a</p><p>b', markdown=True)
    assert result.count('<p') == result.count('</p>'), result
    assert result.endswith('</p>'), result


def test_plain_text_chunk_without_markdown_syntax_still_structured():
    """A prose chunk with no Markdown block syntax is still HTML-shaped: the
    Calibre path sends prose too, and downstream expects <p> there."""
    result = post_process_p_tags('Просто текст без разметки.', markdown=True)
    assert result.startswith('<p>') and result.endswith('</p>'), result


def test_final_edit_does_not_flatten_headings(monkeypatch):
    """End to end through final_edit with an echoing LLM: the headings are
    preserved, so anything lost afterwards would be post-processing damage."""
    monkeypatch.setattr(u.config, 'json_mode', False, raising=False)
    monkeypatch.setattr(u.llm_service, 'complete', lambda **kw: (MARKDOWN_CHUNK, 1))

    ctx = u.TranslationContext(source_text='src', source_lang='english',
                               target_lang='russian', style='text')
    result = u.TranslationPipeline().final_edit(ctx, MARKDOWN_CHUNK).text

    assert '<p>#' not in result, f'final_edit wrapped a Markdown heading in <p>: {result!r}'
    headings = [ln for ln in result.split('\n') if ln.startswith('#')]
    assert [len(h) - len(h.lstrip('#')) for h in headings] == [1, 3], headings


# ---------------------------------------------------------------------------
# F3 (portable part) — ru->ru is not waved through by the Cyrillic shortcut
# ---------------------------------------------------------------------------

def test_detect_language_mismatch_runs_for_same_lang():
    ru = ('Ким Чхольсу пришёл домой. Он открыл дверь и тихо вышел на улицу. '
          'На улице было холодно, и он пожалел, что не взял пальто.')
    assert u._detect_language_mismatch(ru, 'russian', ru) is True, (
        'identical ru source and "translation" must be reported as a mismatch'
    )


def test_detect_language_mismatch_keeps_short_text_shortcut():
    """A short chunk (names/tags) stays accepted for a Cyrillic target — that
    is exactly what the short-circuit was written for."""
    assert u._detect_language_mismatch('Ким Чхольсу', 'russian', 'Kim Cholsu came home.') is False


def test_detect_language_mismatch_still_catches_echo_for_latin():
    src = ('Kim Cholsu came home. He opened the door and quietly went out into '
           'the street. It was cold outside and he regretted not taking a coat.')
    assert u._detect_language_mismatch(src, 'russian', src) is True