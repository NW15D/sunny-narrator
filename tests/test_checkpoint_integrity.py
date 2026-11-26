"""Port of c169697 (F1 critical, #202): checkpoint integrity.

Three holes, all of them silent corruption of the output rather than a crash:

* DEF-C3 — the checkpoint fingerprint did not cover country / fast_mode /
  style. All three change the prompts, so a run under different conditions
  resumed onto the chunks of another mode (mixed translation, no error).
* DEF-C4 — the translated-Markdown dump was reused on mtime alone. Replacing
  the input while keeping its mtime (cp -p, rsync -t, unzip -X) silently
  produced the translation of the PREVIOUS content.
* DEF-C5 — a failed checkpoint save was swallowed: resume protection was
  lost without a single signal in the summary.
"""
import json
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import app as app_module
import src.calibre_pipeline as cp


class _FakeState:
    def __init__(self, text):
        self.final_translation = text
        self.synopsis = ''
        self.synopsis_candidates = []
        self.total_tokens = 0


def _install(monkeypatch, calls, crash_after=None):
    def fake_execute(**kwargs):
        if crash_after is not None and len(calls) >= crash_after:
            raise KeyboardInterrupt()
        calls.append(kwargs['source_text'])
        return _FakeState('TR:' + kwargs['source_text'])

    monkeypatch.setattr(cp._pipeline, 'execute', fake_execute)
    monkeypatch.setattr(cp, 'validate_translation_length',
                        lambda src, dst, label: (True, 0.0, False))
    monkeypatch.setattr(cp, '_split_into_chunks_md',
                        lambda text, size: [p for p in text.split('\n\n') if p])


BOOK = 'AAA\n\nBBB\n\nCCC\n\nDDD'


def _run_first(tmp_path, monkeypatch, **kwargs):
    calls = []
    _install(monkeypatch, calls, crash_after=2)
    ckpt = str(tmp_path / 'book.checkpoint.json')
    with pytest.raises(KeyboardInterrupt):
        cp.translate_chunks(BOOK, checkpoint_file=ckpt, **kwargs)
    assert calls == ['AAA', 'BBB']
    assert os.path.exists(ckpt)
    return ckpt


# ---------------------------------------------------------------------------
# DEF-C3: the fingerprint must cover country / fast_mode / style
# ---------------------------------------------------------------------------

def test_fingerprint_covers_fast_mode(tmp_path, monkeypatch):
    """A fast-draft checkpoint must not be resumed by a quality pass."""
    ckpt = _run_first(tmp_path, monkeypatch, fast_mode=False)

    calls = []
    _install(monkeypatch, calls, crash_after=None)
    cp.translate_chunks(BOOK, checkpoint_file=ckpt, fast_mode=True)

    assert calls == ['AAA', 'BBB', 'CCC', 'DDD'], (
        "a checkpoint written with fast_mode=False was reused by a "
        "fast_mode=True run: the prompts differ, so the progress is not reusable")


def test_fingerprint_covers_country(tmp_path, monkeypatch):
    ckpt = _run_first(tmp_path, monkeypatch, country='russia')

    calls = []
    _install(monkeypatch, calls, crash_after=None)
    cp.translate_chunks(BOOK, checkpoint_file=ckpt, country='japan')

    assert calls == ['AAA', 'BBB', 'CCC', 'DDD'], (
        "a checkpoint written for one country was resumed under another")


def test_fingerprint_covers_style(tmp_path, monkeypatch):
    ckpt = _run_first(tmp_path, monkeypatch, style='text')

    calls = []
    _install(monkeypatch, calls, crash_after=None)
    cp.translate_chunks(BOOK, checkpoint_file=ckpt, style='xml')

    assert calls == ['AAA', 'BBB', 'CCC', 'DDD'], (
        "a text-style checkpoint was resumed by an xml-style run")


def test_same_mode_still_resumes(tmp_path, monkeypatch):
    """The guard must not turn every resume into a restart."""
    ckpt = _run_first(tmp_path, monkeypatch, fast_mode=False, country='russia')

    calls = []
    _install(monkeypatch, calls, crash_after=None)
    cp.translate_chunks(BOOK, checkpoint_file=ckpt, fast_mode=False, country='russia')

    assert calls == ['CCC', 'DDD'], "same parameters must resume, not restart"


# ---------------------------------------------------------------------------
# DEF-C5 (calibre side): a failed checkpoint save is reported, not swallowed
# ---------------------------------------------------------------------------

def test_calibre_stats_report_broken_checkpoint(tmp_path, monkeypatch):
    calls = []
    _install(monkeypatch, calls, crash_after=None)

    class _BrokenMgr:
        def __init__(self, path):
            self.path = path

        def load(self, expected_fingerprint=None):
            return None

        def save(self, **kwargs):
            return False

        def remove(self):
            pass

    monkeypatch.setattr(cp, 'CheckpointManager', _BrokenMgr)

    stats = cp.TranslationStats()
    cp.translate_chunks(BOOK, checkpoint_file=str(tmp_path / 'c.json'), stats_out=stats)

    assert stats.checkpoint_broken is True, (
        "a failed checkpoint save must show up in the run stats, "
        "otherwise the lost resume protection is invisible")


def test_calibre_clean_run_is_not_broken(tmp_path, monkeypatch):
    calls = []
    _install(monkeypatch, calls, crash_after=None)
    stats = cp.TranslationStats()
    cp.translate_chunks(BOOK, checkpoint_file=str(tmp_path / 'c.json'), stats_out=stats)
    assert stats.checkpoint_broken is False


# ---------------------------------------------------------------------------
# DEF-C5 (classic side): engine.save_checkpoint sets the flag, never raises
# ---------------------------------------------------------------------------

def _bare_engine(tmp_path):
    eng = app_module.TranslationEngine.__new__(app_module.TranslationEngine)
    eng.checkpoint_fingerprint = 'fp'
    eng.book_path = '/tmp/book.fb2'
    eng.last_processed_chunk = 0
    eng.last_section_idx = 0
    eng.last_chunk_idx = 0
    eng._tfile_committed = 0
    eng.stats = {'successful': 1, 'failed': 0, 'retry_tokens': 0, 'total_tokens': 0}
    eng.total_source_len = 10
    eng.total_target_len = 12
    eng.synopsis_manager = type('S', (), {'synopsis_cache': {}})()
    eng.vocab_manager = None
    eng.start_time = __import__('datetime').datetime.now()
    eng.checkpoint_broken = False
    return eng


def test_classic_engine_flags_broken_checkpoint(tmp_path):
    eng = _bare_engine(tmp_path)
    with patch('os.replace', side_effect=OSError("Disk full")):
        eng.save_checkpoint(str(tmp_path / 'c.json'))  # must not raise
    assert eng.checkpoint_broken is True


def test_classic_engine_clean_save_is_not_broken(tmp_path):
    eng = _bare_engine(tmp_path)
    eng.save_checkpoint(str(tmp_path / 'c.json'))
    assert eng.checkpoint_broken is False
    assert os.path.exists(str(tmp_path / 'c.json'))