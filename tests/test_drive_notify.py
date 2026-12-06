"""Exercise the native notice pass without a DSM service or network."""
import errno
import hashlib
import json
import os
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from phonoteka import drive_notify as notify
from phonoteka import music_sync
from phonoteka import publication_signal


@pytest.fixture(params=["legacy", "persistent"])
def scenario(tmp_path, request):
    music = tmp_path / "Music"
    state = tmp_path / "notice-state"
    music.mkdir()
    state.mkdir()
    target = music / "confirmed.mp3"
    target.write_bytes(b"confirmed audio")
    os.utime(target, ns=(1_000_000_000, 1_000_000_000))
    identity = music_sync.music_root_identity(music) if request.param == "persistent" else notify.identity(music)
    data = {"schema": 1, "music_identity": identity, "tracks": {
        "confirmed": {"path": target.name, "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                      "publication_id": uuid4().hex, "job_id": str(uuid4()), "delivered_at": time.time() - 60},
        "seed": {"path": "prior.mp3", "sha256": "a" * 64},
    }}
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps(data))
    return target, ledger, state


def test_uses_exact_delivery_and_never_repeats(scenario):
    target, ledger, state = scenario
    status = notify.run(target.parent, ledger, state)
    assert status["notified"] == 1 and status["pending"] == status["conflicts"] == 0
    assert target.read_bytes() == b"confirmed audio"
    mtime = target.stat().st_mtime_ns
    assert mtime > 1_000_000_000
    status = notify.run(target.parent, ledger, state)
    assert status["notified"] == status["pending"] == 0
    assert target.stat().st_mtime_ns == mtime


def test_foreign_edit_is_neither_overwritten_nor_notified(scenario):
    target, ledger, state = scenario
    target.write_bytes(b"external edit")
    mtime = target.stat().st_mtime_ns
    status = notify.run(target.parent, ledger, state)
    assert status["conflicts"] == 1 and status["notified"] == 0
    assert target.read_bytes() == b"external edit" and target.stat().st_mtime_ns == mtime


def test_root_identity_is_pinned(scenario):
    target, ledger, state = scenario
    wrong = target.parent.with_name("replacement")
    wrong.mkdir()
    with pytest.raises(ValueError, match="wrong_music_ledger"):
        notify.run(wrong, ledger, state)
    assert not list(state.iterdir())


def test_same_digest_symlink_is_held(scenario):
    target, ledger, state = scenario
    elsewhere = target.parent.with_name("other.mp3")
    target.rename(elsewhere)
    target.symlink_to(elsewhere)
    status = notify.run(target.parent, ledger, state)
    assert status["conflicts"] == 1 and status["notified"] == 0
    assert elsewhere.stat().st_mtime_ns == 1_000_000_000


def test_unknown_persistent_identity_is_rejected(scenario):
    target, ledger, state = scenario
    data = json.loads(ledger.read_text())
    data["music_identity"] = {"kind": "unknown", "fsid": "0000000000000001", "inode": "1"}
    ledger.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="wrong_music_ledger"):
        notify.run(target.parent, ledger, state)
    assert not list(state.iterdir())


def test_watch_subscribes_then_waits_for_delivery_and_one_maturity_deadline(scenario, monkeypatch):
    target, ledger, state = scenario
    data = json.loads(ledger.read_text())
    del data["tracks"]["confirmed"]["delivered_at"]
    ledger.write_text(json.dumps(data))
    current = [1000.0]
    waits = []
    handlers = {}

    def set_handler(kind, handler):
        previous = handlers.get(kind)
        handlers[kind] = handler
        return previous

    class Watcher:
        def __init__(self, parent, name, mask):
            assert (parent, name, mask) == (ledger.parent, ledger.name, publication_signal.MOVED_TO)

        def __enter__(self):
            assert not list(state.iterdir())
            return self

        def __exit__(self, *_):
            pass

        def wait(self, timeout):
            waits.append(timeout)
            if len(waits) == 1:
                assert timeout is None
                assert target.stat().st_mtime_ns == 1_000_000_000
                data["tracks"]["confirmed"]["delivered_at"] = current[0]
                notify.save(ledger, data)
            elif len(waits) == 2:
                assert timeout == notify.NOTICE_DELAY
                assert target.stat().st_mtime_ns == 1_000_000_000
                current[0] += timeout
            else:
                assert len(waits) == 3 and timeout is None
                assert target.stat().st_mtime_ns == int(current[0] * 1e9)
                handlers[2]()

        def interrupt(self):
            pass

    monkeypatch.setattr(publication_signal, "FileWatch", Watcher)
    monkeypatch.setattr(notify, "time", SimpleNamespace(time=lambda: current[0], time_ns=lambda: int(current[0]*1e9)))
    monkeypatch.setattr(notify, "signal", SimpleNamespace(SIGINT=1, SIGTERM=2, signal=set_handler))
    notify.watch(target.parent, ledger, state)
    assert waits == [None, notify.NOTICE_DELAY, None]
    assert json.loads((state / "status.json").read_text())["notified"] == 1
    assert not handlers[1] and not handlers[2]


def test_watch_drains_multiple_batches_and_then_has_no_deadline(scenario, monkeypatch):
    target, ledger, state = scenario
    data = json.loads(ledger.read_text())
    data["tracks"] = {str(index): data["tracks"]["confirmed"] for index in range(9)}
    ledger.write_text(json.dumps(data))
    calls = []

    def do_notify(_music, _identity, _ledger, key, _record):
        calls.append(key)
        return {"status": "notified"}

    monkeypatch.setattr(notify, "notify", do_notify)
    retries = {}
    first, due = notify._reconcile(target.parent, ledger, state, retries)
    assert len(calls) == first["notified"] == notify.NOTICE_BATCH and first["pending"] == 1
    assert due <= time.time()
    second, due = notify._reconcile(target.parent, ledger, state, retries)
    assert second["notified"] == 1 and second["pending"] == 0 and due is None
    assert len(calls) == len(set(calls)) == 9


def test_watch_retries_only_a_pending_delivery_and_respects_backoff(scenario, monkeypatch):
    target, ledger, state = scenario
    current = [time.time()]
    calls = []

    def do_notify(*_):
        calls.append(current[0])
        if len(calls) == 1:
            raise OSError(errno.EAGAIN, "temporary file activity")
        return {"status": "notified"}

    monkeypatch.setattr(notify, "notify", do_notify)
    monkeypatch.setattr(notify, "time", SimpleNamespace(time=lambda: current[0]))
    retries = {}
    first, due = notify._reconcile(target.parent, ledger, state, retries)
    assert first["pending"] == 1 and due == current[0] + notify.RETRY_DELAY
    current[0] += 3
    deferred, due_after_unrelated_event = notify._reconcile(target.parent, ledger, state, retries)
    assert deferred["errors"] == first["errors"] and due_after_unrelated_event == due and len(calls) == 1
    current[0] = due
    settled, next_due = notify._reconcile(target.parent, ledger, state, retries)
    assert settled["notified"] == 1 and settled["pending"] == 0 and next_due is None
    assert len(calls) == 2 and not retries
