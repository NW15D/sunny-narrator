"""
P-Tags Processing Utility

Handles <p> tag validation and auto-structuring for translated chunks.
"""

import re
from typing import Tuple

_P_OPEN_RE = re.compile(r'<p(?=[\s>/])', re.IGNORECASE)
_P_CLOSE_RE = re.compile(r'</p>', re.IGNORECASE)

# Markdown block syntax at the start of a line: an ATX heading, a fenced code
# block, a blockquote, a table row or a list item. A chunk that has any of
# these is Markdown, not HTML, and its lack of <p> tags is by design, not a
# defect to auto-repair (RC-1 in rv-001: wrapping a Markdown chunk in <p>
# demotes every heading to paragraph text and empties the EPUB TOC).
_MARKDOWN_BLOCK_RE = re.compile(
    r'^(?:#{1,6}[ \t]|```|~~~|>|\||[-*+][ \t])', re.MULTILINE)


def _has_markdown_block_syntax(text: str) -> bool:
    """True when *text* contains Markdown block syntax at a line start."""
    return _MARKDOWN_BLOCK_RE.search(text) is not None


def _has_p_tags(text: str) -> Tuple[bool, bool]:
    """
    Check for presence of <p> and </p> tags.
    
    Returns:
        Tuple of (has_open_tag, has_close_tag)
    """
    has_open = '<p>' in text
    has_close = '</p>' in text
    return has_open, has_close


def _count_p_tags(text: str) -> Tuple[int, int]:
    """
    Count <p> and </p> tags in text.
    
    Returns:
        Tuple of (open_count, close_count)
    """
    open_count = text.count('<p>')
    close_count = text.count('</p>')
    return open_count, close_count


def post_process_p_tags(text: str, *, markdown: bool = False) -> str:
    """
    Process translated chunk to ensure <p> integrity.

    Hybrid logic:
    1. If <p> and/or </p> exist → validate balance (equal counts)
    2. If NO <p> tags exist and *markdown* is False → auto-structure with:
       - <p> prefix
       - \n\n → </p><p> conversion
       - </p> suffix
    3. If NO <p> tags exist and *markdown* is True and the chunk carries
       Markdown block syntax → return it unchanged: a Markdown chunk has no
       <p> tags by design, and wrapping it turns every ATX heading into
       paragraph text (pandoc then emits no <h*>, the EPUB TOC collapses).

    Args:
        text: Translated chunk content (after remove_tags_with_check)
        markdown: True for the Markdown pipeline (Calibre), where a missing
            <p> tag is not a defect. Keyword-only so every existing call site
            keeps its behaviour.

    Returns:
        Processed chunk with valid <p> structure, or the Markdown chunk as is
    """
    # Handle empty/whitespace-only input (`not text` is subsumed by the
    # strip check: an empty string has no non-whitespace characters)
    if not text.strip():
        return text

    # Single scan: counts subsume the presence check (open_count > 0 iff
    # has_open), so _has_p_tags would just repeat this work
    open_count, close_count = _count_p_tags(text)

    if open_count or close_count:
        # Section A: Validate balance
        if open_count != close_count:
            # Auto-balance: add missing tags
            if open_count > close_count:
                # Missing closing tags → add at end
                text += '</p>' * (open_count - close_count)
            else:
                # Missing opening tags → add at start
                text = '<p>' * (close_count - open_count) + text
        
        return text
    
    else:
        # Section B: No <p> tags at all → auto-structure
        if markdown and _has_markdown_block_syntax(text):
            # Section B is skipped on purpose: the chunk is Markdown, not
            # broken HTML. Auto-structuring it is what demoted every heading
            # (RC-1 of rv-001).
            return text
        # 1. Add opening tag
        text = '<p>' + text
        
        # 2. Convert paragraph breaks (\n\n → </p><p>)
        # Note: \n\s*\n handles whitespace between paragraphs
        text = re.sub(r'\n\s*\n', '</p><p>', text)
        
        # 3. Add closing tag
        text += '</p>'
        
        return text
