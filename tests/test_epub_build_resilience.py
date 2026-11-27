"""The EPUB build survives what Calibre refuses to convert.

Port of the portable part of d3b4b07 (#202):

- a stray code fence or a `"}`` line left over from a JSON answer makes pandoc
  turn the rest of the book into one ``<pre><code>`` block, and Calibre cannot
  split a ``<pre>`` ("Could not find reasonable point at which to split"), so
  the EPUB was never built;
- an HTML fragment without ``<head><title>`` makes ebook-convert write
  ``<title>Unknown</title>`` into every file it splits the book into;
- a tool failure reported as the first 500 characters of stderr cuts a Python
  traceback off before its last line, which is the one that names the error.
"""
import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest  # noqa: E402

from src import calibre_pipeline as cp  # noqa: E402


# ---------------------------------------------------------------------------
# Stray LLM markup
# ---------------------------------------------------------------------------

def test_json_tail_line_is_dropped():
    md = 'Текст.\n\n"}\n\nДальше.'
    out = cp._drop_stray_llm_markup(md)
    assert '"}' not in out, out
    assert 'Текст.' in out and 'Дальше.' in out


def test_unclosed_fence_is_dropped():
    md = 'Текст.\n\n```\nостаток книги как код\n\nДальше.'
    out = cp._drop_stray_llm_markup(md)
    assert '```' not in out, out
    assert 'остаток книги как код' in out, out


def test_closed_fence_is_kept():
    md = 'Текст.\n\n```\ncode\n```\n\nДальше.'
    assert cp._drop_stray_llm_markup(md) == md


def test_clean_markdown_is_untouched():
    md = '# Глава 1\n\nТекст.\n'
    assert cp._drop_stray_llm_markup(md) == md


# ---------------------------------------------------------------------------
# stderr excerpt names the real error
# ---------------------------------------------------------------------------

def test_stderr_excerpt_keeps_the_last_line():
    tb = '\n'.join(['Traceback (most recent call last):']
                   + [f'  File "x{i}.py", line {i}' for i in range(200)]
                   + ['ValueError: SplitError: could not split'])
    out = cp._stderr_excerpt(tb)
    assert 'SplitError' in out, out[:200]
    assert out.startswith('...'), 'long stderr must be marked as truncated'


def test_stderr_excerpt_handles_none():
    assert cp._stderr_excerpt(None) == 'Unknown error'


# ---------------------------------------------------------------------------
# <title> in the HTML handed to Calibre
# ---------------------------------------------------------------------------

def test_wrap_html_document_adds_title(tmp_path):
    p = tmp_path / 'out.html'
    p.write_text('<h1>Глава 1</h1>', encoding='utf-8')
    cp._wrap_html_document(str(p), 'Книга & Ко')
    text = p.read_text(encoding='utf-8')
    assert '<title>Книга &amp; Ко</title>' in text, text
    assert '<h1>Глава 1</h1>' in text


def test_wrap_html_document_falls_back_to_book(tmp_path):
    p = tmp_path / 'out.html'
    p.write_text('<p>x</p>', encoding='utf-8')
    cp._wrap_html_document(str(p), '')
    assert '<title>Book</title>' in p.read_text(encoding='utf-8')


# ---------------------------------------------------------------------------
# SplitError retry with --flow-size 0
# ---------------------------------------------------------------------------

def test_split_error_retried_without_splitting(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(list(cmd))
        if len(calls) == 1:
            raise subprocess.CalledProcessError(
                1, cmd, stderr='ebook-convert: Could not find reasonable point at '
                               'which to split\nSplitError')
        # a successful convert really writes its output file
        open(cmd[2], 'wb').close()
        return MagicMock(returncode=0)

    monkeypatch.setattr(cp, 'check_calibre_installed', lambda: True)
    monkeypatch.setattr(cp, '_run_command', fake_run)
    monkeypatch.setattr(cp, '_generate_title_page', lambda m: '')
    monkeypatch.setattr(cp, 'validate_output',
                        lambda path, fmt: MagicMock(valid=True, errors=[], warnings=[]))

    out = tmp_path / 'out.epub'
    with patch('src.calibre_pipeline._markdown_to_html_file') as mk:
        def write_html(md, path, **kwargs):
            open(path, 'w', encoding='utf-8').close()
        mk.side_effect = write_html
        cp.build_output('# Глава 1\n\nТекст.', 'epub',
                        {'title': 'T', 'author': 'A', 'language': 'ru'},
                        output_path=str(out))

    assert len(calls) == 2, calls
    assert calls[1][-2:] == ['--flow-size', '0'], calls[1]


def test_other_calibre_failure_is_not_retried(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(list(cmd))
        raise subprocess.CalledProcessError(1, cmd, stderr='Something else broke')

    monkeypatch.setattr(cp, 'check_calibre_installed', lambda: True)
    monkeypatch.setattr(cp, '_run_command', fake_run)
    monkeypatch.setattr(cp, '_generate_title_page', lambda m: '')
    monkeypatch.setattr(cp, 'validate_output',
                        lambda path, fmt: MagicMock(valid=True, errors=[], warnings=[]))

    with patch('src.calibre_pipeline._markdown_to_html_file') as mk:
        def write_html(md, path, **kwargs):
            open(path, 'w', encoding='utf-8').close()
        mk.side_effect = write_html
        with pytest.raises(ValueError, match='Something else broke'):
            cp.build_output('# Глава 1\n\nТекст.', 'epub',
                            {'title': 'T', 'author': 'A', 'language': 'ru'},
                            output_path=str(tmp_path / 'out.epub'))

    assert len(calls) == 1, calls

def test_build_output_drops_stray_markup_before_conversion(monkeypatch, tmp_path):
    """The cleanup only pays off if build_output actually runs it: the helper
    tests above would keep passing with the wiring deleted."""
    seen = {}

    monkeypatch.setattr(cp, 'check_calibre_installed', lambda: True)
    monkeypatch.setattr(cp, '_generate_title_page', lambda m: '')
    monkeypatch.setattr(cp, 'validate_output',
                        lambda path, fmt: MagicMock(valid=True, errors=[], warnings=[]))

    def write_html(md, path, **kwargs):
        seen['md'] = md
        open(path, 'w', encoding='utf-8').close()

    def fake_run(cmd, *args, **kwargs):
        open(cmd[2], 'wb').close()
        return MagicMock(returncode=0)

    monkeypatch.setattr(cp, '_run_command', fake_run)
    with patch('src.calibre_pipeline._markdown_to_html_file', side_effect=write_html):
        cp.build_output('Текст.\n\n"}\n\n```\nхвост\n', 'epub',
                        {'title': 'T', 'author': 'A', 'language': 'ru'},
                        output_path=str(tmp_path / 'out.epub'))

    assert '"}' not in seen['md'], seen['md']
    assert '```' not in seen['md'], seen['md']
    assert 'хвост' in seen['md'], seen['md']


def test_fallback_title_warns(caplog):
    """A page that falls back to '1' must say so in the log (port d3b4b07)."""
    import logging as _logging
    from src import epub_writer

    soup, _ = epub_writer._xml_soup('<section><p>x</p></section>')
    converter = epub_writer._Converter(soup, {})
    with caplog.at_level(_logging.WARNING, logger='src.epub_writer'):
        title = converter._fallback_title()
    assert title == '1'
    messages = [r.getMessage().lower() for r in caplog.records
                if r.name == 'src.epub_writer']
    assert any('title' in m or 'fallback' in m for m in messages), messages
