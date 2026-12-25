"""Guard: FB2 header edits must not silently drop the xlink `l:href` attributes.

lxml 6.2.0 changed behaviour that BeautifulSoup's XML parser relies on: parsing a
document that declares ``xmlns:l="http://www.w3.org/1999/xlink"`` and contains
``<image l:href="#..."/>`` yields a plain, un-namespaced ``href`` attribute and
loses the declaration on re-serialization. The pipeline used to round-trip FB2
headers through bs4('xml'), so under lxml>=6.2 the written books contained
invalid ``<image href=...>`` (FictionBook.xsd only allows xlink:href) and the
EPUB/FB2 cover lookups broke (#202).

The header writer now works on the lxml document tree instead (src/xml_utils.py:
_load_header/_dump_header, #205), so the namespace declarations survive on both
lxml 6.1 and 6.2. This test guards the writer's output, not bs4's round-trip:
the declaration and the xlink-prefixed hrefs must come out of
update_header_with_metadata / replace_cover_image intact.
"""

from lxml import etree

import src.fb2_handler as fb2

FB2 = "http://www.gribuser.ru/xml/fictionbook/2.0"
XLINK = "http://www.w3.org/1999/xlink"

DOC = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    f'<FictionBook xmlns="{FB2}" xmlns:l="{XLINK}">'
    "<description><title-info>"
    '<coverpage><image l:href="#cover.png"/></coverpage>'
    "</title-info></description>"
    '<body><p>Hi <a l:href="#foot1">1</a></p></body>'
    "</FictionBook>"
)


def test_header_edit_preserves_the_xlink_declaration_and_hrefs():
    out = fb2.update_header_with_metadata(DOC, {"book-title": "T2", "lang": "ru"})
    # Namespace declarations must still be on the root.
    assert 'xmlns="%s"' % FB2 in out, "default FB2 namespace dropped"
    assert 'xmlns:l="%s"' % XLINK in out, "xlink declaration dropped (lxml>=6.2 regression)"
    # And the xlink-prefixed href must still serialise as l:href.
    assert "l:href=" in out, "l: prefix lost on re-serialization"
    # Re-parsed tree must expose the namespaced attribute, not a bare href.
    root = etree.fromstring(out.encode("utf-8"))
    image = root.find(f".//{{{FB2}}}image")
    assert image is not None
    assert image.get(f"{{{XLINK}}}href") == "#cover.png", (
        f"image attribs lost namespace: {dict(image.attrib)}"
    )
    assert "href" not in image.attrib, "xlink:href became a plain href"


def test_cover_replacement_keeps_the_xlink_href_namespaced():
    no_cover = DOC.replace('<coverpage><image l:href="#cover.png"/></coverpage>', '')
    new_header, _new_footer, _body = fb2.replace_cover_image(
        no_cover, "</FictionBook>", "", "aGVsbG8=")
    assert 'xmlns:l="%s"' % XLINK in new_header
    root = etree.fromstring(new_header.encode("utf-8"))
    image = root.find(f".//{{{FB2}}}coverpage/{{{FB2}}}image")
    assert image is not None
    assert image.get(f"{{{XLINK}}}href") == "#cover.png", (
        f"new cover image attribs: {dict(image.attrib)}"
    )
