"""Exercise the native publish job and the real filesystem replacement boundary."""
from dataclasses import replace
import json
import os
import threading

import pytest
from fastapi.testclient import TestClient

from phonoteka import music_sync as sync
from phonoteka import db, media
from phonoteka.app import create_app
from test_backend import accept_publication_review, authenticated, drain, job, settings, synthetic


def run_job(client, headers, config, kind, ids=None, params=None):
    submitted = job(client, headers, kind, ids, params)
    drain(config)
    result = client.get("/api/jobs/" + submitted["id"]).json()
    assert result["state"] == "succeeded", result
    return result


class Scenario:
    def __init__(self, settings, client, identity_kind):
        self.settings = settings
        self.client = client
        self.headers = authenticated(client, settings)
        self.source = synthetic(settings)
        run_job(client, self.headers, settings, "scan")
        self.track = db.fetchone(settings.db_path, "SELECT id FROM tracks WHERE is_current=1")["id"]
        self.music = settings.state_dir.parent / "music"
        self.music.mkdir()
        self.state = settings.state_dir.parent / "sync-state"
        self.state.mkdir()
        info = self.music.stat()
        self.config = {"music": str(self.music), "ready": str(settings.publication_root / "Ready"),
                       "api_url": settings.app_url,
                       "music_identity": (sync.music_root_identity(self.music) if identity_kind == "persistent"
                                          else [info.st_dev, info.st_ino])}
        (settings.publication_root / "Ready").mkdir(parents=True, exist_ok=True)
        (self.state / "state.json").write_text(json.dumps({"schema": 1, "music_identity": self.config["music_identity"],
                                                           "tracks": {}, "conflicts": {}, "pending": None,
                                                           "delivered_count": 0, "queue": {}, "seen_jobs": []}), encoding="utf-8")

    def delivery(self):
        return sync.Delivery(self.config, self.state, self.client)

    def publish(self):
        accept_publication_review(self.client, self.headers, self.track)
        return run_job(self.client, self.headers, self.settings, "publish", [self.track])

    def apply(self):
        row = db.fetchone(self.settings.db_path, "SELECT sha256 FROM tracks WHERE id=?", (self.track,))
        response = self.client.post(f"/api/tracks/{self.track}/proposal",
                                    json={"tags": {"title": "Confirmed fixture"}},
                                    headers={**self.headers, "If-Match": '"' + row["sha256"] + '"'})
        assert response.status_code == 201, response.text
        run_job(self.client, self.headers, self.settings, "apply", [self.track])

    def initial_delivery(self):
        self.publish()
        delivery = self.delivery()
        assert delivery.cycle()["delivered_count"] == 1
        record = delivery.state["tracks"][self.track]
        return self.music / record["path"], record["sha256"]


@pytest.fixture(params=["legacy", "persistent"])
def scenario(settings, request):
    writable = replace(settings, read_only=False, storage_verified=True)
    with TestClient(create_app(writable), base_url=writable.app_url) as client:
        yield Scenario(writable, client, request.param)


def test_native_publication_replaces_only_after_confirmation(scenario):
    target, before = scenario.initial_delivery()
    scenario.apply()
    assert scenario.delivery().cycle()["delivered_count"] == 1
    assert media.sha256_file(target) == before
    scenario.publish()
    delivery = scenario.delivery()
    assert delivery.cycle()["delivered_count"] == 2
    record = delivery.state["tracks"][scenario.track]
    assert record["path"] == target.relative_to(scenario.music).as_posix()
    assert media.sha256_file(target) == record["sha256"] != before
    assert media.sha256_file(delivery.stage / record["backup"]) == before
    assert scenario.delivery().cycle()["delivered_count"] == 2
    result = db.fetchone(scenario.settings.db_path, "SELECT id FROM history WHERE track_id=? AND kind='publish' ORDER BY rowid DESC", (scenario.track,))
    run_job(scenario.client, scenario.headers, scenario.settings, "rollback_ready", [scenario.track],
            {"history_id": result["id"], "expected_ready_sha256": record["sha256"]})
    assert scenario.delivery().cycle()["delivered_count"] == 3
    assert media.sha256_file(target) == before


def test_event_consumer_waits_without_rereading_api_ledger_or_status(scenario, monkeypatch, tmp_path):
    stop = threading.Event()
    reads = []
    ledger_reads = []
    status_writes = []
    waits = []
    get = sync.Catalogue.get
    read_json = sync.read_json
    journal = media._journal

    def observe(catalogue, path, **params):
        reads.append(path)
        if path == "/api/jobs":
            assert params["settled_publication"] == "true"
        return get(catalogue, path, **params)

    def observe_ledger(path):
        ledger_reads.append(path.name)
        return read_json(path)

    def observe_status(path, document):
        if path == scenario.state / "status.json":
            status_writes.append(document["delivered_count"])
        return journal(path, document)

    class Watch:
        def __init__(self, directory):
            assert directory == tmp_path

        def __enter__(self):
            assert not reads
            return self

        def __exit__(self, *_):
            pass

        def barrier(self):
            pass

        def wait(self, timeout):
            waits.append(timeout)
            assert timeout is None
            assert ledger_reads == ["state.json"]
            if len(waits) == 1:
                assert status_writes == [0]
                assert "/api/jobs" in reads
                before = reads.copy()
                run_job(scenario.client, scenario.headers, scenario.settings, "scan")
                scenario.publish()
                assert reads == before
                assert status_writes == [0]
                return True
            assert status_writes == [0, 1]
            stop.set()
            return False

    monkeypatch.setattr(sync.Catalogue, "get", observe)
    monkeypatch.setattr(sync, "read_json", observe_ledger)
    monkeypatch.setattr(media, "_journal", observe_status)
    monkeypatch.setattr(sync, "runtime_directory", lambda: tmp_path)
    monkeypatch.setattr(sync, "PublicationWatch", Watch)
    assert sync.run_delivery(scenario.config, scenario.state, scenario.client, stop=stop) == 0
    assert waits == [None, None]
    state = read_json(scenario.state / "state.json")
    assert state["delivered_count"] == 1 and not state["queue"]
    record = state["tracks"][scenario.track]
    assert media.sha256_file(scenario.music / record["path"]) == record["sha256"]


@pytest.mark.parametrize("temporary", [True, False])
def test_consumer_retries_only_real_pending_work_and_drains_bounded_successes(tmp_path, monkeypatch, temporary):
    stop = threading.Event()
    waits = []
    delivered_counts = [0, 8, 10] if temporary else [8, 10]

    class Delivery:
        def __init__(self, *_):
            self.state = {"delivered_count": 0}

        def cycle(self):
            count = delivered_counts.pop(0)
            self.state["delivered_count"] = count
            return {"observed_at": 0, "state": "watching", "delivered_count": count,
                    "eligible_changes": 10 - count, "deferred": {"fixture": "destination_busy"} if count == 0 else {}}

    class Watch:
        def barrier(self):
            pass

        def wait(self, timeout):
            waits.append(timeout)
            if timeout is None:
                assert not delivered_counts
                stop.set()
            return False

    monkeypatch.setattr(sync, "runtime_directory", lambda: tmp_path)
    monkeypatch.setattr(sync, "PublicationWatch", lambda _: sync.nullcontext(Watch()))
    monkeypatch.setattr(sync, "Delivery", Delivery)
    assert sync.run_delivery({}, tmp_path, None, stop=stop) == 0
    assert waits == ([sync.RETRY_INITIAL, None] if temporary else [None])


def test_health_requires_active_writer_but_not_recent_idle_status(tmp_path):
    (tmp_path / "status.json").write_text('{"state":"watching","observed_at":0}', encoding="utf-8")
    with (tmp_path / "writer.lock").open("w") as writer:
        assert not sync.delivery_healthy(tmp_path)
        sync.fcntl.flock(writer.fileno(), sync.fcntl.LOCK_EX)
        assert sync.delivery_healthy(tmp_path)
    assert not sync.delivery_healthy(tmp_path)


def test_existing_ledger_gains_idle_receipt_without_recopying_or_rebinding(scenario, monkeypatch):
    target, before = scenario.initial_delivery()
    inode = target.stat().st_ino
    state_path = scenario.state / "state.json"
    established = json.loads(state_path.read_text(encoding="utf-8"))
    established.pop("publication_revision")
    state_path.write_text(json.dumps(established), encoding="utf-8")
    reads = []
    get = sync.Catalogue.get

    def observe(catalogue, path, **params):
        reads.append(path)
        return get(catalogue, path, **params)

    monkeypatch.setattr(sync.Catalogue, "get", observe)
    delivery = scenario.delivery()
    assert delivery.cycle()["delivered_count"] == 1
    assert "/api/jobs" in reads
    stored = json.loads(state_path.read_text(encoding="utf-8"))
    receipt = stored.pop("publication_revision")
    assert stored == established

    # The receipt survives a fresh process while the DSM ledger remains bound.
    reads.clear()
    restarted = scenario.delivery()
    assert restarted.cycle()["delivered_count"] == 1
    assert reads == ["/api/jobs/publication-revision"]
    assert restarted.state["publication_revision"] == receipt
    assert target.stat().st_ino == inode
    assert media.sha256_file(target) == before


def test_publication_settled_during_catalogue_scan_is_not_hidden_by_idle_receipt(scenario, monkeypatch):
    delivery = scenario.delivery()
    get = delivery.catalogue.get
    published = []

    def settle_after_publish_page(path, **params):
        result = get(path, **params)
        if path == "/api/jobs" and params.get("kind") == "publish" and not published:
            published.append(scenario.publish())
        return result

    monkeypatch.setattr(delivery.catalogue, "get", settle_after_publish_page)
    assert delivery.cycle()["delivered_count"] == 0
    assert len(published) == 1
    assert "publication_revision" not in delivery.state
    assert "publication_revision" not in json.loads((scenario.state / "state.json").read_text(encoding="utf-8"))

    # A process restart must scan again and discover the publication it missed.
    restarted = scenario.delivery()
    assert restarted.cycle()["delivered_count"] == 1
    record = restarted.state["tracks"][scenario.track]
    assert media.sha256_file(scenario.music / record["path"]) == record["sha256"]
    assert restarted.state["publication_revision"]


def test_queued_delivery_rechecks_publication_gate_when_revision_is_unchanged(scenario, monkeypatch):
    scenario.publish()
    delivery = scenario.delivery()

    def hold_destination(_approved):
        raise sync.Deferred("destination_busy")

    with monkeypatch.context() as pending:
        pending.setattr(delivery, "deliver", hold_destination)
        assert delivery.cycle()["deferred"] == {scenario.track: "destination_busy"}
    revision = delivery.state["publication_revision"]
    get = delivery.catalogue.get
    reads = []
    publication_path = f"/api/tracks/{scenario.track}/publication"

    def revoked_gate(path, **params):
        reads.append(path)
        result = get(path, **params)
        if path == publication_path:
            # Rights may expire after publication without changing its job.
            result["gate"]["state"] = "blocked"
        return result

    monkeypatch.setattr(delivery.catalogue, "get", revoked_gate)
    result = delivery.cycle()
    assert "/api/jobs" not in reads and publication_path in reads
    assert delivery.state["publication_revision"] == revision
    assert result["deferred"] == {scenario.track: "publication_review_required"}
    assert result["delivered_count"] == 0 and result["eligible_changes"] == 1
    assert not list(scenario.music.iterdir())


def test_untracked_ready_and_unsettled_publication_are_held(scenario):
    ready = scenario.settings.publication_root / "Ready"
    ready.mkdir(exist_ok=True)
    (ready / "untracked.flac").write_bytes(b"unapproved")
    assert scenario.delivery().cycle()["registered"] == 0
    submitted = scenario.publish()
    with db.transaction(scenario.settings.db_path) as conn:
        conn.execute("UPDATE jobs SET state='running' WHERE id=?", (submitted["id"],))
    result = scenario.delivery().cycle()
    assert result["registered"] == 0
    assert result["eligible_changes"] == 0
    assert not list(scenario.music.iterdir())


def test_drive_edit_is_preserved(scenario):
    target, _ = scenario.initial_delivery()
    target.write_bytes(b"edited through Drive")
    scenario.apply()
    scenario.publish()
    result = scenario.delivery().cycle()
    assert result["conflicts"][scenario.track]["code"] == "music_revision_conflict"
    assert result["delivered_count"] == 1
    assert target.read_bytes() == b"edited through Drive"


def test_drive_index_links_keep_old_and_new_inodes_readable(scenario, monkeypatch):
    target, before = scenario.initial_delivery()
    target.chmod(0o640)
    os.setxattr(target, "user.drive_test", b"keep access metadata")
    old_alias = scenario.music.parent / "drive-index-old"
    new_alias = scenario.music.parent / "drive-index-new"
    old_inode = target.stat().st_ino
    os.link(target, old_alias)
    scenario.apply()
    scenario.publish()
    exchange = sync.exchange

    def index_new_inode(source, destination):
        exchange(source, destination)
        os.link(destination, new_alias)

    monkeypatch.setattr(sync, "exchange", index_new_inode)
    delivery = scenario.delivery()
    result = delivery.cycle()
    assert result["delivered_count"] == 2 and not result["conflicts"] and not result["deferred"]
    record = delivery.state["tracks"][scenario.track]
    backup = delivery.stage / record["backup"]
    assert sync.stable_hash(backup)[0] == sync.stable_hash(old_alias)[0] == before
    assert backup.stat().st_ino == old_alias.stat().st_ino == old_inode
    assert sync.stable_hash(target)[0] == sync.stable_hash(new_alias)[0] == record["sha256"] != before
    assert target.stat().st_ino == new_alias.stat().st_ino != old_inode
    assert target.stat().st_mode & 0o777 == old_alias.stat().st_mode & 0o777 == 0o640
    assert os.getxattr(target, "user.drive_test") == os.getxattr(old_alias, "user.drive_test") == b"keep access metadata"


def test_race_restores_displaced_drive_edit(scenario, monkeypatch):
    target, _ = scenario.initial_delivery()
    scenario.apply()
    scenario.publish()
    original = sync.exchange
    calls = []
    def race(source, destination):
        if not calls:
            destination.write_bytes(b"Drive writer after compare")
        calls.append(True)
        original(source, destination)
    monkeypatch.setattr(sync, "exchange", race)
    result = scenario.delivery().cycle()
    assert len(calls) == 2
    assert result["conflicts"][scenario.track]["code"] == "music_changed_during_commit"
    assert target.read_bytes() == b"Drive writer after compare"


def test_restart_reconciles_commit_without_copying_again(scenario, monkeypatch):
    target, before = scenario.initial_delivery()
    scenario.apply()
    scenario.publish()
    delivery = scenario.delivery()
    def crash(_pending):
        raise SystemExit("interrupted after file commit")
    monkeypatch.setattr(delivery, "finish", crash)
    with pytest.raises(SystemExit):
        delivery.cycle()
    inode = target.stat().st_ino
    sha = media.sha256_file(target)
    assert sha != before
    assert scenario.delivery().cycle()["delivered_count"] == 2
    assert target.stat().st_ino == inode
    assert media.sha256_file(target) == sha


def test_missing_or_replaced_root_fails_closed(scenario):
    scenario.publish()
    (scenario.music.parent / "other").mkdir()
    scenario.config["music"] = str(scenario.music.parent / "other")
    with pytest.raises(sync.Deferred, match="music_root_changed"):
        scenario.delivery().cycle()
