"""Queue scheduling uses durable submissions, never a timer or a real ASR model."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import queue
import sqlite3
import threading
import time

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from phonoteka import inference


SCHEMA = "CREATE TABLE jobs(id TEXT PRIMARY KEY,input TEXT NOT NULL,state TEXT NOT NULL,result TEXT,created REAL NOT NULL,updated REAL NOT NULL)"


@pytest.fixture
def service(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    source = work / "synthetic.wav"
    source.write_bytes(b"synthetic queue fixture, not decoded")
    secret = tmp_path / "secret"
    secret.write_text("synthetic-queue-test-key")
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(inference, "ROOT", work)
    monkeypatch.setattr(inference, "STATE", state)
    monkeypatch.setattr(inference, "SECRET", secret)

    class FakeModel:
        def __init__(self):
            self.calls = []

        def run(self, body, *, cancel_event=None):
            self.calls.append(body)
            return {"input_sha256": body["sha256"], "words": []}

        def request_stop(self):
            pass

        def close(self):
            pass

    model = FakeModel()
    monkeypatch.setattr(inference, "MODEL_WORKER", model)
    body = {"relative_path": source.name, "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
    headers = {"Authorization": "Bearer synthetic-queue-test-key"}
    return state, model, body, headers


def request(headers):
    return Request({"type": "http", "app": inference.app,
                    "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()]})


def track_claims(monkeypatch):
    original = inference.claim_queued_job
    empty = queue.Queue()
    claims = []

    def claim():
        row = original()
        claims.append(None if row is None else row["id"])
        if row is None:
            empty.put(len(claims))
        return row

    monkeypatch.setattr(inference, "claim_queued_job", claim)
    return claims, empty


def test_idle_does_not_query_and_authorized_commit_wakes_sync_consumer(service, monkeypatch):
    state, model, body, headers = service
    claims, empty = track_claims(monkeypatch)
    with TestClient(inference.app) as client:
        assert empty.get(timeout=3) == 1
        time.sleep(1.1)  # Covers two iterations of the removed 500 ms poll.
        assert claims == [None]
        assert client.post("/jobs", json=body).status_code == 401
        assert claims == [None]
        original_notify = inference.app.state.queue_wakeup.notify
        notifications = []

        def notify_after_commit():
            # A distinct connection must already see the durable queued row.
            with sqlite3.connect(state / "jobs.sqlite3") as conn:
                assert conn.execute("SELECT COUNT(*) FROM jobs WHERE state='queued'").fetchone()[0] == 1
            notifications.append(threading.get_ident())
            original_notify()

        monkeypatch.setattr(inference.app.state.queue_wakeup, "notify", notify_after_commit)
        accepted = client.post("/jobs", headers=headers, json=body)
        assert accepted.status_code == 202
        identity = accepted.json()["id"]
        assert empty.get(timeout=3) == 3
        assert claims == [None, identity, None]
        assert client.get("/jobs/" + identity, headers=headers).json()["state"] == "succeeded"
        assert len(model.calls) == len(notifications) == 1
        assert client.post("/jobs", headers=headers, json=body).json()["id"] == identity
        time.sleep(1.1)
        assert claims == [None, identity, None]
        assert len(model.calls) == len(notifications) == 1


def test_startup_drains_durable_queue_and_adds_index_without_replaying_terminal_jobs(service, monkeypatch):
    state, model, body, headers = service
    data = inference.Input(**body).model_dump()
    identity = inference.identity(data)
    now = time.time()
    with sqlite3.connect(state / "jobs.sqlite3") as conn:
        conn.execute(SCHEMA)
        conn.executemany("INSERT INTO jobs VALUES(?,?,'succeeded',?,?,?)", [
            (f"old-{index}", json.dumps({"terminal_payload": "x" * 4096}), '{"preserved":true}', now - 10, now - 1)
            for index in range(566)
        ])
        conn.execute("INSERT INTO jobs VALUES(?,?,'queued',NULL,?,?)", (identity, json.dumps(data), now, now))
        conn.execute("INSERT INTO jobs VALUES('interrupted-fixture','{}','running',NULL,?,?)", (now, now))
        conn.execute("INSERT INTO jobs VALUES('cancel-fixture','{}','cancelling',NULL,?,?)", (now, now))
    claims, empty = track_claims(monkeypatch)
    with TestClient(inference.app) as client:
        assert empty.get(timeout=3) == 2
        assert claims == [identity, None]
        assert len(model.calls) == 1
        assert client.get("/jobs/" + identity, headers=headers).json()["state"] == "succeeded"
        with sqlite3.connect(state / "jobs.sqlite3") as conn:
            plan = " ".join(row[3] for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT id,input FROM jobs WHERE state='queued' ORDER BY created LIMIT 1"))
            assert "SEARCH jobs USING INDEX jobs_state_created" in plan
            assert "SCAN jobs" not in plan and "TEMP B-TREE" not in plan
            assert conn.execute("SELECT COUNT(*) FROM jobs WHERE id LIKE 'old-%' AND state='succeeded' AND result=?", ('{"preserved":true}',)).fetchone()[0] == 566
            assert conn.execute("SELECT state FROM jobs WHERE id='interrupted-fixture'").fetchone()[0] == "interrupted"
            assert conn.execute("SELECT state FROM jobs WHERE id='cancel-fixture'").fetchone()[0] == "cancelled"


def test_commit_between_empty_query_and_wait_is_not_lost(service, monkeypatch):
    _, model, body, headers = service
    selected_empty = threading.Event()
    commit_finished = threading.Event()
    drained = queue.Queue()
    original = inference.claim_queued_job
    first = True

    def claim():
        nonlocal first
        row = original()
        if row is None and first:
            first = False
            selected_empty.set()
            # Hold the event loop at exactly the empty-query/wait boundary while
            # the sync endpoint commits and schedules call_soon_threadsafe.
            assert commit_finished.wait(3)
        elif row is None:
            drained.put(True)
        return row

    monkeypatch.setattr(inference, "claim_queued_job", claim)

    def submit_during_transition():
        assert selected_empty.wait(3)
        try:
            return inference.submit(inference.Input(**body), request(headers))
        finally:
            commit_finished.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        submitted = pool.submit(submit_during_transition)
        with TestClient(inference.app) as client:
            identity = submitted.result(timeout=3)["id"]
            assert drained.get(timeout=3)
            assert client.get("/jobs/" + identity, headers=headers).json()["state"] == "succeeded"
            assert len(model.calls) == 1


def test_failed_submission_commit_does_not_notify_or_leave_queued_work(service, monkeypatch):
    state, model, body, headers = service
    with sqlite3.connect(state / "jobs.sqlite3") as conn:
        conn.execute(SCHEMA)
    notifications = []

    class Wakeup:
        def notify(self):
            notifications.append(True)

    class FailedCommit(sqlite3.Connection):
        def __exit__(self, exc_type, exc_value, traceback):
            self.rollback()
            self.close()
            raise sqlite3.OperationalError("injected commit failure")

    def fail_commit():
        connection = sqlite3.connect(state / "jobs.sqlite3", factory=FailedCommit)
        connection.row_factory = sqlite3.Row
        return connection

    monkeypatch.setattr(inference.app.state, "queue_wakeup", Wakeup(), raising=False)
    monkeypatch.setattr(inference, "connect", fail_commit)
    with pytest.raises(sqlite3.OperationalError, match="commit failure"):
        inference.submit(inference.Input(**body), request(headers))
    assert notifications == [] and model.calls == []
    with sqlite3.connect(state / "jobs.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
