"""
XML/FB2 utility functions.

Common utilities for XML parsing, metadata extraction, and FB2 manipulation.
Used by fb2_handler, epub_handler, txt_handler.
"""

import base64
import binascii
import re
from bs4 import BeautifulSoup
from lxml import etree
from typing import Dict, Any, Optional, Tuple

IMAGE_EXTENSIONS = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/gif': '.gif',
                    'image/webp': '.webp', 'image/svg+xml': '.svg'}

_FB2_NS = 'http://www.gribuser.ru/xml/fictionbook/2.0'
_XLINK_NS = 'http://www.w3.org/1999/xlink'
_FB2_CLOSE = '</FictionBook>'
_XML_DECL_RE = re.compile(r'^\s*<\?xml[^>]*\?>', re.S)
# What every header starts with on the way out: bs4's XML builder wrote this
# line itself, and it must not echo the source file's encoding attribute (the
# pipeline writes UTF-8 whatever the source was).
_DEFAULT_DECL = '<?xml version="1.0" encoding="utf-8"?>'
_FB2_ROOT_RE = re.compile(r'<FictionBook\b[^>]*>')
# Neutral wrapper for a header that is only a <description> (no FB2 root, no
# namespaces): a namespace-less parent leaves the children's spelling alone.
_FIRST_TAG_RE = re.compile(r'<[A-Za-z_][\w.:-]*')
_FRAGMENT_OPEN = '<fb2header>'
_FRAGMENT_CLOSE = '</fb2header>'


def sniff_image_type(data: bytes, declared: str = '') -> Optional[str]:
    """Media type from the image bytes; the declared type is only a fallback
    (FB2 files and image APIs both mislabel images)."""
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data[:6] in (b'GIF87a', b'GIF89a'):
        return 'image/gif'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    if b'<svg' in data[:1024]:
        return 'image/svg+xml'
    declared = (declared or '').strip().lower()
    if declared == 'image/jpg':
        return 'image/jpeg'
    return declared if declared in IMAGE_EXTENSIONS else None


def sniff_base64_image_type(b64: str, default: str = 'image/png') -> str:
    try:
        head = base64.b64decode(re.sub(r'\s+', '', b64)[:64])
    except (binascii.Error, ValueError):
        return default
    return sniff_image_type(head) or default


def get_safe_xml_parser():
    """Create XXE-safe lxml XML parser.

    Disables external entity resolution, network access, and DTD validation
    to prevent XXE attacks from malicious EPUB/FB2 files.
    """
    from lxml import etree
    return etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        dtd_validation=False,
        # huge_tree=True: same hardening as xmlcheck.py (commit 909d4f3 /
        # DEF-C6) - libxml2's default lookup limits false-positive on very
        # large inline content (multi-MB base64 images, <binary>).
        huge_tree=True,
        recover=True,
    )


_AUTHOR_FIELD_ORDER = ['first-name', 'middle-name', 'last-name', 'nickname',
                       'home-page', 'email', 'id']


def extract_metadata(header: str) -> Dict[str, Any]:
    """
    Extracts key metadata from the FB2 header using BeautifulSoup.
    
    Args:
        header: FB2 header XML string
        
    Returns:
        Dictionary with metadata fields
    """
    soup = BeautifulSoup(header, 'xml')
    title_info = soup.find('title-info')
    if not title_info:
        return {}

    metadata = {}
    
    # Title
    title_tag = title_info.find('book-title')
    metadata['book-title'] = title_tag.get_text() if title_tag else ""

    # Authors
    authors = []
    for author_tag in title_info.find_all('author'):
        author = {}
        for tag_name in ['first-name', 'last-name', 'middle-name', 'nickname']:
            tag = author_tag.find(tag_name)
            if tag:
                author[tag_name] = tag.get_text()
        authors.append(author)
    metadata['author'] = authors

    # Series
    series_tags = title_info.find_all('sequence')
    series_list = []
    for s_tag in series_tags:
        series = {}
        if s_tag.get('name'):
            series['name'] = s_tag.get('name')
        if s_tag.get('number'):
            series['number'] = s_tag.get('number')
        series_list.append(series)
    metadata['sequence'] = series_list

    # Annotation
    annotation_tag = title_info.find('annotation')
    if annotation_tag:
        paragraphs = [p.get_text() for p in annotation_tag.find_all('p')]
        if not paragraphs:
            paragraphs = [annotation_tag.get_text()]
        metadata['annotation'] = paragraphs
    else:
        metadata['annotation'] = []

    # Genres
    genres = [g.get_text() for g in title_info.find_all('genre')]
    metadata['genre'] = genres

    # Languages
    lang_tags = title_info.find_all('lang')
    metadata['lang'] = [l.get_text() for l in lang_tags]
    
    # Date
    date_tag = title_info.find('date')
    metadata['date'] = date_tag.get_text() if date_tag else ""
    
    # Cover
    cover_tag = title_info.find('coverpage')
    if cover_tag:
        cover_image = cover_tag.find('image')
        if cover_image:
            # FB2 files in the wild predominantly declare the xlink namespace
            # with the "l" prefix (xmlns:l=...); some tools use "xlink:" or
            # omit the prefix. Check all conventions so real-world files parse.
            metadata['cover-image'] = (
                cover_image.get('l:href')
                or cover_image.get('xlink:href')
                or cover_image.get('href')
                or ''
            )
    
    return metadata


def _local(tag) -> str:
    """Tag local name: the FB2 helpers below stay namespace-agnostic, the way
    the bs4 calls they replaced were (bs4 dropped namespaces on read)."""
    return tag.split('}')[-1] if isinstance(tag, str) else ''


def _child(parent, name: str):
    """Direct child by local name (bs4's find(name, recursive=False))."""
    return next((el for el in parent if _local(el.tag) == name), None)


def _descendant(parent, name: str):
    """Any descendant by local name (bs4's find(name))."""
    return next((el for el in parent.iter() if _local(el.tag) == name), None)


def _header_parser():
    # Same hardening as get_safe_xml_parser(); recover=True softens broken
    # markup, but it is not the full tolerance bs4 had: fromstring can still
    # return None (no surviving root), which _parse_header reports and the
    # writers answer by leaving the header alone. remove_blank_text is
    # explicitly OFF: libxml2's blank-text rule
    # also drops a whitespace-only text node that is significant in mixed
    # content, so `<emphasis>Hello</emphasis> <emphasis>world</emphasis>`
    # came back as "Helloworld" (issue #205 review, Blocker 1). The glued
    # inserts the writer wants (`<lang>ru</lang><src-lang>en</src-lang>`) are
    # made by putting the new node right after its anchor instead.
    return etree.XMLParser(resolve_entities=False, no_network=True,
                           dtd_validation=False, huge_tree=True,
                           recover=True, remove_blank_text=False)


def _load_header(header: str):
    """Header -> (complete document, had_closer, had_root).

    parse_xml() hands over a *fragment*: the <FictionBook> open tag with its
    namespace declarations, and no closer (it lives in the footer). lxml 6.2
    stopped filling nsmap for the parser-target API, so bs4 lost
    xmlns/xmlns:l on such a fragment and the writer emitted a
    namespace-less <FictionBook> (issue #205). Completing the document first
    lets it be parsed as a tree, where Element.nsmap and tostring() behave the
    same on 4.9 ... 6.2.
    """
    match = _XML_DECL_RE.match(header)
    rest = header[match.end():] if match else header
    if not _FB2_ROOT_RE.search(rest):
        # Headers holding only <description> (tests, converted EPUBs).
        return _FRAGMENT_OPEN + rest + _FRAGMENT_CLOSE, False, False
    # "at the end", not "in the string": a </FictionBook> spelled inside a
    # comment or an annotation is content, not the header's own closer - and
    # taking it for one would let the writer emit a second, spurious one (the
    # footer already carries the real closer) (issue #205 review).
    had_closer = rest.rstrip().endswith(_FB2_CLOSE)
    return rest if had_closer else rest + _FB2_CLOSE, had_closer, True


def _parse_header(header: str, want_xlink: bool = False):
    """Header -> (root, had_closer, had_root, q), or None for a header the
    document parser cannot root at all.

    q() qualifies a tag name with the document's default namespace, so the
    elements written back are the ones the XSD expects. want_xlink lifts
    xmlns:l onto the root when the source header had none, so xlink
    attributes serialise as l:href without a local declaration on every node
    that carries one.

    None is the tolerance case bs4 had and the document API does not: with
    recover=True, fromstring returns None when nothing survives as a root —
    garbage before the FictionBook tag, or a FictionBook open tag only inside
    a comment (which _load_header takes for a root). The callers then return
    the header unchanged, the way the old bs4 round-trip did (issue #205
    review, Blocker 1)."""
    document, had_closer, had_root = _load_header(header)
    root = etree.fromstring(document.encode('utf-8'), _header_parser())
    if root is None:
        return None
    if want_xlink and 'l' not in root.nsmap:
        first_tag = _FIRST_TAG_RE.search(document)
        opened = (document[:first_tag.end()]
                  + ' xmlns:l="%s"' % _XLINK_NS + document[first_tag.end():])
        root = etree.fromstring(opened.encode('utf-8'), _header_parser())
        if root is None:
            return None
    fb2_ns = root.nsmap.get(None)
    q = (lambda name: '{%s}%s' % (fb2_ns, name)) if fb2_ns else (lambda name: name)
    return root, had_closer, had_root, q


def _insert_after(anchor, node):
    """Place node right behind anchor, welded to it.

    The header is parsed with blank text kept (mixed content must survive),
    so the source's indentation lives in the tails. lxml leaves the anchor's
    tail in place when a node is added after it, which would put a newline
    between the pair; moving the tail onto the new node makes them read
    `<lang>ru</lang><src-lang>en</src-lang>` and keeps the following
    siblings' indentation.
    """
    tail = anchor.tail
    anchor.addnext(node)
    anchor.tail = None
    node.tail = tail
    return node


def _insert_before(anchor, node):
    """Place node right in front of anchor, welded to it (see _insert_after).

    lxml gives the new node an empty tail, so the whitespace that separated
    anchor from what precedes it stays put and the pair ends up glued.
    """
    anchor.addprevious(node)
    node.tail = None
    return node


def _dump_header(root, had_closer: bool, had_root: bool = True) -> str:
    """Serialise back into the header contract: the XML declaration first, and
    no </FictionBook> when the header did not carry one (parse_xml keeps the
    closer in the footer).

    The closer is taken from the END only, never by replace(): a header
    without its own closer whose text or comment already mentions
    </FictionBook> (a dump artifact, an escaped example in an annotation)
    would otherwise lose that occurrence mid-document while the appended one
    at the end is dropped - and lxml serialises comments verbatim, so such an
    occurrence is not escaped away (issue #205 review, Blocker 2).

    Note on DOCTYPE: a <!DOCTYPE FictionBook ...> in the source header does
    not survive this path - tostring(root) on the element does not re-emit it.
    The bs4 round-trip kept it; the pipeline never wrote one, an FB2 DTD is
    optional, and dropping an external subset reference is the safer default.
    Pinned by test_update_header_drops_a_doctype."""
    if had_root:
        body = etree.tostring(root, encoding='unicode')
        if not had_closer:
            stripped = body.rstrip()
            if stripped.endswith(_FB2_CLOSE):
                body = stripped[:-len(_FB2_CLOSE)] + body[len(stripped):]
    else:
        body = ''.join(etree.tostring(child, encoding='unicode') for child in root)
    return _DEFAULT_DECL + '\n' + body


def update_header_with_metadata(header: str, metadata: Dict[str, Any]) -> str:
    """
    Updates FB2 header with translated metadata.
    
    Args:
        header: Original FB2 header
        metadata: Dictionary with translated metadata
        
    Returns:
        Updated header string
    """
    parsed = _parse_header(header)
    if parsed is None:
        return header          # unparseable header: the bs4 writer left it alone
    root, had_closer, had_root, q = parsed
    title_info = _descendant(root, 'title-info')

    if title_info is None:
        return header

    # Update title
    if 'book-title' in metadata:
        title_tag = _descendant(title_info, 'book-title')
        if title_tag is not None:
            title_tag.text = metadata['book-title']

    # Update authors. They must stay in front of <book-title> (FB2 schema
    # order), so the new ones go where the old ones were.
    if metadata.get('author'):
        existing = [el for el in title_info if _local(el.tag) == 'author']
        new_authors = []
        for author_data in metadata['author']:
            author_tag = etree.Element(q('author'))
            for field in _AUTHOR_FIELD_ORDER:
                if author_data.get(field):
                    field_tag = etree.SubElement(author_tag, q(field))
                    field_tag.text = author_data[field]
            new_authors.append(author_tag)
        anchor = existing[0] if existing else _child(title_info, 'book-title')
        for author_tag in new_authors:
            if anchor is not None:
                _insert_before(anchor, author_tag)
            else:
                title_info.append(author_tag)
        # The removed blocks owned the indentation that followed them; hand it
        # to the last new block so the next sibling is not glued on.
        tail = existing[0].tail if existing else None
        for author_tag in existing:
            title_info.remove(author_tag)
        if new_authors and tail:
            new_authors[-1].tail = tail

    # Update language: the book is now in the target language; keep the
    # original one as <src-lang>.
    if metadata.get('lang'):
        lang = metadata['lang']
        lang = str(lang[0] if isinstance(lang, list) and lang else lang).strip()
        lang_tag = _child(title_info, 'lang')
        if lang and lang_tag is not None:
            old_lang = (lang_tag.text or '').strip()
            if old_lang and old_lang != lang and _child(title_info, 'src-lang') is None:
                src_tag = etree.Element(q('src-lang'))
                src_tag.text = old_lang
                _insert_after(lang_tag, src_tag)
            lang_tag.text = lang
        elif lang:
            lang_tag = etree.Element(q('lang'))
            lang_tag.text = lang
            anchor = next((_child(title_info, name)
                           for name in ('src-lang', 'translator', 'sequence')
                           if _child(title_info, name) is not None), None)
            if anchor is not None:
                _insert_before(anchor, lang_tag)
            else:
                title_info.append(lang_tag)

    # Update annotation
    if 'annotation' in metadata:
        annotation_tag = _descendant(title_info, 'annotation')
        if annotation_tag is not None:
            for child in list(annotation_tag):
                annotation_tag.remove(child)
            annotation_tag.text = None
            for para in metadata['annotation']:
                p_tag = etree.SubElement(annotation_tag, q('p'))
                p_tag.text = para

    return _dump_header(root, had_closer, had_root)


def get_cover_image(header: str, footer: str) -> Tuple[str, str]:
    """
    Extract cover image data from FB2.
    
    Returns:
        Tuple of (image_href, image_data)
    """
    # Parse header to find cover reference
    soup = BeautifulSoup(header, 'xml')
    cover_tag = soup.find('coverpage')
    
    if not cover_tag:
        return None, None
    
    image_tag = cover_tag.find('image')
    if not image_tag:
        return None, None
    
    # Check all namespace-prefix conventions seen in real FB2 files and
    # across this codebase's writers (l:href is the dominant convention).
    image_href = (
        image_tag.get('l:href')
        or image_tag.get('xlink:href')
        or image_tag.get('href')
        or ''
    )
    if not image_href:
        return None, None
    
    # Extract image ID from href (e.g., "#cover.png" -> "cover.png")
    image_id = image_href.lstrip('#')
    
    # Search for image in footer (binary data section)
    # Look for <binary content-type="image/png" id="cover.png">
    # Attribute order varies between FB2 producers (id first is common)
    binary_pattern = (rf'<binary(?=[^>]*\bcontent-type=["\'][^"\']*image)'
                      rf'(?=[^>]*\bid=["\']{re.escape(image_id)}["\'])[^>]*>(.*?)</binary>')
    match = re.search(binary_pattern, footer, re.DOTALL | re.IGNORECASE)
    
    if match:
        image_data = match.group(1)
        return image_href, image_data
    
    return image_href, None


def replace_cover_image(header: str, footer: str, body: str, new_content: str) -> Tuple[str, str, str]:
    """
    Replace cover image in FB2.
    
    Args:
        header: FB2 header
        footer: FB2 footer (contains binary data)
        body: FB2 body
        new_content: New base64-encoded image data
        
    Returns:
        Tuple of (new_header, new_footer, new_body)
    """
    # Find existing cover image href
    image_href, _ = get_cover_image(header, footer)
    
    if not image_href:
        # No existing cover, add new one
        image_id = "cover.png"
        image_href = f"#{image_id}"
        
        # Add coverpage to header if not exists. An unparseable header is
        # passed through as the bs4 writer passed it (issue #205 review); the
        # footer/body work below still runs, the cover binary is what matters.
        parsed = _parse_header(header, want_xlink=True)
        title_info = None if parsed is None else _descendant(parsed[0], 'title-info')
        if parsed is not None and title_info is not None:
            root, had_closer, had_root, q = parsed
            # Use the "l:" prefix consistently with the rest of the codebase
            # (epub_writer.py, txt_handler.py, fb2_repair.py) so downstream
            # readers (e.g. the EPUB writer's coverpage lookup) find it.
            cover_tag = etree.Element(q('coverpage'))
            image_tag = etree.SubElement(cover_tag, q('image'))
            image_tag.set('{%s}href' % _XLINK_NS, image_href)
            # <coverpage> precedes <lang> in the FB2 schema order
            lang_tag = _child(title_info, 'lang')
            if lang_tag is not None:
                _insert_before(lang_tag, cover_tag)
            else:
                title_info.append(cover_tag)
            header = _dump_header(root, had_closer, had_root)
    
    # Extract image ID
    image_id = image_href.lstrip('#')
    
    # Remove old binary if exists
    binary_pattern = rf'<binary(?=[^>]*\bid=["\']{re.escape(image_id)}["\'])[^>]*>.*?</binary>'
    footer = re.sub(binary_pattern, '', footer, flags=re.DOTALL | re.IGNORECASE)
    
    # Add new binary data (image models return PNG or JPEG depending on the provider)
    content_type = sniff_base64_image_type(new_content)
    new_binary = f'<binary content-type="{content_type}" id="{image_id}">{new_content}</binary>'
    
    # Insert before closing </FictionBook>
    if '</FictionBook>' in footer:
        footer = footer.replace('</FictionBook>', new_binary + '</FictionBook>')
    else:
        footer += new_binary
    
    return header, footer, body
