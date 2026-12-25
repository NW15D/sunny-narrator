"""VocabularyManager takes an RLock around shared state (port c169697 slice, #287).

Two parallel chunk workers touch the vocabulary dict, the matched-terms cache
and session_candidates at once; the lock is an RLock because the record/merge
helpers nest into each other.
"""
import threading


def test_vocabulary_manager_has_an_rlock():
    from src.vocabulary_manager import VocabularyManager
    mgr = VocabularyManager('/books/x.fb2')
    assert isinstance(mgr._lock, type(threading.RLock()))


def test_nested_merge_and_get_vocab_do_not_deadlock():
    from src.vocabulary_manager import VocabularyManager
    mgr = VocabularyManager('/books/x.fb2')
    mgr.load()
    done = []

    def worker():
        mgr.record_dictionary_candidates([{'source': 'Alice', 'target': 'Алиса',
                                           'category': 'PERSON', 'gender': 'she'}])
        mgr.get_vocab_for_chunk('Alice walked in.', 0, 0)
        done.append(True)

    t = threading.Thread(target=worker)
    t.start()
    t.join(timeout=10)
    assert not t.is_alive(), 'the vocabulary lock deadlocked'
    assert done == [True]
