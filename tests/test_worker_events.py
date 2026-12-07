"""Worker wakeups follow committed work or an owner's actual task deadline."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import time
import uuid

import pytest

from phonoteka import db, input_readiness, metadata_preparation, scheduling, webhooks, worker_liveness
from phonoteka.worker import Worker
from test_backend import seed, settings


async def until(predicate, timeout=4):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.01)


def enqueue(settings, *, kind='scan', retry_at=None, state='queued', token=None):
    identity = str(uuid.uuid4())
    payload = {'items': [], 'params': {}}
    if retry_at is not None:payload['retry_at'] = retry_at
    if token:payload.update(auth_token_id=token,auth_scopes=['jobs:create'],auth_limited=True)
    epoch = int(db.setting(settings.db_path,'auth_epoch','0'))
    with db.transaction(settings.db_path) as conn:
        conn.execute("INSERT INTO jobs(id,kind,state,stage,payload,total,created_at,updated_at,auth_epoch) VALUES(?,?,?,?,?,0,?,?,?)",
                     (identity,kind,state,'pending',db.encode(payload),db.utcnow(),db.utcnow(),epoch))
    return identity


def runtime(monkeypatch, directory):
    monkeypatch.setenv('PHONOTEKA_RUNTIME_DIR',directory)


@pytest.mark.skipif(sys.platform != 'linux',reason='Linux runtime socket and commit notifications')
def test_idle_worker_has_no_poll_or_heartbeat_timer_and_commit_wakes_it(settings,monkeypatch):
    # Short independent path avoids sockaddr_un's platform path-length limit.
    with TemporaryDirectory(prefix='ph-events-') as directory:
        runtime(monkeypatch,directory)
        db.initialize(settings.db_path,settings=settings)

        async def exercise():
            worker = Worker(settings)
            claims, beats, effects = [], [], []
            original_claim, original_beat = worker.claim_job,worker.heartbeat

            def claim():
                claims.append(time.monotonic())
                return original_claim()

            def heartbeat():
                beats.append(time.monotonic())
                return original_beat()

            async def process(job):
                effects.append(job['id'])
                await asyncio.to_thread(worker.finish,job['id'],'succeeded')

            monkeypatch.setattr(worker,'claim_job',claim)
            monkeypatch.setattr(worker,'heartbeat',heartbeat)
            monkeypatch.setattr(worker,'process',process)
            running = asyncio.create_task(worker.run())
            try:
                await until(lambda: worker.runtime_liveness and len(claims)>0)
                # Let startup's own committed recovery hint drain once.
                await asyncio.sleep(.15)
                counts = len(claims),len(beats)
                heartbeat_path = Path(directory)/worker_liveness.FILENAME
                stamp = heartbeat_path.stat().st_mtime_ns
                await asyncio.sleep(3.2)
                assert (len(claims),len(beats)) == counts
                first = await asyncio.to_thread(worker_liveness.read,settings.db_path)
                second = await asyncio.to_thread(worker_liveness.read,settings.db_path)
                assert worker_liveness.online(second) and second['at']>=first['at']
                assert second['activity_generation']==worker.activity_generation
                assert heartbeat_path.stat().st_mtime_ns==stamp
                identity = await asyncio.to_thread(enqueue,settings)
                await until(lambda: effects==[identity])
                await until(lambda: db.fetchone(settings.db_path,'SELECT state FROM jobs WHERE id=?',(identity,))['state']=='succeeded')
            finally:
                worker.stopping = True
                await asyncio.wait_for(running,4)
            assert not worker_liveness.online(worker_liveness.read(settings.db_path))
        asyncio.run(exercise())


@pytest.mark.skipif(sys.platform != 'linux',reason='Linux runtime socket and commit notifications')
def test_retry_deadline_and_second_lane_progress_without_polling(settings,monkeypatch):
    with TemporaryDirectory(prefix='ph-events-') as directory:
        runtime(monkeypatch,directory)
        db.initialize(settings.db_path,settings=settings)
        ordinary = enqueue(settings)

        async def exercise():
            worker = Worker(settings)
            entered = asyncio.Event()
            release = asyncio.Event()
            effects = []

            async def process(job):
                effects.append((job['id'],time.time()))
                if job['id']==ordinary:
                    entered.set()
                    await release.wait()
                await asyncio.to_thread(worker.finish,job['id'],'succeeded')

            monkeypatch.setattr(worker,'process',process)
            running = asyncio.create_task(worker.run())
            try:
                await asyncio.wait_for(entered.wait(),4)
                due = time.time()+.25
                inference = await asyncio.to_thread(enqueue,settings,kind='transcribe',retry_at=due)
                await until(lambda: any(identity==inference for identity,_ in effects))
                assert dict(effects)[inference]>=due
                assert not release.is_set()
            finally:
                release.set()
                worker.stopping = True
                await asyncio.wait_for(running,4)
        asyncio.run(exercise())


@pytest.mark.skipif(sys.platform != 'linux',reason='Linux runtime socket and commit notifications')
def test_paused_token_expiry_is_an_admitted_job_deadline(settings,monkeypatch):
    with TemporaryDirectory(prefix='ph-events-') as directory:
        runtime(monkeypatch,directory)
        db.initialize(settings.db_path,settings=settings)
        epoch = int(db.setting(settings.db_path,'auth_epoch','0'))
        due = time.time()+.6
        with db.transaction(settings.db_path) as conn:
            conn.execute('INSERT INTO api_tokens VALUES(?,?,?,?,?,?,?,?,?,?)',
                         ('generated-token','generated-hash','test','["jobs:create"]',time.time(),due,None,0,epoch,db.utcnow()))
        identity = enqueue(settings,state='paused',token='generated-token')

        async def exercise():
            worker = Worker(settings)
            running = asyncio.create_task(worker.run())
            try:
                await until(lambda: db.fetchone(settings.db_path,'SELECT state FROM jobs WHERE id=?',(identity,))['state']=='waiting_authorization')
                assert time.time()>=due
                payload = json.loads(db.fetchone(settings.db_path,'SELECT payload FROM jobs WHERE id=?',(identity,))['payload'])
                assert payload['authorization_wait']['reason']=='authorization_expired'
            finally:
                worker.stopping = True
                await asyncio.wait_for(running,4)
        asyncio.run(exercise())


def test_bare_ttl_expiry_never_requests_background_maintenance(settings):
    db.initialize(settings.db_path,settings=settings)
    with db.transaction(settings.db_path) as conn:
        conn.execute('UPDATE attempt_sweep_schedule SET due=? WHERE singleton=1',(time.time()-1,))
        conn.execute("INSERT INTO policy_cleanup VALUES('analyses','generated-expired',?)",(time.time()-1,))
    worker = Worker(settings)
    try:
        assert worker.maintenance_requested()==(False,False)
        assert worker.next_job_deadline() is None
        assert scheduling.next_deadline(settings) is None
        db.set_setting(settings.db_path,'unrelated_test_value','changed')
        assert worker.maintenance_requested()==(False,False)
        with db.transaction(settings.db_path) as conn:
            conn.execute('UPDATE policy_cleanup SET due=0')
        assert worker.maintenance_requested()==(True,False)
    finally:
        worker.close_idle_probe()
        worker.pool.shutdown()


def test_retry_becoming_due_between_claim_and_wait_is_not_lost(settings):
    db.initialize(settings.db_path,settings=settings)
    enqueue(settings,retry_at=time.time()-1)
    worker = Worker(settings)
    try:
        before=time.time()
        deadline=worker.next_job_deadline()
        assert before<=deadline<=time.time()
    finally:
        worker.close_idle_probe()
        worker.pool.shutdown()


def test_enabled_schedule_has_one_real_deadline_and_waiting_jobs_remove_it(settings):
    db.initialize(settings.db_path,settings=settings)
    due = time.time()+3600
    db.set_setting(settings.db_path,'schedule',db.encode({'enabled':False,'next_run':due}))
    assert scheduling.next_deadline(settings) is None
    db.set_setting(settings.db_path,'schedule',db.encode({'enabled':True,'next_run':due}))
    assert scheduling.next_deadline(settings)==due
    enqueue(settings,state='paused')
    assert scheduling.next_deadline(settings) is None


@pytest.mark.skipif(sys.platform != 'linux',reason='Linux runtime socket and commit notifications')
def test_enabled_schedule_runs_at_its_deadline_without_another_commit(settings,monkeypatch):
    with TemporaryDirectory(prefix='ph-events-') as directory:
        runtime(monkeypatch,directory)
        db.initialize(settings.db_path,settings=settings)
        epoch = int(db.setting(settings.db_path,'auth_epoch','0'))
        due = time.time()+.3
        db.set_setting(settings.db_path,'schedule',db.encode({'enabled':True,'auth_epoch':epoch,
            'remaining':[],'steps':['scan'],'interval_minutes':30,'next_run':due}))

        async def exercise():
            worker = Worker(settings)
            effects = []

            async def process(job):
                effects.append((json.loads(job['payload'])['trigger'],time.time()))
                await asyncio.to_thread(worker.finish,job['id'],'succeeded')

            monkeypatch.setattr(worker,'process',process)
            running = asyncio.create_task(worker.run())
            try:
                await until(lambda: bool(effects))
                assert effects[0][0]=='schedule' and effects[0][1]>=due
                assert len(effects)==1
            finally:
                worker.stopping = True
                await asyncio.wait_for(running,4)
        asyncio.run(exercise())


def test_input_grace_deadline_requires_an_explicit_run_and_two_scan_evidence(settings):
    cfg = replace(settings,input_grace_seconds=30)
    db.initialize(cfg.db_path,settings=cfg)
    identity,sha = seed(cfg)
    metadata = {'sha256':sha,'size':10,'mtime_ns':20}
    metadata['input_readiness'] = {'contract':input_readiness.CONTRACT,
        'signature':input_readiness.signature(metadata),'first_observed_at':98,'confirmations':2}
    with db.transaction(cfg.db_path) as conn:
        conn.execute('UPDATE tracks SET metadata=? WHERE id=?',(db.encode(metadata),identity))
    assert scheduling.next_deadline(cfg,now=100) is None
    run = {'id':str(uuid.uuid4()),'state':'active','reason':'waiting_input_grace',
           'items':[{'track_id':identity}],'job_id':None}
    db.set_setting(cfg.db_path,'metadata_preparation',db.encode(run))
    assert scheduling.next_deadline(cfg,now=100)==128
    metadata['input_readiness']['confirmations']=1
    with db.transaction(cfg.db_path) as conn:
        conn.execute('UPDATE tracks SET metadata=? WHERE id=?',(db.encode(metadata),identity))
    assert scheduling.next_deadline(cfg,now=100) is None


def test_waiting_preparation_and_full_webhook_schedule_do_not_commit_unchanged_state(settings,monkeypatch):
    db.initialize(settings.db_path,settings=settings)
    run = {'id':str(uuid.uuid4()),'state':'active'}
    db.set_setting(settings.db_path,'metadata_preparation',db.encode(run))
    monkeypatch.setattr(metadata_preparation,'advance',lambda *_: None)
    with db.connect(settings.db_path) as observer:
        before = observer.execute('PRAGMA data_version').fetchone()[0]
        metadata_preparation.tick(settings)
        assert observer.execute('PRAGMA data_version').fetchone()[0]==before
    epoch = int(db.setting(settings.db_path,'auth_epoch','0'))
    state = {'enabled':True,'auth_epoch':epoch,'remaining':['scan'],'steps':['scan'],
             'interval_minutes':30,'next_run':0,'waiting_reason':'webhook_queue_full','waiting_inputs':0}
    db.set_setting(settings.db_path,'schedule',db.encode(state))
    monkeypatch.setattr(webhooks,'can_accept',lambda _:False)
    with db.connect(settings.db_path) as observer:
        before = observer.execute('PRAGMA data_version').fetchone()[0]
        assert not scheduling.tick(settings)
        assert observer.execute('PRAGMA data_version').fetchone()[0]==before
    assert scheduling.next_deadline(settings) is None


@pytest.mark.skipif(sys.platform != 'linux',reason='Unix socket liveness')
def test_stale_socket_never_falls_back_to_a_fresh_old_heartbeat(settings,monkeypatch):
    with TemporaryDirectory(prefix='ph-events-') as directory:
        runtime(monkeypatch,directory)
        worker_liveness.write(settings.db_path,{'at':time.time(),'state':'idle'})
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as endpoint:
            endpoint.bind(str(Path(directory)/worker_liveness.SOCKET_NAME))
        assert worker_liveness.read(settings.db_path)=={}


@pytest.mark.skipif(sys.platform != 'linux',reason='Unix socket liveness')
def test_liveness_server_refuses_non_socket_and_cleans_up_start_failure(settings,monkeypatch):
    with TemporaryDirectory(prefix='ph-events-') as directory:
        runtime(monkeypatch,directory)
        path = Path(directory)/worker_liveness.SOCKET_NAME
        path.write_text('keep me')

        async def refused():
            with pytest.raises(RuntimeError,match='Unix socket'):
                async with worker_liveness.Server(lambda:{'at':time.time(),'state':'idle'}):
                    pass
        asyncio.run(refused())
        assert path.read_text()=='keep me'
        path.unlink()
        monkeypatch.setattr(worker_liveness.os,'chmod',lambda *_: (_ for _ in ()).throw(OSError('synthetic chmod failure')))

        async def failed():
            with pytest.raises(OSError,match='synthetic chmod failure'):
                async with worker_liveness.Server(lambda:{'at':time.time(),'state':'idle'}):
                    pass
        asyncio.run(failed())
        assert not path.exists()
