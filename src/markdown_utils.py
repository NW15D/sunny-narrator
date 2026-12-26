"""Markdown chunking for the Calibre pipeline: structure-aware splitting into
translation chunks and surrogate cleanup."""
import re
from typing import List

# A scene divider: a line made only of three or more of the same marker, with
# spaces allowed between them ('* * *', '***', '---', '___', '###'). '#'
# markers are included because a line of only hashes is a divider in the
# project's TXT convention (_SEPARATOR_LINE_RE) and never a heading (an ATX
# heading needs text after the hashes).
_DIVIDER_RE = re.compile(r'^\s*(?:\*\s*){3,}$|^\s*(?:-\s*){3,}$|^\s*(?:_\s*){3,}$|^\s*(?:#\s*){3,}$')

# A scene break is not always three marks: a typeset book writes it as a
# paragraph of a single non-breaking space ('<p>&#160;</p>'), and a one-sign
# ornament ('*', '❦', '⁂', '‡') is the same break in a book that uses one.
# These are the signs such a paragraph may consist of — the classic ornament
# set (`*`, `_`, `-`, `⁂`, `❦`, `•`), plus `‡`, the double dagger an ornament
# is set in. Any counting side must read this same set (via is_source_break),
# so the rewriting side and the counting side cannot disagree. A letter or a
# digit anywhere means prose.
_BREAK_CHARS = frozenset('*_-⁂❦•‡')
# Signs that may stand ALONE as a break: the ornaments, and the asterisk — a
# lone '*' line is what the translation model writes for a break it kept, so
# it must be read as one (and not as an empty bullet: a bullet is '* text').
# '-' and '_' are deliberately not here: alone they are Markdown syntax — an
# empty list item, an emphasis marker — and a stray one must not become a
# visible rule. As a run of three they are the classic dividers and
# _DIVIDER_RE above already covers them.
_SOLO_BREAK_CHARS = frozenset('*⁂❦•‡')
# Whitespace that carries nothing and may surround the sign. ASCII only: Python's
# str.strip() also eats the non-breaking space, which here IS the break.
_BREAK_PADDING = frozenset(' \t\r\n\f\v')
# The author's '&#160;' paragraph: the non-breaking space and its two narrower
# cousins, any number of them (the loss measured in issue #169: 50 breaks in the
# source against 3 in the finished book).
_BREAK_NBSP = frozenset('\xa0\u2007\u202f')


def _break_signs(text: str) -> List[str]:
    """The characters of *text* left after the ASCII padding is dropped — the
    payload both break predicates then judge (nothing left means a blank
    separator, not a break)."""
    return [ch for ch in (text or '') if ch not in _BREAK_PADDING]


def is_source_break(text: str) -> bool:
    """True when a whole source paragraph is a scene break — the counting side's shape.

    A break paragraph has no letter and no digit and consists of whitespace,
    '&#160;' (which the reader has already unescaped back into a non-breaking
    space) and the ornament signs. This predicate reads that shape over the
    text of an HTML ``<p>``, so the breaks counted in the source are exactly
    the ones the pipeline turns into ``<hr />`` before pandoc — a count of
    fifty cannot meet a protection of forty-seven (issue #169).

    Any count of the signs is allowed here, because in the source they are
    authored markup rather than Markdown syntax: '❦ ❦ ❦', '*', '—' is not in the
    set, so an em dash stays a paragraph. ASCII spaces and newlines are padding;
    a paragraph of nothing but padding is a blank separator, not a break.
    """
    signs = _break_signs(text)
    if not signs:
        return False
    return all(ch in _BREAK_CHARS or ch.isspace() for ch in signs)


def is_break_text(text: str) -> bool:
    """True when a whole line of Markdown is a scene-break ornament, not text.

    Three shapes count, each of them the whole line and nothing else:

    - a line of non-breaking space(s) — what pandoc writes for the Calibre EPUB's
      ``<p>&#160;</p>``, the shape issue #169 measured losing 47 of 50;
    - a single ornament sign, ``*``, ``❦``, ``⁂``, ``•``, ``‡``;
    - a run of one and the same sign, three or more of it ('***', '---',
      '❦ ❦ ❦'), the classic Markdown divider.

    Stricter than ``is_source_break`` on purpose: this one reads what a
    translation model returned, where a line is syntax before it is typography.
    A lone '-' or '_' is an empty list item or an emphasis marker, and '**' is
    an unpaired bold marker — turning either into a visible rule would invent a
    scene division the book does not have. In the HTML source those same lines
    are unambiguous glyphs, which is why the two predicates differ there.

    Anything with a letter or a digit in it is prose, and a line of ASCII spaces
    is a paragraph separator rather than a break — those refusals are what keep
    this from turning ordinary layout into dividers.

    Shared on purpose: ``is_divider`` uses this one, ``calibre_pipeline.``
    ``_rewrite_source_breaks`` uses ``is_source_break``, and both read the same
    ``_BREAK_CHARS`` — the protection is one mechanism, extended, not a second
    one beside it (invariant 1 of issue #169).
    """
    signs = _break_signs(text)
    if not signs:
        return False
    if all(ch in _BREAK_NBSP for ch in signs):
        return True                          # the '<p>&#160;</p>' paragraph
    distinct = set(signs)
    if len(distinct) != 1:
        return False                         # '*❦' is not a break, it is noise
    sign = distinct.pop()
    if sign not in _BREAK_CHARS:
        return False
    count = len(signs)
    if sign in _SOLO_BREAK_CHARS:
        return count == 1 or count >= 3
    # '-' and '_': a run of three is the classic divider, and nothing shorter
    # is a break — one of them is Markdown syntax, not a rule to draw
    return count >= 3


# The canonical form written back: a raw HTML horizontal rule. Pandoc passes
# it through as <hr>, and run_pipeline's _protect_markdown_html turns it into
# a placeholder before translation, so the LLM cannot reflow or drop it.
# epub_handler maps <hr> to <empty-line/> for the FB2 path.
DIVIDER = '<hr />'


def is_divider(line: str) -> bool:
    """True when the whole line is a scene divider (not a list/bullet).

    Two shapes count: the classic run of three or more markers ('* * *',
    '---', '___', '###'), and — since issue #169 — the whole-line single
    break of ``is_break_text`` (a line of one non-breaking space, a lone '*',
    '❦', '⁂'). The second shape is what the source's '<p>&#160;</p>' becomes
    after pandoc, and recognising it here is what lets the existing
    normalize → protect → restore chain keep it: the LLM used to receive it as
    a paragraph of text and drop it (50 breaks in, 3 out). A line with any
    letter or digit in it is never a divider, and neither is a blank line.
    """
    line = line or ''
    return _DIVIDER_RE.match(line) is not None or is_break_text(line)




_LIST_ITEM_RE = re.compile(r'^[-*+]\s')
_ORDERED_ITEM_RE = re.compile(r'^\d+\.\s')
_HEADING_RE = re.compile(r'^#{1,6}\s')


def _continues_blockquote(line: str, prev: str) -> bool:
    """True when *line* belongs to the blockquote that ends in *prev*: an
    explicit '>' line, or a lazy continuation — non-empty prose that opens no
    other block, following a quoted line."""
    s = line.strip()
    return s.startswith('>') or (
        s and not _HEADING_RE.match(s) and not s.startswith('```')
        and not s.startswith('|') and not _LIST_ITEM_RE.match(s)
        and not _ORDERED_ITEM_RE.match(s) and prev.strip().startswith('>'))


def _continues_list(lines: List[str], i: int) -> bool:
    """True when lines[i] continues the list block being collected: an item,
    an indented continuation, or a blank line with an item/indented line after."""
    s = lines[i].strip()
    return (_LIST_ITEM_RE.match(s) or _ORDERED_ITEM_RE.match(s) or
            (lines[i].startswith('  ') and s) or
            (s == '' and i + 1 < len(lines) and
             (_LIST_ITEM_RE.match(lines[i + 1].strip()) or
              _ORDERED_ITEM_RE.match(lines[i + 1].strip()) or
              lines[i + 1].startswith('  '))))


def _starts_new_block(line: str) -> bool:
    """True when *line* ends a plain paragraph: blank or the first line of
    any structural block (fence, divider, heading, quote, table, list, image)."""
    s = line.strip()
    return (s == '' or s.startswith('```') or is_divider(line) or
            _HEADING_RE.match(s) or s.startswith('>') or s.startswith('|') or
            _LIST_ITEM_RE.match(s) or _ORDERED_ITEM_RE.match(s) or
            re.match(r'!\[', s) is not None)
# A paragraph that opens with a number marker ('1. Text' / '2) Text'), the
# shape pandoc turns into an <ol><li> when it is really prose (issue #281).
_PARA_NUMBER_RE = re.compile(r'^(\d{1,9})([.)])(\s)')


def escape_paragraph_numbers(text: str) -> tuple:
    """Escape the number marker of a solitary numbered paragraph (issue #281).

    A translated paragraph whose text begins with '1. ' reaches pandoc as
    Markdown ordered-list syntax, and the book loses the paragraph into an
    ``<ol><li>``. A leading number is a list only when it belongs to a run of
    two or more adjacent numbered lines (an authored ordered list); a number
    that stands alone is prose, and its separator is backslash-escaped
    ('1. Text' -> '1\\. Text') so pandoc keeps it as text.

    The run check is made on the original lines, before any escaping, so the
    decision never depends on the order of the scan. Lines inside fenced code
    blocks are left untouched. Already escaped markers do not match (the
    backslash is not a separator), so the function is idempotent.

    Returns the new text and the number of markers escaped.
    """
    lines = (text or '').split('\n')
    result: List[str] = list(lines)
    in_fence = False
    escaped = 0
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith('```'):
            in_fence = not in_fence
            i += 1
            continue
        if in_fence or not _PARA_NUMBER_RE.match(lines[i]):
            i += 1
            continue
        j = i
        while j + 1 < len(lines) and _PARA_NUMBER_RE.match(lines[j + 1]):
            j += 1
        if j == i:                       # a solitary numbered line: prose
            result[i] = _PARA_NUMBER_RE.sub(r'\1\\\2\3', lines[i], count=1)
            escaped += 1
        i = j + 1
    return '\n'.join(result), escaped


# Prompt-label echo (issue #281): the labels a coverage/term rewrite can echo
# back in front of a paragraph ("Source:", "Translation:"). Leading only, at
# most three, so a sentence that mentions the word mid-paragraph keeps every
# word. In this branch there is no coverage_fix module; the helper lives here.
_LABEL_PREFIX = r'^\s*(?:(?P<em>[*_]{1,3})\s*)?'
_LABEL_TAIL = r'(?(em)(?P=em)\s*)?'
_LABEL_RE = re.compile(_LABEL_PREFIX + r'(?:Source|Translation)\s*:\s*' + _LABEL_TAIL, re.I)
_LABEL_ROUNDS = 3


def strip_prompt_labels(line: str) -> str:
    """The line without leading "Source:" / "Translation:" prompt labels."""
    text = line or ''
    for _ in range(_LABEL_ROUNDS):
        stripped = _LABEL_RE.sub('', text, count=1)
        if stripped == text:
            break
        text = stripped
    return text


def fence_step(line: str, fence: str) -> tuple:
    """One line of a Markdown scan for fenced code: (the fence now open, whether the
    line is a fence line). A fence is a run of three or more backticks or tildes; it
    is closed by a run of the same character at least as long and nothing else on
    the line, so a four-backtick fence may show three backticks inside."""
    stripped = line.lstrip()
    if stripped[:1] in ('`', '~') and stripped[:3] in ('```', '~~~'):
        char = stripped[0]
        run = len(stripped) - len(stripped.lstrip(char))
        if not fence:
            return char * run, True
        if fence[0] == char and run >= len(fence) and not stripped[run:].strip():
            return '', True
    return fence, False



def _front_matter_lines(lines: list) -> int:
    """Lines of a YAML front matter at the very start ('---', key: value lines,
    '---' or '...'), else 0."""
    if not lines or lines[0].strip() != '---':
        return 0
    for end in range(1, min(len(lines), 60)):
        if lines[end].strip() in ('---', '...'):
            body = [ln for ln in lines[1:end] if ln.strip()]
            if body and all(re.match(r'^[\w.-]+\s*:', ln) or ln.startswith((' ', '\t', '-')) for ln in body):
                return end + 1
            return 0
    return 0


def normalize_markdown_dividers(text: str) -> str:
    """Rewrite every scene divider as a canonical, blank-line-delimited
    ``<hr />`` line.

    A line that is only '* * *', '***', '---', '___' or '###' is a scene
    break, but pandoc reads it structurally: '---' under a paragraph is a
    setext <h2> (a phantom heading that inflates the TOC), and a divider
    glued to the next sentence ('* * * Он вошёл.') becomes three nested
    bullet lists. Both are RC-3. A glued divider is split first, so the
    sentence keeps its own line and paragraph.

    Fenced code blocks are left untouched; the function is idempotent.
    """
    if not text:
        return text

    lines = text.split('\n')
    out = []
    fence = ''
    skip_blank = False  # the blank line a divider already emitted
    keep = _front_matter_lines(lines)      # a YAML block is not two dividers
    out.extend(lines[:keep])
    for line in lines[keep:]:
        fence, is_fence = fence_step(line, fence)
        if is_fence:
            out.append(line)
            continue
        if fence or line.strip() == DIVIDER:
            out.append(line)
            continue
        rest = _split_glued_divider(line)
        if rest is not None:
            # A divider with text right after it on the same line: the text
            # starts the following paragraph, the divider gets its own line.
            if out and out[-1] != '':
                out.append('')
            out.append(DIVIDER)
            out.append('')
            skip_blank = True
            line = rest
        elif is_divider(line):
            if out and out[-1] != '':
                out.append('')
            out.append(DIVIDER)
            out.append('')
            skip_blank = True
            continue
        if skip_blank and line.strip() == '':
            skip_blank = False  # the separator after the divider is already there
            continue
        skip_blank = False
        out.append(line)
    # a trailing divider leaves one blank line too many; keep the text stable
    while len(out) > 1 and out[-1] == '' and out[-2] == '':
        out.pop()
    return '\n'.join(out)


# A divider glued to the sentence after it: '* * * Он вошёл.' The stars must
# be separated, so a bullet item ('* купил хлеб') is not matched.
_GLUED_DIVIDER_RE = re.compile(r'^\s*(?:\*\s+){2}\*\s+(?=\S)')


def _split_glued_divider(line: str) -> "str | None":
    """The text after a glued divider ('* * * Он вошёл.' -> 'Он вошёл.'),
    or None when the line is not a divider followed by text."""
    match = _GLUED_DIVIDER_RE.match(line)
    return line[match.end():] if match else None




def parse_structural_blocks(content: str) -> List[tuple]:
    """
    Parse markdown into structural blocks that should not be split.

    Returns list of (text, block_type) tuples where block_type is one of:
    'heading', 'divider', 'code_block', 'table', 'list', 'blockquote',
    'image', 'paragraph'

    Adapted from deusyu/translate-book (scripts/convert.py) to prevent
    splitting markdown syntax (fences, list markers, table rows, blockquote
    prefixes) across chunk boundaries.
    """
    blocks = []
    lines = content.split('\n')
    i = 0

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # Scene divider — tested before headings ('###' has no heading text)
        # and before lists ('* * *' otherwise reads as a bullet list, which is
        # what made pandoc render a scene break as three nested <ul>s; RC-3).
        # The raw line, not `stripped`: stripping turns the author's paragraph
        # of one non-breaking space ('<p>&#160;</p>') into '' and the block
        # would be filed as a mere paragraph separator, dropping the break
        # (issue #169).
        if is_divider(line):
            blocks.append((line, 'divider'))
            i += 1
            continue

        # Code block (fenced)
        if stripped.startswith('```'):
            block_lines = [line]
            i += 1
            while i < len(lines):
                block_lines.append(lines[i])
                if lines[i].strip().startswith('```') and len(block_lines) > 1:
                    i += 1
                    break
                i += 1
            blocks.append(('\n'.join(block_lines), 'code_block'))
            continue

        # Heading
        if _HEADING_RE.match(stripped):
            blocks.append((line, 'heading'))
            i += 1
            continue

        # Blockquote
        if stripped.startswith('>'):
            block_lines = [line]
            i += 1
            while i < len(lines) and _continues_blockquote(lines[i], block_lines[-1]):
                block_lines.append(lines[i])
                i += 1
            blocks.append(('\n'.join(block_lines), 'blockquote'))
            continue

        # Table (lines starting with |)
        if stripped.startswith('|'):
            block_lines = [line]
            i += 1
            while i < len(lines) and lines[i].strip().startswith('|'):
                block_lines.append(lines[i])
                i += 1
            blocks.append(('\n'.join(block_lines), 'table'))
            continue

        # List (unordered or ordered)
        if _LIST_ITEM_RE.match(stripped) or _ORDERED_ITEM_RE.match(stripped):
            block_lines = [line]
            i += 1
            while i < len(lines) and _continues_list(lines, i):
                block_lines.append(lines[i])
                i += 1
            blocks.append(('\n'.join(block_lines), 'list'))
            continue

        # Image line (standalone or with surrounding caption)
        if re.match(r'!\[', stripped):
            blocks.append((line, 'image'))
            i += 1
            continue

        # Empty line — just a paragraph separator
        if stripped == '':
            blocks.append((line, 'paragraph'))
            i += 1
            continue

        # Regular paragraph — collect contiguous non-empty, non-special lines
        block_lines = [line]
        i += 1
        while i < len(lines) and not _starts_new_block(lines[i]):
            block_lines.append(lines[i])
            i += 1
        blocks.append(('\n'.join(block_lines), 'paragraph'))
        continue

    return blocks


def merge_blocks_to_chunks(blocks: List[tuple], target_size: int = 6000) -> List[str]:
    """
    Merge structural blocks into chunks respecting target_size.

    Prefers to split at heading boundaries. Never splits within a single
    structural block unless the block itself exceeds target_size * 1.5.
    """
    chunks = []
    current_parts = []
    current_size = 0

    def flush():
        nonlocal current_parts, current_size
        if current_parts:
            chunks.append('\n'.join(current_parts))
            current_parts = []
            current_size = 0

    for text, btype in blocks:
        block_size = len(text)

        # If a single block is oversized, handle degradation
        if block_size > target_size * 1.5:
            flush()
            sub_chunks = _force_split_block(text, target_size)
            chunks.extend(sub_chunks)
            continue

        # Prefer to split at heading boundaries
        if btype == 'heading' and current_size > 0:
            flush()

        # Would adding this block exceed target?
        if current_size + block_size > target_size and current_parts:
            flush()

        current_parts.append(text)
        current_size += block_size

    flush()
    return chunks


def _force_split_block(text: str, target_size: int) -> List[str]:
    """
    Force-split an oversized block by paragraph (empty lines), then by lines.

    For fenced code blocks, each resulting chunk gets proper opening/closing fences
    so it remains valid Markdown.
    """
    stripped = text.strip()
    is_fenced_code = stripped.startswith('```')

    # Extract fence info for code blocks
    fence_opener = ''
    if is_fenced_code:
        first_line = stripped.split('\n', 1)[0]
        fence_opener = first_line  # e.g. "```python"

    # Try splitting by empty lines first (not applicable for code blocks — no empty lines expected)
    if not is_fenced_code:
        paragraphs = re.split(r'\n\n+', text)
        if len(paragraphs) > 1:
            chunks = []
            current = []
            current_size = 0
            for para in paragraphs:
                para_size = len(para)
                if current_size + para_size > target_size and current:
                    chunks.append('\n\n'.join(current))
                    current = [para]
                    current_size = para_size
                else:
                    current.append(para)
                    current_size += para_size
            if current:
                chunks.append('\n\n'.join(current))
            return chunks

    # Split by lines
    lines = text.split('\n')

    # For code blocks, strip the opening and closing fences before splitting content
    if is_fenced_code:
        # Remove opening fence line
        content_lines = lines[1:]
        # Remove closing fence line if present
        if content_lines and content_lines[-1].strip().startswith('```'):
            content_lines = content_lines[:-1]
        lines = content_lines

    chunks = []
    current = []
    current_size = 0
    for line in lines:
        line_size = len(line) + 1
        if current_size + line_size > target_size and current:
            chunks.append('\n'.join(current))
            current = [line]
            current_size = line_size
        else:
            current.append(line)
            current_size += line_size
    if current:
        chunks.append('\n'.join(current))

    # Re-wrap each chunk in fences for code blocks
    if is_fenced_code:
        chunks = [f"{fence_opener}\n{chunk}\n```" for chunk in chunks]

    return chunks


def split_markdown_structured(text: str, target_size: int = 6000) -> List[str]:
    """
    Split markdown into structural chunks that never break markdown syntax.

    Uses parse_structural_blocks + merge_blocks_to_chunks so that fences,
    list markers, table rows and blockquote prefixes stay intact within a chunk.
    """
    if not text or not text.strip():
        return []
    if len(text.strip()) <= target_size:
        return [text]
    blocks = parse_structural_blocks(text)
    return merge_blocks_to_chunks(blocks, target_size)


def sanitize_surrogates(text: str) -> str:
    """
    Remove surrogate code points (U+D800-U+DFFF) from a string.

    Surrogates can appear when pypandoc/calibre processes broken EPUBs
    with invalid UTF-8 bytes. They cause UnicodeEncodeError on encoding.

    Args:
        text: Input string potentially containing surrogates

    Returns:
        String with all surrogate code points replaced by U+FFFD (replacement char)
    """
    if not text:  # handles None, empty string quickly
        return text
    return re.sub(r'[\ud800-\udfff]', '\ufffd', text)


