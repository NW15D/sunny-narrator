"""Header edits must keep FB2 schema order and encoding sane."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import src.fb2_handler as fb2
import src.xmlcheck as xc

RICH = os.path.join(os.path.dirname(__file__), 'data', 'rich_book.fb2')


def _translated_book():
    body, header, footer = fb2.parse_xml(RICH)
    meta = fb2.extract_metadata(header)
    meta['lang'] = 'ru'
    meta['book-title'] = 'Богатая книга'
    meta['author'] = [{'first-name': 'Джейн', 'last-name': 'Писатель', 'middle-name': 'К.'}]
    header = fb2.update_header_with_metadata(header, meta)
    return header, f"{header}<body>\n<section><title><p>Гл</p></title><p>Привет</p></section></body>\n{footer}"


def test_encoding_declaration_is_utf8_for_a_cp1251_source():
    _body, header, _footer = fb2.parse_xml(RICH)
    assert 'windows-1251' not in header and 'encoding="UTF-8"' in header


def test_translator_goes_before_sequence():
    _body, header, _footer = fb2.parse_xml(RICH)
    assert header.index('<translator>') < header.index('<sequence')
    assert fb2.add_translator_info(header) == header      # idempotent


def test_authors_stay_in_front_of_the_title_in_schema_order():
    header, book = _translated_book()
    assert header.index('<author>') < header.index('<book-title>')
    assert header.index('<first-name>Джейн') < header.index('<middle-name>') < header.index('<last-name>')
    assert xc.validate_fb2(book) == []


def test_language_is_updated_and_the_source_language_kept():
    header, _book = _translated_book()
    assert '<lang>ru</lang><src-lang>en</src-lang>' in header
    assert header.index('</lang>') < header.index('<translator>')


def test_new_cover_is_inserted_before_lang():
    header = ('<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0"><description><title-info>'
              '<genre>prose_classic</genre><author><last-name>A</last-name></author><book-title>T</book-title>'
              '<lang>en</lang></title-info></description>')
    new_header, _footer, _body = fb2.replace_cover_image(header, '</FictionBook>', '', 'aGVsbG8=')
    assert new_header.index('<coverpage>') < new_header.index('<lang>')


def test_cover_binary_is_found_whatever_the_attribute_order():
    header = ('<description><title-info><coverpage><image l:href="#c.jpg"/></coverpage>'
              '</title-info></description>')
    for footer in ('<binary id="c.jpg" content-type="image/jpeg">QUJD</binary>',
                   '<binary content-type="image/jpeg" id="c.jpg">QUJD</binary>',
                   "<binary id='c.jpg' content-type='image/jpeg'>QUJD</binary>"):
        assert fb2.get_cover_image(header, footer) == ('#c.jpg', 'QUJD'), footer


def test_replacing_the_cover_drops_the_old_binary_whatever_the_attribute_order():
    header = ('<description><title-info><coverpage><image l:href="#c.jpg"/></coverpage>'
              '</title-info></description>')
    footer = '<binary id="c.jpg" content-type="image/jpeg">OLD</binary></FictionBook>'
    _h, new_footer, _b = fb2.replace_cover_image(header, footer, '', 'NEW')
    assert 'OLD' not in new_footer and new_footer.count('<binary') == 1 and 'NEW' in new_footer


def test_new_cover_binary_gets_the_content_type_of_its_data():
    import base64
    header = ('<description><title-info><coverpage><image l:href="#c.jpg"/></coverpage>'
              '</title-info></description>')
    footer = '<binary id="c.jpg" content-type="image/jpeg">OLD</binary></FictionBook>'
    for data, expected in ((b'\xff\xd8\xff\xe0' + b'\x00' * 20, 'image/jpeg'),
                           (b'\x89PNG\r\n\x1a\n' + b'\x00' * 20, 'image/png'),
                           (b'GIF89a' + b'\x00' * 20, 'image/gif')):
        b64 = base64.b64encode(data).decode()
        _h, new_footer, _b = fb2.replace_cover_image(header, footer, '', b64)
        assert f'<binary content-type="{expected}" id="c.jpg">{b64}</binary>' in new_footer


def test_undecodable_cover_data_falls_back_to_png():
    from src.xml_utils import sniff_base64_image_type
    assert sniff_base64_image_type('%%%') == 'image/png'
    assert sniff_base64_image_type('') == 'image/png'


MIXED_CONTENT_HEADER = (
    '<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
    '<description><title-info><genre>prose_classic</genre>'
    '<author><last-name>A</last-name></author><book-title>T</book-title>'
    '<annotation><p><emphasis>Hello</emphasis> <emphasis>world</emphasis></p></annotation>'
    '<lang>en</lang></title-info></description>'
)


def test_mixed_content_annotation_keeps_its_space_when_metadata_omits_it():
    """The header writer must not eat significant whitespace (issue #205 review).

    metadata has no 'annotation' key, so <annotation> is passed through
    untouched - and a space that separates two inline elements is content, not
    pretty-printing: dropping it turns "Hello world" into "Helloworld".
    """
    header = fb2.update_header_with_metadata(
        MIXED_CONTENT_HEADER, {'book-title': 'T2', 'lang': 'ru'})
    assert '<emphasis>Hello</emphasis> <emphasis>world</emphasis>' in header
    assert '<emphasis>Hello</emphasis><emphasis>world</emphasis>' not in header


def test_mixed_content_annotation_keeps_its_space_in_a_pretty_printed_header():
    """Same guard for a source header indented over several lines: the
    indentation may be dropped or kept, the in-word space may not be."""
    header = fb2.update_header_with_metadata(
        MIXED_CONTENT_HEADER.replace('><', '>\n    <'), {'book-title': 'T2'})
    annotation = header[header.index('<annotation>'):header.index('</annotation>')]
    assert 'Hello</emphasis> <emphasis>world' in annotation


# --- the two tolerance classes the issue #205 review found -------------------

COMMENT_HEADER = MIXED_CONTENT_HEADER.replace(
    '<lang>en</lang>', '<!-- dump artifact: </FictionBook> --><lang>en</lang>')


def test_open_fragment_keeps_an_embedded_closer_in_a_comment():
    """The closer is taken from the END only (issue #205 review, Blocker 2).

    The header arrives without </FictionBook> (it lives in the footer), but a
    comment in its body already spells that tag. lxml serialises comments
    verbatim, so a global removal would eat the comment's occurrence - content
    corruption mid-document, not a formatting change. The writer must drop only
    the closer it appended itself."""
    assert COMMENT_HEADER.count('</FictionBook>') == 1 and not COMMENT_HEADER.endswith('</FictionBook>')
    header = fb2.update_header_with_metadata(COMMENT_HEADER, {'book-title': 'T2', 'lang': 'ru'})
    assert '<!-- dump artifact: </FictionBook> -->' in header
    assert not header.rstrip().endswith('</FictionBook>')


def test_a_header_with_nothing_the_parser_can_root_is_left_alone():
    """recover=True is not the full tolerance bs4 had: fromstring returns None
    when no root survives (issue #205 review, Blocker 1). The writers must then
    pass the header through, the way the bs4 round-trip did."""
    for garbage in ('garbage<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
                    '<description><title-info><book-title>T</book-title></title-info></description>',
                    # a second rootless shape: the FictionBook tag only inside a comment
                    '<!-- <FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0"> --'
                    '><description><p>x</p></description>'):
        assert fb2.update_header_with_metadata(garbage, {'book-title': 'T2'}) == garbage


def test_replace_cover_keeps_an_unrootable_header_but_still_swaps_the_binary():
    header = ('garbage<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
              '<description><title-info><lang>en</lang></title-info></description>')
    footer = '</FictionBook>'
    new_header, new_footer, _body = fb2.replace_cover_image(header, footer, '', 'aGVsbG8=')
    assert new_header == header
    assert '<binary' in new_footer          # the cover itself still goes in


def test_noop_update_of_a_complete_header_is_byte_identical():
    """What the CHANGELOG claims as "the header's own layout is the source's"
    needs a pinned case: an unchanged round-trip must not reformat anything
    (issue #205 review)."""
    whole = fb2.update_header_with_metadata(
        MIXED_CONTENT_HEADER + '</FictionBook>', {})
    assert whole == '<?xml version="1.0" encoding="utf-8"?>\n' + MIXED_CONTENT_HEADER + '</FictionBook>'


def test_update_header_drops_a_doctype():
    """Documented behaviour change vs bs4 (issue #205 review, nit): the element
    round-trip does not re-emit <!DOCTYPE ...>. An FB2 DTD is optional, and the
    pipeline never writes one; the content around it must stay intact."""
    header = ('<!DOCTYPE FictionBook SYSTEM "fictionbook.dtd">'
              + MIXED_CONTENT_HEADER + '</FictionBook>')
    whole = fb2.update_header_with_metadata(header, {})
    assert 'DOCTYPE' not in whole
    assert whole.endswith('</FictionBook>')
