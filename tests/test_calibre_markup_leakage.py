"""Markup from the source EPUB must not reach the reader as text.

Every string in this file is taken from a real translated EPUB, where these
constructs appeared as visible lines of the book:

    ::: {link="blue" vlink="purple"} 1 =
    <span id="freeText8134770031895557530" style="">
    <a class="actionLinkLite" href="http://www.goodreads.com/book/show/...#"></a>

They start as ordinary markup in a scraped source EPUB, survive pandoc's
HTML->Markdown pass as raw HTML or as a fenced div, reach the translation LLM
looking like prose, and come back with the straight quotes rewritten as
typographic ones — at which point they no longer parse as markup and get
rendered literally. See _sanitize_source_html for the full chain.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest  # noqa: E402

from src.calibre_pipeline import (  # noqa: E402
    _init_logger,
    _PANDOC_MD_FORMAT,
    _clean_calibre_markers,
    _protect_markdown_html,
    _protect_markdown_images,
    _protect_markdown_footnotes,
    _restore_markdown_footnotes,
    _restore_markdown_html,
    _restore_markdown_images,
    _sanitize_source_html,
)



@pytest.fixture(autouse=True)
def _logger():
    """calibre_pipeline's module logger is created lazily by the pipeline
    entry points, so anything calling a helper directly must set it up first
    (same pattern as test_calibre_image_protection)."""
    _init_logger()


# --- A1: sanitizing the source HTML ----------------------------------------

def test_sanitize_drops_empty_tracking_anchor():
    html = ('<p>Text<a class="actionLinkLite" '
            'href="http://www.goodreads.com/book/show/10648878#"></a></p>')
    out = _sanitize_source_html(html)
    assert 'goodreads' not in out
    assert 'Text' in out


def test_sanitize_keeps_anchors_that_carry_text():
    html = '<p><a href="http://example.com">real link</a></p>'
    out = _sanitize_source_html(html)
    assert 'real link' in out
    assert 'href="http://example.com"' in out


def test_sanitize_keeps_anchors_wrapping_an_image():
    html = '<p><a href="x.html"><img src="pic.jpg" alt="cover"/></a></p>'
    out = _sanitize_source_html(html)
    assert 'pic.jpg' in out


def test_sanitize_unwraps_id_only_span_but_keeps_its_text():
    html = ('<p><span id="freeText8134770031895557530" style="">'
            'chapter text</span></p>')
    out = _sanitize_source_html(html)
    assert 'freeText8134770031895557530' not in out
    assert '<span' not in out
    assert 'chapter text' in out


def test_sanitize_strips_legacy_body_attributes_that_become_fenced_divs():
    """`<div link=... vlink=...>` is what pandoc turns into `::: {link=...}`."""
    html = '<div link="blue" vlink="purple"><p>Body</p></div>'
    out = _sanitize_source_html(html)
    assert 'vlink' not in out
    assert '<div' not in out
    assert 'Body' in out


def test_sanitize_preserves_headings_needed_for_the_toc():
    html = '<div class="x"><h1 id="c1">Chapter One</h1><h2>Part</h2></div>'
    out = _sanitize_source_html(html)
    assert '<h1' in out and 'Chapter One' in out
    assert '<h2>Part</h2>' in out
    assert 'class="x"' not in out


def test_sanitize_removes_script_and_style():
    html = '<p>a</p><script>evil()</script><style>p{color:red}</style>'
    out = _sanitize_source_html(html)
    assert 'evil()' not in out and 'color:red' not in out


def test_sanitize_never_raises_on_garbage():
    for bad in ('', '   ', '<p>unclosed', '<<<>>>'):
        assert isinstance(_sanitize_source_html(bad), str)


# --- A2: pandoc writer must not re-encode markup ---------------------------

def test_pandoc_markdown_writer_disables_markup_passthrough():
    for ext in ('raw_html', 'native_divs', 'native_spans', 'fenced_divs'):
        assert f'-{ext}' in _PANDOC_MD_FORMAT, (
            f"pandoc would re-encode markup via '{ext}'; that is what puts "
            f"'::: {{...}}' and raw <span> into the translated text"
        )


# --- A3: post-hoc cleanup ---------------------------------------------------

def test_clean_removes_fenced_div_with_straight_quotes():
    assert '::: ' not in _clean_calibre_markers('::: {link="blue" vlink="purple"}\n\nText')


def test_clean_removes_fenced_div_with_typographic_quotes():
    """The exact form seen in the shipped book: the LLM rewrote the quotes."""
    text = '::: {link=“blue” vlink=“purple”} 1 =\n\nText'
    out = _clean_calibre_markers(text)
    assert ':::' not in out
    assert 'vlink' not in out
    assert 'Text' in out


def test_clean_keeps_line_content_after_the_fence_marker():
    out = _clean_calibre_markers('::: {.foo} surviving words\n\nmore')
    assert 'surviving words' in out


def test_clean_removes_empty_inline_wrappers():
    text = '<span id="freeText1"></span>Body<a class="actionLinkLite" href="#"></a>'
    out = _clean_calibre_markers(text)
    assert '<span' not in out and '<a ' not in out
    assert 'Body' in out


def test_clean_removes_nested_empty_wrappers():
    out = _clean_calibre_markers('<span id="x"><a href="#"></a></span>Body')
    assert '<span' not in out and '<a ' not in out
    assert 'Body' in out


def test_clean_leaves_real_markdown_alone():
    md = '# Chapter\n\nSome *text* with [a link](http://x) and a colon: here.\n'
    assert 'Chapter' in _clean_calibre_markers(md)
    assert '[a link](http://x)' in _clean_calibre_markers(md)


# --- A4: protecting what is left through the LLM ---------------------------

def test_protect_and_restore_raw_html_roundtrip():
    md = 'Before <span id="freeText8134770031895557530"> after </span> end.'
    protected, bits = _protect_markdown_html(md)
    assert '<span' not in protected
    assert len(bits) == 2
    assert _restore_markdown_html(protected, bits) == md


def test_protected_html_placeholder_is_not_prose():
    md = 'Text <br/> more'
    protected, _ = _protect_markdown_html(md)
    assert 'sn-htmlref-0' in protected


def test_protect_preserves_order_of_multiple_tags():
    md = '<p>one</p><div>two</div><p>three</p>'
    protected, bits = _protect_markdown_html(md)
    assert _restore_markdown_html(protected, bits) == md


def test_protect_leaves_img_tags_to_the_image_protector():
    md = 'x <img src="pic.jpg"> y'
    protected, bits = _protect_markdown_html(md)
    assert bits == []
    assert protected == md


def test_protect_ignores_prose_that_merely_contains_angle_brackets():
    md = 'The value a < b and the address <nobody@example.com> stay put.'
    protected, bits = _protect_markdown_html(md)
    assert bits == []
    assert protected == md


def test_restore_warns_when_the_llm_lost_a_placeholder(caplog):
    import logging
    protected, bits = _protect_markdown_html('a <b> c')
    mangled = protected.replace('[](sn-htmlref-0)', '')
    with caplog.at_level(logging.WARNING):
        _restore_markdown_html(mangled, bits)
    assert any('Raw HTML restoration mismatch' in r.message for r in caplog.records)


def test_restore_tolerates_out_of_range_placeholder():
    out = _restore_markdown_html('text [](sn-htmlref-9) text', ['<b>'])
    assert 'sn-htmlref-9' in out


def test_html_and_image_placeholders_do_not_collide():
    from src.calibre_pipeline import _protect_markdown_images, _restore_markdown_images

    md = 'See ![cover](images/pic.jpg) and <span id="x">note</span>.'
    step1, images = _protect_markdown_images(md)
    step2, html_bits = _protect_markdown_html(step1)
    assert html_bits, "the span must still be protected after image protection"
    restored = _restore_markdown_images(_restore_markdown_html(step2, html_bits), images)
    assert restored == md




# =========================================================================
# Inline Calibre footnote references (oc/sunny-narrator#171)
#
# Pandoc writes Calibre's `<sup><a href="#calibre_link-26">[8]</a></sup>` as
# an inline marker with escaped label brackets:
#
#     hachidan^[\[8\]](#calibre_link-26)^ de la Hermandad
#
# Chunk 26 of Imperio-Conde sent exactly that to the translation LLM and got
# the sentence back with the marker gone: no footnote link, no number, and a
# `numbers.lost` finding for an "8" the source still had.
# =========================================================================

def test_protect_and_restore_calibre_inline_footnote():
    md = 'hachid\xe1n^[\\[8\\]](#calibre_link-26)^ de la Hermandad'
    protected, footnotes = _protect_markdown_footnotes(md)

    assert footnotes == ['^[\\[8\\]](#calibre_link-26)^']
    assert 'calibre_link-26' not in protected
    assert '[](sn-footref-0)' in protected
    assert _restore_markdown_footnotes(protected, footnotes) == md


def test_footnote_protection_covers_both_pandoc_spellings():
    """The label may come back escaped (``^[\\[8\\]]``) or plain
    (``^[[8]]``); both are the same Calibre reference and both must be
    protected."""
    md = ('a^[\\[8\\]](#calibre_link-26)^b and c^[[9]](#calibre_link-27)^d')
    protected, footnotes = _protect_markdown_footnotes(md)
    assert len(footnotes) == 2
    assert 'calibre_link-2' not in protected
    assert _restore_markdown_footnotes(protected, footnotes) == md


def test_footnote_protection_leaves_prose_alone():
    """`2^10^` is an exponent, `[note](#fn1)` is the author's own link: neither
    is a Calibre page reference, so neither is claimed."""
    md = 'Un exponente 2^10^ y una nota del autor [asi](#fn1) se quedan igual.'
    protected, footnotes = _protect_markdown_footnotes(md)
    assert footnotes == []
    assert protected == md


def test_footnote_placeholder_does_not_collide_with_the_other_two():
    """A footnote marker must not be eaten by the image/html protectors, and
    their placeholders must not be eaten by the footnote restorer."""
    md = ('Texto^[\\[8\\]](#calibre_link-26)^ con ![mapa](images/m.png) '
          'y <span id="x">nota</span>.')
    step1, footnotes = _protect_markdown_footnotes(md)
    step2, images = _protect_markdown_images(step1)
    step3, html_bits = _protect_markdown_html(step2)

    # the span contributes two bits, its opening and its closing tag
    assert len(footnotes) == 1 and len(images) == 1 and len(html_bits) == 2
    assert step3.count('sn-footref-0') == 1
    assert step3.count('sn-imgref-0') == 1
    assert step3.count('sn-htmlref-0') == 1
    assert step3.count('sn-htmlref-1') == 1

    restored = _restore_markdown_footnotes(
        _restore_markdown_images(_restore_markdown_html(step3, html_bits), images),
        footnotes)
    assert restored == md


def test_restore_footnote_warns_when_the_llm_lost_the_placeholder(caplog):
    """Same contract as images and raw HTML: a placeholder the LLM mangled is
    left alone and counted, never dropped in silence."""
    import logging

    protected, footnotes = _protect_markdown_footnotes(
        'a^[\\[8\\]](#calibre_link-26)^b')
    mangled = protected.replace('sn-footref-0', 'sn-foot-ref-0 (garbled)')

    with caplog.at_level(logging.WARNING, logger='src.calibre_pipeline'):
        restored = _restore_markdown_footnotes(mangled, footnotes)

    assert 'calibre_link-26' not in restored
    messages = [r.getMessage() for r in caplog.records
                if r.name == 'src.calibre_pipeline']
    assert any('footnote' in m.lower() and 'mismatch' in m.lower()
               for m in messages)


def test_run_pipeline_wires_footnote_protection_around_translation():
    """The protection only pays off if run_pipeline actually calls it: the
    three helper tests above would keep passing with the wiring deleted."""
    import inspect
    from src.calibre_pipeline import run_pipeline

    source = inspect.getsource(run_pipeline)
    protect = source.find('_protect_markdown_footnotes(')
    translate = source.find('translated_md = translate_chunks(')
    restore = source.find('_restore_markdown_footnotes(')

    assert protect != -1, 'run_pipeline no longer protects footnote markers'
    assert restore != -1, 'run_pipeline no longer restores footnote markers'
    assert protect < translate < restore, (
        'footnote protection must wrap the translate_chunks call: '
        f'protect={protect} translate={translate} restore={restore}')
