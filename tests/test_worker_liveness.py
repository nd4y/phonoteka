"""The shared RAM heartbeat preserves restart proof without SQLite writes."""
from dataclasses import replace
import time

from fastapi.testclient import TestClient

from phonoteka import db, worker_liveness
from phonoteka.app import create_app
from phonoteka.worker import Worker
from test_backend import authenticated, settings
from test_interrupted_cancellation import interrupted


def test_configured_runtime_heartbeat_does_not_write_a_sqlite_setting(settings, tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setenv("PHONOTEKA_RUNTIME_DIR", str(runtime))

    def no_sqlite_write(*args):
        raise AssertionError("A RAM heartbeat must not open a SQLite writer")

    monkeypatch.setattr(db, "set_setting", no_sqlite_write)
    worker = Worker(settings)
    try:
        assert worker_liveness.read(settings.db_path) == {}
        worker.state = "idle"
        worker.heartbeat()
        current = worker_liveness.read(settings.db_path)
        assert worker_liveness.online(current, now=current["at"] + 29)
        assert not worker_liveness.online(current, now=current["at"] + 30)
        assert current["instance_id"] == settings.instance_id
        assert current["activity_generation"] == worker.activity_generation
        assert current["read_only"] is True
        assert current["file_workers"] == settings.file_workers
        assert current["io_threads"] == settings.io_threads
        assert not settings.db_path.exists()
        worker.state = "stopped"
        worker.heartbeat()
        stopped = worker_liveness.read(settings.db_path)
        assert stopped["state"] == "stopped"
        assert not worker_liveness.online(stopped, now=stopped["at"])
        assert list(runtime.iterdir()) == [runtime / worker_liveness.FILENAME]
    finally:
        worker.pool.shutdown()


def test_runtime_recovery_does_not_accept_a_fresh_legacy_heartbeat(settings, tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setenv("PHONOTEKA_RUNTIME_DIR", str(runtime))
    cfg = replace(settings, read_only=False, storage_verified=True)
    worker = Worker(cfg)
    try:
        with TestClient(create_app(cfg), base_url=cfg.app_url) as client:
            headers = authenticated(client, cfg)
            job_id, _ = interrupted(client, cfg, headers)
            worker.recover_jobs()
            after_recovery = {"at": time.time(), "state": "idle", "read_only": False,
                              "instance_id": cfg.instance_id}
            db.set_setting(cfg.db_path, worker_liveness.SETTING, db.encode(after_recovery))
            uri = f"/api/jobs/{job_id}/cancel"
            assert client.post(uri, headers=headers).json()["code"] == "job_recovery_pending"
            worker_liveness.write(cfg.db_path, {**after_recovery, "at": after_recovery["at"] - 1})
            assert client.post(uri, headers=headers).json()["code"] == "job_recovery_pending"
            worker.state = "idle"
            worker.heartbeat()
            cancelled = client.post(uri, headers=headers)
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["state"] == "cancelled_partial"
            assert db.setting(cfg.db_path, worker_liveness.SETTING) == db.encode(after_recovery)
    finally:
        worker.pool.shutdown()
