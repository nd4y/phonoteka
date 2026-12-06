"""Exercise publication wake producers and revision-consistent history pages."""
from phonoteka import db, provider_policy, publication_signal
from phonoteka.worker import Worker
from test_backend import authenticated, client, settings


def insert_job(settings, job_id, kind, state, day, *, completed=0, payload=None):
    timestamp = f"2026-01-{day:02d}T00:00:00+00:00"
    with db.transaction(settings.db_path) as conn:
        epoch = conn.execute("SELECT value FROM settings WHERE key='auth_epoch'").fetchone()[0]
        conn.execute(
            "INSERT INTO jobs(id,kind,state,stage,payload,total,completed,created_at,updated_at,auth_epoch)"
            " VALUES(?,?,?,?,?,2,?,?,?,?)",
            (job_id, kind, state, state, db.encode(payload or {}), completed, timestamp, timestamp, epoch),
        )


def test_publication_pages_use_the_revision_row_set(client, settings):
    authenticated(client, settings)
    insert_job(settings, "older", "publish", "succeeded", 1)
    insert_job(settings, "newer", "publish", "completed_with_errors", 2)
    insert_job(settings, "restore", "rollback_ready", "cancelled_partial", 3)
    insert_job(settings, "unrelated", "analyze", "succeeded", 4)

    def page(index):
        reply = client.get("/api/jobs", params={"settled_publication": True, "kind": "publish",
                                               "page_size": 1, "page": index})
        assert reply.status_code == 200
        return reply.json()

    first = page(1)
    assert first["total"] == 2 and first["items"][0]["id"] == "newer"
    revision = client.get("/api/jobs/publication-revision").json()["revision"]

    # This insertion would otherwise shift the second offset and omit the
    # older settled job, even though the settlement revision remains stable.
    insert_job(settings, "queued-after-page-one", "publish", "queued", 5)
    second = page(2)
    assert second["total"] == 2 and second["items"][0]["id"] == "older"
    assert client.get("/api/jobs/publication-revision").json()["revision"] == revision


def test_worker_settlement_marks_publish_and_owner_cancel_marks_partial_rollback(client, settings, monkeypatch):
    headers = authenticated(client, settings)
    marked = []
    monkeypatch.setattr(publication_signal, "mark", lambda conn, kind, state: marked.append((kind, state)))
    insert_job(settings, "publishing", "publish", "running", 1, completed=2)
    insert_job(settings, "paused-rollback", "rollback_ready", "paused", 2, completed=1)
    worker = Worker(settings)
    try:
        worker.finish("publishing", "succeeded")
    finally:
        worker.pool.shutdown()
    cancelled = client.post("/api/jobs/paused-rollback/cancel", headers=headers)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["state"] == "cancelled_partial"
    assert marked == [("publish", "succeeded"), ("rollback_ready", "cancelled_partial")]


def test_policy_cleanup_marks_partial_publication(client, settings, monkeypatch):
    marked = []
    monkeypatch.setattr(publication_signal, "mark", lambda conn, kind, state: marked.append((kind, state)))
    monkeypatch.setattr(provider_policy, "redact_payload",
                        lambda conn, payload: {**payload, "policy_omitted_fields": ["lrc"]})
    insert_job(settings, "expired-partial", "publish", "paused", 1, completed=1,
               payload={"items": [{"proposal": {"lrc": "[00:01.00]Fixture"}}]})

    assert provider_policy.cleanup_batch(settings)["changed"] == 1
    assert db.fetchone(settings.db_path, "SELECT state FROM jobs WHERE id='expired-partial'")["state"] == "cancelled_partial"
    assert marked == [("publish", "cancelled_partial")]
