"""
Utility functions for translation pipeline.

This module serves as a compatibility layer over the new dual-LLM architecture.
Main translation logic moved to src/translation_pipeline.py

Used functions:
- translate() → pipeline wrapper
- split_text_smartly() → rechunking
- vocabulary() → dictionary generation  
- remove_tags() → cleanup
- translate_metadata() → metadata translation
- process_image_request() → cover processing
- llm_service → LLM client accessor
"""

import logging
import functools
import re
import json
import io
import base64
import httpx
import time
import dataclasses
import threading
from typing import Optional, Dict, Any, List, Tuple
from dataclasses import dataclass, field
from enum import Enum
from PIL import Image

import tiktoken

from src.config import Config
from src.llm_logger import log_llm_call
from src.p_tags_processor import post_process_p_tags
from src import lexicon
from src.term_substitution import replace_vocab_in_text
from src.stage_pipeline import PipelineAborted, current_slot
from src.fb2_structure import join_paragraph_halves, split_in_two, split_paragraph_in_two

# LLMService, TranslationPipeline, translate_chunk are defined in this module


# =============================================================================
# Translation Metrics Tracker
# =============================================================================

class TruncatedResponseError(ValueError):
    """The LLM response hit max_tokens.

    With a large max_tokens this almost always means the model fell into a
    loop (repeating text), not that the translation needs more room;
    translate_chunk answers by halving the chunk, which changes the input.
    """


class TranslationMetrics:
    """
    Track translation quality metrics and token usage.
    
    Logs:
    - Rechunking events (ERROR)
    - Retry tokens (ERROR)
    - XML repairs (ERROR)
    - Language mismatch retries (ERROR)
    - Successful translations (INFO)
    """
    
    def __init__(self):
        self._lock = threading.Lock()
        self.total_tokens = 0
        self.retry_tokens = 0
        self.rechunk_count = 0
        self.language_mismatch_retries = 0
        self.successful_translations = 0
        self.failed_translations = 0
        
    def log_retry(self, tokens: int, reason: str):
        """Log retry event (ERROR level)."""
        with self._lock:
            self.retry_tokens += tokens
        logger.error(f"RETRY: {reason} (tokens: {tokens:,})")
        
    def log_rechunk(self, depth: int, percent_diff: float):
        """Log rechunk event (ERROR level)."""
        with self._lock:
            self.rechunk_count += 1
        logger.error(f"RECHUNK #{self.rechunk_count} at depth {depth}: {percent_diff:.1f}% length difference")
        
    def log_language_mismatch(self, tokens: int):
        """Log language mismatch retry (ERROR level)."""
        with self._lock:
            self.language_mismatch_retries += 1
            self.retry_tokens += tokens
        logger.error(f"LANGUAGE MISMATCH RETRY #{self.language_mismatch_retries} (tokens: {tokens:,})")
        
    def log_success(self, tokens: int):
        """Log successful translation (INFO level)."""
        with self._lock:
            self.successful_translations += 1
            self.total_tokens += tokens
        logger.info(f"Translation successful (tokens: {tokens:,}, total: {self.total_tokens:,})")
        
    def log_failure(self, reason: str):
        """Log failed translation (ERROR level)."""
        with self._lock:
            self.failed_translations += 1
        logger.error(f"TRANSLATION FAILED: {reason}")
        
    def get_report(self) -> dict:
        """Generate metrics report."""
        total = max(1, self.total_tokens + self.retry_tokens)
        return {
            "successful_translations": self.successful_translations,
            "failed_translations": self.failed_translations,
            "total_tokens": self.total_tokens,
            "retry_tokens": self.retry_tokens,
            "retry_percentage": (self.retry_tokens / total) * 100,
            "rechunk_count": self.rechunk_count,
            "language_mismatch_retries": self.language_mismatch_retries
        }
        
    def print_report(self):
        """Print formatted metrics report."""
        report = self.get_report()
        
        logger.info("=" * 60)
        logger.info("TRANSLATION METRICS REPORT")
        logger.info("=" * 60)
        logger.info(f"Successful translations: {report['successful_translations']}")
        logger.info(f"Failed translations: {report['failed_translations']}")
        logger.info(f"Total tokens: {report['total_tokens']:,}")
        logger.info(f"Retry tokens: {report['retry_tokens']:,} ({report['retry_percentage']:.1f}%)")
        logger.info(f"Rechunk events: {report['rechunk_count']}")
        logger.info(f"Language mismatch retries: {report['language_mismatch_retries']}")
        logger.info("=" * 60)


# Global metrics instance
metrics = TranslationMetrics()


# =============================================================================
# Vocabulary formatting for prompts (substitution: src/term_substitution.py)
# =============================================================================

def _format_vocab_for_prompt(
    vocab_dict: Optional[Dict[str, str]] = None,
    vocab_entries: Optional[List[Any]] = None
) -> str:
    """
    Glossary lines for the prompt: "source = target, category, gender, notes"
    per VocabEntry (empty fields omitted), or "source = target" per vocab_dict
    item when there are no entries.
    """
    if vocab_entries:
        lines = []
        for entry in vocab_entries:
            extra = [v for v in (getattr(entry, 'category', ''), getattr(entry, 'gender', ''),
                                 getattr(entry, 'notes', '')) if v]
            line = f"{entry.source} = {entry.target}"
            lines.append(line + ", " + ", ".join(extra) if extra else line)
        return "\n".join(lines)
    return "\n".join(f"{source} = {target}" for source, target in (vocab_dict or {}).items())


_GENDER_LABELS = {
    'he': 'male (he)', 'she': 'female (she)', 'it': 'neuter (it)', 'they': 'plural/non-binary (they)',
}


def _is_hy_mt_model(name: Optional[str]) -> bool:
    """True when the translate slot runs a Tencent Hy-MT family model
    (Hunyuan-MT-7B, Hy-MT2, Hy-MT3 — any casing, GGUF alias included).
    Issue #204 follow-up: the exact match "Hunyuan" left a served alias
    like `hy-mt3-30b-a3b` on the generic prompt branch."""
    n = (name or '').lower().replace('_', '-')
    return 'hunyuan' in n or 'hy-mt' in n


# Hy-MT3 names its languages in the prompt in full ("Russian", not "ru"):
# a code instead of a name breaks the output (HF card). 'zh' is spelled as
# in dict_convert.lang_name: the model answers in Traditional without it.
_HY_MT3_LANG_NAMES = {'zh': 'Chinese (Simplified)'}


def _hy_mt3_lang(lang: str) -> str:
    """Full prompt name of a language for the Hy-MT3 branch: 'ru'/'russian'
    -> 'Russian'; an unknown value is passed capitalized as-is."""
    code = lexicon.lang_code(lang)
    return _HY_MT3_LANG_NAMES.get(code) or lexicon.language_name(code)


def _format_hy_mt3(
    vocab_dict: Optional[Dict[str, str]] = None,
    vocab_entries: Optional[List[Any]] = None
) -> str:
    """Hy-MT3 native terminology contract (#204): one `X translates to Y`
    line per term (the block is introduced by the prompt header). The
    category/notes that _format_vocab_for_prompt carries are dropped —
    the model was trained on plain pairs; genders still travel through
    the <characters> block. Prefers vocab_entries, falls back to vocab_dict."""
    if vocab_entries:
        lines, seen = [], set()
        for entry in vocab_entries:
            source = (getattr(entry, 'source', '') or '').strip()
            target = (getattr(entry, 'target', '') or '').strip()
            if source and target and source not in seen:
                seen.add(source)
                lines.append(f"{source} translates to {target}")
        return "\n".join(lines)
    return "\n".join(f"{source} translates to {target}"
                     for source, target in (vocab_dict or {}).items()
                     if source and target)


def initial_prompt_arm(style: str = 'text') -> str:
    """Which INITIAL prompt a chunk of this `style` actually gets: 'hy-native' |
    'json' | 'xml' | 'text'.

    The single definition of the routing read by `initial_translation`; it has to
    be read in the ORDER THE STAGE USES. The native Hy-MT arm wins over JSON (it
    is what #204 was for), JSON wins over `xml` (a JSON_MODE run of the classic
    pipeline sends the tagged source inside the envelope, as it did before this
    change), and `xml`/`text` are what a JSON_MODE=false run uses.
    """
    if _is_hy_mt_model(config.model_translate) and style != 'xml':
        return 'hy-native'
    if config.json_mode:
        return 'json'
    return 'xml' if style == 'xml' else 'text'


_INITIAL_PROMPT_NOTED: set = set()
_INITIAL_PROMPT_ARM_SEEN: str = ''

# What a Hy-MT slot in each non-native arm is actually given, and why.
_INITIAL_PROMPT_REASON = {
    'json': 'JSON_MODE=true puts the source inside the JSON envelope, and the '
            'vendor template carries no tag contract to replace it with',
    'xml': 'style=xml keeps its FB2 tag contract',
    'text': 'style=text with JSON_MODE=false uses the generic text prompt',
}


def observed_initial_prompt() -> str:
    """The arm a chunk in THIS process was really translated with, or '' when no
    chunk was."""
    return _INITIAL_PROMPT_ARM_SEEN


def note_initial_prompt(arm: str) -> None:
    """Say once per run which INITIAL prompt the book is being translated with.

    Which branch produced the text is the first thing an A/B of models has to
    know. The arm is named, not inferred — and a Hy-MT model whose prompts did
    not go native says so at WARNING level, because that is a run the reader may
    believe is a test of the model's own contract while it is not.
    """
    global _INITIAL_PROMPT_ARM_SEEN
    _INITIAL_PROMPT_ARM_SEEN = arm
    if arm in _INITIAL_PROMPT_NOTED:
        return
    _INITIAL_PROMPT_NOTED.add(arm)
    hy = _is_hy_mt_model(config.model_translate)
    if hy and arm != 'hy-native':
        logger.warning(
            f"Translate model {config.model_translate!r} is a Hy-MT family model, but "
            f"INITIAL uses the {arm} prompt, not the native one of issue #204 "
            f"({_INITIAL_PROMPT_REASON.get(arm, arm)}).")
    else:
        logger.info(f"INITIAL prompt: {arm} (translate model "
                    f"{config.model_translate!r}, JSON_MODE={config.json_mode})")


def reset_initial_prompt_notes() -> None:
    """One note per arm per process (tests and eval arms)."""
    global _INITIAL_PROMPT_ARM_SEEN
    _INITIAL_PROMPT_NOTED.clear()
    _INITIAL_PROMPT_ARM_SEEN = ''


def build_synopsis_characters(vocab_entries, translation: str) -> str:
    """
    List the dictionary characters that appear in the translated chunk,
    with their grammatical gender, for the synopsis prompt.

    Matches both the target-language name (as it stands in the translation)
    and the source name. Returns "" when no gendered entry is present.
    """
    if not vocab_entries:
        return ""
    haystack = translation.lower()
    lines, seen = [], set()
    for entry in vocab_entries:
        get = entry.get if isinstance(entry, dict) else lambda k, d="": getattr(entry, k, d)
        gender = (get('gender', '') or '').strip().lower()
        target = (get('target', '') or '').strip()
        source = (get('source', '') or '').strip()
        if not gender or not (target or source) or (target or source) in seen:
            continue
        if not ((target and target.lower() in haystack) or (source and source.lower() in haystack)):
            continue
        seen.add(target or source)
        lines.append(f"- {target or source}: {_GENDER_LABELS.get(gender, gender)}")
    if not lines:
        return ""
    return "<characters>\n" + "\n".join(lines) + "\n</characters>\n\n"


def build_synopsis_glossary(vocab_entries, native: bool = False) -> str:
    """
    The dictionary entries of this chunk as "source = target" lines for the
    synopsis prompt: the model must not report them, their forms or phrases
    built on them ("Jain node" when "Jain" is listed) as new terms or names.
    Returns "" without entries. With native (the Hy-MT3 translate model runs
    this stage too, #204 follow-up) the lines carry the vendor's terminology
    contract "X translates to Y", the same shape the glossary reaches
    FirstTranslate with.
    """
    lines, seen = [], set()
    for entry in vocab_entries or []:
        get = entry.get if isinstance(entry, dict) else lambda k, d="": getattr(entry, k, d)
        source = (get('source', '') or '').strip()
        target = (get('target', '') or '').strip()
        if source and target and source not in seen:
            seen.add(source)
            lines.append(f"{source} translates to {target}" if native else f"{source} = {target}")
    if not lines:
        return ""
    return "<glossary>\n" + "\n".join(lines) + "\n</glossary>\n\n"


# A block whose closing tag is missing ends where the other block starts
_GENDERS_BLOCK_RE = re.compile(r'<genders>(.*?)(?:</genders>|(?=<terms>)|$)', re.DOTALL | re.IGNORECASE)
_TERMS_BLOCK_RE = re.compile(r'<terms>(.*?)(?:</terms>|(?=<genders>)|$)', re.DOTALL | re.IGNORECASE)
_VALID_GENDERS = {'he', 'she', 'it', 'they'}

# A translation that is a placeholder and not content: `<translated>`, or the
# bare word of the template. A verbatim MT model (hy-mt, FAST_TRANS) copies the
# example line of the synopsis dictionary_rules prompt as it is; a placeholder
# is not a candidate that was lost, it is a model that had nothing to say: no
# translation to keep, no WARNING to raise (#239).
_PLACEHOLDER_TARGET_RE = re.compile(
    r'^[<\[{]?\s*(?:translated|translation|target|перевод|переведено|翻译)\s*[>\]}]?$',
    re.IGNORECASE)


def _placeholder_target(target: str) -> bool:
    return bool(_PLACEHOLDER_TARGET_RE.match(target.strip()))


def _min_term_length(term: str) -> int:
    # Two CJK/Hangul/Thai characters already make a word
    return 2 if lexicon.is_unspaced(term) else 4


def _split_candidate_blocks(text: str) -> tuple:
    """(synopsis, blocks): the text without its <genders>/<terms> blocks and the
    two block bodies in the (PERSON, TERM) order; None for a missing block."""
    synopsis = text or ""
    blocks = []
    for block_re in (_GENDERS_BLOCK_RE, _TERMS_BLOCK_RE):
        match = block_re.search(synopsis)
        blocks.append(match.group(1) if match else None)
        if match:
            synopsis = synopsis[:match.start()] + synopsis[match.end():]
    return synopsis, blocks


def _candidate_fields(line: str, category: str) -> tuple:
    """(source, target, gender) of one line of a block, or None when the line is
    not a candidate: a malformed line (a blank one is such a line too)."""
    parts = [p.strip().strip('"\'*-').strip() for p in line.split('|')]
    if len(parts) != (3 if category == 'PERSON' else 2):
        return None
    source, target = parts[0], parts[1]
    gender = parts[2].lower() if category == 'PERSON' else ''
    return source, target, gender


def _term_candidate_ok(source: str, target: str, plain_source: str,
                       source_lang: str, stop_words) -> bool:
    """A TERM candidate stands in the source chunk (inflected forms by stems) and
    is long and unusual enough to become a .dic key."""
    if (len(source) < _min_term_length(source)
            or lexicon.is_stop_word(source, stop_words)
            or source.lower() == target.lower()):
        return False
    found = (lexicon.find_terms(plain_source, [source], source_lang) if source_lang
             else source.lower() in plain_source.lower())
    return bool(found)


def extract_dictionary_candidates(text: str, source_text: str,
                                  source_lang: str = "") -> Tuple[str, List[Dict[str, str]]]:
    """
    Split the synopsis response into the synopsis itself and the dictionary
    candidates of its <genders> block ("source | target | gender" per line,
    category PERSON) and <terms> block ("source | target" per line, category
    TERM: coined words like "spidergun").

    A candidate is kept only if its source really occurs in the source chunk
    (markup stripped): it becomes a .dic key, so a hallucinated or
    re-transliterated one would never match later chunks. A term may stand
    there inflected (the prompt asks for its base form), so terms are looked
    up with lexicon.find_terms (stems) instead of as a substring.
    """
    synopsis, blocks = _split_candidate_blocks(text)
    if blocks == [None, None]:
        return text, []
    synopsis = synopsis.strip()
    plain_source = ' '.join(lexicon.text_segments(source_text or ""))
    source_lower = plain_source.lower()
    stop_words = lexicon.get_stop_words(source_lang) if source_lang else frozenset()
    candidates, seen = [], set()
    for category, block in zip(('PERSON', 'TERM'), blocks):
        for line in (block or "").splitlines():
            fields = _candidate_fields(line, category)
            if fields is None:
                continue
            source, target, gender = fields
            if not source or not target or source.lower() in seen:
                continue
            if _placeholder_target(target):
                # the example line of the prompt, echoed by a verbatim model:
                # nothing to keep, and nothing lost (#239)
                logger.debug(f"Synopsis {category} candidate {source!r} dropped: "
                             f"the translation is a placeholder: {target!r}")
                continue
            if category == 'PERSON':
                if gender not in _VALID_GENDERS or source.lower() not in source_lower:
                    continue
            elif not _term_candidate_ok(source, target, plain_source, source_lang, stop_words):
                continue
            seen.add(source.lower())
            candidates.append({'source': source, 'target': target, 'gender': gender, 'category': category})
    return synopsis, candidates


# =============================================================================
# Schema Definitions (moved from src/schemas/translation.py)
# =============================================================================

class TranslationStage(Enum):
    """Stages in the translation pipeline."""
    INITIAL = "initial"
    SYNOPSIS = "synopsis"
    REFLECTION = "reflection"      # Merged: quality + nuances + suggestions
    IMPROVE = "improve"            # Apply reflection suggestions
    FINAL = "final"


class LLMRole(Enum):
    """LLM roles in the translation workflow."""
    TRANSLATE = "translate"  # Hunyuan: translation + dictionary
    PROOFREAD = "proofread"  # Instruction-based: quality + style


@dataclass
class TranslationContext:
    """Context passed through the translation pipeline."""
    source_lang: str
    target_lang: str
    source_text: str
    outline_text: str = ""
    vocab_dict: Dict[str, str] = field(default_factory=dict)
    vocab_entries: List[Any] = field(default_factory=list)  # Full VocabEntry objects
    country: str = ""
    style: str = "text"  # "xml" or "text"
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_lang": self.source_lang,
            "target_lang": self.target_lang,
            "outline_text": self.outline_text,
            "vocab_dict": self.vocab_dict,
            "vocab_entries": [e.to_dict() if hasattr(e, 'to_dict') else {
                'source': e.source,
                'target': e.target,
                'category': getattr(e, 'category', ''),
                'gender': getattr(e, 'gender', ''),
                'notes': getattr(e, 'notes', '')
            } for e in self.vocab_entries],
            "country": self.country,
            "style": self.style,
        }


@dataclass
class TranslationResult:
    """Result from a single translation stage."""
    stage: TranslationStage
    llm_role: LLMRole
    text: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    tokens_used: int = 0
    
    
@dataclass
class PipelineState:
    """Complete state of the translation pipeline."""
    context: TranslationContext
    initial_translation: Optional[str] = None
    synopsis: Optional[str] = None
    synopsis_candidates: List[Dict[str, str]] = field(default_factory=list)
    reflection: Optional[str] = None       # Merged quality + nuances
    final_translation: Optional[str] = None
    
    # Metadata
    stage_results: List[TranslationResult] = field(default_factory=list)
    start_time: float = 0.0
    total_tokens: int = 0
    
    def add_result(self, result: TranslationResult):
        """Add a stage result and update state."""
        self.stage_results.append(result)
        self.total_tokens += result.tokens_used
        
        if result.stage == TranslationStage.INITIAL:
            self.initial_translation = result.text
        elif result.stage == TranslationStage.SYNOPSIS:
            self.synopsis = result.text
            self.synopsis_candidates = result.metadata.get("dictionary_candidates", [])
        elif result.stage == TranslationStage.REFLECTION:
            self.reflection = result.text
        elif result.stage == TranslationStage.IMPROVE:
            self.final_translation = result.text
        elif result.stage == TranslationStage.FINAL:
            self.final_translation = result.text


# Initialize global config
config = Config()

# Setup logging
logger = logging.getLogger(__name__)
if config.debug:
    logging.basicConfig(level=logging.DEBUG, format='%(asctime)s - %(levelname)s - %(message)s')
else:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# DEBUG=on floods the log with httpx/httpcore/openai wire-level traces and
# duplicate pypandoc lines (pypandoc attaches its own handler AND propagates
# to root, so every message is printed twice: "[DEBUG] ..." from its own
# handler, then "... - DEBUG - ..." from ours). Keep those quiet unless the
# user explicitly asks for the full trace via DEBUG_HTTP=on.
if not getattr(config, 'debug_http', False):
    logging.getLogger('pypandoc').propagate = False
    for _noisy_logger in ('httpx', 'httpcore', 'openai'):
        logging.getLogger(_noisy_logger).setLevel(logging.WARNING)


def log_entry(func):
    """Decorator to log function entry for key functions."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        logger.debug(f"→ {func.__name__}")
        return func(*args, **kwargs)
    return wrapper


# Constants
MAX_TOKENS_PER_CHUNK = config.max_len_chunk * 2  # 2x chunk size for translation overhead


# =============================================================================
# Dual-LLM Translation Pipeline
# =============================================================================

def _use_sys_not_promt(role: 'LLMRole', override: Optional[bool] = None) -> bool:
    """Whether this call merges the system prompt into the user turn: the
    per-call answer of a stage that knows its model wins, else the config flag
    of the role."""
    if override is not None:
        return override
    if role == LLMRole.TRANSLATE:
        return config.sys_not_promt_translate
    return config.sys_not_promt_proofread


def _json_mode_disabled(role: 'LLMRole') -> bool:
    """The config flag that keeps a local model out of JSON mode."""
    if role == LLMRole.TRANSLATE:
        return config.disable_json_mode_translate
    return config.disable_json_mode_proofread


def _build_messages(system_prompt: str, user_prompt: str, merged: bool) -> list:
    """The messages of the request: one merged user turn, or system and user
    turns of their own."""
    if merged and system_prompt:
        return [{"role": "user", "content": f"{system_prompt}\n\n{user_prompt}"}]
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": user_prompt})
    return messages


def _logged_prompts(system_prompt: str, user_prompt: str, merged: bool) -> tuple:
    """(system, user) as the run log shows them: a merged-away system prompt is
    logged together with the user one."""
    if not merged:
        return system_prompt, user_prompt
    return "", (f"{system_prompt}\n\n{user_prompt}" if system_prompt else user_prompt)


def _log_response_structure(role: 'LLMRole', response) -> None:
    """The debug dump of one answer: its shape, the content type and length,
    the reasoning, the usage details and the tool calls."""
    if not config.debug:
        return
    try:
        logger.debug(f"LLM Raw Response [{role.value}]: choices={len(response.choices)}, model={response.model}")
        if not response.choices:
            return
        msg = response.choices[0].message
        content_type = type(msg.content).__name__ if msg else 'no message'
        content_len = len(msg.content) if msg and msg.content else 0
        content_is_none = msg.content is None if msg else True
        logger.debug(f"  message.content: type={content_type}, len={content_len}, is_none={content_is_none}")
        # Log reasoning tokens if present (gemma4 thinking mode)
        if hasattr(msg, 'reasoning') and msg.reasoning:
            logger.debug(f"  message.reasoning: {len(msg.reasoning)} chars (thinking mode detected!)")
        if hasattr(response, 'usage') and response.usage:
            # Check for separate reasoning/completion tokens
            if hasattr(response.usage, 'completion_tokens_details'):
                details = response.usage.completion_tokens_details
                if details:
                    logger.debug(f"  completion_tokens_details: {details}")
        if hasattr(msg, 'tool_calls') and msg.tool_calls:
            logger.debug(f"  tool_calls={msg.tool_calls}")
    except Exception as e:
        logger.debug(f"Error logging response: {e}")


def _usage_tokens(response, role: 'LLMRole', result, track: bool) -> tuple:
    """(total, input, output) tokens of the answer; zero when the caller asked
    not to track them or the answer carries no usage."""
    if not (track and hasattr(response, 'usage') and response.usage):
        if config.debug:
            logger.debug(f"LLM Response [{role.value}]: {len(result) if result else 0} chars")
        return 0, 0, 0
    tokens_used = response.usage.total_tokens or 0
    tokens_input = response.usage.prompt_tokens or 0
    tokens_output = response.usage.completion_tokens or 0
    if config.debug:
        logger.debug(f"LLM Response [{role.value}]: {len(result) if result else 0} chars, {tokens_used} tokens")
    return tokens_used, tokens_input, tokens_output


class LLMService:
    """Service for LLM interactions with role-based client selection."""
    
    def __init__(self):
        import openai
        
        # Translate LLM client (Hunyuan for translation)
        self._translate_client = openai.OpenAI(
            api_key=config.api_key_translate,
            base_url=config.base_url_translate,
            timeout=config.timeout_translate
        )
        
        # Proofread LLM client (Instruction-based for quality/style)
        self._proofread_client = openai.OpenAI(
            api_key=config.api_key_proofread,
            base_url=config.base_url_proofread,
            timeout=config.timeout_proofread
        )
        
        # Images client (separate)
        self._images_client = openai.OpenAI(
            api_key=config.api_key_images,
            base_url=config.base_url_images,
            timeout=config.timeout_images
        )
    
    def get_client(self, role: LLMRole):
        """Get appropriate client based on LLM role."""
        if role == LLMRole.TRANSLATE:
            return self._translate_client, config.model_translate, config.temp_translate
        else:
            return self._proofread_client, config.model_proofread, config.temp_proofread
    
    def get_temperature_for_stage(self, stage: TranslationStage, role: LLMRole) -> float:
        """
        Get temperature for specific pipeline stage.
        
        Stage-specific temperatures provide better quality than single temperature:
        - INITIAL: Low temp (0.01) for consistent translation
        - REFLECTION: Medium temp (0.4) for creative analysis
        - IMPROVE: Medium temp (0.4) for flexible editing
        - FINAL_EDIT: Low temp (0.15) for precise proofreading
        - SYNOPSIS: Low temp (0.15) for accurate summary
        
        Args:
            stage: TranslationStage enum
            role: LLMRole (TRANSLATE or PROOFREAD)
            
        Returns:
            Temperature value for the stage
        """
        if stage == TranslationStage.INITIAL:
            return config.temp_initial
        elif stage == TranslationStage.REFLECTION:
            return config.temp_reflection
        elif stage == TranslationStage.IMPROVE:
            return config.temp_improve
        elif stage == TranslationStage.FINAL:
            return config.temp_final_edit
        elif stage == TranslationStage.SYNOPSIS:
            return config.temp_synopsis
        else:
            # Fallback to role-based default
            if role == LLMRole.TRANSLATE:
                return config.temp_translate
            else:
                return config.temp_proofread
    
    def _call_target(self, role: 'LLMRole', stage: Optional['TranslationStage'],
                     temperature: Optional[float]) -> tuple:
        """(client, model, temperature) of this call: the temperature of the
        stage when one is given, else the role default; an explicit temperature
        (the smart retry of an empty answer) wins over both."""
        client, model, temp = self.get_client(role)
        if stage is not None:
            temp = self.get_temperature_for_stage(stage, role)
        if temperature is not None:
            temp = temperature
        return client, model, temp

    @staticmethod
    def _request_with_retries(client, comp_kwargs: dict, role: 'LLMRole',
                              model: str) -> tuple:
        """(response, comp_kwargs) of the one request: a network or rate-limit
        error is repeated after the exponential backoff (2, 4, 8 s, capped
        at 30)."""
        max_retries = 3
        for attempt in range(max_retries):
            try:
                return client.chat.completions.create(**comp_kwargs), comp_kwargs
            except Exception as e:
                if attempt == max_retries - 1:
                    raise
                wait = min(2 ** attempt * 2, 30)
                logger.warning(f"API error (attempt {attempt+1}/{max_retries}): {e}. Retrying in {wait}s")
                time.sleep(wait)

    def _empty_response(self, role: 'LLMRole', user_prompt: str, system_prompt: str,
                        result, tokens_used: int, temp: float, max_tokens: int,
                        json_mode: bool, stage: Optional['TranslationStage'], retry_count: int,
                        track_tokens: bool, allow_empty: bool,
                        use_sys_not_promt: bool) -> tuple:
        """The answer of an empty response: accepted when the stage allows it,
        else a smart retry with a lower temperature and an enhanced instruction
        (JSON mode off on the final retry, no system turn for a model that has
        none), at most 2 retries."""
        if allow_empty:
            # For stages where empty response is acceptable (e.g., synopsis)
            logger.debug(f"Empty response for [{role.value}] - continuing (allow_empty=True)")
            return result or "", tokens_used

        logger.error(f"ERROR - Ответ 0 [{role.value}]: LLM returned empty response (retry {retry_count + 1}/2)")
        if retry_count >= 2:  # Max 2 retries
            logger.error(f"Max retries exceeded for [{role.value}], returning empty result")
            return result, tokens_used

        # Smart retry: modify parameters
        enhanced_temp = temp * (0.5 ** (retry_count + 1))  # Lower temp
        enhanced_system = system_prompt + "\nIMPORTANT: If you cannot translate, return the original text unchanged."

        # For JSON mode, add specific fallback instruction
        retry_json_mode = json_mode
        if json_mode:
            enhanced_system += '\nIf no translation, return: {"translation": "ORIGINAL_TEXT"}'

        # FIX #3: On the final retry (retry_count >= 1), disable JSON mode and thinking
        # to maximize chance of getting ANY response content.
        if retry_count >= 1:
            retry_json_mode = False
            logger.debug(f"Final retry [{role.value}]: JSON mode DISABLED for max compatibility")

        logger.debug(f"Smart retry {retry_count + 1}: temp={enhanced_temp:.4f}, enhanced_prompt=True, json_mode={retry_json_mode}")

        # Small delay before retry
        time.sleep(0.5)
        retry_result, retry_tokens = self.complete(
            role=role,
            system_prompt=enhanced_system,  # Use enhanced system prompt
            user_prompt=user_prompt,
            max_tokens=max_tokens,
            json_mode=retry_json_mode,
            stage=stage,
            retry_count=retry_count + 1,
            track_tokens=track_tokens,
            allow_empty=allow_empty,
            temperature=enhanced_temp,  # Pass modified temperature
            # the resolved value, not None: a retry of a call the model was
            # given in one message must not answer with a system turn the
            # model has no trained place for
            sys_not_promt=use_sys_not_promt
        )

        # Add retry tokens to metrics
        if retry_tokens > 0:
            metrics.log_retry(retry_tokens, f"Empty response retry [{role.value}]")
        return retry_result, retry_tokens

    def complete(
        self,
        role: LLMRole,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 8192,
        json_mode: bool = False,
        stage: TranslationStage = None,  # NEW: for stage-specific temperature
        retry_count: int = 0,  # NEW: retry counter for empty responses
        track_tokens: bool = True,  # NEW: extract token usage from response
        allow_empty: bool = False,  # NEW: if True, don't retry on empty response (for synopsis)
        temperature: float = None,  # NEW: override temperature for smart retry
        force_json_mode: bool = False,  # NEW: force JSON mode ignoring config disable
        reasoning_budget: int = None,  # NEW: disable reasoning for vocabulary requests
        chat_template_kwargs: dict = None,  # NEW: additional chat template kwargs
        # NEW (#204): one call's answer to "does this model read a system turn at
        # all", overriding S_PROMT_* for the stage that asks. None = the config
        # flag, which stays the only decision for every other call.
        sys_not_promt: bool = None
    ) -> tuple:
        """
        Execute LLM completion with role-appropriate client.
        
        Handles sys_not_promt mode for models that don't support system prompts:
        - Gemma 2/3: System prompt merged into user prompt
        - Mistral, Llama 3.x: System prompt sent separately
        
        NEW: Automatic retry on empty response (max 2 retries).
        NEW: Configurable JSON mode disable for local LLMs.
        NEW: Returns token usage from API response.
        NEW: reasoning_budget and chat_template_kwargs for vocabulary requests.
        
        Args:
            role: LLMRole.TRANSLATE or LLMRole.PROOFREAD
            system_prompt: System instruction (may be merged with user_prompt)
            user_prompt: User message content
            max_tokens: Maximum tokens to generate
            json_mode: Enable JSON response format
            stage: TranslationStage for temperature selection (optional)
            retry_count: Internal retry counter (do not set manually)
            track_tokens: Whether to extract token usage from response
            allow_empty: If True, accept empty response without retry (for synopsis stage)
            reasoning_budget: Set to 0 to disable reasoning (for vocabulary requests)
            chat_template_kwargs: Additional kwargs for chat template (e.g., {"enable_thinking": false})
            
        Returns:
            Tuple of (generated_text, tokens_used)
        """
        # Start timing for LLM call logging
        call_start_time = time.time()
        
        client, model, temp = self._call_target(role, stage, temperature)
        
        # Models that DON'T support system prompts (Gemma 2/3) take the system
        # prompt merged into the user turn: config.sys_not_promt_translate /
        # config.sys_not_promt_proofread, or the per-call answer of a stage that
        # knows its model (the native Hy-MT arm of #204).
        use_sys_not_promt = _use_sys_not_promt(role, sys_not_promt)
        
        # Check if JSON mode should be disabled for this role (for local LLMs)
        # But allow force_json_mode to override (for vocabulary translation)
        disable_json = _json_mode_disabled(role)
        
        # force_json_mode passed as parameter (not from kwargs)
        if disable_json and json_mode and not force_json_mode:
            json_mode = False
            if config.debug:
                logger.debug(f"JSON mode disabled for {role.value} LLM via config")
        
        messages = _build_messages(system_prompt, user_prompt, use_sys_not_promt)
        
        comp_kwargs = {
            "model": model,
            "temperature": temp,
            "max_tokens": max_tokens,
            "messages": messages
        }
        
        # Add reasoning_budget if specified
        if reasoning_budget is not None:
            comp_kwargs["reasoning_budget"] = reasoning_budget
            
        if json_mode:
            comp_kwargs["response_format"] = {"type": "json_object"}
        
        # FIX: Disable thinking mode for local LLMs (gemma4, qwen3) when nothink config is True.
        # chat_template_kwargs is a llama.cpp-specific parameter, NOT a standard OpenAI API param.
        # The OpenAI Python SDK rejects unknown kwargs, so we must pass it via extra_body.
        nothink_enabled = False
        if role == LLMRole.TRANSLATE and config.nothink_translate:
            nothink_enabled = True
        elif role == LLMRole.PROOFREAD and config.nothink_proofread:
            nothink_enabled = True
        
        # If explicit chat_template_kwargs was passed, use it
        if chat_template_kwargs is not None:
            comp_kwargs["extra_body"] = {"chat_template_kwargs": chat_template_kwargs}
        elif nothink_enabled:
            comp_kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
            if config.debug:
                logger.debug(f"Thinking mode DISABLED for [{role.value}] via nothink config (extra_body)")
        
        if config.debug:
            logger.debug(f"LLM Request [{role.value}]: {model}, {len(user_prompt)} chars, temp={temp:.2f}, sys_not_promt={use_sys_not_promt}, json_mode={json_mode}")
        
        # Store prompts for logging (before potential merge)
        log_system_prompt, log_user_prompt = _logged_prompts(system_prompt, user_prompt,
                                                             use_sys_not_promt)
        
        # Exponential backoff for API errors (network, rate limits, etc.)
        response, comp_kwargs = self._request_with_retries(client, comp_kwargs, role, model)
        
        # Debug: log full response structure
        _log_response_structure(role, response)
        
        _choice = response.choices[0]
        # C12: truncated response must fail loudly, not produce partial translation
        if getattr(_choice, 'finish_reason', None) == 'length':
            raise TruncatedResponseError(
                "LLM response was truncated (finish_reason='length'). "
                "Usually the model looped on this input; the chunk will be split."
            )
        result = _choice.message.content
        
        # Extract token usage from response
        tokens_used, tokens_input, tokens_output = _usage_tokens(response, role, result,
                                                                 track_tokens)
        
        # Log LLM call if not a retry (avoid duplicate logs)
        if retry_count == 0 and config.llm_logging_enabled:
            duration_ms = int((time.time() - call_start_time) * 1000)
            stage_name = stage.value if stage else "unknown"
            log_llm_call(
                stage=stage_name,
                role=role.value,
                model=model,
                temperature=temp,
                duration_ms=duration_ms,
                tokens_input=tokens_input,
                tokens_output=tokens_output,
                tokens_total=tokens_used,
                prompt_system=log_system_prompt,
                prompt_user=log_user_prompt,
                response=result or ""
            )
        
        # Check for empty response and retry (unless allow_empty is True)
        # Log warning if tokens > 0 but result is empty (indicates LLM issue)
        if (not result or len(result.strip()) == 0) and tokens_used > 0:
            logger.warning(f"⚠️ EMPTY RESPONSE [{role.value}]: LLM returned {tokens_used} tokens but result=None/empty")
        
        if not result or len(result.strip()) == 0:
            return self._empty_response(role, user_prompt, system_prompt, result, tokens_used,
                                        temp, max_tokens, json_mode, stage, retry_count,
                                        track_tokens, allow_empty, use_sys_not_promt)

        return result, tokens_used


# Global LLM service instance (for pipeline - returns tuple)
llm_service = LLMService()


def _initial_user_prompt(context: 'TranslationContext', json_mode: bool, hy_native: bool) -> str:
    """The user turn of the INITIAL stage: the JSON contract, the FB2 xml one
    (markup must survive), the Hy-MT3 native one (glossary as `X translates to
    Y` lines, languages by full name) or the plain text one."""
    if json_mode:
        json_input = json.dumps({
            "source": context.source_text,
            "source_lang": context.source_lang,
            "target_lang": context.target_lang,
            "country": context.country,
            "vocabulary": context.vocab_dict or {},
            "synopsis": context.outline_text or ""
        }, ensure_ascii=False)
        return config.get_prompt(
            "initial_translation_json", "user_text",
            json_input=json_input
        )
    if context.style == "xml":
        # Format vocab for prompt: prefer vocab_entries, fallback to vocab_dict
        vocab_str = _format_vocab_for_prompt(
            vocab_dict=context.vocab_dict,
            vocab_entries=context.vocab_entries
        )
        return config.get_prompt(
            "initial_translation", "user_xml",
            source_lang=context.source_lang,
            target_lang=context.target_lang,
            outline_text=context.outline_text,
            vocab_dict=vocab_str,
            source_text=context.source_text
        )
    if hy_native:
        # Hy-MT3 native contract (#204 follow-up): the glossary goes in as
        # `X translates to Y` lines under the prompt's reference header,
        # the languages as full names — served aliases (hy-mt3-30b-a3b)
        # reach this branch too, not only MODEL_TRANSLATE=Hunyuan.
        vocab_str = _format_hy_mt3(
            vocab_dict=context.vocab_dict,
            vocab_entries=context.vocab_entries
        )
        return config.get_prompt(
            "initial_translation", "user_hunyuan",
            source_lang=_hy_mt3_lang(context.source_lang),
            target_lang=_hy_mt3_lang(context.target_lang),
            outline_text=context.outline_text,
            vocab_dict=vocab_str,
            source_text=context.source_text
        )
    # Format vocab for prompt: prefer vocab_entries, fallback to vocab_dict
    vocab_str = _format_vocab_for_prompt(
        vocab_dict=context.vocab_dict,
        vocab_entries=context.vocab_entries
    )
    return config.get_prompt(
        "initial_translation", "user_text",
        source_lang=context.source_lang,
        target_lang=context.target_lang,
        outline_text=context.outline_text,
        vocab_dict=vocab_str,
        source_text=context.source_text
    )


def _retry_empty_initial(system_prompt: str, user_prompt: str, hy_native: bool) -> tuple:
    """(text, tokens) of the one retry of an answer that went empty after the
    wrapper tags were stripped."""
    logger.error("Text became empty after remove_tags, retrying...")
    retry_text, retry_tokens = llm_service.complete(
        role=LLMRole.TRANSLATE,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        max_tokens=MAX_TOKENS_PER_CHUNK,
        stage=TranslationStage.INITIAL,
        sys_not_promt=True if hy_native else None
    )
    text = remove_tags_with_check(retry_text, "initial_translation_retry", LLMRole.TRANSLATE)
    if retry_tokens > 0:
        metrics.log_retry(retry_tokens, "Empty after remove_tags retry [initial]")
    return text, retry_tokens


def _retry_wrong_language(text: str, system_prompt: str, user_prompt: str, hy_native: bool,
                          context: 'TranslationContext') -> tuple:
    """(text, tokens) of the one retry of an answer written in the source
    language: the retry replaces the first answer only when it is closer to a
    translation (fewer of the source's words)."""
    logger.error("Translation returned in wrong language! Retrying...")
    # Retry once with stronger instruction
    user_prompt = (f"Translate into {context.target_lang} only; do not output "
                   f"{context.source_lang} text.\n\n{user_prompt}")
    retry_text, retry_tokens = llm_service.complete(
        role=LLMRole.TRANSLATE,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        max_tokens=MAX_TOKENS_PER_CHUNK,
        stage=TranslationStage.INITIAL,
        sys_not_promt=True if hy_native else None
    )
    retry_text = remove_tags_with_check(retry_text, "initial_translation_retry", LLMRole.TRANSLATE)
    metrics.log_language_mismatch(retry_tokens)
    # The check can be wrong on a short chunk full of shared words:
    # the retry replaces the first answer only when it is closer to
    # a translation (fewer of the source's words)
    first = _source_word_share(text, context.source_text) or 0.0
    retried = _source_word_share(retry_text, context.source_text) or 0.0
    if retry_text and retried < first:
        return retry_text, retry_tokens
    logger.warning("Retry is not more translated than the first answer; keeping the first")
    return text, retry_tokens


class TranslationPipeline:
    """Main translation pipeline implementing dual-LLM workflow."""
    
    def __init__(self):
        # Prompts are loaded from prompts.json via config.get_prompt()
        pass
    
    @log_entry
    def initial_translation(self, context: TranslationContext) -> TranslationResult:
        """Stage 1: Translate LLM."""
        # Replace dictionary words in source_text BEFORE translation
        # This ensures LLM sees translated terms in context
        # Stages 2-4 will see original source_text (no substitution) for quality verification
        if context.vocab_dict:
            context = dataclasses.replace(
                context,
                source_text=replace_vocab_in_text(
                    context.source_text,
                    context.vocab_dict,
                    xml=context.style == 'xml',
                    target_lang=context.target_lang
                )
            )
        
        # Handle empty or very short input
        if not context.source_text or len(context.source_text.strip()) < 2:
            return TranslationResult(
                stage=TranslationStage.INITIAL,
                llm_role=LLMRole.TRANSLATE,
                text="",
                metadata={"prompt_style": context.style, "skipped": "empty_input"}
            )
        
        # The native Hy-MT contract (#204) is chosen BEFORE the JSON branch, and
        # only for this stage. An MT-specialised model is trained on an
        # instruction that stands in its user turn, while JSON_MODE=true (the
        # default) put every INITIAL call of every Hy-MT run into the generic
        # JSON prompt — so the native branch never ran.
        #
        # `style == 'xml'` keeps its branch: that prompt is the FB2 contract about
        # tags surviving, and no vendor template of a translation model carries it.
        # One source of truth: the stage asks initial_prompt_arm() instead of
        # re-deriving the routing, so any artifact quoting it cannot disagree.
        arm = initial_prompt_arm(context.style)
        hy_native = arm == 'hy-native'
        json_mode = arm == 'json'
        note_initial_prompt(arm)

        user_prompt = _initial_user_prompt(context, json_mode, hy_native)

        # Use initial_translation_json category when json_mode is enabled
        prompt_category = "initial_translation_json" if json_mode else "initial_translation"
        system_prompt = config.get_prompt(prompt_category, "system")
        
        text, tokens_used = llm_service.complete(
            role=LLMRole.TRANSLATE,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=MAX_TOKENS_PER_CHUNK,
            stage=TranslationStage.INITIAL,  # Stage-specific temperature
            json_mode=json_mode,
            # the native arm of #204: Hy-MT3 has no trained system turn, so the
            # rules of `initial_translation.system` go in the user message,
            # where the model was trained to read them
            sys_not_promt=True if hy_native else None
        )
        
        text = remove_tags_with_check(text, "initial_translation", LLMRole.TRANSLATE)
        
        # Retry if text became empty after remove_tags
        if not text or len(text.strip()) == 0:
            text, retry_tokens = _retry_empty_initial(system_prompt, user_prompt, hy_native)
            tokens_used += retry_tokens

        # Check if translation is in correct language (detect if LLM returned source language)
        if _detect_language_mismatch(text, context.target_lang, context.source_text):
            text, retry_tokens = _retry_wrong_language(text, system_prompt, user_prompt, hy_native,
                                                      context)
            tokens_used += retry_tokens

        return TranslationResult(
            stage=TranslationStage.INITIAL,
            llm_role=LLMRole.TRANSLATE,
            text=text,
            metadata={"prompt_style": context.style},
            tokens_used=tokens_used
        )
    
    @log_entry
    def generate_synopsis(self, context: TranslationContext, translation: str) -> TranslationResult:
        """Stage 5: Generate synopsis from FINAL translation using translate LLM.
        
        If translation is too short (< 200 chars), skip LLM call and return empty synopsis.
        """
        # Skip synopsis generation for short translations
        MIN_SYNOPSIS_LENGTH = 200
        if len(translation) < MIN_SYNOPSIS_LENGTH:
            logger.debug(f"[synopsis] Skipping: translation too short ({len(translation)} < {MIN_SYNOPSIS_LENGTH} chars)")
            return TranslationResult(
                stage=TranslationStage.SYNOPSIS,
                llm_role=LLMRole.PROOFREAD,
                text="",
                tokens_used=0
            )
        
        # The SYNOPSIS stage runs on the translate slot, so the Hy-MT3 native
        # contract of #204 applies here too: glossary lines as "X translates
        # to Y", the language by its full name — a code breaks Hy-MT3 output.
        _hy = _is_hy_mt_model(config.model_translate)
        prompt_key = "user_hunyuan" if _hy else "user"
        user_prompt = config.get_prompt(
            "synopsis", prompt_key,
            target_lang=_hy_mt3_lang(context.target_lang) if _hy else context.target_lang,
            source_text=context.source_text,
            final_translation=translation,
            characters_block=build_synopsis_characters(context.vocab_entries, translation),
            glossary_block=build_synopsis_glossary(context.vocab_entries, native=_hy),
            dictionary_rules=config.get_prompt("synopsis", "dictionary_rules")
        )
        system_prompt = config.get_prompt("synopsis", "system")
        
        text, tokens_used = llm_service.complete(
            role=LLMRole.TRANSLATE,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=MAX_TOKENS_PER_CHUNK,
            stage=TranslationStage.SYNOPSIS,
            allow_empty=True  # Synopsis can be empty - no retry needed
        )
        
        # Cut the <genders>/<terms> blocks out before tag cleanup, which could
        # otherwise pick a block's content as "the" answer instead of the synopsis.
        text, candidates = extract_dictionary_candidates(text, context.source_text, context.source_lang)
        if candidates:
            logger.info(f"[synopsis] Dictionary candidates reported: {len(candidates)}")

        text = remove_tags_with_check(text, "generate_synopsis", LLMRole.TRANSLATE)

        # Synopsis can be empty - pipeline continues without it
        if not text or len(text.strip()) == 0:
            logger.warning("WARNING [synopsis]: Empty synopsis returned, continuing without synopsis")
            text = ""

        return TranslationResult(
            stage=TranslationStage.SYNOPSIS,
            llm_role=LLMRole.TRANSLATE,
            text=text,
            metadata={"dictionary_candidates": candidates},
            tokens_used=tokens_used
        )
    
    @log_entry
    def reflection(self, context: TranslationContext, translation: str) -> TranslationResult:
        """
        Stage 2: proofread LLM reflection.
        Returns ONLY numbered suggestions/improvements (not translation).
        
        Note: Uses vocab_dict to verify terminology consistency.
        """
        # JSON mode: prepare structured JSON input
        json_mode = config.json_mode
        if json_mode:
            json_input = json.dumps({
                "source": context.source_text,
                "translation": translation,
                "source_lang": context.source_lang,
                "target_lang": context.target_lang,
                "country": context.country,
                "vocabulary": context.vocab_dict or {}
            }, ensure_ascii=False)
            
            user_prompt = config.get_prompt(
                "reflection_json", "user_text",
                json_input=json_input
            )
            system_prompt = config.get_prompt("reflection_json", "system",
                target_lang=context.target_lang,
                country=context.country
            )
        else:
            # Format vocab for prompt: prefer vocab_entries, fallback to vocab_dict
            vocab_str = _format_vocab_for_prompt(
                vocab_dict=context.vocab_dict,
                vocab_entries=context.vocab_entries
            )
            user_prompt = config.get_prompt(
                "reflection", f"user_{context.style}",
                source_lang=context.source_lang,
                target_lang=context.target_lang,
                source_text=context.source_text,
                translation=translation,
                country=context.country,
                vocab_dict=vocab_str
            )
            system_prompt = config.get_prompt("reflection", "system",
                target_lang=context.target_lang,
                country=context.country
            )
        
        text, tokens_used = llm_service.complete(
            role=LLMRole.PROOFREAD,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=MAX_TOKENS_PER_CHUNK,
            stage=TranslationStage.REFLECTION,
            json_mode=json_mode
        )
        
        return TranslationResult(
            stage=TranslationStage.REFLECTION,
            llm_role=LLMRole.PROOFREAD,
            text=text,
            metadata={"stage": "reflection", "output_type": "suggestions_only", "vocabulary_checked": True},
            tokens_used=tokens_used
        )
    
    @log_entry
    def improve_translation(self, context: TranslationContext, translation: str, reflection: str) -> TranslationResult:
        """Stage 3: Apply reflection suggestions to improve translation."""
        # JSON mode: prepare structured JSON input
        json_mode = config.json_mode
        if json_mode:
            # Convert reflection to list if it's a string
            suggestions = reflection.split('\n') if isinstance(reflection, str) else reflection
            json_input = json.dumps({
                "translation": translation,
                "suggestions": suggestions,
                "target_lang": context.target_lang,
                "country": context.country,
                "vocabulary": context.vocab_dict or {}
            }, ensure_ascii=False)
            
            user_prompt = config.get_prompt(
                "improve_json", "user_text",
                json_input=json_input
            )
            system_prompt = config.get_prompt("improve_json", "system",
                target_lang=context.target_lang,
                country=context.country
            )
        else:
            # Format vocab for prompt: prefer vocab_entries, fallback to vocab_dict
            vocab_str = _format_vocab_for_prompt(
                vocab_dict=context.vocab_dict,
                vocab_entries=context.vocab_entries
            )
            user_prompt = config.get_prompt(
                "improve", f"user_{context.style}",
                target_lang=context.target_lang,
                country=context.country,
                translation=translation,
                reflection=reflection,
                vocab_dict=vocab_str
            )
            system_prompt = config.get_prompt("improve", "system",
                target_lang=context.target_lang,
                country=context.country
            )
        
        text, tokens_used = llm_service.complete(
            role=LLMRole.PROOFREAD,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=MAX_TOKENS_PER_CHUNK,
            stage=TranslationStage.IMPROVE,
            json_mode=json_mode
        )
        
        text = remove_tags_with_check(text, "improve_translation", LLMRole.PROOFREAD)
        
        # Retry if text became empty after remove_tags
        if (not text or len(text.strip()) == 0) and tokens_used > 0:
            logger.error(f"Text became empty after remove_tags (used {tokens_used} tokens), retrying...")
            retry_text, retry_tokens = llm_service.complete(
                role=LLMRole.PROOFREAD,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                max_tokens=MAX_TOKENS_PER_CHUNK,
                stage=TranslationStage.IMPROVE,
                json_mode=json_mode
            )
            text = remove_tags_with_check(retry_text, "improve_translation_retry", LLMRole.PROOFREAD)
            tokens_used += retry_tokens
            if retry_tokens > 0:
                metrics.log_retry(retry_tokens, "Empty after remove_tags retry [improve]")
        
        return TranslationResult(
            stage=TranslationStage.IMPROVE,
            llm_role=LLMRole.PROOFREAD,
            text=text,
            tokens_used=tokens_used
        )
    
    @log_entry
    def final_edit(self, context: TranslationContext, translation: str) -> TranslationResult:
        """
        Stage 4: Final editing/proofreading - fix grammar, style, XML tags.
        Receives ONLY the improved translation (no original/vocabulary).
        """
        # JSON mode: prepare structured JSON input
        json_mode = config.json_mode
        if json_mode:
            json_input = json.dumps({
                "translation": translation,
                "target_lang": context.target_lang,
                "country": context.country
            }, ensure_ascii=False)
            
            user_prompt = config.get_prompt(
                "editor_json", "user_text",
                json_input=json_input
            )
            system_prompt = config.get_prompt("editor_json", "system",
                target_lang=context.target_lang,
                country=context.country
            )
        else:
            user_prompt = config.get_prompt(
                "editor", f"user_{context.style}",
                target_lang=context.target_lang,
                country=context.country,
                translation=translation
            )
            system_prompt = config.get_prompt("editor", "system",
                target_lang=context.target_lang,
                country=context.country
            )
        
        text, tokens_used = llm_service.complete(
            role=LLMRole.PROOFREAD,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=MAX_TOKENS_PER_CHUNK,
            stage=TranslationStage.FINAL,
            json_mode=json_mode
        )
        
        text = remove_tags_with_check(text, "final_edit", LLMRole.PROOFREAD)
        
        # Post-process <p> tags (validate balance or auto-structure). Skipped
        # for FB2 ("xml" style): it appends missing </p> at the end of the
        # chunk and wraps poems in <p>; the classic pipeline rebalances
        # translated chunks locally (fb2_structure.repair_fragment) instead.
        # markdown=True: the Calibre pipeline translates a Markdown stream,
        # where a missing <p> is normal. Wrapping it in <p> turned every ATX
        # heading into paragraph text, so pandoc emitted no <h*>, the EPUB TOC
        # collapsed to one navPoint and chapter titles became
        # "<title>Unknown</title>" (RC-1, rv-001). Do NOT switch
        # context.style to 'xml' instead: get_prompt(f"user_{style}") would
        # then pick the XML prompts for the whole Calibre path.
        if context.style != 'xml':
            text = post_process_p_tags(text, markdown=True)
        
        # Retry if text became empty after remove_tags
        if (not text or len(text.strip()) == 0) and tokens_used > 0:
            logger.error(f"Text became empty after remove_tags (used {tokens_used} tokens), retrying...")
            retry_text, retry_tokens = llm_service.complete(
                role=LLMRole.PROOFREAD,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                max_tokens=MAX_TOKENS_PER_CHUNK,
                stage=TranslationStage.FINAL,
                json_mode=json_mode
            )
            text = remove_tags_with_check(retry_text, "final_edit_retry", LLMRole.PROOFREAD)
            tokens_used += retry_tokens
            if retry_tokens > 0:
                metrics.log_retry(retry_tokens, "Empty after remove_tags retry [final]")
        
        return TranslationResult(
            stage=TranslationStage.FINAL,
            llm_role=LLMRole.PROOFREAD,
            text=text,
            metadata={"stage": "final_edit", "compared_with_original": True, "vocabulary_used": True},
            tokens_used=tokens_used
        )
    
    def execute(self, source_lang: str, target_lang: str, source_text: str,
                outline_text: str, vocab_dict: dict, vocab_entries: list = None,
                country: str = "", style: str = "text", fast_mode: bool = False) -> PipelineState:
        """
        Execute the complete translation pipeline.
        
        UPDATED ORDER (5 stages):
        1. INITIAL - translate LLM
        2. REFLECTION - proofread LLM quality review (NO vocab_dict)
        3. IMPROVE - Apply reflection suggestions
        4. FINAL_EDIT - Final proofreading WITH vocabulary (UPDATED)
        5. SYNOPSIS - Create summary from final translation
        """
        context = TranslationContext(
            source_lang=source_lang,
            target_lang=target_lang,
            source_text=source_text,
            outline_text=outline_text,
            vocab_dict=vocab_dict,
            vocab_entries=vocab_entries or [],
            country=country,
            style=style
        )
        
        state = PipelineState(context=context)
        state.start_time = time.time()
        
        # Stage 1: Initial Translation (translate LLM)
        initial_result = self.initial_translation(context)
        state.add_result(initial_result)
        
        if fast_mode:
            # Fast path: skip reflection/improve/final_edit, return initial translation
            final_result = TranslationResult(
                stage=TranslationStage.FINAL,
                llm_role=LLMRole.TRANSLATE,
                text=initial_result.text,
                metadata={"fast_mode": True, "applied_reflection": False}
            )
            state.add_result(final_result)
            
            # Even in fast mode, generate synopsis from final translation
            synopsis_result = self.generate_synopsis(context, final_result.text)
            state.add_result(synopsis_result)
        else:
            # PARALLEL_STAGES=2: the synopsis comes from the draft, so the next
            # chunk can start its translate stages while this one is proofread
            slot = current_slot()
            if slot is not None:
                synopsis_result = self.generate_synopsis(context, initial_result.text)
                state.add_result(synopsis_result)
                slot.draft_ready(synopsis_result.text, initial_result.text,
                                 synopsis_result.metadata.get("dictionary_candidates", []))
                slot.enter_proofread()

            # Stage 2: Reflection (proofread LLM) - NO vocab_dict
            reflection_result = self.reflection(context, initial_result.text)
            state.add_result(reflection_result)
            
            # Stage 3: Improve (proofread LLM)
            improve_result = self.improve_translation(
                context, initial_result.text, reflection_result.text
            )
            state.add_result(improve_result)
            
            # Stage 4: Final Edit (proofread LLM) - WITH vocab_dict
            final_edit_result = self.final_edit(context, improve_result.text)
            state.add_result(final_edit_result)
            
            # Stage 5: Synopsis (translate LLM) - from final translation
            # (already done from the draft when the stages are pipelined)
            if slot is None:
                synopsis_result = self.generate_synopsis(context, final_edit_result.text)
                state.add_result(synopsis_result)
            
            final_result = TranslationResult(
                stage=TranslationStage.FINAL,
                llm_role=LLMRole.PROOFREAD,
                text=final_edit_result.text,
                metadata={"fast_mode": False, "applied_reflection": True, "final_edit": True}
            )
            state.add_result(final_result)
        
        return state


# Global pipeline instance
_pipeline = TranslationPipeline()


# =============================================================================
# Length Validation (Rechunking Support)
# =============================================================================

MIN_CHUNK_SIZE = 2000  # Minimum chunk size for rechunking
MAX_DEPTH = 3  # Maximum recursion depth
MAX_LLM_CALLS_PER_CHUNK = 15  # Cap total LLM calls per chunk (prevents exponential blowup)


class LengthCalibration:
    """
    Expected target/source length ratio, learned from this book's own chunks.

    Character counts differ a lot between languages (a Korean chunk becomes
    roughly twice as long in Russian, Chinese even more), so the length check
    compares against the median ratio of already accepted chunks instead of
    assuming 1:1. Until WARMUP chunks are collected only gross failures
    (outside WARMUP_RANGE) are rejected.
    """
    WARMUP = 3
    WARMUP_RANGE = (0.25, 5.0)

    def __init__(self):
        self.ratios: List[float] = []

    def reset(self):
        self.ratios.clear()

    def record(self, source_len: int, target_len: int):
        # Short chunks (headings, single lines) have noisy ratios
        if source_len >= MIN_CHUNK_SIZE and target_len > 0:
            self.ratios.append(target_len / source_len)

    def expected_ratio(self) -> Optional[float]:
        if len(self.ratios) < self.WARMUP:
            return None
        ordered = sorted(self.ratios)
        mid = len(ordered) // 2
        return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


length_calibration = LengthCalibration()


def validate_translation_length(source_text: str, translated_text: str,
                                 stage_name: str = "") -> tuple:
    """
    Validate translation length and determine if rechunking is needed.

    Args:
        source_text: Original source text
        translated_text: Translated text
        stage_name: Name of pipeline stage (for logging)

    Returns:
        Tuple of (is_valid: bool, percent_diff: float, should_split: bool)
        percent_diff is the deviation from the expected (calibrated) length.
    """
    source_len = len(source_text)
    target_len = len(translated_text)

    if source_len == 0:
        return True, 0.0, False

    ratio = target_len / source_len
    expected = length_calibration.expected_ratio()
    if expected is None:
        low, high = LengthCalibration.WARMUP_RANGE
        percent_diff = abs(target_len - source_len) / source_len * 100
        out_of_range = not (low <= ratio < high)
        expectation = "calibrating"
    else:
        expected_len = source_len * expected
        percent_diff = abs(target_len - expected_len) / expected_len * 100
        out_of_range = percent_diff > config.length_check_threshold
        expectation = f"expected ×{expected:.2f}"

    should_split = source_len >= MIN_CHUNK_SIZE and out_of_range

    if should_split:
        logger.error(f"⚠ SPLIT [{stage_name}] {source_len} → {target_len} chars (×{ratio:.2f}, {expectation}, {percent_diff:.1f}% off) - rechunking needed")
    elif config.debug:
        logger.debug(f"[{stage_name}] {source_len} → {target_len} chars (×{ratio:.2f}, {expectation}) ✓ OK")

    return not should_split, percent_diff, should_split


def _split_failed_chunk(source_text: str, style: str):
    """Halves for a failed chunk as ((part1, part2), rejoin), or None if it cannot be split."""
    part1, part2 = (split_in_two(source_text) if style == 'xml'
                    else split_text_smartly(source_text))
    if part1.strip() and part2.strip():
        return (part1, part2), None
    halves = split_paragraph_in_two(source_text)
    return (halves, join_paragraph_halves) if halves else None


def _split_halves(source_text: str, style: str):
    """((part1, part2), rejoin) of a length split, or None when the chunk is a
    single block that cannot be split (kept as it is). xml splits between
    blocks to stay well-formed; a single huge block is cut at a sentence end."""
    part1, part2 = (split_in_two(source_text) if style == 'xml'
                    else split_text_smartly(source_text))
    rejoin = None
    if not part2.strip():
        # A single block: split a huge paragraph at a sentence end and
        # glue the two translations back into one paragraph.
        halves = split_paragraph_in_two(source_text)
        if halves:
            (part1, part2), rejoin = halves, join_paragraph_halves
        else:
            logger.warning("Chunk is a single FB2 block and cannot be split; keeping its translation")
            return None
    return (part1, part2), rejoin


def _retry_empty_translation(source_lang: str, target_lang: str, source_text: str,
                            outline_text: str, vocab_dict: dict, vocab_entries: list,
                            country: str, style: str, fast_mode: bool, depth: int,
                            _llm_call_count: list, candidate_sink: list) -> tuple:
    """An empty translation is retried on the same chunk (not split: there is no
    text to split), at most until the depth or the call cap."""
    metrics.log_failure("Empty translation from LLM")
    logger.error(f"EMPTY TRANSLATION at depth {depth}: LLM returned empty result")
    if depth < MAX_DEPTH and _llm_call_count[0] < MAX_LLM_CALLS_PER_CHUNK:
        logger.error(f"Retrying translation at depth {depth}...")
        return translate_chunk(
            source_lang, target_lang, source_text, outline_text,
            vocab_dict, vocab_entries, country, style, fast_mode, depth + 1,
            _llm_call_count=_llm_call_count, candidate_sink=candidate_sink
        )
    if _llm_call_count[0] >= MAX_LLM_CALLS_PER_CHUNK:
        logger.warning(f"LLM call cap ({MAX_LLM_CALLS_PER_CHUNK}) reached, stopping recursion")
    return "", ""


def translate_chunk(source_lang: str, target_lang: str, source_text: str,
                    outline_text: str, vocab_dict: dict, vocab_entries: list = None,
                    country: str = "", style: str = "text", fast_mode: bool = False,
                    depth: int = 0, _llm_call_count: list = None,
                    candidate_sink: list = None) -> tuple:
    """
    Translate a single chunk using the dual-LLM pipeline.
    
    Includes automatic rechunking if length validation fails.
    
    Args:
        source_lang: Source language
        target_lang: Target language
        source_text: Text to translate
        outline_text: Context synopsis from previous chunks
        vocab_dict: Translation dictionary
        vocab_entries: Full VocabEntry objects for rich formatting (optional)
        country: Target country for cultural context
        style: "xml" or "text"
        fast_mode: Skip reflection/improve stages
        depth: Current recursion depth (for rechunking)
        candidate_sink: If given, extended with the dictionary candidates
            ({source, target, gender, category} dicts: named characters and
            coined terms) the synopsis stage reported, so the caller can
            update the .dic
    
    Returns:
        Tuple of (final_translation, synopsis)
    """
    # Initialize LLM call counter (mutable list to share across recursive calls)
    if _llm_call_count is None:
        _llm_call_count = [0]
    
    # Check cap BEFORE making the call (prevents cap + batch_size actual calls)
    if _llm_call_count[0] >= MAX_LLM_CALLS_PER_CHUNK:
        logger.warning(f"LLM call cap ({MAX_LLM_CALLS_PER_CHUNK}) reached, stopping recursion")
        return "", ""
    
    _llm_call_count[0] += 1  # Count this invocation
    
    # Debug: Log vocabulary status
    if config.debug:
        vocab_count = len(vocab_dict) if vocab_dict else 0
        entries_count = len(vocab_entries) if vocab_entries else 0
        logger.debug(f"translate_chunk: vocab_dict={vocab_count} terms, vocab_entries={entries_count}, outline_len={len(outline_text) if outline_text else 0}")
    
    # Execute pipeline
    try:
        state = _pipeline.execute(
            source_lang=source_lang,
            target_lang=target_lang,
            source_text=source_text,
            outline_text=outline_text,
            vocab_dict=vocab_dict,
            vocab_entries=vocab_entries,
            country=country,
            style=style,
            fast_mode=fast_mode
        )
    except PipelineAborted:
        raise  # a neighbouring chunk failed: the run stops, nothing to split
    except Exception as e:
        # Any failure (truncated output, malformed response, API error): a
        # retry of the same chunk tends to fail the same way - a model that
        # looped on an input usually loops on it again - while its halves are
        # a different input and usually go through. Bounded by MAX_DEPTH and
        # the call cap.
        halves = _split_failed_chunk(source_text, style) if depth < MAX_DEPTH else None
        if halves is None or _llm_call_count[0] >= MAX_LLM_CALLS_PER_CHUNK:
            raise
        logger.warning(f"Chunk failed at depth {depth} ({type(e).__name__}: {e}); splitting in two")
        metrics.log_rechunk(depth, 0.0)
        (part1, part2), rejoin = halves
        result1, syn1 = translate_chunk(
            source_lang, target_lang, part1, outline_text,
            vocab_dict, vocab_entries, country, style, fast_mode, depth + 1,
            _llm_call_count=_llm_call_count, candidate_sink=candidate_sink
        )
        result2, syn2 = translate_chunk(
            source_lang, target_lang, part2, outline_text,
            vocab_dict, vocab_entries, country, style, fast_mode, depth + 1,
            _llm_call_count=_llm_call_count, candidate_sink=candidate_sink
        )
        if not (result1 or "").strip() or not (result2 or "").strip():
            # Re-raise rather than return "": the caller retries the whole
            # chunk on an exception, but takes an empty result as final
            logger.error("RECHUNK FAIL-FAST after error: a half returned empty translation")
            raise e
        combined = rejoin(result1, result2) if rejoin else result1 + "\n\n" + result2
        return combined, " ".join(x for x in (syn1, syn2) if x)
    
    # Validate final translation length
    is_valid, percent_diff, should_split = validate_translation_length(
        source_text, state.final_translation, "FINAL"
    )
    
    # Check for empty translation (indicates LLM failure)
    if not state.final_translation or len(state.final_translation.strip()) == 0:
        return _retry_empty_translation(
            source_lang, target_lang, source_text, outline_text,
            vocab_dict, vocab_entries, country, style, fast_mode, depth,
            _llm_call_count, candidate_sink)
    
    # Rechunking if needed (ERROR logging). FB2 ("xml") chunks are split
    # between blocks so both halves stay well-formed; a single block that
    # cannot be split is accepted as is.
    do_split = should_split and depth < MAX_DEPTH
    rejoin = None
    if do_split:
        split = _split_halves(source_text, style)
        if split is None:
            do_split = False
        else:
            (part1, part2), rejoin = split
    if do_split:
        if _llm_call_count[0] >= MAX_LLM_CALLS_PER_CHUNK:
            logger.warning(f"LLM call cap ({MAX_LLM_CALLS_PER_CHUNK}) reached before split, stopping recursion")
            return state.final_translation, state.synopsis
        metrics.log_rechunk(depth, percent_diff)  # ERROR level
        
        # Translate parts recursively
        result1, syn1 = translate_chunk(
            source_lang, target_lang, part1, outline_text,
            vocab_dict, vocab_entries, country, style, fast_mode, depth + 1,
            _llm_call_count=_llm_call_count, candidate_sink=candidate_sink
        )
        result2, syn2 = translate_chunk(
            source_lang, target_lang, part2, outline_text,
            vocab_dict, vocab_entries, country, style, fast_mode, depth + 1,
            _llm_call_count=_llm_call_count, candidate_sink=candidate_sink
        )
        
        # Combine results (C4: fail-fast — an empty half means lost content)
        if not (result1 or "").strip() or not (result2 or "").strip():
            metrics.log_failure("Rechunk half returned empty translation")
            logger.error(
                f"RECHUNK FAIL-FAST at depth {depth}: a half returned empty "
                "translation — refusing to combine partial results"
            )
            return "", ""
        combined_translation = rejoin(result1, result2) if rejoin else result1 + "\n\n" + result2
        combined_synopsis = " ".join(s for s in (syn1, syn2) if s)
        
        return combined_translation, combined_synopsis
    
    if candidate_sink is not None:
        candidate_sink.extend(state.synopsis_candidates)

    # Also reached when splitting is exhausted (MAX_DEPTH): such an outlier
    # must not shift the expected ratio.
    if not should_split:
        length_calibration.record(len(source_text), len(state.final_translation))

    # Success - log tokens (F6: state.total_tokens is accumulated in
    # PipelineState.add_result; state.final_result does not exist)
    tokens = state.total_tokens if isinstance(state.total_tokens, (int, float)) else 0
    metrics.log_success(tokens)  # INFO level
    
    return state.final_translation, state.synopsis


# =============================================================================
# LLM Service (compatibility layer)
# =============================================================================

class LLMServiceCompat:
    """
    Compatibility layer for old LLMService interface.
    Delegates to LLMService in the same module.
    """
    
    def __init__(self):
        self._new_service = llm_service

    def complete(self, role: LLMRole, system_prompt: str, user_prompt: str,
                 max_tokens: int = 8192, json_mode: bool = False,
                 stage: 'TranslationStage' = None) -> str:
        """
        Direct LLM completion (delegates to translation_pipeline.LLMService).
        Used by synopsis_manager.py and other modules.
        
        Args:
            role: LLM role (TRANSLATE or PROOFREAD)
            system_prompt: System message
            user_prompt: User message
            max_tokens: Maximum tokens to generate
            json_mode: Enable JSON response format
            stage: TranslationStage for temperature selection (optional)
            
        Returns:
            Generated text from LLM (tokens_used discarded for compatibility)
        """
        text, _ = self._new_service.complete(
            role=role,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=max_tokens,
            json_mode=json_mode,
            stage=stage,  # Pass stage for temperature selection
            track_tokens=False  # Don't track tokens for compatibility layer
        )
        return text
    
    def get_completion(self, role: str, prompt_category: str, prompt_key: str = None,
                       temperature: float = None, max_tokens: int = None, json_mode: bool = False,
                       stage: 'TranslationStage' = None,  # For stage-specific temperature
                       **kwargs) -> str:
        """
        Get completion using prompts.json templates.
        Compatibility wrapper for old-style calls.
        
        Args:
            role: LLM role ("translate" or "proofread")
            prompt_category: Category in prompts.json (e.g., "vocabulary")
            prompt_key: Key in category (e.g., "user", "user_hunyuan")
            temperature: Override temperature (optional)
            max_tokens: Override max tokens (optional)
            json_mode: Enable JSON response format
            stage: TranslationStage for temperature selection (optional)
            **kwargs: Template variables for prompt formatting
            
        Returns:
            Generated text from LLM
        """
        # Get prompt template
        template = config.prompts.get(prompt_category, {})
        if isinstance(template, dict):
            prompt_template = template.get(prompt_key, template.get('user', ''))
        else:
            prompt_template = str(template)
        
        # Filter out None values from kwargs to prevent formatting errors
        safe_kwargs = {k: v for k, v in kwargs.items() if v is not None}
        
        # Format template
        try:
            user_prompt = prompt_template.format(**safe_kwargs)
        except KeyError as e:
            logger.warning(f"Missing variable for prompt: {e}")
            user_prompt = prompt_template
        
        # Determine LLM role
        llm_role = LLMRole.TRANSLATE if role == "translate" else LLMRole.PROOFREAD
        
        # Get completion (discard tokens for compatibility)
        # Pass force_json_mode to override config disable_json flags
        text, _ = self._new_service.complete(
            role=llm_role,
            system_prompt="",  # Prompts are self-contained
            user_prompt=user_prompt,
            max_tokens=max_tokens or MAX_TOKENS_PER_CHUNK,
            json_mode=json_mode,
            stage=stage,  # Pass stage for temperature selection
            track_tokens=False,
            force_json_mode=kwargs.get('force_json_mode', False),
            reasoning_budget=kwargs.get('reasoning_budget', None),
            chat_template_kwargs=kwargs.get('chat_template_kwargs', None)
        )
        return text


# Compatibility layer for legacy code
llm_service_compat = LLMServiceCompat()


# =============================================================================
# JSON Parsing Functions
# =============================================================================

def _strip_markdown_fences(text: str) -> str:
    """
    Remove markdown code fences (```json ... ``` or ``` ... ```).
    LLMs often wrap JSON in code fences even when asked not to.
    """
    if not text:
        return text
    # Match ```json\n...\n``` or ```\n...\n```
    stripped = re.sub(r'```(?:json)?\s*\n([\s\S]*?)\s*```', r'\1', text)
    return stripped


def _extract_json_brace(text: str) -> str:
    """
    Extract a complete JSON object by counting braces.
    More robust than simple regex — handles nested objects, arrays, escaped quotes.
    Returns the first complete JSON string found, or empty string.
    """
    if not text:
        return ""
    
    start = text.find('{')
    if start == -1:
        return ""
    
    depth = 0
    in_string = False
    escape_next = False
    
    for i in range(start, len(text)):
        ch = text[i]
        
        if escape_next:
            escape_next = False
            continue
        
        if ch == '\\':
            if in_string:
                escape_next = True
            continue
        
        if ch == '"':
            in_string = not in_string
            continue
        
        if in_string:
            continue
        
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                return text[start:i+1]
    
    return ""


def parse_json_response(text: str) -> tuple:
    """
    Parse JSON response from LLM.
    Returns: (result: str or list, success: bool)
    
    Priority:
    1. Strip markdown fences, find complete JSON by brace counting
    2. Extract translation or suggestions
    3. Fallback to non-JSON if invalid
    """
    if not text:
        return "", False
    
    # Strip markdown code fences first
    cleaned = _strip_markdown_fences(text)
    
    # Extract JSON by brace counting (handles nested structures)
    json_str = _extract_json_brace(cleaned)
    if not json_str:
        return text.strip(), False  # No JSON found, return as-is
    
    try:
        data = json.loads(json_str)
        
        # Check for translation (INITIAL, IMPROVE, EDITOR stages)
        if 'translation' in data:
            return data['translation'].strip(), True
        
        # Check for suggestions (REFLECTION stage)
        if 'suggestions' in data:
            suggestions = data['suggestions']
            if isinstance(suggestions, list):
                return suggestions, True
            elif isinstance(suggestions, str) and suggestions.strip():
                return suggestions.strip(), True
        
        # JSON found but no valid content
        logger.debug("JSON parsed but no valid 'translation' or 'suggestions' key")
        return text.strip(), False
        
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        logger.debug(f"Failed to parse JSON: {e}")
        return text.strip(), False


# =============================================================================
# Core Functions (used by app.py)
# =============================================================================

# Precompiled regex patterns for remove_tags (module-level for efficiency)
_JSON_TRANSLATION_RE = re.compile(
    r'\{[\s]*["\']translation["\'][\s]*:[\s]*["\']([\s\S]*?)["\'][\s]*\}'
)

# Wrapper tags in priority order (as asked in LLM prompts)
_WRAPPER_TAGS = (
    'ttext',                 # Primary wrapper tag (used in most prompts)
    'translated',            # Alternative wrapper
    'TRANSLATION',           # Fallback wrapper
    'TRANS',                 # Short form
    'target',                # From older prompts
    'IMPROVED_TRANSLATION',  # From reflection pipeline
    'source',                # From initial_translation prompt (contains lang attribute)
)
_WRAPPER_TAG_RES = tuple(
    (tag, re.compile(rf'<{tag}[^>]*>([\s\S]*?)</{tag}>', re.IGNORECASE))
    for tag in _WRAPPER_TAGS
)

@log_entry
def remove_tags(text: str) -> str:
    """
    Extract translation from wrapper tags. Minimal cleanup.
    
    Priority:
    1. JSON: {"translation": "..."}
    2. <ttext>...</ttext>
    3. <translated>...</translated>
    4. <TRANSLATION>...</TRANSLATION>
    5. Fallback: return entire text (no cleanup)
    
    This conservative approach prevents false positives where valid translation
    content was being removed by aggressive cleanup patterns.
    
    Args:
        text: Raw LLM response (may contain wrapper tags)
        
    Returns:
        Extracted translation or full text if no wrapper found
    """
    if not text:
        return ""
    
    # STEP 1: Try to extract from JSON format (PREFERRED)
    # Use brace-counting extraction to handle escaped quotes and multi-line JSON
    json_str = _extract_json_brace(text)
    if json_str:
        try:
            data = json.loads(json_str)
            if 'translation' in data and data['translation']:
                logger.debug("Extracted translation from JSON format (robust parser)")
                return data['translation'].strip()
        except json.JSONDecodeError:
            pass  # Fall through to regex fallback
    
    # Regex fallback for simple JSON cases
    json_match = _JSON_TRANSLATION_RE.search(text)
    if json_match:
        logger.debug("Extracted translation from JSON format (regex fallback)")
        return json_match.group(1).strip()
    
    # STEP 2: Try wrapper tags in priority order (precompiled patterns)
    for tag, tag_re in _WRAPPER_TAG_RES:
        match = tag_re.search(text)
        if match and match.group(1).strip():
            logger.debug(f"Extracted content from <{tag}> wrapper")
            return match.group(1).strip()
    
    # STEP 3: Fallback — return entire text without any cleanup
    # This prevents losing valid translation when LLM doesn't use wrapper tags
    logger.debug("No wrapper tags found, returning full text")
    return text.strip()


def remove_tags_with_check(text: str, stage_name: str = "", role: LLMRole = None) -> str:
    """
    Remove tags and check for empty result. Log ERROR if result is empty.
    
    Priority:
    1. JSON parsing (new - for JSON_MODE)
    2. XML tag extraction (existing)
    3. Fallback to original text
    
    Args:
        text: Raw LLM response
        stage_name: Name of pipeline stage for logging
        role: LLM role for context
        
    Returns:
        Cleaned text, or original text if cleanup failed
    """
    if not text:
        logger.error(f"ERROR - Ответ 0 [{stage_name}]: LLM returned None/empty before remove_tags")
        return ""
    
    original_len = len(text)
    
    # PRIORITY 1: Try JSON parsing first (JSON_MODE)
    parsed, is_json = parse_json_response(text)
    if is_json and parsed:
        # Handle list (suggestions from reflection) vs string (translation)
        if isinstance(parsed, list):
            logger.debug(f"Extracted {len(parsed)} suggestions from JSON [{stage_name}]")
            return '\n'.join(str(s) for s in parsed) if parsed else ""
        else:
            logger.debug(f"Extracted translation from JSON [{stage_name}]")
            return parsed
    
    # PRIORITY 2: Fall back to XML tag extraction
    cleaned = remove_tags(text)
    cleaned_len = len(cleaned)
    
    # Check if result became empty after cleanup
    if original_len > 0 and cleaned_len == 0:
        role_str = role.value if role else "unknown"
        logger.warning(f"⚠️ FALLBACK [{stage_name}/{role_str}]: {original_len} chars → 0 chars after remove_tags, using original text")
        # Log the original content for debugging
        preview = text[:500].replace('\n', ' ').replace('\r', ' ')
        logger.debug(f"DEBUG - Content that became empty [{stage_name}]: {preview}")
        if len(text) > 500:
            logger.debug(f"DEBUG - ... (truncated, total {original_len} chars)")
        
        # FALLBACK: Return original text instead of empty string
        # This prevents losing valid translations when remove_tags fails to extract
        return text.strip()
    
    return cleaned


_CYRILLIC_TARGETS = {'ru', 'uk', 'be', 'bg', 'sr', 'mk', 'kk'}


def _source_word_share(text: str, source_text: str) -> Optional[float]:
    """
    Share of the distinct words of `text` that also occur in `source_text`,
    or None when either has fewer than 8 such words (too short to judge).
    Not counted: markup (lexicon.text_segments), numbers, and words written
    with a capital in the source — names and coined terms (Jain, Ares,
    Spidergun) legitimately stay the same in a Latin-script translation.
    """
    source_surface = [w for seg in lexicon.text_segments(source_text)
                      for w in (lexicon._surface_words(seg) or [])]
    capitalized = {lexicon.normalize(w) for w in source_surface if w[:1].isupper()}

    def words(t: str) -> set:
        return {w for w in lexicon.tokenize(' '.join(lexicon.text_segments(t)))
                if not w.isdigit() and w not in capitalized}

    text_words, source_words = words(text), words(source_text)
    if min(len(text_words), len(source_words)) < 8:
        return None
    return len(text_words & source_words) / min(len(text_words), len(source_words))


def _detect_language_mismatch(text: str, expected_lang: str, source_text: str) -> bool:
    """
    Whether the "translation" is still the source text (the model echoed or
    skipped it), for any target language: more than half of its ordinary
    words also occur in the source (_source_word_share).

    The word-share test runs first, and the "a Cyrillic target with Cyrillic
    letters counts as translated" short-circuit only answers when that test
    is inconclusive (text too short to judge). The old order let the
    short-circuit veto real evidence: for ru->ru — e.g. a previously produced
    *_ru file fed back in — the words are *supposed* to be identical, so
    "it is Cyrillic" can never separate a translation from an echo, and the
    echo defence was structurally disabled (RC-5c). ``share`` is None for
    short texts, which is the case the short-circuit was written for (names
    and tags must not look like an untranslated chunk).
    """
    if not text or not source_text:
        return False
    share = _source_word_share(text, source_text)
    if share is not None and share > 0.5:
        logger.warning(f"Language mismatch detected: expected {expected_lang}, "
                       f"{share:.0%} of the words are the source's")
        return True
    code = lexicon.lang_code(expected_lang)
    if code in _CYRILLIC_TARGETS and any('\u0400' <= ch <= '\u04ff' for ch in text):
        return False
    return False


# Cut points for split_text_smartly, best first. Each pattern's match END is
# the cut position, so the separator stays with the first half.
_SPLIT_TIERS = (
    re.compile(r'\n[ \t]*\n'),                                      # paragraph break
    re.compile(r'</[A-Za-z][\w:-]*\s*>'),                            # end of a closing tag
    re.compile(r'[.!?\u2026][\u00bb\u201d\u2019"\')\]]*\s+'           # sentence end ...
               r'|[\u3002\uff01\uff1f][\u300d\u300f\u201d\uff09]*'),     # ... also CJK 。！？
    re.compile(r'\n'),                                                # line break
    re.compile(r'\s+'),                                               # between words
)


@log_entry
def split_text_smartly(text: str) -> tuple:
    """
    Split text roughly in half for rechunking (length validation failed).

    The cut goes, in order of preference, after a paragraph break, after a
    closing tag, after a sentence end (Latin/Cyrillic or CJK punctuation),
    at a line break or between words — the candidate closest to the middle
    within the central half of the text. Never inside a ``` code fence or
    inside a tag. Falls back to the middle only for text without any of these
    (e.g. one long CJK run without punctuation).
    """
    if not text:
        return "", ""

    length = len(text)
    low, high = length * 0.25, length * 0.75
    fences = [m.start() for m in re.finditer(r'^[ \t]*```', text, re.MULTILINE)]
    tags = [(m.start(), m.end()) for m in re.finditer(r'<[^<>]*>', text)]

    def allowed(pos: int) -> bool:
        if sum(1 for f in fences if f < pos) % 2:
            return False  # inside a code fence
        return not any(start < pos < end for start, end in tags)

    for tier in _SPLIT_TIERS:
        cuts = [m.end() for m in tier.finditer(text) if low <= m.end() <= high and allowed(m.end())]
        if cuts:
            split_pos = min(cuts, key=lambda c: abs(c - length / 2))
            return text[:split_pos], text[split_pos:]

    split_pos = length // 2
    return text[:split_pos], text[split_pos:]


@log_entry
def vocabulary(source_lang: str, target_lang: str, source_text: str,
               country: str, role: str) -> str:
    """
    Generate vocabulary for proper nouns using LLM.
    
    Args:
        source_lang: Source language
        target_lang: Target language
        source_text: Text with terms to translate (from NER)
        country: Target country
        role: LLM role ("translate" or "proofread")
        
    Returns:
        Translated vocabulary terms
    """
    # Validate input
    if not source_text or not source_text.strip():
        logger.warning("vocabulary() called with empty source_text")
        return ""
    
    # Use standard prompt for vocabulary translation (not Hunyuan-specific)
    # Vocabulary translation uses proofread LLM with standard prompt
    prompt_key = "user"
    
    # Translate a single chunk (chunking is done by the caller)
    max_tokens = 32512  # Always use 32K tokens for vocabulary
    
    result = llm_service_compat.get_completion(
        role=role,
        prompt_category="vocabulary",
        prompt_key=prompt_key,
        source_lang=source_lang,
        target_lang=target_lang,
        country=country,
        source_text=source_text,
        max_tokens=max_tokens,
        json_mode=True,
        force_json_mode=True
    )
    
    if config.debug:
        logger.debug(f"Vocabulary generated: {len(result)} chars")
    
    return result


def build_metadata_vocab_block(vocab_entries, metadata: dict) -> str:
    """
    Build the <vocabulary> prompt block for metadata translation.

    Keeps only the glossary terms that occur in the metadata values (title,
    author, description/annotation, ...), so the title and the introduction
    use the same names as the translated body. Entries may be VocabEntry
    objects or dicts with source/target/category keys. Returns "" when
    nothing matches, so the prompt stays unchanged for books without a .dic.
    """
    if not vocab_entries:
        return ""
    haystack = json.dumps(metadata, ensure_ascii=False).lower()
    lines = []
    for entry in vocab_entries:
        get = entry.get if isinstance(entry, dict) else lambda k, d="": getattr(entry, k, d)
        source, target = (get('source', '') or '').strip(), (get('target', '') or '').strip()
        if not source or not target or source.lower() not in haystack:
            continue
        line = f"{source} = {target}"
        category = (get('category', '') or '').strip()
        if category:
            line += f", {category}"
        lines.append(line)
    if not lines:
        return ""
    return (
        "<vocabulary>\n" + "\n".join(lines) + "\n</vocabulary>\n"
        "Use these glossary translations exactly for the listed terms and names.\n\n"
    )


@log_entry
def translate_metadata(metadata: dict, source_lang: str, target_lang: str,
                       country: str, vocab_entries: list = None) -> dict:
    """
    Translate metadata dictionary using LLM in JSON mode.

    vocab_entries: optional glossary entries; the ones present in the
    metadata are injected into the prompt so titles/annotation follow the
    book's dictionary.
    """
    try:
        # Use Hunyuan-specific prompt if model is Hunyuan
        prompt_key = "user_hunyuan" if config.model_translate == "Hunyuan" else "user"
        
        response = llm_service_compat.get_completion(
            role="proofread",
            prompt_category="metadata_translation",
            prompt_key=prompt_key,
            json_mode=True,
            source_lang=source_lang,
            target_lang=target_lang,
            country=country,
            metadata_json=json.dumps(metadata, ensure_ascii=False),
            vocabulary_block=build_metadata_vocab_block(vocab_entries, metadata)
        )
        
        if not response:
            return metadata
        
        # Extract JSON from response
        match = re.search(r'(\{.*\})', response, re.DOTALL)
        clean_json = match.group(1) if match else response.strip()
        
        return json.loads(clean_json)
        
    except Exception as e:
        logger.error(f"Error translating metadata: {e}")
        return metadata


@log_entry
def process_image_request(image_data: str, source_lang: str, target_lang: str,
                          country: str, metadata: dict = None) -> Optional[str]:
    """
    Process cover image: generate variation or new image.
    
    Args:
        image_data: Base64 encoded image data
        source_lang: Source language
        target_lang: Target language
        country: Target country
        metadata: Book metadata for prompt generation
    
    Returns:
        Base64 encoded result image or None on failure
    """
    try:
        # Build prompt
        if metadata:
            title = metadata.get('book-title', '')
            authors = metadata.get('author', [])
            authors_str = ", ".join(
                f"{a.get('first-name', '')} {a.get('last-name', '')}".strip()
                for a in authors if isinstance(a, dict)
            )
            genres = ", ".join(metadata.get('genre', []))
            annotation = " ".join(metadata.get('annotation', []))[:300]
            
            prompt = config.get_prompt(
                "image_generation", "generation",
                target_lang=target_lang, title=title,
                authors_str=authors_str, genres=genres, annotation=annotation
            )
        else:
            prompt = config.get_prompt(
                "image_generation", "variation",
                source_lang=source_lang, target_lang=target_lang
            )
        
        if config.debug:
            logger.debug(f"Image prompt: {prompt[:100]}...")
        
        client = llm_service._images_client
        
        if metadata:
            # Generate new image
            response = client.images.generate(
                model=config.model_images,
                prompt=prompt,
                n=1,
                size="1024x1024"
            )
        else:
            # Create variation
            image_bytes = base64.b64decode(image_data)
            img = Image.open(io.BytesIO(image_bytes))
            
            if img.mode != 'RGBA':
                img = img.convert('RGBA')
            
            # Crop to square
            w, h = img.size
            size = min(w, h)
            left = (w - size) / 2
            top = (h - size) / 2
            img = img.crop((left, top, left + size, top + size))
            img = img.resize((1024, 1024), Image.Resampling.LANCZOS)
            
            buffer = io.BytesIO()
            img.save(buffer, format="PNG")
            buffer.seek(0)
            
            response = client.images.create_variation(
                image=buffer,
                n=1,
                size="1024x1024",
                model=config.model_images
            )
        
        # Get image data
        generated = response.data[0]
        
        if hasattr(generated, 'b64_json') and generated.b64_json:
            img_bytes = base64.b64decode(generated.b64_json)
        elif hasattr(generated, 'url') and generated.url:
            logger.info(f"Downloading image from URL: {generated.url}")
            with httpx.Client(timeout=30.0) as client:
                r = client.get(generated.url)
                if r.status_code != 200:
                    logger.error(f"Failed to download image: {r.status_code}")
                    return None
                img_bytes = r.content
        else:
            logger.error("No image data in response")
            return None
        
        # Resize and encode
        img = Image.open(io.BytesIO(img_bytes))
        img = img.resize((1024, 1536), Image.Resampling.LANCZOS)
        if img.mode != 'RGB':
            img = img.convert('RGB')  # image models return RGBA PNGs; JPEG has no alpha

        output = io.BytesIO()
        img.save(output, format="JPEG", quality=70)
        
        return base64.b64encode(output.getvalue()).decode('utf-8')
        
    except Exception as e:
        logger.error(f"Error processing image: {e}")
        return None


# =============================================================================
# Utility Functions
# =============================================================================

_tiktoken_encoding = None

def _get_tiktoken_encoding(encoding_name: str = "cl100k_base"):
    """Get cached tiktoken encoding (avoids reloading on every call)."""
    global _tiktoken_encoding
    if _tiktoken_encoding is None or _tiktoken_encoding.name != encoding_name:
        _tiktoken_encoding = tiktoken.get_encoding(encoding_name)
    return _tiktoken_encoding

def num_tokens_in_string(input_str: str, encoding_name: str = "cl100k_base") -> int:
    """Calculate number of tokens in string."""
    try:
        encoding = _get_tiktoken_encoding(encoding_name)
    except Exception:
        encoding = tiktoken.get_encoding("cl100k_base")
    return len(encoding.encode(input_str))


# =============================================================================
# Translation Report
# =============================================================================

def _print_statistics_block(source_len: int, target_len: int) -> None:
    """The "--- Statistics ---" block of both pipelines (no output when both
    lengths are 0, i.e. nothing was translated)."""
    print("\n--- Statistics ---")
    print(f"Source: {source_len:,} chars")
    print(f"Target: {target_len:,} chars")
    if source_len > 0:
        diff = (target_len - source_len) / source_len * 100
        print(f"Length diff: {diff:+.1f}%")
    print("------------------\n")


def print_translation_report(
    source_len: int = 0,
    target_len: int = 0,
    elapsed: Optional[float] = None,
    output_path: Optional[str] = None,
) -> None:
    """Print translation metrics summary at end of translation.

    Shared by both pipelines (classic FB2/TXT and Calibre DOCX/EPUB/PDF) so
    their end-of-run reports can't drift out of format with each other —
    both go through the same "--- Statistics ---" block plus the same
    metrics.print_report(). The classic pipeline used to print its own
    inline copy of the Statistics block (app.py); it now calls this
    function too.

    Args:
        source_len: Total source characters translated (0 to skip the block).
        target_len: Total target characters produced.
        elapsed: Wall-clock seconds since the run started, if known.
        output_path: Path to the final output file, if known.
    """
    if source_len or target_len:
        _print_statistics_block(source_len, target_len)

    metrics.print_report()

    if elapsed is not None:
        logger.info(f"Elapsed time: {elapsed:.1f}s")
    if output_path:
        logger.info(f"Output file: {output_path}")
