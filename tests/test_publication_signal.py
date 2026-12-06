"""Publication hints must neither expose uncommitted work nor require polling."""
from contextlib import closing
import os
import sqlite3
import sys
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from phonoteka import publication_signal as signal


pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='Linux shared mount uses inotify and flock')


def test_subscriber_waits_for_commit_and_stops_without_another_hint(tmp_path, monkeypatch):
    monkeypatch.setenv('PHONOTEKA_RUNTIME_DIR', str(tmp_path))
    database = tmp_path / 'catalogue.db'
    with closing(sqlite3.connect(database)) as writer:
        writer.execute('CREATE TABLE published (id TEXT)')
        writer.commit()
        signal.initialize()
        touched = Event()
        visible = Event()
        rows = []
        stopped = []
        with signal.PublicationWatch(tmp_path) as watch:
            def consume():
                if watch.wait(2):
                    touched.set()
                    watch.barrier()
                    with closing(sqlite3.connect(database)) as reader:
                        rows.extend(reader.execute('SELECT id FROM published').fetchall())
                    visible.set()
                    stopped.append(watch.wait())

            thread = Thread(target=consume)
            thread.start()
            try:
                conn = SimpleNamespace()
                signal.mark(conn, 'publish', 'succeeded')
                writer.execute("INSERT INTO published VALUES ('ready')")
                with signal.before_commit(conn):
                    assert touched.wait(2)
                    assert not visible.wait(.04)
                    writer.commit()
                assert visible.wait(2)
                assert rows == [('ready',)]
            finally:
                watch.interrupt()
                thread.join(3)
            assert stopped == [False]


def test_only_deliverable_terminal_changes_signal(tmp_path, monkeypatch):
    monkeypatch.setenv('PHONOTEKA_RUNTIME_DIR', str(tmp_path))
    with signal.PublicationWatch(tmp_path) as watch:
        signal.initialize()
        for kind, state in [('apply', 'succeeded'), ('publish', 'running'), ('publish', 'cancelled')]:
            conn = SimpleNamespace()
            signal.mark(conn, kind, state)
            with signal.before_commit(conn):
                pass
        assert not watch.wait(.04)
        conn = SimpleNamespace()
        signal.mark(conn, 'rollback_ready', 'cancelled_partial')
        with signal.before_commit(conn):
            pass
        assert watch.wait(.5)


def test_drive_watcher_only_wakes_on_atomic_ledger_publish(tmp_path):
    with signal.FileWatch(tmp_path, 'state.json', signal.MOVED_TO) as watch:
        draft = tmp_path / 'draft'
        draft.write_text('{}')
        os.replace(draft, tmp_path / 'status.json')
        assert not watch.wait(.04)
        draft.write_text('{}')
        os.replace(draft, tmp_path / 'state.json')
        assert watch.wait(.5)
