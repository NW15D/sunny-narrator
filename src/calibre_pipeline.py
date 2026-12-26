"""
Calibre Pipeline - Convert EPUB/FB2 to Markdown and translate using Calibre.

This module provides functions to:
1. Convert EPUB/FB2 to Markdown using Calibre (ebook-convert)
2. Translate Markdown in chunks using existing translate_chunk
3. Build output FB2/EPUB from translated Markdown
"""

__all__ = [
    'convert_to_markdown',
    'translate_chunks',
    'build_output',
    'run_pipeline',
    'check_calibre_installed',
    'TempDir',
    'TranslationStats',
    'ValidationIssue',
    'ValidationReport',
    'validate_epub',
    'validate_fb2',
    'validate_output',
]

import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional
from datetime import datetime

try:
    import pypandoc
    PANDOC_AVAILABLE = True
except ImportError:
    PANDOC_AVAILABLE = False
    pypandoc = None

# Import existing utilities
from src.utils import config, validate_translation_length, translate_chunk, translate_metadata, length_calibration
from src.utils import _pipeline  # noqa: F401  (tests monkeypatch cp._pipeline.execute)
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from src.stage_pipeline import StageSequencer, chunk_slot, COMMITTED
from src.checkpoint_manager import (CheckpointManager, compute_fingerprint,
                                    fp_params as _fp_params, dict_sha256_for)
from src import lexicon, markdown_utils
from src.config import default_country
from src.markdown_utils import sanitize_surrogates

# Precompiled Calibre-specific cleanup patterns (narrowed to avoid removing valid Pandoc attributes)
_RE_CALIBRE_COMMENT = re.compile(r'<!--\s*\d+\s*-->')
_RE_CALIBRE_SECTION_FULL = re.compile(r'<[^>]*>:::\s*\{#calibre_link-\d+\s+\.calibre\d+\}\s*:::</[^>]*>', re.DOTALL)
_RE_CALIBRE_SECTION_CLASS = re.compile(r'<[^>]*>:::\s*\{\.calibre\d+\}\s*:::</[^>]*>', re.DOTALL)
_RE_CALIBRE_SECTION_BARE = re.compile(r'<[^>]*>:::</[^>]*>', re.DOTALL)
# Only match standalone ::: not part of fenced div syntax (e.g. ::: {.class})
_RE_CALIBRE_TRIPLE_COLON = re.compile(r':::(?!\s*\{)')
_RE_CALIBRE_PARA = re.compile(r'<p>\s*\{#calibre[^}]*\}\s*</p>', re.DOTALL)
_RE_CALIBRE_ANCHOR = re.compile(r'\{#calibre[^}]*\}')  # Only calibre-specific anchors
_RE_CALIBRE_CLASS = re.compile(r'\{\.calibre\d*\}')  # Only calibre-specific classes
_RE_CALIBRE_ID_ATTR = re.compile(r'\s+id\s*=\s*["\'][^"\']*calibre_link[^"\']*["\']', re.IGNORECASE)
_RE_CALIBRE_CLASS_ATTR = re.compile(r'\s+class\s*=\s*["\'][^"\']*calibre[^"\']*["\']', re.IGNORECASE)
# Only match --- that is a standalone line (not setext H2 underline, not pipe table separator)
# Must be preceded by \n\n (blank line) to avoid destroying headings and tables
_RE_HR_MARKERS = re.compile(r'(?<=\n\n)---\s*\n')
_RE_MULTI_BLANK = re.compile(r'\n{3,}')
# Markdown image syntax: ![alt](path "optional title"). Alt text may itself
# contain a bracketed footnote-style ref (e.g. "![alt [1]](x.jpg)"), so the
# alt group allows nested [...] one level deep instead of stopping at the
# first "]".
_RE_MD_IMAGE = re.compile(r'!\[(?:[^\[\]]|\[[^\[\]]*\])*\]\([^)]+\)')
# Raw HTML <img> tags pandoc sometimes emits verbatim instead of markdown
# syntax — these bypass _RE_MD_IMAGE entirely unless protected separately.
_RE_HTML_IMG_TAG = re.compile(r'<img\b[^>]*>', re.IGNORECASE)
# Placeholder is itself valid markdown image syntax (not an opaque token)
# so markdown_utils.parse_structural_blocks still recognizes the line as an
# image block while chunking, and it renders as an actual link target the
# translation LLM has no prose reason to alter.
_IMG_PLACEHOLDER_FMT = '![](sn-imgref-{})'
# Legacy placeholder form (kept only to restore old .translated.md dumps
# written before this format changed): invisible-separator wrapper.
_IMG_PLACEHOLDER_LEGACY_FMT = '⁣IMGREF{}⁣'
_RE_IMG_PLACEHOLDER = re.compile(r'!\[\]\(sn-imgref-(\d+)\)', re.IGNORECASE)
_RE_IMG_PLACEHOLDER_LEGACY = re.compile(r'⁣?IMGREF(\d+)⁣?', re.IGNORECASE)
# C3 fix: <img src="images/foo.jpg"> -> <img src="foo.jpg"> — book images are
# copied to the HTML's own temp dir (root), not into an images/ subdirectory,
# so ebook-convert needs the bare filename to find them.
_RE_IMG_SRC = re.compile(
    r'(<img[^>]*\bsrc=["\'])(?:images/)?([^/"\'\s>]+)(["\'])',
    re.IGNORECASE
)

# Pandoc fenced-div marker for *any* div, not just Calibre's own: a legacy
# `<body link="blue" vlink="purple">` in a scraped source EPUB comes back out
# of pandoc as `::: {link="blue" vlink="purple"}`. The attribute block is
# matched loosely (no quote characters spelled out) because by the time this
# runs the translation LLM may already have rewritten the straight quotes as
# typographic ones — which is exactly what stops the construct from parsing
# again on the way back to HTML and lands it in the book as visible text.
# Only the marker is removed; any text sharing its line survives.
_RE_FENCED_DIV_OPEN = re.compile(r'^[ \t]*:::+[ \t]*\{[^}\n]*\}[ \t]*', re.MULTILINE)
# Empty inline wrappers from scraped EPUBs: Goodreads tracking anchors
# (`<a class="actionLinkLite" href="...#"></a>`) and id-only spans. They hold
# no text, only markup noise.
_RE_EMPTY_INLINE_TAG = re.compile(r'<(span|a)\b[^>]*>\s*</\1>', re.IGNORECASE)

# Raw HTML that still reaches the Markdown after _sanitize_source_html and the
# extension-restricted pandoc writer below. Whatever it is, it is markup, not
# prose, so it is swapped for a placeholder before translation and put back
# afterwards — see _protect_markdown_html. <img> is excluded because
# _protect_markdown_images claims those first, with a placeholder that keeps
# the line recognizable as an image block during chunking.
_RE_RAW_HTML_TAG = re.compile(r'</?(?!img\b)[a-zA-Z][a-zA-Z0-9]*(?:\s[^<>]*)?/?>')
# Placeholder is an empty markdown link: unremarkable to the LLM, and if one
# is lost anyway it renders as nothing rather than as stray visible text.
_HTML_PLACEHOLDER_FMT = '[](sn-htmlref-{})'
_RE_HTML_PLACEHOLDER = re.compile(r'\[\]\(sn-htmlref-(\d+)\)', re.IGNORECASE)

# Calibre's inline footnote reference, the way pandoc writes it out of
# `<sup><a href="#calibre_link-26">[8]</a></sup>`:
#
#     hachidan^[\[8\]](#calibre_link-26)^ de la Hermandad
#
# A caret, a bracketed link whose label is the footnote number (pandoc escapes
# the label's own brackets as `\[`/`\]`), an anchor into Calibre's
# `#calibre_link-*` page map, and the closing caret. One inline construct, not
# a block: it sits inside a sentence and the sentence around it is translated
# normally.
#
# The translation LLM drops it. In chunk 26 of Imperio-Conde the caret
# reference to footnote 8 simply did not come back (issue #171),
# taking both the footnote link and its number with it. The escaped label is
# what makes the marker fragile: it does not parse as an ordinary markdown
# link, so nothing downstream recognises it as markup and it reaches the model
# as noise in the middle of a word.
#
# Anchored on `#calibre_link-` on purpose. `2^10^` is an exponent,
# `[note](#fn1)` is the author's own link: neither is a Calibre page
# reference, and claiming only the anchor Calibre writes is the cheapest way
# to never eat prose. Both spellings pandoc can produce are covered —
# `^[[8]](...)` and the escaped `^[\[8\]](...)`.
_RE_CALIBRE_INLINE_FOOTNOTE = re.compile(
    r'\^\[[ \t]*(?:\\?\[[ \t]*[^\[\]\n]{0,24}[ \t]*\\?\]|[^\[\]\n]{0,24})?\]'
    r'[ \t]*\(#calibre_link-\d+\)\^'
)
# An empty markdown link, the same shape as the raw-HTML placeholder: nothing
# the LLM has a prose reason to rewrite, and a placeholder lost anyway renders
# as nothing rather than as stray visible text. The keyword is its own
# (`sn-footref-`), so neither _RE_HTML_PLACEHOLDER nor _RE_IMG_PLACEHOLDER —
# nor their restore stages — can claim a footnote marker, and this regex
# cannot claim theirs.
_FOOTNOTE_PLACEHOLDER_FMT = '[](sn-footref-{})'
_RE_FOOTNOTE_PLACEHOLDER = re.compile(r'\[\]\(sn-footref-(\d+)\)', re.IGNORECASE)

# Attributes worth carrying into Markdown, per tag. Everything else (class,
# style, legacy link/vlink/bgcolor, scraper-generated ids) only ever reaches
# the translation LLM as noise — see _sanitize_source_html.
_HTML_KEEP_ATTRS = {'img': ('src', 'alt', 'title'), 'a': ('href', 'title', 'id')}
_HTML_KEEP_ATTRS_DEFAULT = ('id',)
# Purely presentational containers: dropped, contents kept. These are what
# pandoc would otherwise re-encode as fenced divs / bracketed spans.
_HTML_UNWRAP_TAGS = ('span', 'div', 'font', 'section', 'article', 'header', 'footer')

# Pandoc's default `markdown` writer keeps raw HTML verbatim and re-encodes
# <div>/<span> as fenced divs and bracketed spans. None of that is book
# content and none of it survives a translation round-trip intact, so the
# writer is asked for plain Markdown instead. Kept as a module constant so
# tests can assert on it without shelling out to pandoc.
_PANDOC_MD_FORMAT = (
    'markdown-raw_html-native_divs-native_spans'
    '-fenced_divs-bracketed_spans-link_attributes-header_attributes'
)

# Same credit the classic FB2 pipeline injects via
# src.fb2_handler.add_translator_info() (kept as a literal here rather than
# imported, since that module's version lives inline in a function body,
# not as a reusable constant) — keeps the "translated by" credit consistent
# across both pipelines' output formats.
_TRANSLATOR_CREDIT = "Sunny narrator opensource AI translator"

@dataclass
class TranslationStats:
    """Aggregate counters from a translate_chunks() run.

    translate_chunks previously computed total_source_len/total_target_len/
    failed_chunks locally and threw them away once translation finished
    (they were only persisted inside checkpoint payloads, which vanish once
    checkpoint_mgr.remove() runs). Passing a TranslationStats instance via
    stats_out lets run_pipeline() surface the same numbers the classic FB2
    pipeline already prints via print_translation_report().
    """
    total_source_len: int = 0
    total_target_len: int = 0
    total_chunks: int = 0
    failed_chunks: int = 0
    # A checkpoint save failed: the run continued, but resume protection was
    # lost and the summary must say so (port c169697, DEF-C5).
    checkpoint_broken: bool = False


@dataclass
class ValidationIssue:
    """Single validation issue found during output file validation."""
    severity: str  # "error" or "warning"
    message: str
    details: str = ""
    file_line: int = 0


@dataclass
class ValidationReport:
    """Validation result report for output file."""
    is_valid: bool = False
    file_path: str = ""
    file_size: int = 0
    format: str = ""
    issues: List[ValidationIssue] = field(default_factory=list)

    def add_issue(self, severity: str, message: str, details: str = "", line: int = 0):
        """Add an issue to the report."""
        self.issues.append(ValidationIssue(severity, message, details, line))

    def has_errors(self) -> bool:
        """Check if report has any errors (not warnings)."""
        return any(issue.severity == "error" for issue in self.issues)

    def summary(self) -> str:
        """Return human-readable summary of validation results."""
        errors = sum(1 for i in self.issues if i.severity == "error")
        warnings = sum(1 for i in self.issues if i.severity == "warning")
        status = "PASS" if self.is_valid else "FAIL"
        return (
            f"Validation {status}: {self.file_path} "
            f"({self.file_size} bytes, {self.format}) — "
            f"{errors} error(s), {warnings} warning(s)"
        )


logger = None


def _init_logger():
    """Lazy import of logger to avoid circular imports."""
    global logger
    if logger is None:
        try:
            import logging
            logger = logging.getLogger(__name__)
        except ImportError:
            import logging
            logging.basicConfig(level=logging.INFO)
            logger = logging.getLogger(__name__)


class TempDir:
    """Context manager for temporary directory cleanup."""
    
    def __init__(self, prefix: str = "calibre_"):
        self.path: Optional[str] = None
        self.prefix = prefix
    
    def __enter__(self) -> str:
        self.path = tempfile.mkdtemp(prefix=self.prefix)
        return self.path
    
    def __exit__(self, _exc_type, _exc_val, _exc_tb):
        if self.path and os.path.exists(self.path):
            shutil.rmtree(self.path)
        return False


def _run_command(cmd: list, timeout: int = 300) -> subprocess.CompletedProcess:
    """
    Run a shell command and return the result.
    
    Args:
        cmd: Command as list of strings
        timeout: Timeout in seconds
        
    Returns:
        CompletedProcess instance
        
    Raises:
        FileNotFoundError: If command is not found
        subprocess.CalledProcessError: If command fails
        subprocess.TimeoutExpired: If command times out
    """
    _init_logger()
    logger.info(f"Running: {' '.join(cmd)}")
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True
    )


def check_calibre_installed() -> bool:
    """
    Check if Calibre (ebook-convert) is installed and available.
    
    Returns:
        True if Calibre is installed, False otherwise
    """
    try:
        result = subprocess.run(
            ["ebook-convert", "--version"],
            capture_output=True,
            text=True,
            timeout=10
        )
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def extract_metadata_from_opf(opf_content: str) -> dict:
    """
    Extract metadata from OPF file content.
    
    Args:
        opf_content: Content of the OPF file
        
    Returns:
        Dictionary with metadata fields
    """
    metadata = {
        "title": "",
        "author": "",
        "language": "",
        "publisher": "",
        "isbn": "",
        "description": ""
    }
    
    # Extract title
    title_match = re.search(r'<dc:title[^>]*>([^<]+)</dc:title>', opf_content, re.IGNORECASE)
    if title_match:
        metadata["title"] = title_match.group(1).strip()
    
    # Extract author
    author_match = re.search(r'<dc:creator[^>]*>([^<]+)</dc:creator>', opf_content, re.IGNORECASE)
    if author_match:
        metadata["author"] = author_match.group(1).strip()
    
    # Extract language
    lang_match = re.search(r'<dc:language[^>]*>([^<]+)</dc:language>', opf_content, re.IGNORECASE)
    if lang_match:
        metadata["language"] = lang_match.group(1).strip()
    
    # Extract publisher
    pub_match = re.search(r'<dc:publisher[^>]*>([^<]+)</dc:publisher>', opf_content, re.IGNORECASE)
    if pub_match:
        metadata["publisher"] = pub_match.group(1).strip()
    
    # Extract ISBN (M10: validate format — only accept ISBN-10 or ISBN-13 patterns)
    isbn_match = re.search(r'<dc:identifier[^>]*>([^<]+)</dc:identifier>', opf_content, re.IGNORECASE)
    if isbn_match:
        raw_isbn = isbn_match.group(1).strip()
        # Strip common prefixes and hyphens
        isbn_clean = re.sub(r'^urn:isbn:', '', raw_isbn, flags=re.IGNORECASE).replace('-', '').strip()
        if re.match(r'^(?:\d{9}[\dXx]|\d{13})$', isbn_clean):
            metadata["isbn"] = raw_isbn
    
    # M11: decode HTML entities in all metadata fields
    import html as _html_dec
    for key in metadata:
        if isinstance(metadata[key], str):
            metadata[key] = _html_dec.unescape(metadata[key])
    
    # Extract description
    desc_match = re.search(r'<dc:description[^>]*>([^<]+)</dc:description>', opf_content, re.IGNORECASE)
    if desc_match:
        metadata["description"] = desc_match.group(1).strip()
    
    return metadata


def convert_to_markdown(input_path: str) -> tuple[str, dict]:
    """
    Convert EPUB/FB2 to Markdown using Calibre.
    
    This function:
    1. Validates Calibre is installed
    2. Converts input to HTMLZ using Calibre ebook-convert
    3. Extracts HTML from HTMLZ archive
    4. Converts HTML to Markdown using pypandoc
    5. Cleans Calibre-specific markers
    6. Extracts metadata from OPF
    7. Cleans up temporary files
    
    Args:
        input_path: Path to EPUB or FB2 file
        
    Returns:
        Tuple of (markdown_text, metadata_dict)
        
    Raises:
        FileNotFoundError: If Calibre is not installed or input file not found
        ValueError: If conversion fails
    """
    _init_logger()
    
    # Check Calibre is installed FIRST
    if not check_calibre_installed():
        raise FileNotFoundError(
            "Calibre (ebook-convert) is not installed. "
            "Please install Calibre: https://calibre-ebook.com/download"
        )
    
    # Validate input file exists
    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Input file not found: {input_path}")
    
    # Determine input format
    input_ext = Path(input_path).suffix.lower()
    if input_ext not in ['.docx', '.epub', '.pdf']:
        raise ValueError(f"Unsupported input format: {input_ext}")
    
    with TempDir(prefix="calibre_conv_") as temp_dir:
        try:
            htmlz_path = os.path.join(temp_dir, "output.htmlz")
            
            # Step 1: Convert to HTMLZ using Calibre
            # Note: ebook-convert determines format from file extensions
            logger.info(f"Converting {input_path} to HTMLZ...")
            cmd = [
                "ebook-convert",
                input_path,
                htmlz_path,
            ]
            
            calibre_timeout = int(getattr(config, 'calibre_timeout', 1800))
            try:
                _run_command(cmd, timeout=calibre_timeout)
            except subprocess.CalledProcessError as e:
                raise ValueError(
                    f"Calibre conversion failed: {_stderr_excerpt(e.stderr)}")
            except subprocess.TimeoutExpired:
                raise ValueError(f"Calibre conversion timed out (>{calibre_timeout}s)")

            if not os.path.exists(htmlz_path):
                raise ValueError("HTMLZ file was not created")
            
            # Step 2: Extract HTML from HTMLZ
            logger.info("Extracting HTML from HTMLZ...")
            html_content = ""
            metadata_opf = ""
            
            # Create images directory for HTMLZ images
            htmlz_images_dir = os.path.join(temp_dir, "htmlz_images")
            os.makedirs(htmlz_images_dir, exist_ok=True)
            
            with zipfile.ZipFile(htmlz_path, 'r') as zf:
                # Find and read the main HTML file
                for name in zf.namelist():
                    if name.endswith('.html') or name.endswith('.xhtml'):
                        html_content = zf.read(name).decode('utf-8')
                        break
                
                # Find and read metadata OPF
                for name in zf.namelist():
                    if name.endswith('.opf'):
                        metadata_opf = zf.read(name).decode('utf-8')
                        break

                # Determine the cover image's filename from the OPF, so the
                # extraction loop below can flag it as `metadata['cover']`.
                # index.html never references the cover (Calibre stores it
                # as a standalone manifest item), so nothing else in this
                # pipeline can find it — without this, build_output has no
                # way to pass --cover to ebook-convert.
                cover_href = None
                if metadata_opf:
                    cover_meta_match = re.search(
                        r'<meta[^>]*\bname=["\']cover["\'][^>]*\bcontent=["\']([^"\']+)["\']',
                        metadata_opf, re.IGNORECASE
                    )
                    if cover_meta_match:
                        cover_id = re.escape(cover_meta_match.group(1))
                        # Attribute order in <item> isn't guaranteed (id before
                        # href, or href before id) — try both.
                        item_match = (
                            re.search(rf'<item[^>]*\bid=["\']{cover_id}["\'][^>]*\bhref=["\']([^"\']+)["\']',
                                      metadata_opf, re.IGNORECASE)
                            or re.search(rf'<item[^>]*\bhref=["\']([^"\']+)["\'][^>]*\bid=["\']{cover_id}["\']',
                                         metadata_opf, re.IGNORECASE)
                        )
                        if item_match:
                            cover_href = os.path.basename(item_match.group(1))

                # Extract images from HTMLZ
                image_extensions = ('.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp')
                # C8 fix: keep images in a persistent dir next to the input file;
                # the temp dir is deleted when convert_to_markdown returns
                persistent_images_dir = os.path.splitext(input_path)[0] + '_images'
                try:
                    os.makedirs(persistent_images_dir, exist_ok=True)
                except OSError as e:
                    logger.warning(f"Cannot create persistent images dir {persistent_images_dir}: {e}")
                    persistent_images_dir = None
                cover_image_name = None
                for name in zf.namelist():
                    if name.lower().endswith(image_extensions):
                        try:
                            img_data = zf.read(name)
                            img_name = os.path.basename(name)
                            img_path = os.path.join(htmlz_images_dir, img_name)
                            with open(img_path, 'wb') as img_file:
                                img_file.write(img_data)
                            if persistent_images_dir:
                                persistent_img_path = os.path.join(persistent_images_dir, img_name)
                                with open(persistent_img_path, 'wb') as img_file:
                                    img_file.write(img_data)
                            # Prefer the OPF-declared cover; fall back to a
                            # root-level file stemmed "cover" (Calibre's own
                            # convention) for archives without a <meta
                            # name="cover"> entry.
                            if cover_href and img_name.lower() == cover_href.lower():
                                cover_image_name = img_name
                            elif (cover_image_name is None and '/' not in name
                                  and os.path.splitext(img_name)[0].lower() == 'cover'):
                                cover_image_name = img_name
                        except Exception as e:
                            logger.warning(f"Failed to extract image {name}: {e}")
            
            # Step 2b: Clean Calibre markers from HTML (before Markdown conversion)
            if html_content:
                logger.info("Cleaning Calibre markers from HTML...")
                html_content = _clean_calibre_markers(html_content)
                # Drop the source EPUB's own presentational markup before the
                # Markdown round-trip — see _sanitize_source_html for why this
                # has to happen here and not after translation.
                html_content = _sanitize_source_html(html_content)
                # Scene breaks the source writes as a paragraph of one nbsp or
                # one ornament become the canonical <hr /> here, while they are
                # still markup: after pandoc they are a paragraph of text, and
                # the translation LLM drops a paragraph with nothing to
                # translate (issue #169: 50 breaks in, 3 out). After the
                # sanitizer, not before — the aria-hidden ornaments it drops
                # are the duplicate of a rule that already carries the break.
                html_content = _rewrite_source_breaks(html_content)
            
            if not html_content:
                raise ValueError("No HTML content found in HTMLZ")
            
            # Step 3: Extract metadata from OPF
            metadata = {}
            if metadata_opf:
                metadata = extract_metadata_from_opf(metadata_opf)
            # Basename only (not an absolute temp path) so this survives
            # round-tripping through _dump_translation's JSON on resume.
            if cover_image_name:
                metadata['cover'] = cover_image_name
            
            # Step 4: Convert HTML to Markdown using pypandoc
            logger.info("Converting HTML to Markdown...")
            if not PANDOC_AVAILABLE:
                raise FileNotFoundError(
                    "pypandoc is not installed. "
                    "Install it: pip install pypandoc (requires pandoc: https://pandoc.org/installing.html)"
                )
            # File-to-file via the real pandoc binary (not pypandoc.convert_text,
            # which offers no timeout) — mirrors the fix in _markdown_to_html_file
            # for the same reason: an in-memory, unbounded, timeout-less pandoc
            # call on a whole book can stall/OOM with no traceback.
            try:
                pandoc_exe = pypandoc.get_pandoc_path()
            except Exception:
                pandoc_exe = "pandoc"
            html_input_path = os.path.join(temp_dir, "input.html")
            with open(html_input_path, 'w', encoding='utf-8') as f:
                f.write(html_content)
            markdown_output_path = os.path.join(temp_dir, "output.md")
            pandoc_timeout = int(getattr(config, 'pandoc_timeout', 900))
            # Use --wrap=auto to prevent extremely long lines
            # This ensures better chunking behavior later
            def _pandoc_md_cmd(md_format: str) -> list:
                return [pandoc_exe, html_input_path, '-f', 'html', '-t', md_format,
                        '--wrap=auto', '-o', markdown_output_path]

            try:
                _run_command(_pandoc_md_cmd(_PANDOC_MD_FORMAT), timeout=pandoc_timeout)
            except subprocess.CalledProcessError as e:
                # A pandoc old enough to not know one of the disabled extension
                # names rejects the whole format string. Falling back to the
                # default writer costs cleanliness, not correctness:
                # _clean_calibre_markers and _protect_markdown_html still catch
                # what it lets through.
                logger.warning(
                    f"Pandoc rejected the extension-restricted Markdown writer "
                    f"({(e.stderr or '')[:200].strip()}); retrying with plain 'markdown'."
                )
                try:
                    _run_command(_pandoc_md_cmd('markdown'), timeout=pandoc_timeout)
                except subprocess.CalledProcessError as retry_error:
                    stderr = (retry_error.stderr or "Unknown error")[:500]
                    raise ValueError(f"Pandoc conversion failed: {stderr}")
            except subprocess.TimeoutExpired:
                raise ValueError(f"Pandoc conversion timed out (>{pandoc_timeout}s)")

            if not os.path.exists(markdown_output_path):
                raise ValueError("Pandoc did not produce Markdown output")

            with open(markdown_output_path, 'r', encoding='utf-8') as f:
                markdown_text = f.read()
            # Remove surrogate code points produced by broken EPUB
            markdown_text = markdown_utils.sanitize_surrogates(markdown_text)
            
            # Step 5: Clean Calibre markers
            markdown_text = _clean_calibre_markers(markdown_text)
            # Second sanitize pass after marker cleaning
            markdown_text = markdown_utils.sanitize_surrogates(markdown_text)
            
            logger.info(f"Conversion complete: {len(markdown_text)} chars, title='{metadata.get('title', 'N/A')}'")
            
            return markdown_text, metadata
            
        except Exception as e:
            logger.error(f"Conversion failed: {e}")
            raise


def _sanitize_source_html(html: str) -> str:
    """Strip presentational markup out of the HTMLZ payload before pandoc sees it.

    Scraped EPUBs carry a lot of markup that is not book content: Goodreads
    tracking anchors (``<a class="actionLinkLite" href="...#"></a>``), id-only
    wrapper spans, legacy ``<body link="blue" vlink="purple">`` attributes.
    Pandoc faithfully re-encodes every bit of it into Markdown — as raw HTML,
    or as a fenced div — and from there it travels to the translation LLM
    looking exactly like prose. The LLM rewrites the straight quotes as
    typographic ones, which stops the construct parsing on the way back to
    HTML, and it ships in the finished book as literal visible text.

    Here is the one place removing it costs nothing, because at this point it
    is still unambiguously markup rather than a line of the translated book.

    Never raises: a book with unparseable HTML should still translate, just
    with the noise left in, so any failure returns the input unchanged.
    """
    if not html or not html.strip():
        return html

    try:
        from bs4 import BeautifulSoup, Comment
    except ImportError:
        logger.warning("beautifulsoup4 unavailable; skipping source HTML sanitizing")
        return html

    try:
        soup = BeautifulSoup(html, 'html.parser')

        for node in soup.find_all(string=lambda t: isinstance(t, Comment)):
            node.extract()
        for tag in soup.find_all(['script', 'style']):
            tag.decompose()

        # Anchors with no text and no image are navigation/tracking leftovers,
        # not links a reader can follow.
        empty_anchors = 0
        for tag in soup.find_all('a'):
            if not tag.get_text(strip=True) and not tag.find('img'):
                tag.decompose()
                empty_anchors += 1

        for tag in soup.find_all(True):
            keep = _HTML_KEEP_ATTRS.get(tag.name, _HTML_KEEP_ATTRS_DEFAULT)
            tag.attrs = {k: v for k, v in tag.attrs.items() if k in keep}

        unwrapped = 0
        for tag in soup.find_all(_HTML_UNWRAP_TAGS):
            tag.unwrap()
            unwrapped += 1

        logger.info(
            f"Sanitized source HTML: dropped {empty_anchors} empty anchor(s), "
            f"unwrapped {unwrapped} presentational container(s)"
        )
        return str(soup)
    except Exception as e:
        logger.warning(f"Source HTML sanitizing failed ({e}); using HTML as-is")
        return html


def _rewrite_source_breaks(html: str) -> str:
    """Rewrite the source's own scene-break paragraphs as a canonical ``<hr />``.

    The author's break reaches the pipeline in one of two shapes: a paragraph of
    a single non-breaking space (``<p>&#160;</p>``, 49 of them in the conde8
    book) or a paragraph of one ornament sign (``<p>❦</p>``, ``<p>‡</p>``).
    Pandoc writes either one as a Markdown paragraph of that single character,
    which is not text anyone can translate: the model drops it, and the finished
    book loses the division of scenes — 50 breaks in the source against 3 in the
    translation (issue #169).

    The fix is to hand pandoc a shape it reads structurally instead. ``<hr />``
    goes through the Markdown pass as a horizontal rule, and the rest of the
    chain already protects it: ``markdown_utils.normalize_markdown_dividers``
    canonicalises it, ``_protect_markdown_html`` swaps it for a placeholder
    before the LLM sees it, and ``_restore_markdown_html`` puts it back. One
    break shape, one protection — not a second mechanism beside the existing
    one (invariant 1 of the ticket).

    Runs after ``_sanitize_source_html`` on purpose: the ``aria-hidden``
    ornaments that sanitizer drops are the decoration drawn next to a rule that
    already carries the break, and rewriting them first would turn every one of
    them into a second rule.

    Only a ``<p>`` whose whole text is the break is rewritten — a paragraph
    with a letter or a digit in it is prose, and a predicate that is not the
    source of truth for that distinction would eat a real paragraph of the
    book. ``markdown_utils.is_source_break`` is that source of truth, and it
    is the one predicate the pipeline reads, so what the report counts and what
    the rewriting puts back cannot disagree.

    Never raises: a book with unparseable HTML should still translate, just with
    the breaks left as paragraphs, so any failure returns the input unchanged.
    """
    if not html or not html.strip():
        return html

    try:
        from bs4 import BeautifulSoup
    except ImportError:
        logger.warning("beautifulsoup4 unavailable; skipping source break rewriting")
        return html

    try:
        soup = BeautifulSoup(html, 'html.parser')
        rewritten = 0
        for tag in soup.find_all('p'):
            # Content-bearing children mean the paragraph is not a bare glyph:
            # '<p>&#160;<img/></p>' would lose the image to a rule, and an
            # anchor or a <br> is structure of its own. Emphasis (<em>, <b>,
            # <i>) is not in the list — an ornament set in italics is still the
            # ornament, and get_text() reads it as one.
            if tag.find(['img', 'a', 'br', 'hr', 'svg', 'audio', 'video', 'object']):
                continue
            if not markdown_utils.is_source_break(tag.get_text()):
                continue
            # A paragraph inside a list item or a table cell is layout, not a
            # division of scenes: a lone '*' there is a footnote mark and a
            # nbsp is a spacer, and turning either into a rule would put a rule
            # inside the list or the table.
            if tag.find_parent(['li', 'td', 'th']):
                continue
            tag.replace_with(soup.new_tag('hr'))
            rewritten += 1
        if not rewritten:
            return html
        logger.info(f"Rewrote scene-break paragraphs of the source as <hr />: {rewritten}")
        return str(soup)
    except Exception as e:
        logger.warning(f"Source break rewriting failed ({e}); using HTML as-is")
        return html


def _clean_calibre_markers(text: str) -> str:
    """
    Remove Calibre-specific markers and clean up the text.
    
    Handles:
    - HTML Calibre markers: :::{#calibre_link-* .calibre*}:::
    - Inline Calibre markers: {#calibre_link-* .calibre*}
    - Class attributes: class="calibreX"
    
    Args:
        text: Markdown/HTML text with Calibre markers
        
    Returns:
        Cleaned text
    """
    if not text or not text.strip():
        return text
    
    # Remove Calibre comment markers like: <!-- 1 -->
    text = _RE_CALIBRE_COMMENT.sub('', text)
    
    # Remove Calibre section markers in HTML format (:::{...}::: inside <div> or <p>)
    text = _RE_CALIBRE_SECTION_FULL.sub('', text)
    text = _RE_CALIBRE_SECTION_CLASS.sub('', text)
    
    # Remove standalone :::
    text = _RE_CALIBRE_SECTION_BARE.sub('', text)
    text = _RE_CALIBRE_TRIPLE_COLON.sub('', text)

    # Remove pandoc fenced-div markers for non-Calibre divs too. The
    # Calibre-specific patterns above all require the literal substring
    # "calibre", so a `::: {link="blue" vlink="purple"}` from the source
    # EPUB's own markup used to sail straight through into the book text.
    text = _RE_FENCED_DIV_OPEN.sub('', text)

    # Remove empty <span>/<a> wrappers. Looped because unwrapping an inner
    # anchor can leave its parent span empty in turn, and a single pass has
    # already moved past the parent by then.
    for _ in range(3):
        cleaned = _RE_EMPTY_INLINE_TAG.sub('', text)
        if cleaned == text:
            break
        text = cleaned
    
    # Remove HTML paragraphs containing only Calibre markers
    text = _RE_CALIBRE_PARA.sub('', text)
    
    # Remove inline Calibre markers (narrowed to Calibre-specific only)
    text = _RE_CALIBRE_ANCHOR.sub('', text)  # {#calibre_link-0 .calibre} and similar
    text = _RE_CALIBRE_CLASS.sub('', text)  # {.calibre1} and similar
    
    # Remove Calibre IDs: id="calibre_link-*"
    text = _RE_CALIBRE_ID_ATTR.sub('', text)
    
    # Remove Calibre class attributes from HTML tags
    text = _RE_CALIBRE_CLASS_ATTR.sub('', text)
    
    # Remove horizontal rules that are Calibre section markers
    text = _RE_HR_MARKERS.sub('\n\n', text)
    
    # Clean up multiple blank lines
    text = _RE_MULTI_BLANK.sub('\n\n', text)
    
    # Remove leading/trailing whitespace per line
    lines = [line.rstrip() for line in text.split('\n')]
    text = '\n'.join(lines)
    
    return text.strip()


def _protect_markdown_images(markdown_text: str) -> tuple[str, list[str]]:
    """Replace markdown image references with placeholder tokens before the
    text is sent to the translation LLM.

    Image markup (``![alt](images/foo.jpg)``) is not prose, and asking the
    LLM to translate a chunk containing it commonly drops or mangles the
    reference, silently losing the image from the final output. Swapping
    each occurrence for a placeholder keeps the reference intact through
    translation; _restore_markdown_images puts the original markup back
    afterwards.

    The placeholder (``![](sn-imgref-N)``) is itself valid markdown image
    syntax rather than an opaque token, for two reasons: it keeps
    markdown_utils.parse_structural_blocks recognizing the line as a
    standalone 'image' block during chunking (an opaque token falls through
    to the generic paragraph branch and can be split mid-sentence), and it
    gives the LLM an unremarkable link target instead of a token that
    invisible-separator characters used to make prone to silent stripping.

    Raw ``<img ...>`` tags (pandoc occasionally emits these instead of
    markdown syntax) are protected the same way so they don't reach the LLM
    unguarded.
    """
    images: list[str] = []

    def _replace(match: "re.Match[str]") -> str:
        images.append(match.group(0))
        return _IMG_PLACEHOLDER_FMT.format(len(images) - 1)

    protected = _RE_MD_IMAGE.sub(_replace, markdown_text)
    protected = _RE_HTML_IMG_TAG.sub(_replace, protected)
    return protected, images


def _restore_markdown_images(text: str, images: list[str]) -> str:
    """Undo _protect_markdown_images after translation.

    Restores both the current placeholder form and the legacy
    invisible-separator form (``⁣IMGREFn⁣``), so a ``.translated.md`` dump
    written before the placeholder format changed still restores correctly.
    Any placeholder that survives restoration (index out of range, or the
    LLM mangled it beyond either regex) is left in place and counted, so
    callers can log a mismatch instead of silently shipping a book with
    fewer images than were extracted.
    """
    restored = 0

    def _sub(match: "re.Match[str]") -> str:
        nonlocal restored
        idx = int(match.group(1))
        if 0 <= idx < len(images):
            restored += 1
            return images[idx]
        return match.group(0)

    text = _RE_IMG_PLACEHOLDER.sub(_sub, text)
    text = _RE_IMG_PLACEHOLDER_LEGACY.sub(_sub, text)

    if images and restored != len(images):
        logger.warning(
            f"Image reference restoration mismatch: {len(images)} protected, "
            f"{restored} restored ({len(images) - restored} lost during translation)."
        )

    return text


def _protect_markdown_html(markdown_text: str) -> tuple[str, list[str]]:
    """Replace leftover raw HTML tags with placeholders before translation.

    _sanitize_source_html and the extension-restricted pandoc writer between
    them remove nearly all of it, but "nearly" is the operative word: a tag
    that does reach the LLM comes back reworded, re-quoted, or reflowed, and a
    tag that no longer parses is a tag that renders as visible text in the
    finished book. Swapping each one for a placeholder is what keeps markup
    behaving as markup — it goes back verbatim in _restore_markdown_html and
    is real HTML again by the time pandoc converts Markdown back to HTML.

    Call this after _protect_markdown_images: images get a placeholder shaped
    to survive chunking as an image block, and are excluded here.
    """
    html_bits: list[str] = []

    def _replace(match: "re.Match[str]") -> str:
        html_bits.append(match.group(0))
        return _HTML_PLACEHOLDER_FMT.format(len(html_bits) - 1)

    return _RE_RAW_HTML_TAG.sub(_replace, markdown_text), html_bits


def _restore_markdown_html(text: str, html_bits: list[str]) -> str:
    """Undo _protect_markdown_html after translation.

    Mirrors _restore_markdown_images: placeholders the LLM mangled past
    recognition are left alone and counted, so a mismatch gets logged rather
    than silently shipping a book with markup missing. An unrestored
    placeholder renders as an empty link, i.e. as nothing — which is the
    reason for that placeholder shape.
    """
    restored = 0

    def _sub(match: "re.Match[str]") -> str:
        nonlocal restored
        idx = int(match.group(1))
        if 0 <= idx < len(html_bits):
            restored += 1
            return html_bits[idx]
        return match.group(0)

    text = _RE_HTML_PLACEHOLDER.sub(_sub, text)

    if html_bits and restored != len(html_bits):
        logger.warning(
            f"Raw HTML restoration mismatch: {len(html_bits)} protected, "
            f"{restored} restored ({len(html_bits) - restored} lost during translation)."
        )

    return text


def _protect_markdown_footnotes(markdown_text: str) -> tuple[str, list[str]]:
    r"""Replace Calibre's inline footnote references with placeholders.

    The marker pandoc writes for `<sup><a href="#calibre_link-26">[8]</a></sup>`
    — ``^[\[8\]](#calibre_link-26)^`` — is one inline construct inside a
    sentence, and the translation LLM drops it: in chunk 26 of Imperio-Conde
    the marker around footnote 8 did not come back at all
    (issue #171), so the finished book had neither the footnote link
    nor the number.

    Swapping each marker for ``[](sn-footref-N)`` keeps it out of the model's
    way; _restore_markdown_footnotes puts the original text back verbatim after
    translation. Unlike the image placeholder this one is not shaped to survive
    chunking as a block — a footnote marker is inline by definition and must
    stay inside the sentence that carries it.

    Call this before _protect_markdown_images/_protect_markdown_html: the
    marker's bracketed label is the one piece of markup those two stages could
    otherwise only see as prose.
    """
    footnotes: list[str] = []

    def _replace(match: "re.Match[str]") -> str:
        footnotes.append(match.group(0))
        return _FOOTNOTE_PLACEHOLDER_FMT.format(len(footnotes) - 1)

    return _RE_CALIBRE_INLINE_FOOTNOTE.sub(_replace, markdown_text), footnotes


def _restore_markdown_footnotes(text: str, footnotes: list[str]) -> str:
    """Undo _protect_markdown_footnotes after translation.

    Mirrors _restore_markdown_images and _restore_markdown_html: a placeholder
    the LLM mangled past recognition is left alone and counted, so the mismatch
    is logged instead of a book shipping with a footnote silently missing. An
    unrestored placeholder renders as an empty link, i.e. as nothing — the
    reason for that placeholder shape.
    """
    restored = 0

    def _sub(match: "re.Match[str]") -> str:
        nonlocal restored
        idx = int(match.group(1))
        if 0 <= idx < len(footnotes):
            restored += 1
            return footnotes[idx]
        return match.group(0)

    text = _RE_FOOTNOTE_PLACEHOLDER.sub(_sub, text)

    if footnotes and restored != len(footnotes):
        logger.warning(
            f"Footnote reference restoration mismatch: {len(footnotes)} protected, "
            f"{restored} restored ({len(footnotes) - restored} lost during translation)."
        )

    return text


def _default_max_chunk_size() -> int:
    """MAX_LEN_CHUNK from config, else 6000 (the same fallback translate_chunks
    used inline). Shared so the dump fingerprint can be built before Step 3."""
    try:
        from src.config import Config
        return Config().max_len_chunk
    except Exception as e:
        logger.warning(f"Failed to get MAX_LEN_CHUNK from config, using default 6000: {e}")
        return 6000


def _resume_fp_params(*, max_chunk_size: int, source_lang: str, target_lang: str,
                      country: str, fast_mode: bool, style: str, dict_only: bool,
                      book_path: Optional[str], dict_file: Optional[str]) -> dict:
    """The fingerprint parameters both resume mechanisms share (issue #274).

    The chunk checkpoint digest and the translated-Markdown dump digest are
    built from this one dict: the chunking/target keys, the four keys of
    checkpoint_manager.fp_params (dictionary content, both models, the prompt
    templates). Callers add the dict_only key themselves (its C1 rule lives in
    the call site) and pass `chunks` or `()` to compute_fingerprint.

    The dictionary path is resolved the way VocabularyManager resolves it:
    explicit dict_file > config.dictionary > next to the book, <book>_<lang>.dic.
    """
    resolved = dict_file or getattr(config, 'dictionary', None)
    if not resolved and book_path:
        # VocabularyManager.__init__ resolves a missing dict_file the same way:
        # next to the book, <book_name>.dic (this branch has no language marker
        # in that name).
        resolved = os.path.join(os.path.dirname(book_path),
                                f"{os.path.splitext(os.path.basename(book_path))[0]}.dic")
    params = {
        'max_chunk_size': max_chunk_size,
        'source_lang': source_lang,
        'target_lang': target_lang,
        'country': country,
        'fast_mode': fast_mode,
        'style': style,
    }
    params.update(_fp_params(
        dict_file_resolved=resolved,
        config=config,
        max_chunk_size=max_chunk_size,
        source_lang=source_lang,
        target_lang=target_lang,
        country=country,
        fast_mode=fast_mode,
        style=style,
        dict_only=dict_only,
    ))
    return params


def translate_chunks(
    markdown_text: str,
    max_chunk_size: int = 6000,
    source_lang: Optional[str] = None,
    target_lang: Optional[str] = None,
    country: Optional[str] = None,
    style: str = "text",
    fast_mode: bool = False,
    book_path: Optional[str] = None,
    dict_file: Optional[str] = None,
    checkpoint_file: Optional[str] = None,
    remove_on_success: bool = True,
    stats_out: Optional['TranslationStats'] = None,
    vocab_manager=None,
) -> str:
    """
    Translate Markdown text in chunks using existing translate_chunk.

    This function:
    1. Splits text into chunks (respecting max_chunk_size)
    2. Translates each chunk using translate_chunk
    3. Reassembles the translated chunks
    4. Displays progress during translation

    Args:
        markdown_text: Markdown content to translate
        max_chunk_size: Maximum chunk size in characters (default 6000)
        source_lang: Source language (default SOURCE_LANG)
        target_lang: Target language (default TARGET_LANG)
        country: Target country for cultural context (default COUNTRY, else
            derived from the target language: config.default_country)
        style: Translation style - "text" or "xml" (default "text")
        fast_mode: Skip reflection/improve stages (default False)
        book_path: Optional path to the book file. Its glossary (.dic) is
            loaded and matched per chunk by VocabularyManager — the same
            code the classic FB2/TXT pipeline uses.
        dict_file: Optional explicit .dic path (DICTIONARY env/--dictionary
            override). Takes precedence over the auto <book_name>.dic lookup
            derived from book_path.
        checkpoint_file: Optional path to a checkpoint JSON for resume support
        remove_on_success: If True (default), delete the checkpoint once all
            chunks are translated. run_pipeline() passes False so the
            checkpoint survives a crash during build_output — it deletes the
            checkpoint itself only after the output file is built and
            validated, so a build failure doesn't discard the translation.
        stats_out: Optional TranslationStats instance to fill in-place with
            aggregate counters (source/target chars, chunk counts). Lets
            callers print a statistics report even though this function
            itself only returns the translated text.
        vocab_manager: Already loaded VocabularyManager (run_pipeline passes
            the one it initialized). None: one is created for book_path.

    Returns:
        Translated markdown text
    """
    _init_logger()
    source_lang = source_lang or config.source_lang
    target_lang = target_lang or config.target_lang
    country = country or (config.country if target_lang == config.target_lang
                          else default_country(target_lang))
    
    if not markdown_text or not markdown_text.strip():
        if logger:
            logger.warning("Empty markdown text, skipping translation")
        else:
            print("Empty markdown text, skipping translation")
        return markdown_text
    
    # Split into chunks using paragraph-aware splitter (for new Calibre pipeline)
    # This ensures chunks don't exceed max_chunk_size (unlike old _split_into_chunks)
    chunks = _split_into_chunks_md(markdown_text, max_chunk_size)
    total_chunks = len(chunks)
    length_calibration.reset()  # expected length ratio is learned per book
    
    if logger:
        logger.info(f"Text length: {len(markdown_text):,} chars, max_chunk_size: {max_chunk_size}")
        logger.info(f"Generated {total_chunks} chunks")
        
        # Log first few chunk sizes for debugging
        if len(chunks) > 0:
            sample_sizes = [len(c) for c in chunks[:5]]
            if len(chunks) > 5:
                sample_sizes.extend([len(c) for c in chunks[-2:]])
            logger.info(f"First chunk sizes: {sample_sizes}")
        
        logger.info(f"Translating {total_chunks} chunks (max_chunk_size={max_chunk_size})...")
    else:
        print(f"Text length: {len(markdown_text):,} chars, max_chunk_size: {max_chunk_size}")
        print(f"Generated {total_chunks} chunks")
        if len(chunks) > 0:
            sample_sizes = [len(c) for c in chunks[:5]]
            if len(chunks) > 5:
                sample_sizes.extend([len(c) for c in chunks[-2:]])
            print(f"First chunk sizes: {sample_sizes}")
        print(f"Translating {total_chunks} chunks (max_chunk_size={max_chunk_size})...")
    
    translated_parts = []
    outline_text = ""  # Context for next chunk
    failed_chunks = 0  # Track chunks that failed translation
    # Set when a checkpoint save fails; the run continues, but the degraded
    # resume protection must show up in the summary, not vanish (DEF-C5).
    checkpoint_broken = False

    # D5: checkpoint/resume support (per-chunk persistence)
    checkpoint_mgr = CheckpointManager(checkpoint_file) if checkpoint_file else None
    start_idx = 0
    start_time_iso = datetime.now().isoformat()
    total_source_len = 0
    total_target_len = 0
    # Identifies this exact chunk list, so a checkpoint written against a
    # different slicing of the book is discarded instead of being spliced onto
    # boundaries it never belonged to — see compute_fingerprint.
    fingerprint = compute_fingerprint(
        chunks,
        **_resume_fp_params(
            max_chunk_size=max_chunk_size,
            source_lang=source_lang,
            target_lang=target_lang,
            country=country,
            fast_mode=fast_mode,
            style=style,
            dict_only=False,
            book_path=book_path,
            dict_file=dict_file,
        ),
    )
    session_terms = []  # dictionary entries found by an interrupted run
    if checkpoint_mgr is not None:
        saved = checkpoint_mgr.load(expected_fingerprint=fingerprint)
        if saved is not None and os.path.realpath(saved.get("book_path", "")) == os.path.realpath(book_path or ""):
            start_idx = saved.get("last_chunk", -1) + 1
            extra = saved.get("extra", {}) or {}
            translated_parts = list(extra.get("translated_parts", []))
            outline_text = extra.get("outline_text", "")
            failed_chunks = int(extra.get("failed_chunks", 0))
            session_terms = list(extra.get("session_terms", []))
            total_source_len = saved.get("lengths", {}).get("total_source_len", 0)
            total_target_len = saved.get("lengths", {}).get("total_target_len", 0)
            start_time_iso = saved.get("created_at", start_time_iso)
            logger.info(f"Resuming from checkpoint: chunk {start_idx}/{total_chunks}")
        elif saved is not None:
            logger.warning("Checkpoint belongs to another book, starting fresh")
            checkpoint_mgr.remove()

    # Glossary: one VocabularyManager for all formats, so loading, per-chunk
    # matching (inflected forms, CJK, word-vector similarity) and gender
    # write-back behave exactly as in the classic pipeline.
    if vocab_manager is None and book_path:
        from src.vocabulary_manager import get_vocabulary_manager
        try:
            vocab_manager = get_vocabulary_manager(book_path, dict_file=dict_file, source_lang=source_lang,
                                                   target_lang=target_lang, country=country)
            vocab_manager.load()
            if vocab_manager.vocab and logger:
                logger.info(f"Loaded vocabulary: {len(vocab_manager.vocab)} terms from {vocab_manager.dict_file}")
        except Exception as e:
            if logger:
                logger.warning(f"Failed to load vocabulary: {e}")
            else:
                print(f"Warning: Failed to load vocabulary: {e}")
            vocab_manager = None
    if vocab_manager is not None:
        vocab_manager.restore_session_candidates(session_terms)

    # PARALLEL_STAGES=2: the translate stages of the next chunk overlap with the
    # proofread stages of this one (see src/stage_pipeline.py). Fast mode has no
    # proofread stages, nothing to overlap.
    parallel = config.parallel_stages >= 2 and not fast_mode
    sequencer = StageSequencer(first_index=start_idx) if parallel else None
    # State right after each chunk's draft: what its checkpoint must record,
    # the live state may already hold the next chunk's draft
    draft_state = {}

    def process_chunk(i, chunk):
        nonlocal outline_text, failed_chunks, total_source_len, total_target_len

        # Sanitize surrogates before translation
        chunk = sanitize_surrogates(chunk)

        # Show progress
        progress = ((i + 1) / total_chunks) * 100
        print(f"\rProgress: {i + 1}/{total_chunks} ({progress:.1f}%)", end="", flush=True)
        
        # Translate chunk via utils.translate_chunk() (H2) — this routes through
        # the same _pipeline.execute but adds retry-on-empty, rechunking and the
        # MAX_LLM_CALLS_PER_CHUNK guard. The outer retry loop below additionally
        # catches exceptions that propagate out of translate_chunk.
        # Only the glossary terms present in this chunk go into the prompt
        translation = None
        candidates = []
        drafted = False

        def on_draft(draft_synopsis, draft_translation, draft_candidates):
            # The next chunk starts now: it needs this chunk's synopsis and
            # the terms it found (from the draft, not the proofread text)
            nonlocal outline_text
            outline_text = draft_synopsis or ""
            if draft_candidates and vocab_manager is not None:
                try:
                    vocab_manager.record_dictionary_candidates(draft_candidates)
                except OSError as e:
                    logger.warning(f"Could not update dictionary with synopsis candidates: {e}")
            draft_state[i] = (outline_text,
                              list(vocab_manager.session_candidates) if vocab_manager is not None else [])

        # In parallel mode this waits for the previous chunk's draft, so the
        # glossary and the synopsis below already include it
        with (chunk_slot(sequencer, i, on_draft) if parallel else nullcontext()) as slot:
            chunk_outline = outline_text
            chunk_vocab_entries = []
            if vocab_manager is not None and vocab_manager.vocab:
                chunk_vocab_entries = vocab_manager.get_vocab_for_chunk(chunk, 0, i)
            chunk_vocab_dict = {e.source: e.target for e in chunk_vocab_entries}
            for attempt in range(3):  # Up to 3 attempts
                try:
                    candidates = []
                    translation, synopsis = translate_chunk(
                        source_lang=source_lang,
                        target_lang=target_lang,
                        source_text=chunk,
                        outline_text=chunk_outline,
                        vocab_dict=chunk_vocab_dict,
                        vocab_entries=chunk_vocab_entries,
                        country=country,
                        style=style,
                        fast_mode=fast_mode,
                        candidate_sink=candidates
                    )

                    if slot is None:
                        outline_text = synopsis or ""
                    break  # Success

                except Exception as e:
                    logger.warning(f"Translation attempt {attempt + 1} failed for chunk {i + 1} ({type(e).__name__}): {e}")
                    if attempt < 2:
                        backoff = 2 ** (attempt + 1)  # 2s, 4s
                        logger.info(f"Retrying chunk {i + 1} in {backoff}s...")
                        time.sleep(backoff)
            drafted = slot is not None and slot.drafted
            if slot is not None and not drafted and translation is not None:
                outline_text = synopsis or ""  # no draft was reported: take the final one

        # Results are written strictly in book order
        if parallel:
            sequencer.wait(COMMITTED, i - 1)
        try:
            commit_chunk(i, chunk, translation, candidates, drafted)
        finally:
            if parallel:
                sequencer.mark(COMMITTED, i)

    def commit_chunk(i, chunk, translation, candidates, drafted):
        nonlocal failed_chunks, total_source_len, total_target_len, checkpoint_broken
        chunk_failed = False  # H3: failed chunks must not advance the checkpoint
        if translation is not None:
            # Validate translation length
            is_valid, percent_diff, should_split = validate_translation_length(
                chunk, translation, f"chunk_{i+1}"
            )
            
            if not is_valid:
                logger.warning(f"Chunk {i+1} length validation failed ({percent_diff:.1f}% diff)")
            
            # M7: warn when translation is abnormally large and should be rechunked
            if should_split:
                logger.warning(
                    f"Chunk {i+1} translation is {percent_diff:.1f}% larger than source "
                    f"— consider reducing --max-chunk-size for better quality"
                )
            
            # Fallback: if translation is empty, keep original
            if not translation or not translation.strip():
                print(f"Empty translation for chunk {i + 1}, keeping original")
                translation = chunk
                failed_chunks += 1
                chunk_failed = True
        else:
            # All retries exhausted
            logger.error(f"All retries exhausted for chunk {i + 1}, keeping original")
            translation = chunk
            failed_chunks += 1
            chunk_failed = True

        if candidates and not chunk_failed and not drafted and vocab_manager is not None:
            try:
                vocab_manager.record_dictionary_candidates(candidates)
            except OSError as e:
                logger.warning(f"Could not update dictionary with synopsis candidates: {e}")

        # Sanitize surrogates before storing
        translation = sanitize_surrogates(translation)
        translated_parts.append(translation)

        total_source_len += len(chunk)
        total_target_len += len(translation)

        # Save checkpoint after each chunk (D5)
        # M9/TODO: checkpoint saves the full translated_parts list each time,
        # leading to O(n²) I/O. For long books, consider append-only incremental
        # writes (e.g. one file per chunk + manifest) instead of full rewrite.
        # H3: failed chunks (empty translation or all retries exhausted) are written
        # to translated_parts as the original text so the current run can finish,
        # but they are NOT persisted to the checkpoint. Skipping the save keeps
        # last_chunk at the last successfully translated chunk, so a resumed run
        # starts at the failed chunk and retries it through the real LLM pipeline
        # instead of silently shipping the untranslated original text.
        if checkpoint_mgr is not None and not chunk_failed:
            saved_outline, saved_terms = draft_state.pop(i, (
                outline_text, vocab_manager.session_candidates if vocab_manager is not None else []))
            saved_ok = checkpoint_mgr.save(
                chunk_id=i,
                section_idx=0,
                chunk_idx=i,
                stats={'successful': len(translated_parts) - failed_chunks,
                       'failed': failed_chunks},
                total_source_len=total_source_len,
                total_target_len=total_target_len,
                synopsis_history={},
                book_path=book_path or "",
                start_time_iso=start_time_iso,
                fingerprint=fingerprint,
                extra={
                    'translated_parts': translated_parts,
                    'outline_text': saved_outline,
                    'failed_chunks': failed_chunks,
                    # with DICT_AUTO_SAVE off they live only in memory
                    'session_terms': saved_terms,
                },
            )
            if not saved_ok:
                if not checkpoint_broken:
                    logger.warning(
                        f"Checkpoint save failed after chunk {i + 1}/{total_chunks}: "
                        f"the run continues, but a crash from here on resumes from the "
                        f"last saved chunk - resume protection is degraded (see the log above)")
                checkpoint_broken = True
    if not parallel:
        for i, chunk in enumerate(chunks):
            if i >= start_idx:  # earlier chunks were translated before the checkpoint
                process_chunk(i, chunk)
    else:
        # Two workers = two chunks in flight: the next one starts as soon as a
        # worker is free, i.e. once the chunk before the previous is committed
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(process_chunk, i, chunk)
                       for i, chunk in enumerate(chunks) if i >= start_idx]
            try:
                for future in futures:
                    future.result()
            except BaseException:
                sequencer.abort()
                for future in futures:
                    future.cancel()
                raise

    print()  # New line after progress
    
    # Report failures
    if failed_chunks > 0:
        fail_pct = failed_chunks / total_chunks * 100
        logger.warning(f"⚠️ {failed_chunks}/{total_chunks} chunks failed to translate ({fail_pct:.1f}%)")
        # C11: by default ANY untranslated chunk is a failure; threshold is configurable
        max_failed_ratio = float(getattr(config, 'max_failed_chunk_ratio', 0.0))
        if failed_chunks / total_chunks > max_failed_ratio:
            raise RuntimeError(
                f"Translation failed: {failed_chunks}/{total_chunks} chunks ({fail_pct:.1f}%) untranslated. "
                f"Threshold: {max_failed_ratio:.0%}. Fix LLM output or raise max_failed_chunk_ratio."
            )
    
    # All chunks done: drop the checkpoint so the next run starts fresh,
    # unless the caller wants to keep it around until some later step (e.g.
    # run_pipeline keeps it until build_output/validate_output succeed, so a
    # crash during EPUB assembly doesn't throw away a finished translation).
    if checkpoint_mgr is not None and remove_on_success:
        checkpoint_mgr.remove()

    if stats_out is not None:
        stats_out.total_source_len = total_source_len
        stats_out.total_target_len = total_target_len
        stats_out.total_chunks = total_chunks
        stats_out.failed_chunks = failed_chunks
        stats_out.checkpoint_broken = checkpoint_broken

    # Reassemble translated text
    translated_text = '\n\n'.join(translated_parts)

    # Final sanitize pass before return
    translated_text = sanitize_surrogates(translated_text)

    if logger:
        logger.info(f"Translation complete: {len(translated_text)} chars")
    else:
        print(f"Translation complete: {len(translated_text)} chars")
    
    return translated_text


def _split_into_chunks_md(text: str, max_chunk_size: int) -> list[str]:
    """Split markdown into chunks, never breaking structural syntax.

    Uses structural-block-aware chunking (split_markdown_structured) so that
    fences, list markers, table rows and blockquote prefixes stay intact
    within a chunk — prevents LLM context fragmentation.
    """
    return markdown_utils.split_markdown_structured(text, target_size=max_chunk_size)


def _markdown_to_html_file(
    markdown_text: str,
    html_path: str,
    temp_dir: str,
    batch_chars: int = 200000,
    timeout: int = 900,
) -> None:
    """Convert markdown to an HTML file on disk, batch by batch.

    This used to be a single pypandoc.convert_text() call on the whole
    book's markdown held as one Python string, with no timeout. On a
    ~920KB book that call stalled inside pandoc's own internals with no
    traceback: the log simply stopped after pypandoc's "Running pandoc..."
    debug line, and since nohup batched.sh runs books sequentially with
    `wait $app_pid`, the hang silently blocked every remaining book in the
    batch too.

    Splitting the markdown into batch_chars-sized batches (at structural
    block boundaries via markdown_utils.split_markdown_structured, so
    headings/tables/fences are never cut mid-block) and shelling out to the
    real `pandoc` binary file-to-file via _run_command bounds peak memory to
    one batch and gives every conversion call a real, enforced timeout —
    a stuck or oversized batch now raises ValueError instead of hanging.

    Raises:
        FileNotFoundError: pypandoc/pandoc is not installed.
        ValueError: a batch failed, timed out, or produced no output.
            Callers (build_output) are expected to catch this and fall back
            to feeding markdown directly to ebook-convert rather than leave
            a partially-written html_path in place.
    """
    if not PANDOC_AVAILABLE:
        raise FileNotFoundError(
            "pypandoc is not installed. "
            "Install it: pip install pypandoc (requires pandoc: https://pandoc.org/installing.html)"
        )

    try:
        pandoc_exe = pypandoc.get_pandoc_path()
    except Exception:
        pandoc_exe = "pandoc"

    if len(markdown_text) > batch_chars:
        batches = markdown_utils.split_markdown_structured(markdown_text, target_size=batch_chars)
    else:
        batches = [markdown_text]

    # Truncate/create html_path up front so callers see a real (if empty)
    # file rather than none at all if batches turns out to be empty.
    open(html_path, 'w', encoding='utf-8').close()

    for i, batch in enumerate(batches):
        batch_md_path = os.path.join(temp_dir, f"pandoc_batch_{i}.md")
        batch_html_path = os.path.join(temp_dir, f"pandoc_batch_{i}.html")
        with open(batch_md_path, 'w', encoding='utf-8') as f:
            f.write(batch)

        logger.info(
            f"Converting Markdown to HTML: batch {i + 1}/{len(batches)} "
            f"({len(batch):,} chars)..."
        )
        cmd = [pandoc_exe, batch_md_path, '-f', 'markdown', '-t', 'html', '--wrap=none', '-o', batch_html_path]
        try:
            _run_command(cmd, timeout=timeout)
        except subprocess.CalledProcessError as e:
            stderr = (e.stderr or "Unknown error")[:500]
            raise ValueError(f"Pandoc HTML conversion failed on batch {i + 1}/{len(batches)}: {stderr}")
        except subprocess.TimeoutExpired:
            raise ValueError(
                f"Pandoc HTML conversion timed out on batch {i + 1}/{len(batches)} "
                f"(>{timeout}s, {len(batch):,} chars). "
                f"Increase PANDOC_TIMEOUT or lower PANDOC_BATCH_CHARS."
            )

        if not os.path.exists(batch_html_path):
            raise ValueError(f"Pandoc did not produce output for batch {i + 1}/{len(batches)}")

        with open(batch_html_path, 'r', encoding='utf-8') as f:
            batch_html = f.read()

        # Same mutations the old single-shot conversion applied to the whole
        # document, now applied per batch, so html_path only ever accumulates
        # post-mutation content (mirrors the write-after-mutation invariant
        # the original code relied on).
        batch_html = markdown_utils.sanitize_surrogates(batch_html)
        batch_html = _clean_calibre_markers(batch_html)
        batch_html = markdown_utils.sanitize_surrogates(batch_html)
        batch_html = _RE_IMG_SRC.sub(r'\1\2\3', batch_html)

        with open(html_path, 'a', encoding='utf-8') as f:
            f.write(batch_html)
            f.write('\n')


_FENCE_LINE_RE = re.compile(r'^[ \t]*(?:```|~~~)[\w-]*[ \t]*$')
_JSON_TAIL_LINE_RE = re.compile(r'^[ \t]*"\}[ \t]*$')


def _drop_stray_llm_markup(markdown_text: str) -> str:
    """Remnants of a JSON answer in the translated book: a line that is only
    `"}` and a code-fence line that never closes. A lone fence makes pandoc
    turn everything after it into one <pre><code>, and Calibre cannot split a
    <pre> (SplitError "Could not find reasonable point at which to split"), so
    the EPUB was not built (1exodus, 2026-10-24: three 200 KB <pre> blocks)."""
    lines = markdown_text.split('\n')
    drop = {i for i, line in enumerate(lines) if _JSON_TAIL_LINE_RE.match(line)}
    opened = None
    for i, line in enumerate(lines):
        if i in drop or not _FENCE_LINE_RE.match(line):
            continue
        opened = i if opened is None else None
    if opened is not None:
        drop.add(opened)
    if not drop:
        return markdown_text
    _init_logger()
    logger.warning(f"Dropped {len(drop)} stray line(s) of a JSON answer or an unclosed code fence "
                   f"from the translated markdown (lines {sorted(i + 1 for i in drop)[:10]})")
    return '\n'.join(line for i, line in enumerate(lines) if i not in drop)


def _stderr_excerpt(stderr: Optional[str], limit: int = 1500) -> str:
    """The end of a tool's stderr: a Python traceback names its error in the
    last line, and the first 500 characters cut it off."""
    text = (stderr or "Unknown error").strip()
    return text if len(text) <= limit else "..." + text[-limit:]


def _wrap_html_document(html_path: str, title: str) -> None:
    """Put the pandoc fragments of html_path into a document with a <head>.
    Without a <title> Calibre writes `<title>Unknown</title>` into every file
    it splits the EPUB into (checked: 40 of 40 files without, the book title in
    40 of 40 with)."""
    with open(html_path, 'r', encoding='utf-8') as f:
        body = f.read()
    with open(html_path, 'w', encoding='utf-8') as f:
        f.write('<!DOCTYPE html>\n<html><head><meta charset="utf-8">'
                f'<title>{html.escape(title or "Book", quote=False)}</title></head>\n<body>\n')
        f.write(body)
        f.write('\n</body></html>\n')


def build_output(
    translated_md: str,
    output_format: str,
    metadata: dict,
    output_path: Optional[str] = None,
    images_dir: Optional[str] = None,
    input_path: Optional[str] = None,
    target_lang: Optional[str] = None
) -> str:
    """
    Build final output (FB2/EPUB) from translated Markdown.

    This function:
    1. Converts Markdown to HTML (with TOC) using pandoc
    2. Converts HTML to desired output format using Calibre
    3. Cleans up temporary files

    Args:
        translated_md: Translated Markdown content
        output_format: Output format - "docx", "epub" or "pdf"
        metadata: Book metadata dictionary
        output_path: Optional output path (auto-generated if not provided)
        input_path: Source file path. When output_path is not given, the
            output is placed next to this file instead of the CWD.
        target_lang: Target language, used to append a language marker
            (e.g. "_ru") to the auto-generated filename. Falls back to
            config.target_lang when not given.

    Returns:
        Path to the generated output file

    Raises:
        ValueError: If output format is invalid
        FileNotFoundError: If Calibre is not installed
    """
    _init_logger()
    
    # Validate translated markdown is not empty or identical to source
    if not translated_md or not translated_md.strip():
        raise ValueError("Translated markdown is empty or whitespace")

    # Issue #281 build-path cleanups, in this order: the prompt labels
    # ('Source:', 'Translation:') a rewrite can echo back, stripped only when
    # the target is not English (an English book may print such a word
    # itself), and the escape of a solitary numbered paragraph so pandoc keeps
    # it a <p> instead of an <ol><li>. This branch has no _prepare_build_input,
    # so the pair sits here at the top of build_output.
    labels_stripped = 0
    if lexicon.lang_code(target_lang or config.target_lang) != 'en':
        lines = translated_md.split('\n')
        for i, line in enumerate(lines):
            stripped = markdown_utils.strip_prompt_labels(line)
            if stripped != line:
                lines[i] = stripped
                labels_stripped += 1
        translated_md = '\n'.join(lines)
    translated_md, numbers_escaped = markdown_utils.escape_paragraph_numbers(translated_md)
    logger.info(f"Build: {labels_stripped} label(s) stripped, "
                f"{numbers_escaped} number marker(s) escaped")

    # Untranslated output: mostly Latin letters for a target with its own
    # script (Cyrillic, CJK, Greek, Arabic, ...). Says nothing for a
    # Latin-script target such as Turkish or French, so it is skipped there.
    check_lang = target_lang or config.target_lang
    ascii_ratio = lexicon.latin_share(translated_md)
    if ascii_ratio > 0.85 and not lexicon.is_latin_script(check_lang):
        logger.warning(f"{ascii_ratio:.0%} of the letters in the translated markdown are Latin for "
                       f"target {check_lang}: the translation may have failed.")
    
    output_format = output_format.lower()
    valid_formats = {'docx', 'epub', 'pdf'}
    if output_format not in valid_formats:
        raise ValueError(f"Unsupported output format: {output_format}. Valid: {', '.join(sorted(valid_formats))}")
    
    # Check Calibre is installed
    if not check_calibre_installed():
        raise FileNotFoundError(
            "Calibre (ebook-convert) is not installed. "
            "Please install Calibre: https://calibre-ebook.com/download"
    )
    
    # Language marker (e.g. "ru") for the auto-generated filename AND for
    # the --language flag below — computed once, unconditionally, so it's
    # in scope regardless of whether output_path was supplied by the caller.
    # Previously this lived only inside the `if not output_path:` branch,
    # so ebook-convert's --language always got metadata['language'] (the
    # *source* book's OPF language) instead of the translation target.
    lang_marker = config.lang_marker(target_lang)

    # Work on a copy: build_output must not mutate the caller's metadata
    # dict (run_pipeline may still reference/dump it after this call).
    metadata = dict(metadata)
    if lang_marker:
        metadata['language'] = lang_marker

    # Generate output filename if not provided
    if not output_path:
        # Use the untranslated title for the filename, even when metadata
        # has been translated to the target language: keeps the existing
        # ASCII-safe naming scheme (re.sub(r'[^\w\-]', ...) treats Cyrillic
        # as a normal \w character, so a translated title would otherwise
        # start producing Cyrillic filenames inconsistent with books
        # already on disk from before metadata translation existed).
        title = metadata.get('title_original') or metadata.get('title', 'output')
        # Sanitize filename: remove special chars and spaces
        safe_title = re.sub(r'[^\w\-]', '_', title).strip()[:50]
        # Save next to the source file instead of the CWD.
        out_dir = os.path.dirname(input_path) if input_path else ''
        out_dir = out_dir or '.'
        filename = f"{safe_title}_{lang_marker}.{output_format}" if lang_marker else f"{safe_title}.{output_format}"
        output_path = os.path.join(out_dir, filename)

    with TempDir(prefix="calibre_output_") as temp_dir:
        try:
            # C8 fix: put book images next to the temp dir so ebook-convert
            # embeds them, whichever conversion path below is taken. Mirrored
            # under images/ too (not just the root) so the markdown-fallback
            # path — which still references "images/foo.jpg" verbatim,
            # unlike the HTML path where _RE_IMG_SRC strips the prefix below
            # — resolves without needing a second rewrite regex.
            copied_image_count = 0
            cover_tmp_path = None
            if images_dir and os.path.isdir(images_dir):
                import shutil
                images_subdir = os.path.join(temp_dir, "images")
                os.makedirs(images_subdir, exist_ok=True)
                for img_name in os.listdir(images_dir):
                    src_img = os.path.join(images_dir, img_name)
                    if os.path.isfile(src_img):
                        dest_img = os.path.join(temp_dir, img_name)
                        shutil.copy2(src_img, dest_img)
                        shutil.copy2(src_img, os.path.join(images_subdir, img_name))
                        copied_image_count += 1
                # Cover: prefer the name convert_to_markdown recorded from
                # the source OPF; fall back to a stem-"cover" file in
                # images_dir for books whose metadata dump predates that
                # (metadata['cover'] didn't exist yet).
                cover_name = metadata.get('cover')
                if not cover_name:
                    for img_name in os.listdir(images_dir):
                        if os.path.splitext(img_name)[0].lower() == 'cover':
                            cover_name = img_name
                            break
                if cover_name:
                    candidate = os.path.join(temp_dir, cover_name)
                    if os.path.isfile(candidate):
                        cover_tmp_path = candidate

            logger.info(
                f"Embedding {copied_image_count} image(s), "
                f"cover: {'yes' if cover_tmp_path else 'no'}"
            )

            # Add metadata as title page
            title_html = _generate_title_page(metadata)
            # A stray code fence or a `"}` line from a JSON answer turns the
            # rest of the book into one <pre> that Calibre cannot split, so the
            # EPUB was never built (see _drop_stray_llm_markup).
            full_markdown = f"{title_html}\n\n{_drop_stray_llm_markup(translated_md)}"

            # Step 1: Convert Markdown to HTML (batched, file-to-file, with a
            # real timeout — see _markdown_to_html_file for why the old
            # single-shot pypandoc.convert_text() call was replaced).
            html_path = os.path.join(temp_dir, "output.html")
            conversion_input_path = html_path
            using_markdown_fallback = False

            try:
                logger.info("Converting Markdown to HTML...")
                _markdown_to_html_file(
                    full_markdown,
                    html_path,
                    temp_dir=temp_dir,
                    batch_chars=int(getattr(config, 'pandoc_batch_chars', 200000)),
                    timeout=int(getattr(config, 'pandoc_timeout', 900)),
                )
                _wrap_html_document(
                    html_path,
                    metadata.get('title') or metadata.get('title_original') or '')
            except Exception as e:
                # pandoc missing, or every batch failed/timed out: Calibre
                # understands markdown input natively, so feed it the raw
                # markdown instead of failing the whole build over a pandoc
                # hiccup. Formatting/TOC may differ slightly from the
                # pandoc-HTML path — this is a safety net, not the norm.
                logger.warning(
                    f"Markdown→HTML conversion via pandoc failed ({e}); "
                    f"falling back to feeding markdown directly to Calibre. "
                    f"Output formatting/TOC may differ."
                )
                md_fallback_path = os.path.join(temp_dir, "book.md")
                with open(md_fallback_path, 'w', encoding='utf-8') as f:
                    f.write(full_markdown)
                conversion_input_path = md_fallback_path
                using_markdown_fallback = True

            # Step 3: Convert HTML (or markdown fallback) to output format using Calibre
            logger.info(
                f"Converting {'Markdown' if using_markdown_fallback else 'HTML'} "
                f"to {output_format.upper()}..."
            )
            cmd = [
                "ebook-convert",
                conversion_input_path,
                output_path,
            ]
            # C9 fix: pass metadata to Calibre so it lands in the output file
            if metadata.get('title'):
                cmd += ["--title", str(metadata['title'])]
            if metadata.get('author'):
                cmd += ["--authors", str(metadata['author'])]
            if metadata.get('language'):
                cmd += ["--language", str(metadata['language'])]
            if cover_tmp_path:
                cmd += ["--cover", cover_tmp_path]
            # Credit the AI translator (same text the classic FB2 pipeline
            # writes into <translator> — see _TRANSLATOR_CREDIT above).
            cmd += ["--book-producer", _TRANSLATOR_CREDIT]

            # B4: Calibre builds no table of contents unless asked to. Its
            # default chapter detection matches an English keyword list
            # ("chapter", "part", "prologue", ...) against h1/h2 text, so a
            # book translated into any other language detects zero chapters
            # and ships with no navigation at all — which is exactly what was
            # happening. Heading-level XPath is language-independent.
            # --max-toc-links 0 stops Calibre falling back to scraping the
            # body's <a> tags, which on a scraped source EPUB produces a TOC
            # made of the source site's own links; --toc-threshold 0 keeps it
            # from doing so when few chapters are detected.
            cmd += [
                "--level1-toc", "//*[name()='h1']",
                "--level2-toc", "//*[name()='h2']",
                "--level3-toc", "//*[name()='h3']",
                "--chapter", "//*[name()='h1' or name()='h2']",
                "--max-toc-links", "0",
                "--toc-threshold", "0",
            ]

            calibre_timeout = int(getattr(config, 'calibre_timeout', 1800))
            try:
                try:
                    _run_command(cmd, timeout=calibre_timeout)
                except subprocess.CalledProcessError as e:
                    if output_format != 'epub' or 'SplitError' not in (e.stderr or ''):
                        raise
                    # an HTML block that cannot be split (a huge <pre> or table):
                    # a book with one big file is better than no book
                    logger.warning("Calibre could not split the HTML into EPUB files "
                                   "(SplitError); retrying without splitting (--flow-size 0).")
                    _run_command(cmd + ["--flow-size", "0"], timeout=calibre_timeout)
            except subprocess.CalledProcessError as e:
                raise ValueError(
                    f"Calibre output conversion failed: {_stderr_excerpt(e.stderr)}")
            except subprocess.TimeoutExpired:
                raise ValueError(f"Calibre output conversion timed out (>{calibre_timeout}s)")

            if not os.path.exists(output_path):
                raise ValueError(f"Output file was not created: {output_path}")

            # Sanity check: if source images existed, confirm at least one
            # made it into the EPUB manifest. validate_epub() (Step 5) never
            # checks this, so an image-less book otherwise passes validation
            # silently — this is what let the original bug ship unnoticed.
            if output_format == 'epub' and copied_image_count > 0:
                try:
                    with zipfile.ZipFile(output_path, 'r') as zf:
                        embedded = sum(
                            1 for n in zf.namelist()
                            if n.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp'))
                        )
                    if embedded == 0:
                        logger.warning(
                            f"{copied_image_count} image(s) were available but 0 "
                            f"ended up in {output_path} — check translation/markdown "
                            f"image references."
                        )
                    else:
                        logger.info(f"Verified {embedded} image(s) embedded in output.")
                except Exception as e:
                    logger.warning(f"Could not verify embedded images in {output_path}: {e}")

            logger.info(f"Output created: {output_path}")
            return output_path

        except Exception as e:
            logger.error(f"Output build failed: {e}")
            raise


def _generate_title_page(metadata: dict) -> str:
    """
    Generate HTML title page from metadata.
    
    Args:
        metadata: Book metadata dictionary
        
    Returns:
        HTML string for title page
    """
    import html as _html
    # C2 fix: escape all metadata values to prevent HTML injection
    _e = lambda s: _html.escape(str(s), quote=True)
    title = _e(metadata.get('title', 'Untitled'))
    author = _e(metadata.get('author', ''))
    publisher = _e(metadata.get('publisher', ''))
    language = _e(metadata.get('language', ''))
    description = _e(metadata.get('description', ''))
    
    # C9 fix: title page must be an HTML fragment, not a full document
    html = f"""<div class="titlepage">
<h1>{title}</h1>
"""
    
    if author:
        # Not an <h2>: the TOC XPath in build_output promotes every h2 into a
        # navigation entry, and "by <author>" is not a chapter.
        html += f'<p class="author">by {author}</p>\n'
    
    if publisher:
        html += f"<p><em>{publisher}</em></p>\n"
    
    if language:
        html += f"<p>Language: {language}</p>\n"

    if description:
        html += f"<p>{description}</p>\n"

    # Same credit the classic FB2 pipeline adds via
    # fb2_handler.add_translator_info() — see _TRANSLATOR_CREDIT.
    html += f"<p><em>{_e(_TRANSLATOR_CREDIT)}</em></p>\n"

    html += "</div>"
    
    return html


# ---------------------------------------------------------------------------
# Output file validation
# ---------------------------------------------------------------------------

def validate_epub(output_path: str) -> ValidationReport:
    """
    Validate EPUB file structure and content.

    Checks:
    - File exists and size > 0
    - Valid ZIP structure
    - META-INF/container.xml exists
    - OPF file exists and contains dc:title / dc:creator
    - TOC file present (warning if missing)
    - No Calibre artifact markers

    Args:
        output_path: Path to EPUB file

    Returns:
        ValidationReport with results
    """
    _init_logger()
    report = ValidationReport(is_valid=False, file_path=output_path, format="epub")

    # --- File existence & size ---
    if not os.path.exists(output_path):
        report.add_issue("error", "File does not exist")
        return report

    file_size = os.path.getsize(output_path)
    if file_size == 0:
        report.add_issue("error", "File is empty")
        return report
    report.file_size = file_size

    # --- ZIP structure ---
    try:
        with zipfile.ZipFile(output_path, 'r') as zf:
            names = set(zf.namelist())

            # container.xml
            if 'META-INF/container.xml' not in names:
                report.add_issue("error", "Missing META-INF/container.xml")

            # OPF file
            opf_files = [n for n in names if n.endswith('.opf')]
            if not opf_files:
                report.add_issue("error", "No OPF file found in EPUB")
            else:
                for opf_name in opf_files:
                    with zf.open(opf_name) as f:
                        opf_content = f.read().decode('utf-8', errors='replace')
                    if '<dc:title>' not in opf_content:
                        report.add_issue("error", f"Missing <dc:title> in {opf_name}")
                    # M3: use regex (same as metadata extraction) to match dc:creator with attributes
                    if not re.search(r'<dc:creator[^>]*>', opf_content, re.IGNORECASE):
                        report.add_issue("warning", f"Missing <dc:creator> in {opf_name}")

            # TOC (NCX or NAV / XHTML with 'toc' in name)
            toc_found = (
                any('toc' in n.lower() for n in names)
                or any(n.endswith('.ncx') for n in names)
            )
            if not toc_found:
                report.add_issue("warning", "No TOC file found")

            # Calibre artifacts
            for name in names:
                if 'calibre' in name.lower():
                    report.add_issue("warning", f"Calibre artifact found: {name}")

    except zipfile.BadZipFile:
        report.add_issue("error", "Invalid ZIP structure (not a valid EPUB)")
        return report

    report.is_valid = not report.has_errors()
    logger.info(f"EPUB validation: {report.summary()}")
    return report


def validate_fb2(output_path: str) -> ValidationReport:
    """
    Validate FB2 file structure and content.

    Checks:
    - File exists and size > 0
    - Valid XML structure
    - Root element is FictionBook (with FB2 namespace)
    - <title-info> section present
    - <body> section present
    - No Calibre artifact markers

    Args:
        output_path: Path to FB2 file

    Returns:
        ValidationReport with results
    """
    _init_logger()
    report = ValidationReport(is_valid=False, file_path=output_path, format="fb2")

    if not os.path.exists(output_path):
        report.add_issue("error", "File does not exist")
        return report

    file_size = os.path.getsize(output_path)
    if file_size == 0:
        report.add_issue("error", "File is empty")
        return report
    report.file_size = file_size

    # --- XML parsing ---
    try:
        tree = ET.parse(output_path)
        root = tree.getroot()
    except ET.ParseError as e:
        report.add_issue("error", f"Invalid XML structure: {e}")
        return report

    # FB2 namespace
    FB2_NS = 'http://www.gribuser.ru/xml/fictionbook/2.0'
    ns = {'fb2': FB2_NS}

    # Root element check — accept with or without namespace
    root_tag = root.tag
    if root_tag != f'{{{FB2_NS}}}FictionBook' and root_tag != 'FictionBook':
        report.add_issue("error", f"Invalid FB2 root element: {root_tag}")
        return report

    # title-info
    title_info = root.find('.//fb2:title-info', ns)
    if title_info is None:
        # Try without namespace
        title_info = root.find('.//title-info')
    if title_info is None:
        report.add_issue("error", "Missing <title-info> section")

    # body
    bodies = root.findall('.//fb2:body', ns)
    if not bodies:
        bodies = root.findall('.//body')
    if not bodies:
        report.add_issue("error", "Missing <body> section")

    # Calibre artifacts
    with open(output_path, 'r', encoding='utf-8', errors='ignore') as f:
        content = f.read()
    if 'calibre-' in content.lower():
        report.add_issue("warning", "Calibre artifact found in FB2 content")

    report.is_valid = not report.has_errors()
    logger.info(f"FB2 validation: {report.summary()}")
    return report


def validate_docx(output_path: str) -> ValidationReport:
    """
    Validate DOCX file structure and content.

    Checks:
    - File exists and size > 0
    - Valid ZIP (OOXML) structure
    - word/document.xml present
    - [Content_Types].xml present

    Args:
        output_path: Path to DOCX file

    Returns:
        ValidationReport with results
    """
    _init_logger()
    report = ValidationReport(is_valid=False, file_path=output_path, format="docx")

    if not os.path.exists(output_path):
        report.add_issue("error", "File does not exist")
        return report

    file_size = os.path.getsize(output_path)
    if file_size == 0:
        report.add_issue("error", "File is empty")
        return report
    report.file_size = file_size

    try:
        with zipfile.ZipFile(output_path, 'r') as zf:
            names = set(zf.namelist())
            if 'word/document.xml' not in names:
                report.add_issue("error", "Missing word/document.xml")
            if '[Content_Types].xml' not in names:
                report.add_issue("error", "Missing [Content_Types].xml")
            # Ensure document.xml parses as XML
            if 'word/document.xml' in names:
                try:
                    zf.read('word/document.xml')
                except Exception as e:
                    report.add_issue("error", f"Cannot read word/document.xml: {e}")
    except zipfile.BadZipFile:
        report.add_issue("error", "Invalid ZIP structure (not a valid DOCX)")
        return report

    report.is_valid = not report.has_errors()
    logger.info(f"DOCX validation: {report.summary()}")
    return report


def validate_pdf(output_path: str) -> ValidationReport:
    """
    Validate PDF file structure and content.

    Checks:
    - File exists and size > 0
    - Starts with %PDF-
    - Contains EOF marker (%%EOF)

    Args:
        output_path: Path to PDF file

    Returns:
        ValidationReport with results
    """
    _init_logger()
    report = ValidationReport(is_valid=False, file_path=output_path, format="pdf")

    if not os.path.exists(output_path):
        report.add_issue("error", "File does not exist")
        return report

    file_size = os.path.getsize(output_path)
    if file_size == 0:
        report.add_issue("error", "File is empty")
        return report
    report.file_size = file_size

    with open(output_path, 'rb') as f:
        header = f.read(1024)
    if not header.startswith(b'%PDF-'):
        report.add_issue("error", "Invalid PDF header (missing %PDF-)")

    with open(output_path, 'rb') as f:
        # Read trailing bytes (handle files smaller than 1024 bytes)
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 1024), 0)
        tail = f.read()
    if b'%%EOF' not in tail:
        report.add_issue("warning", "Missing %%EOF marker")

    report.is_valid = not report.has_errors()
    logger.info(f"PDF validation: {report.summary()}")
    return report


def validate_output(output_path: str, output_format: str) -> ValidationReport:
    """
    Validate output file based on format.

    Dispatches to validate_epub() or validate_fb2() depending on format.

    Args:
        output_path: Path to output file
        output_format: "docx", "epub" or "pdf"

    Returns:
        ValidationReport with results
    """
    _init_logger()
    fmt = output_format.lower()
    if fmt == "epub":
        return validate_epub(output_path)
    elif fmt == "docx":
        return validate_docx(output_path)
    elif fmt == "pdf":
        return validate_pdf(output_path)
    elif fmt == "fb2":
        report = ValidationReport(is_valid=False, file_path=output_path, format=fmt)
        report.add_issue(
            "error",
            "FB2 output is not supported by the Calibre pipeline. "
            "Use the classic pipeline for FB2.",
        )
        return report
    else:
        report = ValidationReport(is_valid=False, file_path=output_path, format=fmt)
        report.add_issue("error", f"Unsupported output format: {output_format}")
        return report


def _enforce_validation(validation, allow_invalid: bool) -> None:
    """C10: raise when validation found errors unless explicitly allowed."""
    if validation.is_valid or allow_invalid:
        return
    raise RuntimeError(
        f"Output validation failed ({validation.file_path}): {validation.summary()}"
    )


def _atomic_write_text(path: str, content: str) -> None:
    """Write text to `path` atomically (temp file + os.replace).

    Same pattern as CheckpointManager.save() — a crash mid-write leaves the
    original file (or nothing) rather than a half-written one.
    """
    tmp_path = path + ".tmp"
    with open(tmp_path, 'w', encoding='utf-8') as f:
        f.write(content)
    os.replace(tmp_path, path)


def _input_identity(path: str) -> Optional[dict]:
    """Size + sha256 of an input file: the identity a translated-Markdown
    dump is made from (port c169697, DEF-C4).

    run_pipeline's fast resume path used to trust the dump's mtime alone;
    replacing the input while keeping its mtime (cp -p, rsync -t, unzip -X)
    silently produced the translation of the PREVIOUS content. Only a content
    digest can catch that. Returns None when the file cannot be read, so the
    caller never treats an unknown input as a match.
    """
    try:
        digest = hashlib.sha256()
        with open(path, 'rb') as f:
            for block in iter(lambda: f.read(1024 * 1024), b''):
                digest.update(block)
        return {'size': os.path.getsize(path), 'sha256': digest.hexdigest()}
    except OSError as e:
        logger.warning(f"Could not fingerprint input file {path}: {e}")
        return None


def _dump_translation(
    translated_dump_path: str,
    meta_dump_path: str,
    translated_md: str,
    metadata: dict,
    stats: 'TranslationStats',
    input_identity: Optional[dict] = None,
    resume_fingerprint: Optional[str] = None,
) -> None:
    """Persist a finished translation to disk before build_output runs.

    Without this, a crash/hang during build_output (pandoc/ebook-convert)
    throws away the entire translation — nothing in the Calibre pipeline
    wrote the translated Markdown anywhere, only a temporary output.html
    inside a TempDir that gets rmtree'd. run_pipeline reads these files back
    on the next run (see its resume logic) and skips straight to Step 4,
    so a build failure costs zero additional LLM calls to recover from.
    """
    _atomic_write_text(translated_dump_path, translated_md)
    payload = {
        'metadata': metadata,
        # What this translation was made from: the reuse path compares
        # size+sha256 before skipping steps 1-3 (port c169697, DEF-C4).
        'input': input_identity,
        # Issue #274: the mode/dictionary/model/prompts digest the dump was
        # produced under. A dump without it cannot be proven to match this
        # run's configuration and is not reused.
        'fingerprint': resume_fingerprint,
        'translation_stats': {
            'total_source_len': stats.total_source_len,
            'total_target_len': stats.total_target_len,
            'total_chunks': stats.total_chunks,
            'failed_chunks': stats.failed_chunks,
        },
    }
    _atomic_write_text(meta_dump_path, json.dumps(payload, ensure_ascii=False, indent=2))


def _translate_output_metadata(metadata: dict, source_lang: str, target_lang: str, country: str,
                               vocab_entries: Optional[list] = None) -> None:
    """Translate title/author/publisher/description into the target
    language, in place.

    The Calibre pipeline previously left OPF-extracted metadata in the
    *source* language (extract_metadata_from_opf reads it straight from
    the input book), unlike the classic FB2/TXT pipeline, which already
    calls this exact function before writing its output header (see
    app.py's "5. Metadata & Cover" step, ta.translate_metadata(...)).
    Reusing it here keeps both pipelines' metadata-translation behavior
    identical instead of maintaining two implementations.

    isbn/language/cover are intentionally excluded from the LLM call:
    isbn is a fixed identifier that must not be paraphrased, language is
    set from config/lang_code_map elsewhere (see build_output), and cover
    is a filename, not translatable text.
    """
    translatable = {
        key: metadata[key]
        for key in ('title', 'author', 'publisher', 'description')
        if metadata.get(key)
    }
    if not translatable:
        return
    try:
        translated = translate_metadata(translatable, source_lang, target_lang, country,
                                        vocab_entries=vocab_entries)
    except Exception as e:
        logger.warning(f"Metadata translation failed (non-fatal, keeping source values): {e}")
        return
    if not isinstance(translated, dict) or not translated:
        logger.warning("Metadata translation returned no usable data; keeping source values")
        return
    for key, original_value in translatable.items():
        new_value = translated.get(key)
        if isinstance(new_value, str) and new_value.strip():
            metadata[f"{key}_original"] = original_value
            metadata[key] = new_value.strip()
    logger.info(
        f"Metadata translated: title {translatable.get('title', '')!r} -> "
        f"{metadata.get('title', '')!r}"
    )


# Convenience function for full pipeline
def run_pipeline(
    input_path: str,
    output_format: str = "epub",
    max_chunk_size: int = None,  # None = use MAX_LEN_CHUNK from config
    source_lang: Optional[str] = None,
    target_lang: Optional[str] = None,
    country: Optional[str] = None,
    fast_mode: bool = False,
    skip_validation: bool = False,
    allow_invalid: bool = False,
    checkpoint_file: Optional[str] = None,
    fresh: bool = False,
    dict_file: Optional[str] = None,
    stats_out: Optional['TranslationStats'] = None,
    reuse_dump: bool = False
) -> str:
    """
    Run the complete Calibre pipeline: convert -> translate -> build output -> validate.

    Args:
        input_path: Path to input DOCX/EPUB/PDF file
        output_format: Output format - "docx", "epub" or "pdf"
        max_chunk_size: Maximum chunk size for translation
        source_lang: Source language code
        target_lang: Target language code
        country: Target country for cultural context
        fast_mode: Skip reflection/improve stages
        skip_validation: Skip output validation step (for testing)
        dict_file: Explicit .dic vocabulary path (DICTIONARY env/--dictionary
            override), taking precedence over the automatic <book_name>.dic
            lookup next to input_path. Defaults to config.dictionary.
        checkpoint_file: Optional path to a translation checkpoint JSON. If
            not given, one is derived from input_path + target_lang next to
            the source file (deterministic, no timestamp — same naming
            convention as app.py:build_resume_paths for the classic
            pipeline; see CLAUDE.md's output-file-naming section).
        fresh: If True, ignore any existing checkpoint and translated-Markdown
            dump and translate the book from scratch.
        stats_out: Optional TranslationStats instance filled in-place with
            aggregate counters (source/target chars, chunk counts), so
            callers can print the same statistics report the classic FB2
            pipeline prints via src.utils.print_translation_report().

    Returns:
        Path to the generated output file
    """
    _init_logger()
    source_lang = source_lang or config.source_lang
    target_lang = target_lang or config.target_lang
    country = country or (config.country if target_lang == config.target_lang
                          else default_country(target_lang))

    # dict_file precedence: explicit argument > DICTIONARY env/config
    dict_file = dict_file or getattr(config, 'dictionary', None)

    # MAX_LEN_CHUNK from config when the caller did not pick a chunk size.
    # Resolved before the dump check: this run's fingerprint needs it.
    if max_chunk_size is None:
        max_chunk_size = _default_max_chunk_size()

    # Validate input/output format scope: Calibre pipeline is for
    # DOCX/EPUB/PDF only. FB2 stays with the classic pipeline (direct XML
    # manipulation) because Calibre's HTMLZ intermediate loses FB2 structure
    # (poem/stanza/v etc.) and flattens it into <p>/<empty-line/>.
    from pathlib import Path as _Path
    input_ext = _Path(input_path).suffix.lower()
    if input_ext not in ('.docx', '.epub', '.pdf'):
        raise ValueError(
            f"Unsupported input format for Calibre pipeline: {input_ext}. "
            f"Calibre pipeline supports DOCX/EPUB/PDF. "
            f"For FB2 use the classic pipeline (without --pipeline new)."
        )
    output_format = (output_format or 'epub').lower()
    if output_format not in ('docx', 'epub', 'pdf'):
        raise ValueError(
            f"Unsupported output format for Calibre pipeline: {output_format}. "
            f"Valid: docx, epub, pdf. For FB2 use the classic pipeline."
        )

    # Deterministic (no timestamp) paths next to the source file, so a
    # second run on the same book finds what the first run left behind.
    stem = os.path.splitext(input_path)[0]
    lang_marker = config.lang_marker(target_lang)
    suffix = f"_{lang_marker}" if lang_marker else ""
    if checkpoint_file is None:
        checkpoint_file = f"{stem}{suffix}.checkpoint.json"
    translated_dump_path = f"{stem}{suffix}.translated.md"
    meta_dump_path = f"{stem}{suffix}.meta.json"

    if fresh and os.path.exists(checkpoint_file):
        # Its chunks and its dictionary entries (session_terms) must not come
        # back, e.g. a fast draft pass before a quality pass
        logger.info(f"--fresh: ignoring checkpoint {checkpoint_file}")
        os.remove(checkpoint_file)

    # Resume fast path: a previous run that got all the way through
    # translation but crashed/hung during build_output (pandoc/ebook-convert
    # — see _markdown_to_html_file's docstring for the incident this
    # closes) left the finished translation on disk. Reuse it instead of
    # re-translating the whole book through the LLM again.
    translated_md = None
    metadata = None
    input_identity = _input_identity(input_path)
    # Issue #274: the dump is the second resume mechanism and is held to the
    # same strictness as the chunk checkpoint. Its digest is the chunk-
    # independent form of the same schema (empty chunk list + the shared
    # params), so one builder feeds both.
    dump_fp = compute_fingerprint(
        (),
        **_resume_fp_params(
            max_chunk_size=max_chunk_size, source_lang=source_lang,
            target_lang=target_lang, country=country, fast_mode=fast_mode,
            style='text', dict_only=False, book_path=input_path,
            dict_file=dict_file),
    )
    if not fresh and os.path.exists(translated_dump_path) and os.path.exists(meta_dump_path):
        try:
            if os.path.getmtime(translated_dump_path) >= os.path.getmtime(input_path):
                with open(translated_dump_path, 'r', encoding='utf-8') as f:
                    translated_md = f.read()
                with open(meta_dump_path, 'r', encoding='utf-8') as f:
                    dump_payload = json.load(f)
                # DEF-C4: mtime alone does not prove the dump describes this
                # input — a cp -p/rsync -t replacement keeps it. The dump is
                # only reusable when the recorded size+sha256 still match.
                dumped_input = dump_payload.get('input')
                if not input_identity or dumped_input != input_identity:
                    logger.info(
                        f"Translated dump {translated_dump_path} was made from a "
                        f"different input (size+sha256); translating from scratch.")
                    translated_md = None
                    metadata = None
                else:
                    saved_fp = dump_payload.get('fingerprint')
                    fp_match = (saved_fp == dump_fp)
                    if not fp_match and not reuse_dump:
                        # Issue #274: the input is the same file, but the run
                        # is configured differently (fast mode, another .dic,
                        # another model, edited prompts). A legacy dump without
                        # a 'fingerprint' cannot be proven either.
                        logger.warning(
                            f"Dump {translated_dump_path} does not match the config "
                            f"fingerprint (mode/dictionary/model/prompts changed); "
                            f"full re-translation. --reuse-dump forces reuse."
                        )
                        translated_md = None
                        metadata = None
                    else:
                        if not fp_match:
                            logger.warning(
                                f"--reuse-dump: reusing {translated_dump_path} despite a "
                                f"config-fingerprint mismatch (mode/dictionary/model/prompts changed)"
                            )
                        metadata = dump_payload.get('metadata', {}) or {}
                        dumped_stats = dump_payload.get('translation_stats') or {}
                        if stats_out is not None:
                            stats_out.total_source_len = dumped_stats.get('total_source_len', 0)
                            stats_out.total_target_len = dumped_stats.get('total_target_len', 0)
                            stats_out.total_chunks = dumped_stats.get('total_chunks', 0)
                            stats_out.failed_chunks = dumped_stats.get('failed_chunks', 0)
                        logger.info(
                            f"Steps 1-3 skipped: reusing translated Markdown from "
                            f"{translated_dump_path} (same input size+sha256, "
                            f"config fingerprint matches). "
                            f"Pass fresh=True (--fresh) to force a full re-translation."
                        )
            else:
                logger.info(
                    f"Translated dump {translated_dump_path} is older than "
                    f"{input_path}; translating from scratch."
                )
        except Exception as e:
            logger.warning(f"Failed to reuse translated dump ({e}); translating from scratch")
            translated_md = None
            metadata = None

    # C8: convert_to_markdown persists images next to the input file — true
    # whether or not Steps 1-3 run on this call.
    images_dir = os.path.splitext(input_path)[0] + '_images'

    if translated_md is None:
        # Step 1: Convert to Markdown
        logger.info(f"Step 1/5: Converting {input_path} to Markdown...")
        markdown_text, metadata = convert_to_markdown(input_path)

        # Step 2: Dictionary. Same VocabularyManager.initialize() as the classic
        # pipeline, fed with the converted Markdown: an existing .dic is loaded;
        # a missing one is built (NER + LLM) and DictionaryCreatedSignal stops
        # the run so the user can review it before anything is translated.
        logger.info("Step 2/5: Dictionary...")
        from src.vocabulary_manager import get_vocabulary_manager
        vocab_manager = get_vocabulary_manager(input_path, dict_file=dict_file, source_lang=source_lang,
                                               target_lang=target_lang, country=country)
        vocab_manager.initialize(source_text=markdown_text)

        # Translate title/author/publisher/description so the output
        # file's own metadata (and title page) match the target language
        # instead of staying in the source language — mirrors app.py's
        # classic-pipeline call to the same translate_metadata().
        # Done after Step 2 so the glossary exists and the title and
        # description use the same names as the translated body.
        metadata_vocab = list(vocab_manager.vocab.values())
        _translate_output_metadata(metadata, source_lang, target_lang, country, metadata_vocab)

        # Step 3: Translate
        logger.info("Step 3/5: Translating...")

        # max_chunk_size was resolved above (before the dump check, #274).

        # Inline Calibre footnote references first: `^[\[8\]](#calibre_link-26)^`
        # is one inline construct, and the translation LLM drops it whole —
        # the footnote link and its number leave the book (#171). Protected
        # before the block-level stages below because that marker is the one
        # piece of markup they would otherwise only ever see as prose.
        protected_md, footnote_refs = _protect_markdown_footnotes(markdown_text)
        # Protect image references so the translation LLM can't drop/mangle
        # them; restored once translation is done (see _protect_markdown_images).
        protected_md, image_refs = _protect_markdown_images(protected_md)
        # Anything still carrying raw HTML after image protection is markup
        # too, and just as unable to survive the LLM unguarded — see
        # _protect_markdown_html.
        protected_md, html_refs = _protect_markdown_html(protected_md)

        translate_stats = TranslationStats()
        translated_md = translate_chunks(
            protected_md,
            max_chunk_size=max_chunk_size,
            source_lang=source_lang,
            target_lang=target_lang,
            country=country,
            fast_mode=fast_mode,
            book_path=input_path,  # Enable vocabulary loading
            dict_file=dict_file,
            checkpoint_file=checkpoint_file,
            # Keep the checkpoint until build_output/validate_output below
            # actually succeed — a crash during EPUB assembly must not
            # discard a finished translation.
            remove_on_success=False,
            stats_out=translate_stats,
            vocab_manager=vocab_manager,
        )
        # Unprotect in reverse order of protection.
        translated_md = _restore_markdown_html(translated_md, html_refs)
        translated_md = _restore_markdown_images(translated_md, image_refs)
        translated_md = _restore_markdown_footnotes(translated_md, footnote_refs)

        if stats_out is not None:
            stats_out.total_source_len = translate_stats.total_source_len
            stats_out.total_target_len = translate_stats.total_target_len
            stats_out.total_chunks = translate_stats.total_chunks
            stats_out.failed_chunks = translate_stats.failed_chunks

        # Persist the finished translation before attempting to build the
        # output file — see _dump_translation's docstring.
        try:
            _dump_translation(translated_dump_path, meta_dump_path, translated_md,
                             metadata, translate_stats, input_identity,
                             resume_fingerprint=dump_fp)
        except Exception as e:
            logger.warning(f"Failed to write translated-Markdown dump (non-fatal): {e}")

    # Step 4: Build output
    logger.info(f"Step 4/5: Building {output_format.upper()} output...")
    output_path = build_output(
        translated_md,
        output_format,
        metadata,
        images_dir=images_dir,
        input_path=input_path,
        target_lang=target_lang
    )

    # Step 5: Validate output
    if not skip_validation:
        logger.info("Step 5/5: Validating output file...")
        validation = validate_output(output_path, output_format)

        if validation.is_valid:
            logger.info(f"  ✓ {validation.summary()}")
        else:
            logger.error("  ✗ Validation failed:")
            for issue in validation.issues:
                logger.error(f"    [{issue.severity.upper()}] {issue.message}")
            _enforce_validation(validation, allow_invalid)
    else:
        logger.info("Step 5/5: Validation skipped (skip_validation=True)")

    # Output built (and validated, unless skipped) — the recovery artifacts
    # have done their job. If build_output or validation above raised, this
    # is never reached and both are left in place for the next run.
    if os.path.exists(checkpoint_file):
        try:
            os.remove(checkpoint_file)
        except OSError as e:
            logger.warning(f"Failed to remove checkpoint {checkpoint_file}: {e}")
    for dump_path in (translated_dump_path, meta_dump_path):
        if os.path.exists(dump_path):
            try:
                os.remove(dump_path)
            except OSError as e:
                logger.warning(f"Failed to remove {dump_path}: {e}")

    logger.info(f"Pipeline complete: {output_path}")
    return output_path
