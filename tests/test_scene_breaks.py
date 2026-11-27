"""Scene breaks of the source survive the translation (port of ed21bad, #169).

A typeset book writes a scene break either as a paragraph of a single
non-breaking space (``<p>&#160;</p>``) or as a one-sign ornament
(``<p>❦</p>``). Pandoc turns either into a Markdown paragraph of that single
character, which is not text anyone can translate: the model drops it and the
finished book loses the division of scenes (issue #169: 50 breaks in the
source against 3 in the translation).

The fix is one mechanism, extended: the existing divider machinery
(``is_divider`` / ``normalize_markdown_dividers``) learns the ornament shapes,
and the source's own break paragraphs are rewritten to ``<hr />`` before
pandoc, while they are still markup.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest  # noqa: E402

from src import markdown_utils  # noqa: E402
from src.calibre_pipeline import _init_logger  # noqa: E402


@pytest.fixture(autouse=True)
def _logger():
    """calibre_pipeline's module logger is created lazily by the pipeline
    entry points, so anything calling a helper directly must set it up first
    (same pattern as test_calibre_markup_leakage)."""
    _init_logger()


# ---------------------------------------------------------------------------
# The counting/accepted shapes on a single line of Markdown
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('line', [
    '\xa0',                 # the '<p>&#160;</p>' paragraph after pandoc
    '*',                    # a lone asterisk: a break, not an empty bullet
    '❦', '⁂', '•', '‡',     # one-sign ornaments
    '* * *', '***', '---', '___',
    '❦ ❦ ❦',
])
def test_break_text_is_a_line_break(line):
    assert markdown_utils.is_break_text(line), f'{line!r} must read as a break'


@pytest.mark.parametrize('line', [
    '', '   ',              # blank separators are not breaks
    '* купил хлеб',         # a bullet item is a list, not a break
    '-', '_', '**',         # Markdown syntax, not a rule to draw
    'Текст.', 'Chapter 1',  # anything with a letter is prose
    '123',
])
def test_prose_and_syntax_are_not_breaks(line):
    assert not markdown_utils.is_break_text(line), f'{line!r} must not be a break'


def test_is_divider_accepts_ornament_shapes():
    # '###' is not an ornament (is_break_text) but is a classic divider
    assert markdown_utils.is_divider('###')
    assert markdown_utils.is_divider('\xa0')
    assert markdown_utils.is_divider('*')
    assert markdown_utils.is_divider('❦')
    assert not markdown_utils.is_divider('Ким Чхольсу пришёл домой.')
    assert not markdown_utils.is_divider('')


# ---------------------------------------------------------------------------
# The source-side predicate used by the HTML rewriter
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('text', ['\xa0', '\u2007', '\u202f', '*', '❦ ❦ ❦', '⁂'])
def test_is_source_break_accepts_break_paragraphs(text):
    assert markdown_utils.is_source_break(text)


@pytest.mark.parametrize('text', ['', '   ', '—', 'Text', '50', '* купил'])
def test_is_source_break_rejects_prose(text):
    assert not markdown_utils.is_source_break(text)


# ---------------------------------------------------------------------------
# Chunking sees a divider as a divider, not as a bullet list
# ---------------------------------------------------------------------------

def test_divider_classified_as_divider_not_list():
    blocks = markdown_utils.parse_structural_blocks('* * *')
    assert blocks, 'no blocks parsed'
    assert blocks[0][1] == 'divider', (
        f"divider classified as {blocks[0][1]!r}, expected 'divider'"
    )


def test_nbsp_line_stays_a_divider_through_the_raw_line():
    """`stripped` turns a bare non-breaking space into '' — the block must be
    read from the raw line, or the break is filed as a paragraph separator."""
    blocks = markdown_utils.parse_structural_blocks('\xa0')
    assert blocks and blocks[0][1] == 'divider', blocks


def test_divider_ends_a_paragraph_block():
    blocks = markdown_utils.parse_structural_blocks('Текст.\n* * *\nДальше.')
    kinds = [kind for _text, kind in blocks]
    assert 'divider' in kinds, kinds
    assert kinds.index('divider') == 1, kinds


# ---------------------------------------------------------------------------
# Normalization: one canonical <hr />, blank-line delimited, idempotent
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('raw', [
    'Текст.\n* * *\nДальше.',
    'Текст.\n\n* * *\n\nДальше.',
    'Текст.\n---\n\nДальше.',
])
def test_divider_normalized_to_hr_with_blank_lines(raw):
    out = markdown_utils.normalize_markdown_dividers(raw)
    lines = out.split('\n')
    idx = lines.index(markdown_utils.DIVIDER)
    assert lines[idx - 1] == '' and lines[idx + 1] == '', out
    assert 'Текст.' in out and 'Дальше.' in out


def test_glued_divider_is_split_from_its_sentence():
    out = markdown_utils.normalize_markdown_dividers('Текст.\n* * * Он вошёл.')
    assert markdown_utils.DIVIDER in out.split('\n'), out
    assert 'Он вошёл.' in out
    assert '* * * Он' not in out


def test_normalize_dividers_is_idempotent():
    once = markdown_utils.normalize_markdown_dividers('Текст.\n\n* * *\n\nДальше.')
    assert markdown_utils.normalize_markdown_dividers(once) == once


def test_fenced_code_is_left_alone():
    md = 'Текст.\n\n```\n* * *\n---\n```\n\nДальше.'
    out = markdown_utils.normalize_markdown_dividers(md)
    assert '* * *' in out and '```' in out, out


# ---------------------------------------------------------------------------
# The HTML side: source break paragraphs become <hr /> before pandoc
# ---------------------------------------------------------------------------

def test_source_nbsp_paragraph_becomes_hr():
    from src.calibre_pipeline import _rewrite_source_breaks

    html = '<p>Текст.</p><p>&#160;</p><p>Дальше.</p>'
    out = _rewrite_source_breaks(html)
    assert '<hr' in out, out
    assert '&#160;' not in out and '\xa0' not in out, out
    assert 'Текст.' in out and 'Дальше.' in out


def test_source_ornament_paragraph_becomes_hr():
    from src.calibre_pipeline import _rewrite_source_breaks

    out = _rewrite_source_breaks('<p>Текст.</p><p>❦</p><p>Дальше.</p>')
    assert '<hr' in out, out
    assert '❦' not in out, out


@pytest.mark.parametrize('html', [
    '<p>Ким Чхольсу пришёл домой.</p>',
    '<p>50</p>',
    '<p>&#160;<img src="x.png"/></p>',      # the image must not become a rule
    '<ul><li><p>*</p></li></ul>',            # a lone '*' in a list is a footnote mark
    '<table><tr><td><p>&#160;</p></td></tr></table>',
    '',
])
def test_source_rewriter_leaves_everything_else_alone(html):
    from src.calibre_pipeline import _rewrite_source_breaks

    assert _rewrite_source_breaks(html) == html


def test_source_rewriter_never_raises_on_broken_html():
    from src.calibre_pipeline import _rewrite_source_breaks

    # unparseable soup: the book must still translate, breaks left as paragraphs
    assert _rewrite_source_breaks('<p>❦<p>>>>>') is not None