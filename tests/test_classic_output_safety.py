"""Port of e4c2f50 (#202): classic pipeline concurrency and output safety.

Holes in the FB2/TXT path, all producing a damaged book rather than an error:

* stats counters are bumped from two worker threads (PARALLEL_STAGES=2) with
  no lock, so increments are lost;
* the checkpoint temp file has one writer only by accident — a signal handler
  can cut into a save of its own thread, so the lock must be re-entrant;
* SIGINT/SIGTERM waited for the LLM calls in flight (up to TIMEOUT_TRANSLATE)
  although the checkpoint was already saved;
* write_to_file truncated the target before writing, so a full disk or a kill
  left half a book instead of the previous file.
"""
import os
import sys
import threading
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import app as app_module
from app import TranslationEngine


def _engine():
    eng = TranslationEngine.__new__(TranslationEngine)
    eng.stats = {'successful': 0, 'failed': 0, 'retry_tokens': 0, 'total_tokens': 0}
    return eng


# ---------------------------------------------------------------------------
# 1. Counters under a lock
# ---------------------------------------------------------------------------

def test_engine_declares_the_concurrency_guards():
    assert hasattr(TranslationEngine, '_stats_lock'), (
        "two worker threads bump the same counters; without a lock "
        "increments are lost")
    assert hasattr(TranslationEngine, '_checkpoint_lock')
    assert hasattr(TranslationEngine, 'workers_running')
    assert TranslationEngine.workers_running is False


def test_stats_lock_serialises_lost_updates():
    """500 unlocked += from 4 threads lose increments; the lock must not."""
    eng = _engine()
    lock = TranslationEngine._stats_lock
    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    try:
        def worker():
            for _ in range(125):
                with lock:
                    eng.stats['successful'] += 1

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
    finally:
        sys.setswitchinterval(old_interval)
    assert eng.stats['successful'] == 500


def test_checkpoint_lock_is_reentrant():
    lock = TranslationEngine._checkpoint_lock
    assert lock.acquire(timeout=1) is True
    try:
        assert lock.acquire(timeout=1) is True, (
            "the signal handler may interrupt a save of its own thread: "
            "the checkpoint lock must be re-entrant")
        lock.release()
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# 2. atomic FB2 write
# ---------------------------------------------------------------------------

def test_write_to_file_keeps_the_previous_book_when_the_write_fails(tmp_path, monkeypatch):
    out = tmp_path / "book.fb2"
    out.write_text("old", encoding="utf-8")
    monkeypatch.setattr(app_module.os, "replace", MagicMock(side_effect=OSError("disk full")))
    try:
        app_module.write_to_file("new", str(out))
    except OSError:
        pass
    assert out.read_text(encoding="utf-8") == "old", (
        "a failed write must not truncate the previous book")
    assert not (tmp_path / "book.fb2.tmp").exists(), "temp file must be cleaned up"

    monkeypatch.undo()
    app_module.write_to_file("new", str(out))
    assert out.read_text(encoding="utf-8") == "new"


def test_write_to_file_success_leaves_no_temp_file(tmp_path):
    out = tmp_path / "book.fb2"
    app_module.write_to_file(["<FictionBook/>"], str(out))
    assert out.read_text(encoding="utf-8") == "<FictionBook/>"
    assert not os.path.exists(str(out) + ".tmp")


# ---------------------------------------------------------------------------
# 3. one writer of the checkpoint file, and the hard exit for in-flight chunks
# ---------------------------------------------------------------------------

def test_save_checkpoint_holds_the_checkpoint_lock(tmp_path, monkeypatch):
    eng = _engine()
    eng.checkpoint_fingerprint = 'fp'
    eng.book_path = '/tmp/book.fb2'
    eng.last_processed_chunk = 0
    eng.last_section_idx = 0
    eng.last_chunk_idx = 0
    eng._tfile_committed = 0
    eng.checkpoint_broken = False
    eng.total_source_len = 1
    eng.total_target_len = 1
    eng.synopsis_manager = type('S', (), {'synopsis_cache': {}})()
    eng.vocab_manager = None
    eng.start_time = __import__('datetime').datetime.now()

    held = {'n': 0}
    real_lock = TranslationEngine._checkpoint_lock

    class _CountingRLock:
        def acquire(self, *a, **kw):
            held['n'] += 1
            return real_lock.acquire(*a, **kw)

        def release(self):
            return real_lock.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *a):
            self.release()
            return False

    monkeypatch.setattr(TranslationEngine, '_checkpoint_lock', _CountingRLock())
    eng.save_checkpoint(str(tmp_path / 'c.json'))
    assert held['n'] > 0, "save_checkpoint must take the checkpoint lock"


def test_signal_handler_hard_exits_when_workers_run(tmp_path):
    """With chunks in flight a normal exit would wait for them (an LLM call
    lasts up to TIMEOUT_TRANSLATE); the checkpoint is already saved."""
    import inspect
    src = inspect.getsource(app_module.main)
    assert 'os._exit' in src, (
        "main()'s shutdown handler must hard-exit while workers are running")
    assert 'workers_running' in src