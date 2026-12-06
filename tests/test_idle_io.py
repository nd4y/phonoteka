"""Idle paths must not materialize historical payloads or skip expiry enforcement."""
import json
import sqlite3
import time

import pytest

from phonoteka import db, provider_policy as policy
from phonoteka.app import public_job
from phonoteka.metrics import DatabaseCollector
from test_backend import authenticated, client, settings, seed
from test_provider_policy import grant, lyrics


def insert_job(conn, identity, payload, *, kind='scan', state='succeeded', stage=None):
    conn.execute('INSERT INTO jobs(id,kind,state,stage,payload,total,completed,failed,created_at,updated_at) VALUES(?,?,?,?,?,3,2,1,?,?)',
                 (identity, kind, state, stage or state, db.encode(payload), db.utcnow(), db.utcnow()))


def test_list_status_matches_full_rows_without_reading_frozen_payload(client, settings, monkeypatch):
    authenticated(client, settings)
    with db.transaction(settings.db_path) as conn:
        for index, version in enumerate((0, 7, True, 'bad')):
            insert_job(conn, f'list-{index}', {'items': [{'large': 'x' * 200000}],
                'trigger': 'metadata-preparation-v1', 'params': {'reconcile_root': True},
                'pause_requested': index == 1, 'authorization_version': version,
                'scan_inventory': {'mode':'incremental','discovered':25,'unchanged':22,'not_public':'x'*200000},
                'authorization_wait': {'reason': 'authorization_revoked'}, 'export_progress': {'completed': 2}},
                kind='export_ready' if index == 0 else 'scan', state='waiting_authorization' if index == 2 else 'succeeded')
    expected = {r['id']: public_job(settings, r) for r in db.fetchall(settings.db_path, 'SELECT * FROM jobs')}
    assert expected['list-2']['authorization']['reason'] == 'authorization_revoked'
    assert expected['list-2']['authorization']['version'] == 0
    assert expected['list-1']['scan_inventory'] == {'mode':'incremental','discovered':25,'unchanged':22}
    original = db.connect

    def light_connection(*args, **kwargs):
        conn = original(*args, **kwargs)
        def authorize(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and table == 'jobs' and column == 'payload':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        conn.set_authorizer(authorize)
        return conn

    monkeypatch.setattr(db, 'connect', light_connection)
    response = client.get('/api/jobs?active_first=true&recoverable_first=true')
    assert response.status_code == 200, response.text
    assert {r['id']: r for r in response.json()['items']} == expected
    assert response.json()['total'] == 4


def test_existing_job_projection_is_upgraded_before_new_summary_writes(client, settings):
    with db.transaction(settings.db_path) as conn:
        conn.execute('DROP TRIGGER job_status_update')
        conn.execute("CREATE TRIGGER job_status_update AFTER UPDATE OF payload ON jobs BEGIN UPDATE job_status SET public_payload='{}' WHERE job_id=NEW.id; END")
        insert_job(conn, 'scan-extension', {'items':[{'large':'x'*200000}]})
    db.initialize(settings.db_path)
    with db.transaction(settings.db_path) as conn:
        payload = {'items':[{'large':'x'*200000}], 'scan_inventory':{'mode':'incremental','discovered':25,'unchanged':22}}
        conn.execute('UPDATE jobs SET payload=? WHERE id=?', (db.encode(payload),'scan-extension'))
        saved = json.loads(conn.execute('SELECT public_payload FROM job_status WHERE job_id=?',('scan-extension',)).fetchone()[0])
        assert saved['scan_inventory'] == payload['scan_inventory'] and 'items' not in saved
        assert len(db.encode(saved)) < 1000


def test_invalid_scan_summary_cannot_expand_small_status_projection(client, settings):
    with db.transaction(settings.db_path) as conn:
        insert_job(conn,'malformed-scan-summary',{'scan_inventory':{'mode':{'large':'x'*200000},'discovered':['x'*200000],'unchanged':'x'*200000}})
        saved = conn.execute('SELECT public_payload FROM job_status WHERE job_id=?',('malformed-scan-summary',)).fetchone()[0]
        assert len(saved) < 1000
        assert json.loads(saved)['scan_inventory'] == {'mode':None,'discovered':None,'unchanged':None}
    malformed = db.fetchone(settings.db_path,'SELECT * FROM jobs WHERE id=?',('malformed-scan-summary',))
    assert 'scan_inventory' not in public_job(settings, malformed)


def test_status_projection_changes_atomically_and_cannot_bypass_schema_guard(client, settings):
    with db.transaction(settings.db_path) as conn:
        insert_job(conn, 'atomic', {'pause_requested': False})
    with pytest.raises(RuntimeError):
        with db.transaction(settings.db_path) as conn:
            conn.execute('UPDATE jobs SET payload=? WHERE id=?', (db.encode({'pause_requested': True}), 'atomic'))
            raise RuntimeError('rollback')
    assert not json.loads(db.fetchone(settings.db_path, 'SELECT public_payload FROM job_status WHERE job_id=?', ('atomic',))['public_payload'])['pause_requested']
    with db.transaction(settings.db_path) as conn:
        conn.create_function('phonoteka_schema_version', 0, lambda: 1)
        with pytest.raises(sqlite3.IntegrityError, match='schema_write_guard'):
            conn.execute("DELETE FROM policy_cleanup")
        conn.create_function('phonoteka_schema_version', 0, lambda: 2)
        conn.execute('UPDATE jobs SET payload=? WHERE id=?', (db.encode({'pause_requested': True}), 'atomic'))
    assert json.loads(db.fetchone(settings.db_path, 'SELECT public_payload FROM job_status WHERE job_id=?', ('atomic',))['public_payload'])['pause_requested'] is True


def test_compatible_extension_seeds_legacy_and_old_v2_writes(tmp_path):
    path = tmp_path / 'legacy.sqlite3'
    with db.connect(path) as conn:
        db.create_base_schema(conn)
        db.create_trace_schema(conn)
        db.install_schema_guard(conn, 0, None)
        conn.execute('PRAGMA user_version=2')
        insert_job(conn, 'legacy', {'pause_requested': True})
        conn.execute('INSERT INTO tracks(id,relative_path,sha256,metadata,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                     ('legacy-track','fixture.mp3','a'*64,'{}',db.utcnow(),db.utcnow()))
        conn.execute('INSERT INTO analyses VALUES(?,?,?,?)', ('legacy-track','a'*64,'{"sources":[{"provider":"lrclib","state":"candidates"}]}',db.utcnow()))
        conn.execute('INSERT INTO provider_cache VALUES(?,?,?,?)', ('legacy-cache','musicbrainz','юю',1900000000))
    db.initialize(path)
    with db.connect(path) as conn:
        db.verify_schema(conn)
        assert json.loads(conn.execute('SELECT public_payload FROM job_status').fetchone()[0])['pause_requested'] is True
        assert json.loads(conn.execute('SELECT sources FROM analysis_status').fetchone()[0]) == [{'provider':'lrclib','state':'candidates'}]
        assert conn.execute('SELECT id FROM track_status').fetchone()[0] == 'legacy-track'
        conn.execute('UPDATE jobs SET payload=? WHERE id=?', ('{"pause_requested":false}', 'legacy'))
        conn.execute('UPDATE tracks SET metadata=? WHERE id=?', ('{"format":"flac"}', 'legacy-track'))
        conn.execute('UPDATE provider_cache SET payload=? WHERE key=?', ('ююю','legacy-cache'))
    db.initialize(path)
    assert json.loads(db.fetchone(path, 'SELECT public_payload FROM job_status')['public_payload'])['pause_requested'] is False
    assert db.fetchone(path, 'SELECT format FROM track_status')['format'] == 'flac'
    assert db.fetchone(path, 'SELECT payload_length FROM provider_cache_status')['payload_length'] == 3


def test_cleanup_processes_due_changes_once_and_keeps_expiry(client, settings, monkeypatch):
    track_id, revision = seed(settings)
    clock = [time.time()]
    monkeypatch.setattr(policy.time, 'time', lambda: clock[0])
    with db.transaction(settings.db_path) as conn:
        grant(conn, cache_ttl=10)
        candidate = lyrics()
        candidate['usage'] = policy.candidate_usage(conn, candidate)
        conn.execute('INSERT INTO analyses VALUES(?,?,?,?)', (track_id, revision, db.encode({'candidates': [candidate]}), db.utcnow()))
    assert policy.cleanup_batch(settings)['scanned'] == 1
    original_transaction = db.transaction
    writes = []
    from contextlib import contextmanager
    @contextmanager
    def observe(path):
        with original_transaction(path) as conn:
            before = conn.total_changes
            yield conn
            writes.append(conn.total_changes - before)
    monkeypatch.setattr(db, 'transaction', observe)
    assert policy.cleanup_batch(settings)['scanned'] == 0
    assert writes == [0]
    clock[0] += 11
    assert policy.cleanup_batch(settings)['changed'] == 1
    data = json.loads(db.fetchone(settings.db_path, 'SELECT payload FROM analyses')['payload'])
    assert 'lrc' not in data['candidates'][0] and data['candidates'][0]['transient_only']
    assert policy.cleanup_batch(settings)['scanned'] == 0
    # Same-length edits are invalidated by the database trigger, not timestamps/size.
    with db.transaction(settings.db_path) as conn:
        candidate['lrc'] = '[00:01]Other provider words'
        candidate['usage'] = policy.candidate_usage(conn, candidate)
        conn.execute('UPDATE analyses SET payload=?', (db.encode({'candidates': [candidate]}),))
    assert policy.cleanup_batch(settings)['scanned'] == 1


def test_cleanup_policy_change_and_running_job_transition_survive_restart(client, settings):
    with db.transaction(settings.db_path) as conn:
        grant(conn)
        candidate = lyrics();usage = policy.candidate_usage(conn, candidate)
        proposal = {'lrc': candidate['lrc'], 'field_sources': {'lrc': {'usage': usage}}}
        insert_job(conn, 'running', {'items': [{'proposal': proposal}]}, state='running')
    assert policy.cleanup_batch(settings)['scanned'] == 0
    with db.transaction(settings.db_path) as conn:
        grant(conn, allow_cache=False)
        conn.execute("UPDATE jobs SET state='succeeded' WHERE id='running'")
    db.initialize(settings.db_path)
    assert policy.cleanup_batch(settings)['changed'] == 1
    stored = json.loads(db.fetchone(settings.db_path, "SELECT payload FROM jobs WHERE id='running'")['payload'])
    assert 'lrc' not in stored['items'][0]['proposal']


def test_cleanup_release_reference_uses_its_original_expiry(client, settings, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(policy.time, 'time', lambda: clock[0])
    with db.transaction(settings.db_path) as conn:
        usage = {**policy.rule(conn, 'musicbrainz', 'metadata'), 'origin': 'provider_acquired', 'acquired_at': clock[0], 'expires_at': clock[0] + 5}
        conn.execute('INSERT INTO settings VALUES(?,?)', ('release_review:fixture', db.encode({'reference': {'id': 'fixture'}, 'usage': usage})))
    assert policy.cleanup_batch(settings)['scanned'] == 1
    clock[0] += 6
    assert policy.cleanup_batch(settings)['changed'] == 1
    stored = json.loads(db.setting(settings.db_path, 'release_review:fixture'))
    assert 'reference' not in stored and stored['reference_state'] == 'reference_expired_or_policy_denied'


def test_cleanup_inherited_proposal_deadline_and_policy_shortening(client, settings, monkeypatch):
    track_id, revision = seed(settings)
    clock = [time.time()]
    monkeypatch.setattr(policy.time, 'time', lambda: clock[0])
    with db.transaction(settings.db_path) as conn:
        grant(conn, cache_ttl=100)
        acquired = policy.candidate_usage(conn, lyrics())
        usage = {'origin': 'owner_supplied', 'inherited_restrictions': [acquired]}
        payload = {'lrc': lyrics()['lrc'], 'field_sources': {'lrc': {'usage': usage}}}
        conn.execute('INSERT INTO proposals VALUES(?,?,?,?,?)', ('inherited', track_id, revision, db.encode(payload), db.utcnow()))
    assert policy.cleanup_batch(settings)['scanned'] == 1
    assert policy.cleanup_batch(settings)['scanned'] == 0
    clock[0] += 20
    with db.transaction(settings.db_path) as conn:
        grant(conn, cache_ttl=10)
    assert policy.cleanup_batch(settings)['changed'] == 1
    stored = json.loads(db.fetchone(settings.db_path, "SELECT payload FROM proposals WHERE id='inherited'")['payload'])
    assert 'lrc' not in stored


def test_cleanup_denied_provenance_without_acquisition_time_stays_parked(client, settings, monkeypatch):
    track_id, revision = seed(settings)
    clock = [time.time()]
    monkeypatch.setattr(policy.time, 'time', lambda: clock[0])
    with db.transaction(settings.db_path) as conn:
        usage = {'provider': 'lrclib', 'data_type': 'metadata', 'origin': 'provider_acquired'}
        payload = {'tags': {}, 'sources': [usage], 'policy_omitted_fields': ['title']}
        conn.execute('INSERT INTO proposals VALUES(?,?,?,?,?)', ('denied-no-time', track_id, revision, db.encode(payload), db.utcnow()))
    assert policy.cleanup_batch(settings)['scanned'] == 1
    assert db.fetchone(settings.db_path, "SELECT due FROM policy_cleanup WHERE identity='denied-no-time'")['due'] is None
    # Neither restart nor later idle rounds should manufacture a fresh deadline.
    db.initialize(settings.db_path)
    clock[0] += 60
    assert policy.cleanup_batch(settings)['scanned'] == 0
    with db.transaction(settings.db_path) as conn:
        # A real payload edit must still invalidate the parked entry.
        conn.execute("UPDATE proposals SET payload=? WHERE id='denied-no-time'", (db.encode({**payload, 'tags': {'title': 'Fixture'}}),))
    assert policy.cleanup_batch(settings)['scanned'] == 1
    stored = json.loads(db.fetchone(settings.db_path, "SELECT payload FROM proposals WHERE id='denied-no-time'")['payload'])
    assert not stored['tags']
    clock[0] += 60
    assert policy.cleanup_batch(settings)['scanned'] == 0


def test_cleanup_bounds_backlog_and_never_touches_audio(client, settings):
    with db.transaction(settings.db_path) as conn:
        for index in range(80):
            insert_job(conn, f'bounded-{index}', {'items': []})
    first = policy.cleanup_batch(settings, limit=16)
    assert first['scanned'] == 16 and first['pending']
    assert first['music_deleted'] is first['rollback_versions_deleted'] is False
    total = first['scanned']
    while first['pending']:
        first = policy.cleanup_batch(settings, limit=16)
        assert first['scanned'] <= 16
        total += first['scanned']
    assert total == 80
    assert policy.cleanup_batch(settings)['scanned'] == 0


def metric_values(conn, settings):
    return {(s.name, tuple(sorted(s.labels.items()))): s.value
            for family in DatabaseCollector(settings).application(conn, 1800000000)
            for s in family.samples}


def test_metrics_use_compact_status_and_preserve_current_revision_and_cache_lengths(client, settings):
    track_id, revision = seed(settings)
    payload = {'sources': [{'provider': 'lrclib', 'state': 'candidates'}], 'padding': 'x' * 200000}
    with db.transaction(settings.db_path) as conn:
        insert_job(conn, 'metrics', {'padding': 'y' * 200000, 'retry_at': 1800000012},
                   state='queued', stage='waiting_provider')
        conn.execute('INSERT INTO analyses VALUES(?,?,?,?)', (track_id, revision, db.encode(payload), db.utcnow()))
        conn.execute('INSERT INTO provider_cache VALUES(?,?,?,?)', ('unicode', 'musicbrainz', 'ю' * 1000, 1900000000))
    with db.connect(settings.db_path) as conn:
        def authorize(action, table, column, *_):
            forbidden = table in {'jobs','analyses','provider_cache'} and column == 'payload' or table == 'tracks' and column == 'metadata'
            return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and forbidden else sqlite3.SQLITE_OK
        conn.set_authorizer(authorize)
        values = metric_values(conn, settings)
    source = ('phonoteka_analysis_sources', (('provider','lrclib'), ('state','candidates')))
    assert values[source] == 1
    assert values[('phonoteka_provider_retry_wait_seconds', (('kind','scan'),))] == 12
    assert values[('phonoteka_provider_cache_bytes', (('provider','musicbrainz'),))] == 1000
    with db.transaction(settings.db_path) as conn:
        conn.execute('UPDATE provider_cache SET payload=?,expires=? WHERE key=?', ('ю'*2000,1900000000,'unicode'))
        assert metric_values(conn, settings)[('phonoteka_provider_cache_bytes', (('provider','musicbrainz'),))] == 2000
        conn.execute('UPDATE provider_cache SET expires=? WHERE key=?', (1700000000,'unicode'))
        assert metric_values(conn, settings)[('phonoteka_provider_cache_bytes', (('provider','musicbrainz'),))] == 0
        conn.execute('DELETE FROM provider_cache WHERE key=?', ('unicode',))
        assert not conn.execute('SELECT 1 FROM provider_cache_status WHERE key=?', ('unicode',)).fetchone()
        conn.execute('UPDATE analyses SET input_sha256=? WHERE track_id=?', ('b'*64, track_id))
        assert source not in metric_values(conn, settings)
        conn.execute('UPDATE analyses SET input_sha256=?,payload=? WHERE track_id=?', (revision, db.encode({'sources': [{'provider': 'lrclib','state': 'no_match'}]}), track_id))
        values = metric_values(conn, settings)
        assert source not in values
        assert values[('phonoteka_analysis_sources', (('provider','lrclib'), ('state','no_match')))] == 1
        conn.execute('DELETE FROM analyses WHERE track_id=?', (track_id,))
        assert not conn.execute('SELECT 1 FROM analysis_status WHERE track_id=?', (track_id,)).fetchone()
        conn.execute('UPDATE tracks SET metadata=?,status=? WHERE id=?', (db.encode({'format':'flac','has_art':True,'lrc':'[00:01]fixture','input_error':{},'write_supported':True}), 'ready', track_id))
        values = metric_values(conn, settings)
        assert values[('phonoteka_collection_formats', (('format','flac'),))] == 1
        for feature in ('cover','lrc','input_error','writable'):
            assert values[('phonoteka_collection_features', (('feature',feature),))] == 1
        conn.execute('UPDATE tracks SET is_current=0 WHERE id=?', (track_id,))
        assert metric_values(conn, settings)[('phonoteka_collection_files', ())] == 0
        conn.execute('UPDATE tracks SET is_current=1 WHERE id=?', (track_id,))
        conn.execute('DELETE FROM tracks WHERE id=?', (track_id,))
        assert not conn.execute('SELECT 1 FROM track_status WHERE id=?', (track_id,)).fetchone()


def test_analysis_projection_rolls_back_and_cannot_bypass_schema_guard(client, settings):
    track_id, revision = seed(settings)
    before = db.fetchone(settings.db_path, 'SELECT * FROM track_status WHERE id=?', (track_id,))
    with pytest.raises(RuntimeError):
        with db.transaction(settings.db_path) as conn:
            conn.execute('UPDATE tracks SET metadata=? WHERE id=?', ('{"format":"flac"}', track_id))
            raise RuntimeError('rollback')
    assert db.fetchone(settings.db_path, 'SELECT * FROM track_status WHERE id=?', (track_id,)) == before
    with pytest.raises(RuntimeError):
        with db.transaction(settings.db_path) as conn:
            conn.execute('INSERT INTO analyses VALUES(?,?,?,?)', (track_id, revision, '{"sources":[]}', db.utcnow()))
            raise RuntimeError('rollback')
    assert not db.fetchone(settings.db_path, 'SELECT 1 FROM analysis_status')
    with db.transaction(settings.db_path) as conn:
        conn.execute('INSERT INTO analyses VALUES(?,?,?,?)', (track_id, revision, '{"sources":[]}', db.utcnow()))
        conn.execute('INSERT INTO provider_cache VALUES(?,?,?,?)', ('guard','musicbrainz','{}',1900000000))
        conn.create_function('phonoteka_schema_version', 0, lambda: 1)
        with pytest.raises(sqlite3.IntegrityError, match='schema_write_guard'):
            conn.execute('DELETE FROM analysis_status')
        with pytest.raises(sqlite3.IntegrityError, match='schema_write_guard'):
            conn.execute('DELETE FROM track_status')
        with pytest.raises(sqlite3.IntegrityError, match='schema_write_guard'):
            conn.execute('DELETE FROM provider_cache_status')


@pytest.fixture
def idle_worker(settings):
    from phonoteka.worker import Worker
    db.initialize(settings.db_path, settings=settings)
    worker = Worker(settings)
    try:
        yield worker
    finally:
        worker.close_idle_probe()
        worker.pool.shutdown(wait=True)


def queue_idle_job(settings, identity, payload=None, *, state='queued'):
    with db.transaction(settings.db_path) as conn:
        epoch = int(conn.execute("SELECT value FROM settings WHERE key='auth_epoch'").fetchone()[0])
        insert_job(conn, identity, payload or {}, state=state)
        conn.execute('UPDATE jobs SET auth_epoch=? WHERE id=?', (epoch, identity))


def test_empty_claim_never_reads_historical_payload_or_enters_writer(settings, idle_worker, monkeypatch):
    with db.transaction(settings.db_path) as conn:
        for number in range(12):
            insert_job(conn, f'large-finished-{number}', {'items': ['x' * 262144]})
    idle_worker.idle_rows('SELECT 1')
    connection = idle_worker.idle_probe

    def authorize(action, table, column, *_):
        if action == sqlite3.SQLITE_READ and table == 'jobs' and column == 'payload':
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    connection.set_authorizer(authorize)

    def forbidden(*_args, **_kwargs):
        raise AssertionError('An empty queue must not reserve the SQLite writer')

    monkeypatch.setattr(db, 'transaction', forbidden)
    for _ in range(4):
        assert idle_worker.claim_job() is None
        assert idle_worker.idle_probe is connection
        assert not connection.in_transaction
    with pytest.raises(sqlite3.OperationalError, match='readonly'):
        idle_worker.idle_rows('CREATE TABLE forbidden_idle_write(value)')


def test_idle_probe_sees_external_enqueue_across_threads_without_pinning_wal(settings, idle_worker):
    from concurrent.futures import ThreadPoolExecutor
    assert idle_worker.claim_job() is None
    connection = idle_worker.idle_probe
    queue_idle_job(settings, 'new-work', {'items': []})
    with db.connect(settings.db_path) as conn:
        assert conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
    with ThreadPoolExecutor(max_workers=1) as executor:
        claimed = executor.submit(idle_worker.claim_job).result(timeout=3)
    assert claimed['id'] == 'new-work'
    assert idle_worker.idle_probe is connection and not connection.in_transaction
    assert db.fetchone(settings.db_path, "SELECT state FROM jobs WHERE id='new-work'")['state'] == 'running'
    assert db.fetchone(settings.db_path, "SELECT count(*) n FROM events WHERE kind='job_started'")['n'] == 1


def test_idle_probe_preserves_retry_deadline_and_expired_paused_grant(settings, idle_worker):
    now = time.time()
    with db.transaction(settings.db_path) as conn:
        epoch = int(conn.execute("SELECT value FROM settings WHERE key='auth_epoch'").fetchone()[0])
        conn.execute('INSERT INTO api_tokens(id,token_hash,name,scopes,created,expires,auth_epoch,created_at) VALUES(?,?,?,?,?,?,?,?)',
                     ('expired', 'f' * 64, 'generated', '["jobs:create"]', now - 10, now - 1, epoch, db.utcnow()))
    queue_idle_job(settings, 'paused-expired', {'auth_token_id': 'expired', 'auth_scopes': ['jobs:create']}, state='paused')
    queue_idle_job(settings, 'retry-later', {'retry_at': now + 3600})
    assert idle_worker.claim_job() is None
    paused = db.fetchone(settings.db_path, "SELECT state,completed,failed,payload FROM jobs WHERE id='paused-expired'")
    assert paused['state'] == 'waiting_authorization' and paused['completed'] == 2 and paused['failed'] == 1
    assert json.loads(paused['payload'])['authorization_wait']['reason'] == 'authorization_expired'
    assert db.fetchone(settings.db_path, "SELECT state FROM jobs WHERE id='retry-later'")['state'] == 'queued'
    with db.transaction(settings.db_path) as conn:
        conn.execute("UPDATE jobs SET payload=? WHERE id='retry-later'", (db.encode({'retry_at': now - 1}),))
    assert idle_worker.claim_job()['id'] == 'retry-later'


def test_disabled_background_states_do_not_materialize_saved_inputs(settings, idle_worker):
    for key in ('folder_preparation', 'metadata_preparation'):
        db.set_setting(settings.db_path, key, db.encode({'state': 'review', 'items': ['x' * 1048576]}))
    db.set_setting(settings.db_path, 'schedule', '{"enabled":false}')
    idle_worker.idle_rows('SELECT 1')

    def authorize(action, table, column, *_):
        if action == sqlite3.SQLITE_READ and ((table == 'settings' and column == 'value') or column == 'payload'):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    idle_worker.idle_probe.set_authorizer(authorize)
    assert idle_worker.scheduling_due() is False
    assert idle_worker.cleanup_due() is False


@pytest.mark.parametrize('key,active,inactive', [
    ('schedule', {'enabled': True}, {'enabled': False}),
    ('folder_preparation', {'state': 'active'}, {'state': 'complete'}),
    ('metadata_preparation', {'state': 'active'}, {'state': 'review'}),
])
def test_background_projection_follows_legacy_commit_rename_and_rollback(settings, idle_worker, key, active, inactive):
    # A schema2 writer needs only the pre-existing barrier function. No new
    # process-local callback or worker restart is needed to invalidate idle.
    legacy = sqlite3.connect(settings.db_path)
    legacy.create_function('phonoteka_schema_version', 0, lambda: 2)
    try:
        legacy.execute('INSERT INTO settings VALUES(?,?)', (key, db.encode(active)))
        legacy.commit()
        assert idle_worker.scheduling_due()
        legacy.execute('UPDATE settings SET value=? WHERE key=?', (db.encode(inactive), key))
        legacy.rollback()
        assert idle_worker.scheduling_due()
        legacy.execute('UPDATE settings SET value=? WHERE key=?', (db.encode(inactive), key))
        legacy.commit()
        assert not idle_worker.scheduling_due()
        legacy.execute("UPDATE settings SET key='unrelated-idle-test',value=? WHERE key=?", (db.encode(active), key))
        legacy.commit()
        assert not idle_worker.scheduling_due()
        legacy.execute("UPDATE settings SET key=? WHERE key='unrelated-idle-test'", (key,))
        legacy.commit()
        assert idle_worker.scheduling_due()
        legacy.execute('DELETE FROM settings WHERE key=?', (key,))
        legacy.commit()
        assert not idle_worker.scheduling_due()
    finally:
        legacy.close()


@pytest.mark.parametrize('value', ['not-json', '[]', 'null', '"invalid"'])
def test_malformed_saved_background_state_is_not_silently_parked(settings, idle_worker, value):
    db.set_setting(settings.db_path, 'folder_preparation', value)
    assert idle_worker.scheduling_due()


def test_background_projection_backfills_and_keeps_schema_barrier(settings, idle_worker):
    db.set_setting(settings.db_path, 'folder_preparation', '{"state":"active"}')
    with db.transaction(settings.db_path) as conn:
        conn.execute('DELETE FROM worker_background_status')
    db.initialize(settings.db_path, settings=settings)
    assert idle_worker.scheduling_due()
    with db.transaction(settings.db_path) as conn:
        conn.create_function('phonoteka_schema_version', 0, lambda: 1)
        with pytest.raises(sqlite3.IntegrityError, match='schema_write_guard'):
            conn.execute('DELETE FROM worker_background_status')


def test_due_attempts_and_policy_cleanup_wake_from_parked_idle(settings, idle_worker):
    from phonoteka import provider_attempts
    now = time.time()
    provider_attempts.recover_stale(settings, now=now)
    assert not idle_worker.attempts_due()
    assert not idle_worker.cleanup_due()
    with db.transaction(settings.db_path) as conn:
        conn.execute('INSERT INTO settings VALUES(?,?)', ('provider_attempt:generated', db.encode({
            'state': 'reserved', 'reserved_at': now - 181, 'budget_spent': True})))
        conn.execute("INSERT INTO policy_cleanup VALUES('settings','generated',?)", (now + 3600,))
    assert idle_worker.attempts_due() and not idle_worker.cleanup_due()
    provider_attempts.recover_stale(settings, now=now)
    saved = json.loads(db.setting(settings.db_path, 'provider_attempt:generated'))
    assert saved['state'] == 'unknown_outcome' and saved['budget_spent'] is True
    assert not idle_worker.attempts_due()
    with db.transaction(settings.db_path) as conn:
        conn.execute("UPDATE policy_cleanup SET due=? WHERE identity='generated'", (now - 1,))
    assert idle_worker.cleanup_due()


def test_unexpired_cache_still_requests_original_policy_cleanup(settings, idle_worker):
    with db.transaction(settings.db_path) as conn:
        conn.execute('INSERT INTO provider_cache VALUES(?,?,?,?)', ('cache', 'musicbrainz', '{}', time.time() + 3600))
    # A future TTL cannot hide content whose provider policy has just changed.
    assert idle_worker.cleanup_due()


def test_idle_heartbeat_reduces_writes_but_preserves_phase_and_stop_updates(settings, idle_worker, monkeypatch):
    from phonoteka import worker as module
    from types import SimpleNamespace
    clock = [100.0]
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock[0])
    original = db.set_setting
    writes = []

    def observed(path, key, value):
        result = original(path, key, value)
        if key == 'worker_heartbeat':
            writes.append(json.loads(value))
        return result

    monkeypatch.setattr(db, 'set_setting', observed)
    idle_worker.state = 'idle'
    idle_worker.heartbeat()
    clock[0] = 103
    idle_worker.heartbeat()
    assert len(writes) == 1
    clock[0] = 109
    idle_worker.heartbeat()
    assert len(writes) == 2
    idle_worker.state = 'scan'
    idle_worker.heartbeat()
    assert len(writes) == 3 and writes[-1]['state'] == 'scan'
    idle_worker.state = 'idle'
    idle_worker.heartbeat()
    idle_worker.inference_task = SimpleNamespace(done=lambda: False)
    clock[0] = 110
    idle_worker.heartbeat()
    assert len(writes) == 5, 'an active second lane must keep the original heartbeat cadence'
    idle_worker.state = 'stopped'
    idle_worker.heartbeat()
    assert len(writes) == 6 and writes[-1]['state'] == 'stopped'
    assert writes[-1]['instance_id'] == settings.instance_id
