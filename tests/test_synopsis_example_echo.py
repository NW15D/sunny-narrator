"""The MT model (hy-mt, FAST_TRANS) copies the example lines of the synopsis
dictionary_rules prompt verbatim into its answer. The example carried the
placeholder `<translated>`, and `<` / `>` are characters a dictionary entry
cannot have, so every such echo was reported as a lost candidate: 29 WARNINGs
in 65 answers of the live run, about a line that was never a candidate at all.

Two things are pinned here: the prompt no longer shows a placeholder a model
can copy, and a line whose translation is a bare placeholder is dropped in
silence — a placeholder means the model had nothing to say, not that a
candidate was lost.

Adapted for this branch: `dict_validate.entry_problem` does not exist here, so
the guard is the local `_placeholder_target` check (see src/utils.py). The
"markup still warns" case of the original test has no warning path in this
branch's extractor and is not carried over.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from src import utils as u  # noqa: E402

SOURCE = 'Dave listened. The spidergun hummed in the dark, and 김철수 said nothing.'


def _warnings(caplog):
    return [r for r in caplog.records if r.levelname in ('WARNING', 'ERROR')]


def test_placeholder_example_echo_is_not_a_candidate_and_says_nothing(caplog):
    """The exact tail of the hy-mt answers: both example lines, placeholders intact."""
    response = ("Synopsis about Dave and the spidergun.\n"
                "<genders>\n김철수 | <translated> | he\n</genders>\n"
                "<terms>\nspidergun | <translated>\n</terms>")
    with caplog.at_level('WARNING'):
        synopsis, candidates = u.extract_dictionary_candidates(response, SOURCE, 'english')
    assert candidates == []
    assert _warnings(caplog) == [], caplog.text
    assert 'Synopsis about Dave' in synopsis


def test_placeholder_target_is_dropped_even_when_the_source_is_in_the_chunk(caplog):
    """The guard runs before the source rule: a real word echoed with the
    placeholder target is skipped, not kept as a dictionary entry."""
    response = "Synopsis.\n<terms>\nspidergun | <translated>\n</terms>"
    with caplog.at_level('WARNING'):
        _, candidates = u.extract_dictionary_candidates(response, SOURCE, 'english')
    assert candidates == []
    assert _warnings(caplog) == [], caplog.text


def test_echo_of_a_concrete_example_is_dropped_by_the_source_rule_in_silence(caplog):
    """After the prompt fix the model may copy a real-looking pair instead of a
    placeholder: it is still an example (`spidergun` is not in the Russian
    chunk), so the "source must stand in the chunk" rule drops it — without a
    WARNING, because nothing is lost."""
    response = "Synopsis.\n<terms>\nspidergun | пауко-пушка\n</terms>"
    with caplog.at_level('WARNING'):
        _, candidates = u.extract_dictionary_candidates(response, 'Дэйв слушал тишину.', 'english')
    assert candidates == []
    assert _warnings(caplog) == [], caplog.text


def test_placeholder_words_without_brackets_are_placeholders_too(caplog):
    """A model that drops the angle brackets still wrote no translation."""
    response = "Synopsis.\n<terms>\nspidergun | Translated\n</terms>"
    with caplog.at_level('WARNING'):
        _, candidates = u.extract_dictionary_candidates(response, SOURCE, 'english')
    assert candidates == [], 'a placeholder is not a translation to keep'
    assert _warnings(caplog) == [], caplog.text


def test_a_translation_that_only_looks_like_a_placeholder_is_kept():
    """The narrow rule: a real translation is still a candidate."""
    response = "Synopsis.\n<terms>\nspidergun | пауко-пушка\n</terms>"
    _, candidates = u.extract_dictionary_candidates(response, SOURCE, 'english')
    assert [c['target'] for c in candidates] == ['пауко-пушка']


def test_the_prompt_carries_no_placeholder_a_model_can_copy():
    from src.config import Config
    rules = Config().get_prompt('synopsis', 'dictionary_rules')
    assert '<translated>' not in rules
