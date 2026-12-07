import asyncio
import time

import pytest

from phonoteka import db, db_watch, job_activity, security
from phonoteka.app import create_app
from test_backend import settings


def test_commit_wakes_existing_waiters_and_rollback_does_not(settings):
    db.initialize(settings.db_path)

    async def scenario():
        async with db_watch.Watch(settings.db_path) as watch:
            with pytest.raises(ValueError), db.transaction(settings.db_path) as conn:
                conn.execute("INSERT INTO settings VALUES('rolled-back','1')")
                raise ValueError('rollback')
            assert not await watch.wait(.03)
            with db.connect(settings.db_path) as conn:
                conn.execute("INSERT INTO settings VALUES('committed','1')")
            assert await watch.wait(1)
            assert db.setting(settings.db_path, 'committed') == '1'
            assert not await watch.wait(.03)
    asyncio.run(scenario())


def test_bearer_stream_is_quiet_and_revocation_ends_it(settings):
    db.initialize(settings.db_path)
    db.set_setting(settings.db_path, 'auth_epoch', '0')
    token = 'a-test-token-for-event-stream-testing-only'
    with db.transaction(settings.db_path) as conn:
        conn.execute("""INSERT INTO api_tokens(id,token_hash,name,scopes,created,expires,auth_epoch,created_at)
                      VALUES('stream',?,'test','["library:read"]',?,?,0,?)""",
                     (security.token_hash(token), time.time(), time.time() + 120, db.utcnow()))
    app = create_app(settings)

    async def scenario():
        events = asyncio.Queue()
        requests = asyncio.Queue()
        scope = {'type':'http', 'asgi':{'version':'3.0','spec_version':'2.4'},
                 'method':'GET','path':'/api/events','raw_path':b'/api/events','query_string':b'live=1',
                 'root_path':'','scheme':'https','server':('testserver',443),'client':('127.0.0.1',1),
                 'http_version':'1.1','headers':[(b'host', b'testserver'),
                                                 (b'authorization', ('Bearer '+token).encode())]}
        await requests.put({'type':'http.request','body':b'','more_body':False})
        serving = asyncio.create_task(app(scope, requests.get, events.put))
        try:
            start = await asyncio.wait_for(events.get(), 2)
            assert start['status'] == 200
            opened = await asyncio.wait_for(events.get(), 2)
            assert b'connected' in opened['body']
            used = db.fetchone(settings.db_path, "SELECT last_used FROM api_tokens WHERE id='stream'")['last_used']
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(events.get(), .7)
            db.set_setting(settings.db_path, 'visible-change', '1')
            change = await asyncio.wait_for(events.get(), 2)
            assert b'event: state_changed' in change['body']
            assert db.fetchone(settings.db_path, "SELECT last_used FROM api_tokens WHERE id='stream'")['last_used'] == used
            with db.transaction(settings.db_path) as conn:
                conn.execute("UPDATE api_tokens SET revoked=1 WHERE id='stream'")
            end = await asyncio.wait_for(events.get(), 2)
            assert not end.get('more_body',False)
            await asyncio.wait_for(serving, 2)
        finally:
            serving.cancel()
            await asyncio.gather(serving,return_exceptions=True)
    asyncio.run(scenario())


def test_job_stream_replays_only_new_events_and_keeps_cursor(settings):
    db.initialize(settings.db_path)
    stamp = db.utcnow()
    with db.transaction(settings.db_path) as conn:
        conn.execute("""INSERT INTO jobs(id,kind,state,stage,payload,total,created_at,updated_at)
                        VALUES('selected','scan','queued','queued','{}',0,?,?)""", (stamp,stamp))
        conn.execute("""INSERT INTO jobs(id,kind,state,stage,payload,total,created_at,updated_at)
                        VALUES('other','scan','queued','queued','{}',0,?,?)""", (stamp,stamp))
        for who in ('selected','other','selected','other','selected'):
            db.event(conn,'job_started',{'job_id':who})
    page = job_activity.stream_changes(settings, 'selected', 1, 1)
    assert page['has_more'] and [evt['id'] for evt in page['events']] == [3]
    next_page = job_activity.stream_changes(settings, 'selected', page['cursor'], 1)
    assert not next_page['has_more'] and [evt['id'] for evt in next_page['events']] == [5]
    assert not job_activity.stream_changes(settings,'selected',next_page['cursor'])['events']
