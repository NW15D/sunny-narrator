"""Tests for markdown_utils module."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from src.utils import validate_translation_length


def _calibrate_one_to_one():
    from src.utils import length_calibration
    for _ in range(length_calibration.WARMUP):
        length_calibration.record(2000, 2000)


def test_validate_translation_length_rejects_too_long():
    """Test length validation function from src.utils."""
    from src.utils import validate_translation_length
    _calibrate_one_to_one()
    
    # Test chunk with 50% diff (above threshold of 20%) - need >2000 chars for MIN_CHUNK_SIZE
    is_valid, percent_diff, should_split = validate_translation_length(
        "x" * 2000, "x" * 3000, "test"
    )
    # percent_diff = 50% > threshold 20%, so should_split = True
    assert percent_diff == 50.0
    assert should_split == True
    
    # Test chunk with 51% diff
    is_valid, percent_diff, should_split = validate_translation_length(
        "x" * 2000, "x" * 3020, "test"
    )
    assert percent_diff == 51.0
    assert should_split == True


def test_validate_translation_length_accepts_ok_and_rejects_small_chunk():
    """Test length validation function from src.utils."""
    _calibrate_one_to_one()
    # Test chunk with 50% diff (source_len >= 2000 required for split)
    is_valid, percent_diff, should_split = validate_translation_length(
        "x" * 2500, "x" * 3750, "test"  # 50% diff, source >= MIN_CHUNK_SIZE
    )
    # percent_diff = 50% > threshold 20%, so should_split = True
    assert percent_diff == 50.0
    assert should_split == True
    assert is_valid == False

    # Test chunk with 15% diff (below threshold)
    is_valid, percent_diff, should_split = validate_translation_length(
        "x" * 2500, "x" * 2875, "test"  # 15% diff
    )
    # percent_diff = 15% < threshold 20%, so should_split = False
    assert percent_diff == 15.0
    assert should_split == False
    assert is_valid == True

    # Test small chunk (source_len < MIN_CHUNK_SIZE = 2000) - should NOT split
    is_valid, percent_diff, should_split = validate_translation_length(
        "x" * 1000, "x" * 1500, "test"  # 50% diff but source < MIN_CHUNK_SIZE
    )
    # should_split = False because source_len < MIN_CHUNK_SIZE
    assert percent_diff == 50.0
    assert should_split == False
    assert is_valid == True


# --- escape_paragraph_numbers / strip_prompt_labels (issue #281) -------------

def test_escape_a_single_numbered_paragraph():
    from src.markdown_utils import escape_paragraph_numbers
    out, count = escape_paragraph_numbers('1. Текст.')
    assert out == '1\\. Текст.', out
    assert count == 1


def test_escape_a_single_numbered_paragraph_with_paren():
    from src.markdown_utils import escape_paragraph_numbers
    out, count = escape_paragraph_numbers('2) Текст.')
    assert out == '2\\) Текст.', out
    assert count == 1


def test_escaped_marker_is_not_an_ordered_item():
    from src.markdown_utils import escape_paragraph_numbers, _ORDERED_ITEM_RE
    out, _ = escape_paragraph_numbers('1. Текст.')
    assert _ORDERED_ITEM_RE.match('1. Текст.')
    assert not _ORDERED_ITEM_RE.match(out), out


def test_adjacent_numbered_lines_are_left_alone():
    from src.markdown_utils import escape_paragraph_numbers
    text = '1. Первый пункт.\n2. Второй пункт.\n3. Третий пункт.'
    out, count = escape_paragraph_numbers(text)
    assert out == text
    assert count == 0


def test_a_single_numbered_line_next_to_prose_is_escaped():
    from src.markdown_utils import escape_paragraph_numbers
    text = 'Обычный абзац.\n\n1. Одиночный пункт.\n\nЕщё абзац.'
    out, count = escape_paragraph_numbers(text)
    assert count == 1
    assert '1\\. Одиночный пункт.' in out
    assert 'Обычный абзац.' in out and 'Ещё абзац.' in out


def test_numbered_lines_inside_a_code_fence_are_left_alone():
    from src.markdown_utils import escape_paragraph_numbers
    text = '```\n1. Код\n2. Код\n```\n'
    out, count = escape_paragraph_numbers(text)
    assert out == text
    assert count == 0


def test_escape_is_idempotent():
    from src.markdown_utils import escape_paragraph_numbers
    once, first = escape_paragraph_numbers('1. Текст.')
    twice, second = escape_paragraph_numbers(once)
    assert first == 1 and second == 0
    assert twice == once


def test_escape_leaves_non_numbered_text_unchanged():
    from src.markdown_utils import escape_paragraph_numbers
    text = 'Просто текст.\n\n2020 год был долгим.\n\n1234567890. Слишком много цифр.'
    out, count = escape_paragraph_numbers(text)
    assert out == text
    assert count == 0


def test_strip_prompt_labels_strips_only_leading_labels():
    from src.markdown_utils import strip_prompt_labels
    assert strip_prompt_labels('Translation: Кот спал.') == 'Кот спал.'
    assert strip_prompt_labels('Source: The cat slept.') == 'The cat slept.'
    assert strip_prompt_labels('**Source:** X') == 'X'
    # a label word mid-sentence is the book's own text
    assert strip_prompt_labels('Он сказал: translation: нет.') == 'Он сказал: translation: нет.'
    assert strip_prompt_labels('Обычный абзац.') == 'Обычный абзац.'
