"""Guard: bs4('xml') must not silently drop the FB2 xlink `l:href` attributes.

lxml 6.2.0 changed behaviour that BeautifulSoup's XML parser relies on: parsing a
document that declares ``xmlns:l="http://www.w3.org/1999/xlink"`` and contains
``<image l:href="#..."/>`` yields a plain, un-namespaced ``href`` attribute and
loses the declaration on re-serialization. The pipeline round-trips FB2 headers
through bs4('xml'), so under lxml>=6.2 the written books contain invalid
``<image href=...>`` (FictionBook.xsd only allows xlink:href) and the EPUB/FB2
cover lookups break.

This test reproduces that loss behaviorally; it fails under lxml>=6.2 and passes
under the pinned range (pyproject caps ``lxml<6.2`` until bs4/lxml resolve this
upstream). See issue #202.
"""

from bs4 import BeautifulSoup
from lxml import etree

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


def test_bs4_xml_roundtrip_preserves_xlink_href():
    soup = BeautifulSoup(DOC, "xml")
    out = str(soup)
    # The serialized document must still carry the xlink-prefixed hrefs.
    assert "l:href=" in out, "bs4 dropped the l: prefix (lxml>=6.2 regression)"
    # And the re-parsed tree must expose them as namespaced xlink attributes.
    root = etree.fromstring(out.encode("utf-8"))
    image = root.find(f".//{{{FB2}}}image")
    assert image is not None
    assert image.get(f"{{{XLINK}}}href") == "#cover.png", (
        f"image attribs lost namespace: {dict(image.attrib)}"
    )
