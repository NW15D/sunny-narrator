"""parse_candidate_json: the JSON strategy of _parse_and_append_chunk, reused.

The dictionary extractor answers in the wire form of the vocabulary prompt
({"terms": [...]}) or with a bare array; the parsing was hoisted out of the
private method so other callers can reuse it. The edge cases pinned here are
the ones the inline code had: a JSON array wins over a terms object, prose
around the JSON is ignored, and anything unparsable yields an empty list (the
caller then falls back to the markdown/plain-text strategies).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from src.vocabulary_manager import parse_candidate_json


def test_terms_object_form():
    text = 'Here you go: {"terms": [{"source": "Bob", "target": "Боб"}]} done.'
    assert parse_candidate_json(text) == [{"source": "Bob", "target": "Боб"}]


def test_bare_array_form():
    text = '[{"source": "Bob", "target": "Боб"}, {"source": "Ann", "target": "Энн"}]'
    assert parse_candidate_json(text) == [
        {"source": "Bob", "target": "Боб"},
        {"source": "Ann", "target": "Энн"},
    ]


def test_terms_object_parses_its_inner_array():
    """A {"terms": [...]} object is matched by the array branch itself: the
    first array of objects in the text is the one inside the object."""
    text = ('{"terms": [{"source": "in-object", "target": "x"}]}\n'
            '[{"source": "in-array", "target": "y"}]')
    assert parse_candidate_json(text) == [{"source": "in-object", "target": "x"}]


def test_terms_object_without_terms_key():
    assert parse_candidate_json('{"other": []}') == []


def test_no_json_yields_empty_list():
    assert parse_candidate_json('| Source | Target |\n| Bob | Боб |') == []


def test_malformed_json_yields_empty_list():
    assert parse_candidate_json('[{"source": broken]') == []
