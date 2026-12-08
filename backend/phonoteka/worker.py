"""Durable single scheduler with bounded, concurrent file I/O workers.

Run independently of the API: ``python -m phonoteka.worker``.
The database is a queue, not a message acknowledgement shortcut for file commits.
"""

import argparse
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack, AsyncExitStack
import json
import logging
import os
from pathlib import Path
import signal
import sqlite3
import sys
import threading
import time
import uuid
from contextvars import copy_context

from . import work_folders, db, media, cue, cue_export, inference_client, intake, recognition, loudness, scheduling, exports, youtube, field_policy, provider_policy, provider_attempts, input_readiness, automation, recording_review, processing_activity, scan_inventory
from . import publication_signal, worker_liveness, db_watch, source_title_restore
from .providers import Providers, ProviderError
from .enrichment_gaps import can_search_album, matches_music_gap
from .config import Settings
from .db import sqlite_busy
from .telemetry import Metrics, configure_logging, context, log, opaque_id, bounded, KINDS, worker_server

LOG = logging.getLogger("phonoteka.worker")
AUDIO_EXTENSIONS = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".aiff", ".ape", ".wv", ".wma", ".webm", ".cue", ".m4b", ".oga", ".aif", ".mp4", ".mka", ".mkv", ".dsf", ".dff", ".ac3", ".wave", ".bin"}
EXCLUDED_DIRS = work_folders.EXCLUDED
DB_BUSY_RETRY_SECONDS = .5
IDLE_HEARTBEAT_SECONDS = 9


@contextmanager
def scheduler_guard(state: Path):
    """Second scheduler cannot mark the first scheduler's jobs interrupted."""
    state.mkdir(parents=True, exist_ok=True)
    path = state / "scheduler.lock"
    if path.is_symlink():
        raise RuntimeError("Scheduler lock must not be a symlink")
    with path.open("a+b") as handle:
        if sys.platform == "win32":
            import msvcrt
            handle.seek(0)
            if not handle.read(1):
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("Another scheduler owns this state directory") from exc
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Another scheduler owns this state directory") from exc
        yield


def verify_storage(settings: Settings):
    """Check installer attestation; never infer host mapping from container paths."""
    if not settings.writable:
        return
    path = settings.storage_guard_dir / "deployment.json"
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 65536:
        raise RuntimeError("Verified deployment manifest is required for music writes")
    document = json.loads(path.read_text(encoding="utf-8"))
    expected = {"instance_id": settings.instance_id, "work_root": str(settings.work_root),
                "source_root": str(settings.source_root), "publication_root": str(settings.publication_root)}
    if not document.get("storage_domain") or any(document.get(key) != val for key, val in expected.items()):
        raise RuntimeError("Storage deployment manifest does not match this worker")
    identities = set()
    for path in settings.roots.values():
        if not path.is_dir() or path.is_symlink():
            raise RuntimeError("Storage roots must be existing local directories")
        stat = path.stat()
        identity = (stat.st_dev, stat.st_ino)
        if identity in identities:
            raise RuntimeError("Storage roots refer to the same physical directory through aliases")
        identities.add(identity)


def root_identity(path: Path):
    if not path.is_dir() or path.is_symlink():
        raise media.MediaError("storage_unavailable", "Work root is unavailable")
    stat = path.stat()
    return {"device": stat.st_dev, "inode": stat.st_ino, "path": str(path.resolve())}


def enumerate_audio(root: Path):
    """Bounded metadata-only enumeration; errors make the whole scan partial."""
    files, errors = [], []
    def on_error(exc):
        errors.append({"code": "directory_unavailable", "message": str(exc)})
    for folder, dirs, names in os.walk(root, followlinks=False, onerror=on_error):
        dirs[:] = [name for name in dirs if name.lower() not in EXCLUDED_DIRS and not (Path(folder)/name).is_symlink()]
        for name in names:
            path = Path(folder)/name
            candidate=path.suffix.lower() in AUDIO_EXTENSIONS
            if not candidate and not path.is_symlink():
                try:
                    with media._file(path) as stream:candidate=intake.header_is_audio(stream.read(32))
                except (OSError,media.MediaError) as exc:
                    errors.append({'code':'discovery_unreadable','relative_path':str(path.relative_to(root))})
                    continue
            if candidate:
                if path.is_symlink():
                    errors.append({"code": "symlink_skipped", "relative_path": str(path.relative_to(root))})
                    continue
                files.append(path.relative_to(root).as_posix())
    return sorted(files), errors


def normalize_metadata(meta: dict):
    result = dict(meta)
    result["lrc"] = result.get("lrc") or ""
    result["lyrics"] = result.get("lyrics") or ""
    return result


class Worker:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.pool = ThreadPoolExecutor(max_workers=settings.io_threads, thread_name_prefix="music-io")
        self._stopping = False
        self._state = "starting"
        self.loop = None
        self.activity_changed = asyncio.Event()
        self.stop_requested = asyncio.Event()
        self.runtime_liveness = False
        self.providers = None
        self.inference_task = None
        self.normal_task = None
        self.metrics = Metrics('worker')
        self.item_started = {}
        self.activity_generation = str(uuid.uuid4())
        self.authorization_cursor = ''
        self.authorization_more = False
        self.maintenance_policy = None
        self.idle_probe_lock = threading.Lock()
        self.idle_probe = None
        self.heartbeat_lock = threading.Lock()
        self.heartbeat_state = None
        self.heartbeat_at = None
        # Keep a group's file rename and subsequent catalog/history commit in
        # one lane. Other workers cannot observe our own half-persisted SHA.
        # Storage/scheduler guards already restrict this domain to one Worker.
        self.album_gain_mutation_lock = threading.RLock()

    def _notify(self, event):
        if self.loop is not None and self.loop.is_running():
            self.loop.call_soon_threadsafe(event.set)
        else:
            event.set()

    @property
    def stopping(self):
        return self._stopping

    @stopping.setter
    def stopping(self, value):
        self._stopping = bool(value)
        if value:
            self._notify(self.stop_requested)
            self._notify(self.activity_changed)

    @property
    def state(self):
        return self._state

    @state.setter
    def state(self, value):
        self._state = value
        self._notify(self.activity_changed)

    def active_lanes(self):
        return [task for task in (self.normal_task, self.inference_task) if task and not task.done()]

    def liveness_snapshot(self):
        return {"at": time.time(), "last_seen": db.utcnow(), "state": self.state,
                "instance_id": self.settings.instance_id, "activity_generation": self.activity_generation,
                "read_only": not self.settings.writable, "file_workers": self.settings.file_workers,
                "io_threads": self.settings.io_threads}

    async def io(self, fn, *args, **kwargs):
        loop = asyncio.get_running_loop()
        copied = copy_context()
        return await loop.run_in_executor(self.pool, lambda: copied.run(fn, *args, **kwargs))

    def heartbeat(self):
        with self.heartbeat_lock:
            now = time.monotonic()
            if (self.state == self.heartbeat_state == 'idle' and self.heartbeat_at is not None
                    and not self.active_lanes()
                    and (self.runtime_liveness or now - self.heartbeat_at < IDLE_HEARTBEAT_SECONDS)):
                return
            state = self.state
            worker_liveness.write(self.settings.db_path, self.liveness_snapshot())
            self.heartbeat_state, self.heartbeat_at = state, now

    def idle_rows(self, sql, params=()):
        # to_thread may use a different thread on each poll. Serialize this
        # read-only connection and finish every statement, never pinning a WAL
        # read snapshot while the worker sleeps or another thread commits.
        with self.idle_probe_lock:
            if self.idle_probe is None:
                connection = sqlite3.connect(self.settings.db_path.resolve().as_uri() + '?mode=ro',
                                             uri=True, timeout=15, check_same_thread=False)
                try:
                    connection.execute('PRAGMA query_only=ON').close()
                except BaseException:
                    connection.close()
                    raise
                self.idle_probe = connection
            cursor = self.idle_probe.execute(sql, params)
            try:
                return cursor.fetchall()
            finally:
                cursor.close()

    def close_idle_probe(self):
        with self.idle_probe_lock:
            if self.idle_probe is not None:
                self.idle_probe.close()
                self.idle_probe = None

    def cleanup_due(self):
        return bool(self.idle_rows('SELECT 1 FROM policy_cleanup WHERE due<=? LIMIT 1', (time.time(),))
                    or self.idle_rows('SELECT 1 FROM provider_cache_status LIMIT 1'))

    def attempts_due(self):
        rows = self.idle_rows('SELECT due FROM attempt_sweep_schedule WHERE singleton=1')
        return not rows or (rows[0][0] is not None and rows[0][0] <= time.time())

    def scheduling_due(self):
        return bool(self.idle_rows('SELECT 1 FROM worker_background_status WHERE active=1 LIMIT 1'))

    def maintenance_requested(self):
        """Dirty receipts represent committed work; elapsed TTL alone does not.

        The cleanup queue is invalidated to zero by payload/policy changes. A
        future due value may expire while idle, but is serviced only by another
        relevant event or the next owner-enabled schedule run.
        """
        policy = tuple(self.idle_rows("SELECT key,value FROM settings WHERE key LIKE 'provider_usage:%' ORDER BY key"))
        changed = self.maintenance_policy is not None and policy != self.maintenance_policy
        self.maintenance_policy = policy
        cleanup = changed or bool(self.idle_rows('SELECT 1 FROM policy_cleanup WHERE due=0 LIMIT 1'))
        attempts = bool(self.idle_rows('SELECT 1 FROM attempt_sweep_schedule WHERE singleton=1 AND due=0'))
        return cleanup, attempts

    def next_job_deadline(self):
        busy = bool(self.inference_task and not self.inference_task.done())
        ordinary_busy = bool(self.normal_task and not self.normal_task.done())
        now = time.time()
        retry = self.idle_rows("""SELECT MIN(COALESCE(json_extract(s.public_payload,'$.retry_at'),0))
            FROM jobs j JOIN job_status s ON s.job_id=j.id WHERE j.state='queued' AND j.cancel_requested=0
            AND (?=0 OR j.kind NOT IN ('transcribe','align'))
            AND (?=0 OR j.kind IN ('transcribe','align'))""", (int(busy),int(ordinary_busy)))[0][0]
        # Expiry is a clock of an already admitted job, not periodic cleanup.
        expiry = self.idle_rows("""SELECT MIN(t.expires) FROM jobs j JOIN api_tokens t
            ON t.id=json_extract(j.payload,'$.auth_token_id') WHERE j.state IN ('queued','paused') AND j.cancel_requested=0""")[0][0]
        values = [value for value in (retry, expiry) if value is not None]
        return max(now,min(values)) if values else None

    async def heartbeats(self):
        while not self.stopping:
            self.activity_changed.clear()
            delay = 3
            try:
                await asyncio.to_thread(self.heartbeat)
            except sqlite3.OperationalError as exc:
                if not sqlite_busy(exc):
                    raise
                log('worker_database_busy', logging.WARNING, operation='heartbeat')
                delay = DB_BUSY_RETRY_SECONDS
            else:
                if self.runtime_liveness and self.state == 'idle' and not self.active_lanes():
                    delay = None
            try:
                await asyncio.wait_for(self.activity_changed.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    def claim_job(self):
        self.authorization_more = False
        if self.stopping:return None
        # A covering state-index lookup must precede the writer transaction and
        # its authorization/payload scans. Commit notifications wake admission;
        # paused and future-retry jobs retain the atomic authorization path.
        if not self.idle_rows("SELECT 1 FROM jobs WHERE state IN ('queued','paused') LIMIT 1"):
            return None
        if self.stopping:return None
        with db.transaction(self.settings.db_path) as conn:
            # Rotate a bounded projection through queued/paused jobs, including
            # provider waits not yet due. Expired grants cannot stay silently
            # paused or cause another scheduled job to overtake this job.
            rows=conn.execute(f"SELECT {automation.CONTROL_COLUMNS} FROM jobs WHERE state IN ('queued','paused') AND id>? ORDER BY id LIMIT 64",(self.authorization_cursor,)).fetchall()
            if not rows:
                self.authorization_cursor=''
                rows=conn.execute(f"SELECT {automation.CONTROL_COLUMNS} FROM jobs WHERE state IN ('queued','paused') ORDER BY id LIMIT 64").fetchall()
            for control in rows:
                self.authorization_cursor=control['id']
                reason=automation.grant_reason(conn,control)
                if reason:automation.wait_for_authorization(conn,control['id'],reason)
            self.authorization_more = len(rows)==64 and bool(conn.execute(
                "SELECT 1 FROM jobs WHERE state IN ('queued','paused') AND id>? LIMIT 1",
                (self.authorization_cursor,)).fetchone())
            busy = bool(self.inference_task and not self.inference_task.done())
            ordinary_busy = bool(self.normal_task and not self.normal_task.done())
            # A fatal mutation may finish while this threaded claim is waiting.
            # Observe its stop flag after sampling the completed lane.
            if self.stopping:return None
            for _ in range(64):
                row = conn.execute("SELECT * FROM jobs WHERE state='queued' AND COALESCE(json_extract(payload,'$.retry_at'),0)<=? AND (?=0 OR kind NOT IN ('transcribe','align')) AND (?=0 OR kind IN ('transcribe','align')) ORDER BY created_at,rowid LIMIT 1",(time.time(),int(busy),int(ordinary_busy))).fetchone()
                if not row:return None
                control=conn.execute(f'SELECT {automation.CONTROL_COLUMNS} FROM jobs WHERE id=?',(row['id'],)).fetchone()
                reason=automation.grant_reason(conn,control)
                if reason:
                    automation.wait_for_authorization(conn,row['id'],reason)
                    continue
                conn.execute("UPDATE jobs SET state='running',stage=?,heartbeat=?,updated_at=? WHERE id=?", (row["kind"],time.time(),db.utcnow(),row["id"]))
                db.event(conn, "job_started", {"job_id": row["id"]})
                return dict(row)
            return None

    def job_control(self, job_id):
        # Do not transfer/decode the full immutable 10,000-item payload for
        # every admission check. Only these mutable controls leave SQLite.
        return db.fetchone(self.settings.db_path, f'SELECT {automation.CONTROL_COLUMNS} FROM jobs WHERE id=?', (job_id,))

    def authorization_reason(self, job_id):
        with db.connect(self.settings.db_path) as conn:
            row=conn.execute(f'SELECT {automation.CONTROL_COLUMNS} FROM jobs WHERE id=?',(job_id,)).fetchone()
            return automation.grant_reason(conn,row) if row else 'authorization_grant_invalid'

    def user_cancelled(self, job_id):
        row=self.job_control(job_id)
        return self.stopping or not row or bool(row['cancel_requested'])

    def control_cancelled(self, row):
        if self.stopping or not row or bool(row['cancel_requested']):return True
        with db.connect(self.settings.db_path) as conn:
            return bool(automation.grant_reason(conn,row))

    def cancelled(self, job_id):
        return self.stopping or self.control_cancelled(self.job_control(job_id))

    def authorize_grant(self, job):
        from . import metadata_preparation
        metadata_preparation.authorize(self.settings, job)
        if '"collection_fill_id"' in job['payload']:
            from . import collection_fill
            collection_fill.authorize(self.settings, job)
        parent = json.loads(job['payload']).get('confirmed_fields_parent')
        if parent:
            previous = db.fetchone(self.settings.db_path, 'SELECT cancel_requested,state FROM jobs WHERE id=?', (parent,))
            if not previous or previous['cancel_requested'] or previous['state'] in {'cancelled', 'cancelled_partial'}:
                with db.transaction(self.settings.db_path) as conn:
                    conn.execute('UPDATE jobs SET cancel_requested=1,updated_at=? WHERE id=?', (db.utcnow(), job['id']))
                raise media.MediaError('cancelled', 'Публикация остановлена вместе с заполнением полей')
        if self.user_cancelled(job['id']):
            raise media.MediaError('cancelled','Job was cancelled before its next effect')
        reason=self.authorization_reason(job['id'])
        if reason:raise media.MediaError(reason,'Owner approval is required before the next effect')

    def authorize(self, job):
        if db.setting(self.settings.db_path,'recovery_required','false')=='true':
            raise media.MediaError('recovery_required','Сначала завершите сверку восстановленного состояния')
        if not self.settings.writable:
            raise media.MediaError("read_only", "Music writes are disabled")
        self.authorize_grant(job)

    def item_result(self, job_id, key, state, result):
        with db.transaction(self.settings.db_path) as conn:
            previous=conn.execute('SELECT state,result FROM job_items WHERE job_id=? AND item_key=?',(job_id,key)).fetchone()
            if previous:
                saved=json.loads(previous['result'])
                # A grant renewal joins the same submitted inference request;
                # neither a running checkpoint nor a denial loses its handle.
                result={**{name:saved[name] for name in ('inference_job_id','model','model_revision','profile_revision') if name in saved},**result}
            control=conn.execute(f'SELECT {automation.CONTROL_COLUMNS} FROM jobs WHERE id=?',(job_id,)).fetchone()
            # Field checks share one file checkpoint. A provider retry must not
            # erase its sibling's conclusive result before the worker reads it.
            if previous and control and control['kind']=='collection_evidence' and state=='running':
                result = saved
            reason=automation.grant_reason(conn,control) if control and not control['cancel_requested'] else None
            # An unbegun effect denied by its grant remains pending. A real
            # media/provider failure and an interrupted journal remain facts.
            if reason and (result.get('code') in automation.AUTHORIZATION_REASONS|{'cancelled','media_cancelled'} or state=='cancelled'):
                if state!='interrupted' and not result.get('recovery_required'):
                    if previous and previous['state'] in {'succeeded','failed','conflict','needs_review'}:return
                    if control['kind']=='collection_evidence' and previous and saved.get('group') and saved.get('revision'):
                        # The grant receipt is stored on the job. This file's
                        # provider error still determines which field to retry.
                        result=saved
                    else:
                        result={**(saved if previous else {}),**result,'code':reason}
                    state='deferred'
                    automation.wait_for_authorization(conn,job_id,reason)
            conn.execute("INSERT INTO job_items VALUES(?,?,?,?) ON CONFLICT(job_id,item_key) DO UPDATE SET state=excluded.state,result=excluded.result", (job_id,key,state,db.encode(result)))
            completed = conn.execute("SELECT COUNT(*) FROM job_items WHERE job_id=? AND state='succeeded'", (job_id,)).fetchone()[0]
            failed = conn.execute("SELECT COUNT(*) FROM job_items WHERE job_id=? AND state IN ('failed','conflict','needs_review')", (job_id,)).fetchone()[0]
            conn.execute("UPDATE jobs SET completed=?,failed=?,updated_at=?,heartbeat=? WHERE id=?", (completed,failed,db.utcnow(),time.time(),job_id))
            db.event(conn, "job_progress", {"job_id": job_id, "completed": completed, "failed": failed, "track_id": key, "state": state})
            kind = conn.execute('SELECT kind FROM jobs WHERE id=?',(job_id,)).fetchone()['kind']
        processing_activity.outcome(state)
        if state == 'running':
            self.item_started[job_id,key] = time.perf_counter()
        else:
            kind = bounded(kind,KINDS)
            self.metrics.items.labels(kind,bounded(state,{'succeeded','failed','needs_review','conflict','interrupted','deferred'})).inc()
            started = self.item_started.pop((job_id,key),None)
            duration = time.perf_counter()-started if started is not None else None
            if duration is not None: self.metrics.item_duration.labels(kind).observe(duration)
            log('item_finished',logging.WARNING if state in {'failed','conflict','interrupted','needs_review','deferred'} else logging.INFO,
                job_id=job_id,track_id=opaque_id(key),kind=kind,state=state,completed=completed,failed=failed,
                duration_seconds=round(duration,6) if duration is not None else None,
                code=bounded(result.get('code'),{'conflict','revision_conflict','needs_review','invalid_lyrics','unsupported_format','authorization_revoked','provider_unavailable','rate_limited','budget_exhausted','cancelled','storage_unavailable','decode_failed','internal_error','recognition_attempt_budget_exhausted','recognition_identity_required'}) if result.get('code') else None)

    def item_action(self,job,item,action):
        processing_activity.action(action)
        try:
            with db.transaction(self.settings.db_path) as conn:
                db.event(conn,'job_action',{'job_id':job['id'],'track_id':item['track_id'],'action':action})
        except sqlite3.OperationalError as exc:
            if not sqlite_busy(exc):
                raise
            # Progress is advisory. Authorization and the durable file journal
            # still gate every filesystem change.
            log('worker_database_busy', logging.WARNING, operation='item_progress',
                job_id=job['id'], action=action)
        log('item_action',job_id=job['id'],track_id=opaque_id(item['track_id']),kind=job['kind'],action=action)

    def finish(self, job_id, state, error=None):
        with db.transaction(self.settings.db_path) as conn:
            row=conn.execute('SELECT * FROM jobs WHERE id=?',(job_id,)).fetchone()
            control=conn.execute(f'SELECT {automation.CONTROL_COLUMNS} FROM jobs WHERE id=?',(job_id,)).fetchone()
            reason=automation.grant_reason(conn,control) if control and not control['cancel_requested'] else None
            if reason and state!='interrupted':
                if not row['total'] or row['completed']+row['failed']<row['total']:
                    automation.wait_for_authorization(conn,job_id,reason,drained=True)
                    log('job_waiting_authorization',job_id=job_id,state='waiting_authorization',code=reason)
                    return
                # All actual outcomes were already committed before the grant
                # changed. Do not label those effects as cancelled.
                if state in {'cancelled','cancelled_partial'}:
                    state='completed_with_errors' if row['failed'] else 'succeeded'
            conn.execute("UPDATE jobs SET state=?,stage=?,error=?,updated_at=? WHERE id=?", (state,state,error,db.utcnow(),job_id))
            db.event(conn, "job_finished", {"job_id": job_id, "state": state})
            if row is not None:
                publication_signal.mark(conn, row["kind"], state)
        log('job_finished',logging.ERROR if state in {'failed','interrupted'} else logging.INFO,job_id=job_id,state=state)

    async def bounded_items(self, items, fn, *, should_stop=None):
        queue = asyncio.Queue(maxsize=self.settings.file_workers * 2)
        def stopped():
            return bool(should_stop and should_stop())
        async def consumer():
            while True:
                item = await queue.get()
                try:
                    if item is None:
                        return
                    if not stopped():
                        await fn(item)
                finally:
                    queue.task_done()
        async def producer():
            source=iter(items)
            while not stopped():
                try:item=next(source)
                except StopIteration:break
                await queue.put(item)
            # Control requests stop admission and discard only the bounded
            # pending queue. Already started fn calls finish normally; never
            # cancel their asyncio futures or the executor's file operations.
            for _ in range(self.settings.file_workers):
                await queue.put(None)
        # TaskGroup cancels the producer if any consumer fails, preventing a full
        # queue or unfinished join from hanging shutdown indefinitely.
        async with asyncio.TaskGroup() as group:
            for _ in range(self.settings.file_workers):
                group.create_task(consumer())
            group.create_task(producer())

    def scan_one(self, relative, scan_id, expected=None):
        path = self.settings.work_root / relative
        before = path.stat()
        try:
            inspected = cue.inspect_cue(path, self.settings.work_root) if path.suffix.lower() == '.cue' else media.inspect_audio(path, self.settings.roots)
        except media.MediaError as exc:
            if exc.code not in {'invalid_audio','unsupported_format'}: raise
            inspected = media.fallback_inventory(path, self.settings.roots, exc)
        meta = normalize_metadata(inspected)
        recording_review.annotate(meta,meta['sha256'],False)
        if meta.get('format')!='cue' and not meta.get('input_error'):
            meta['youtube']=youtube.merge(youtube.discover(path,self.settings,meta))
        after = path.stat()
        if scan_inventory.signature(before) != scan_inventory.signature(after):
            raise media.MediaError("file_changing", "File changed during inventory")
        # inspect_audio/fallback/CUE inventory performed a complete SHA-256 read.
        # Publish this timestamp only after the inventory's stability check; an
        # old record's date is never carried onto an external replacement.
        meta['hash_verified_at'] = db.utcnow()
        meta['inventory_stat'] = scan_inventory.signature(after)
        with db.transaction(self.settings.db_path) as conn:
            current = conn.execute("SELECT * FROM tracks WHERE relative_path=? AND is_current=1", (relative,)).fetchone()
            if expected and (not current or current['id'] != expected['track_id']
                             or current['sha256'] != expected['sha256'] or meta['sha256'] != expected['sha256']):
                raise media.MediaError('preparation_stale', 'Файл изменился при подготовке. Обновите план.')
            now = db.utcnow()
            if current:
                identity = current["id"]
                old = json.loads(current["metadata"])
                meta['input_readiness'] = input_readiness.observed(meta, old, scan_id)
                for key in ("cue_sheets", "cue_album_image"):
                    if key in old:
                        meta[key] = old[key]
                if current["sha256"] == meta["sha256"]:
                    for key in ("audit", "publication", "cue_sheets", "cue_album_image", "derived_from", "cue_export", "audio_export", "usage_provenance", "preferred_lyrics_slot", "lyrics_selection_empty", "preferred_cover", "artwork_transform", "recording_classification", "possible_mix", "record_type"):
                        if key in old:
                            meta[key] = old[key]
                    if old.get('preferred_lyrics_slot') or old.get('lyrics_selection_empty'):
                        meta['lrc'], meta['lyrics'] = old.get('lrc', ''), old.get('lyrics', '')
                    if 'youtube' in meta:
                        if old.get('derived_from'):
                            meta['youtube']=youtube.discover(path,self.settings,old)
                        meta['youtube']=youtube.merge(meta['youtube'],old.get('youtube'))
                    status = current["status"] if current["status"] not in {"missing", "error"} else "indexed"
                    if meta.get("input_error"): status = "error"
                else:
                    # An external path replacement is not proof of physical-copy
                    # identity. Keep old history on its old ID; do not transfer it
                    # to potentially different audio at the same pathname.
                    conn.execute("UPDATE tracks SET is_current=0,status='superseded',updated_at=? WHERE id=?", (now,identity))
                    previous_id, identity = identity, str(uuid.uuid4())
                    conn.execute("INSERT INTO tracks(id,relative_path,sha256,metadata,status,scan_id,created_at,updated_at) VALUES(?,?,?,?,'needs_review',?,?,?)", (identity,relative,meta["sha256"],db.encode(meta),scan_id,now,now))
                    db.event(conn, "file_replaced", {"previous_track_id": previous_id, "track_id": identity})
                    if meta.get('input_error'): conn.execute("UPDATE tracks SET status='error' WHERE id=?",(identity,))
                    return {"track_id": identity, "sha256": meta["sha256"], "relative_path": relative, "identity_changed": True, **({'input_error':meta['input_error']} if meta.get('input_error') else {})}
                if meta.get('format') == 'cue':
                    status = 'needs_review' if meta.get('cue', {}).get('errors') else 'indexed'
                conn.execute("UPDATE tracks SET sha256=?,metadata=?,status=?,scan_id=?,updated_at=? WHERE id=?", (meta["sha256"],db.encode(meta),status,scan_id,now,identity))
            else:
                meta['input_readiness'] = input_readiness.observed(meta, {}, scan_id)
                identity = str(uuid.uuid4())
                conn.execute("INSERT INTO tracks(id,relative_path,sha256,metadata,scan_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?)", (identity,relative,meta["sha256"],db.encode(meta),scan_id,now,now))
                if meta.get('cue', {}).get('errors'):
                    conn.execute("UPDATE tracks SET status='needs_review' WHERE id=?", (identity,))
            if meta.get('input_error'):
                conn.execute("UPDATE tracks SET status='error' WHERE id=?", (identity,))
        return {"track_id": identity, "sha256": meta["sha256"], "relative_path": relative, **({'input_error':meta['input_error']} if meta.get('input_error') else {})}

    def confirm_scan_inputs(self, scan_id, coverage_complete, prefix="", unchanged=None):
        """Unrelated invalid audio does not invalidate a fully observed good file.

        Root/enumeration/cancellation failures never establish a second pass.
        Unseen and changed entries lose readiness, including after partial scans.
        """
        unchanged = unchanged or {}
        with db.transaction(self.settings.db_path) as conn:
            for row in conn.execute('SELECT id,scan_id,metadata FROM tracks WHERE is_current=1 AND instr(relative_path,?)=1',(prefix,)).fetchall():
                meta=json.loads(row['metadata'])
                if row['scan_id'] == scan_id:
                    value=input_readiness.confirm(meta,scan_id,complete=coverage_complete,
                        grace_seconds=self.settings.input_grace_seconds)
                elif unchanged.get(row['id']) == meta.get('sha256'):
                    # Retain the previous independent proofs, never mint a new one.
                    continue
                else:
                    value=input_readiness.observed(meta,{},None)
                if value is not None:
                    meta['input_readiness']=value
                    conn.execute('UPDATE tracks SET metadata=? WHERE id=?',(db.encode(meta),row['id']))

    def link_cue_sheets(self, prefix=""):
        """Mark album images explicitly; individual CUE songs never write their tags."""
        with db.transaction(self.settings.db_path) as conn:
            rows = conn.execute("SELECT id,relative_path,sha256,metadata FROM tracks WHERE is_current=1 AND status<>'missing'").fetchall()
            links = {}
            uncertain = any(json.loads(row['metadata']).get('cue', {}).get('errors') for row in rows)
            for row in rows:
                meta = json.loads(row['metadata'])
                document = meta.get('cue', {})
                counts = {}
                for track in document.get('tracks', []):
                    source = document['files'][track['file_index']]
                    if source.get('relative_path'):
                        path = source['relative_path']
                        counts[path] = counts.get(path, 0) + 1
                for path, count in counts.items():
                    links.setdefault(path, []).append({'id': row['id'], 'title': document.get('title') or Path(row['relative_path']).stem, 'track_count': count})
            for row in rows:
                meta = json.loads(row['metadata'])
                before = db.encode(meta)
                if meta.get('format') == 'cue' or not row['relative_path'].startswith(prefix):
                    continue
                # A damaged sheet must not silently unlock a known album image.
                if uncertain and meta.get('cue_album_image') and row['relative_path'] not in links:
                    continue
                meta['cue_sheets'] = links.get(row['relative_path'], [])
                meta['cue_album_image'] = any(x['track_count'] > 1 for x in meta['cue_sheets'])
                recording_review.annotate(meta,row['sha256'],False)
                encoded = db.encode(meta)
                if encoded != before:
                    conn.execute('UPDATE tracks SET metadata=? WHERE id=?', (encoded, row['id']))

    async def scan(self, job):
        from . import metadata_preparation
        if json.loads(job['payload']).get('params', {}).get('reconcile_root') is True:
            from . import work_reconciliation
            return await work_reconciliation.run(self, job)
        if json.loads(job['payload']).get('trigger') == metadata_preparation.CONTRACT:
            return await metadata_preparation.scan(self, job)
        self.authorize_grant(job)
        identity = await self.io(root_identity, self.settings.work_root)
        previous = db.setting(self.settings.db_path, "work_root_identity")
        if previous and json.loads(previous) != identity:
            raise media.MediaError("root_identity_changed", "Work mount changed; administrator reconciliation is required")
        if not previous:
            db.set_setting(self.settings.db_path, "work_root_identity", db.encode(identity))
        folder = json.loads(job.get("payload") or "{}").get("params", {}).get("folder", "")
        source = work_folders.directory(self.settings.work_root, folder)
        scope_identity = await self.io(root_identity, source) if folder else identity
        prefix = folder + "/" if folder else ""
        paths, errors = await self.io(enumerate_audio, source)
        paths = [prefix + path for path in paths] if folder else paths
        done_items = {r['item_key']: dict(r) for r in db.fetchall(self.settings.db_path,"SELECT item_key,state,result FROM job_items WHERE job_id=? AND state IN ('succeeded','failed','conflict','needs_review')",(job['id'],))}
        # Old accepted jobs retain their full-scan behavior. The API freezes the
        # new default explicitly, so an upgrade cannot reinterpret a queued job.
        mode = json.loads(job.get('payload') or '{}').get('params', {}).get('scan_mode', 'full')
        pending, skipped, done = await self.io(scan_inventory.plan, self.settings, paths, done_items) if mode == 'incremental' else (paths, {}, set(done_items))
        def save_summary():
            with db.transaction(self.settings.db_path) as conn:
                payload = json.loads(conn.execute('SELECT payload FROM jobs WHERE id=?', (job['id'],)).fetchone()[0])
                payload['scan_inventory'] = {'mode': mode, 'discovered': len(paths), 'unchanged': len(skipped)}
                conn.execute('UPDATE jobs SET total=?,payload=? WHERE id=?', (len(pending) + len(set(done_items) - set(paths)),db.encode(payload),job['id']))
        await self.io(save_summary)
        halted=False
        def stop_admission():
            nonlocal halted
            halted=halted or self.cancelled(job['id'])
            return halted
        async def one(relative):
            if stop_admission():
                return
            try:
                self.authorize_grant(job)
                result = await self.io(self.scan_one, relative, job["id"])
                self.item_result(job["id"], relative, "failed" if result.get("input_error") else "succeeded", result)
            except Exception as exc:
                self.item_result(job["id"], relative, "failed", self.failure(exc))
        await self.bounded_items((path for path in pending if path not in done), one, should_stop=stop_admission)
        if skipped:
            skipped, changed = await self.io(scan_inventory.recheck, self.settings, skipped)
            if changed:
                pending += changed
                await self.io(save_summary)
                await self.bounded_items(changed, one, should_stop=stop_admission)
        stats = db.fetchone(self.settings.db_path, "SELECT * FROM jobs WHERE id=?", (job["id"],))
        final_identity = await self.io(root_identity, self.settings.work_root)
        if folder and root_identity(work_folders.directory(self.settings.work_root, folder)) != scope_identity:
            raise media.MediaError("root_identity_changed", "Выбранная папка изменилась при сканировании")
        await self.io(self.confirm_scan_inputs,job['id'],not errors and not self.cancelled(job['id']) and final_identity == identity, prefix,
                      {value['track_id']: value['sha256'] for value in skipped.values()})
        complete = not errors and not stats["failed"] and not self.cancelled(job["id"]) and final_identity == identity
        if complete:
            present = set(paths)
            with db.transaction(self.settings.db_path) as conn:
                for row in conn.execute('SELECT id,relative_path FROM tracks WHERE is_current=1 AND instr(relative_path,?)=1', (prefix,)).fetchall():
                    if row['relative_path'] not in present:
                        conn.execute("UPDATE tracks SET status='missing',updated_at=? WHERE id=?", (db.utcnow(),row['id']))
        await self.io(self.link_cue_sheets, prefix)
        db.set_setting(self.settings.db_path, "last_folder_scan" if folder else "last_scan", db.encode({"id": job["id"], "state": "complete" if complete else "partial", "errors": errors[:50], "coverage_complete": not errors and not self.cancelled(job["id"]) and final_identity == identity, "at": db.utcnow()}))
        state = "cancelled_partial" if self.cancelled(job["id"]) and stats["completed"] else "cancelled" if self.cancelled(job["id"]) else "succeeded" if complete else "completed_with_errors"
        if json.loads(job["payload"]).get("collect_observations") and state in {"succeeded", "completed_with_errors"}:
            from . import collection_fill
            await self.io(collection_fill.capture, self.settings, job, skipped)
        self.finish(job["id"], state, "partial_scan" if not complete else None)

    @staticmethod
    def failure(exc):
        if isinstance(exc, media.MediaError):
            return {"code": exc.code, "message": exc.message, "retryable": exc.retryable}
        if isinstance(exc, OSError):
            return {"code": "storage_error", "message": "Ошибка доступа к хранилищу", "retryable": True}
        cause = exc
        while isinstance(cause, ExceptionGroup) and len(cause.exceptions) == 1:
            cause = cause.exceptions[0]
        LOG.error('Unexpected file operation failure', exc_info=(type(cause), cause, cause.__traceback__),
                  extra={'event': 'file_operation_failed'})
        return {"code": "internal_error", "message": "Ошибка обработки файла", "retryable": False}

    def retain_lyrics_draft(self, conn, current, old, metadata, item, result):
        if current['sha256'] != item['sha256'] or not result.get('audio_identity'):
            return None
        if any((old.get(key) or '') != (metadata.get(key) or '') for key in ('lrc', 'lyrics')):
            return None
        latest = conn.execute('SELECT id,payload FROM proposals WHERE track_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1',
                              (current['id'],)).fetchone()
        if not latest or latest['id'] != item['proposal_id']:
            return None
        _, pending = field_policy.cover_lyrics_draft_parts(json.loads(latest['payload']))
        if any(not provider_policy._allowed(conn, usage, 'cache') for usage in provider_policy.references(pending)):
            return None
        if selection := pending.get('slot_selection'):
            inventory = metadata.get('slot_inventory', {})
            slot = selection['lyrics_slot_id']
            if inventory.get('truncated') or not inventory.get('inventory_sha256'):
                return None
            if slot != 'new' and not any(entry['id'] == slot and entry['kind'] == 'lyrics' and entry.get('editable')
                                         for entry in inventory.get('slots', [])):
                return None
            selection['inventory_sha256'] = inventory['inventory_sha256']
        identity = str(uuid.uuid4())
        conn.execute('INSERT INTO proposals VALUES(?,?,?,?,?)',
                     (identity, current['id'], metadata['sha256'], db.encode(pending), db.utcnow()))
        return identity

    def persist_mutation(self, job, item, result, metadata=None):
        incoming_result = result
        if job['kind'] in {'publish', 'rollback_ready'}:
            from . import publication
            # The file operation has committed. Retry only its rolled-back
            # catalog transaction with the same receipt and revision checks.
            for delay in (.5, 1.5):
                try:
                    return publication.persist(self.settings, job, item, result)
                except sqlite3.OperationalError as exc:
                    if not sqlite_busy(exc):
                        raise
                    log('worker_database_busy', logging.WARNING, operation='ready_catalog_commit', job_id=job['id'])
                    time.sleep(delay)
            return publication.persist(self.settings, job, item, result)
        track_id = item["track_id"]
        path = self.settings.work_root / item["relative_path"]
        metadata = normalize_metadata(metadata or media.inspect_audio(path, self.settings.roots))
        from . import media_slots
        metadata['hash_verified_at'] = db.utcnow()
        result = dict(result)
        result["after_sha256"] = result.get("after_sha256", result.get("sha256"))
        restoration = item.get(source_title_restore.ITEM)
        if restoration:
            receipt = source_title_restore.receipt(path, restoration, result)
            result[source_title_restore.ITEM] = incoming_result[source_title_restore.ITEM] = receipt
        with db.transaction(self.settings.db_path) as conn:
            current = conn.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()
            old = json.loads(current["metadata"])
            result['canonical_before'] = media_slots.canonical_snapshot(old)
            if old.get('artwork_transform'): result['artwork_transform_before'] = old['artwork_transform']
            provenance=old.get('usage_provenance',{})
            if job['kind']=='apply':
                provenance = {**provenance, **item['proposal'].get('field_sources', {})}
                if restoration:
                    provenance['title'] = source_title_restore.title_provenance(metadata['tags']['title'], restoration)
            elif job['kind']=='rollback':
                previous_history=conn.execute('SELECT details FROM history WHERE id=? AND track_id=?',(item['history_id'],track_id)).fetchone()
                if previous_history:
                    previous_details = json.loads(previous_history['details'])
                    provenance = previous_details.get('usage_before',provenance)
                    metadata = media_slots.restore_canonical(path, metadata, previous_details.get('canonical_before'))
                    if previous_details.get('artwork_transform_before'): metadata['artwork_transform'] = previous_details['artwork_transform_before']
            if provenance:metadata['usage_provenance']=provenance
            if job['kind'] == 'apply':
                metadata = media_slots.committed_metadata(old, metadata, item['proposal'], result)
            result['usage_before']=old.get('usage_provenance',{})
            result['usage_after']=provenance
            for field in ('derived_from','cue_sheets','cue_album_image','youtube'):
                if field in old: metadata[field]=old[field]
            if old.get('recording_classification') and result.get('audio_identity'):
                # Native edits verified identical audio packets. The explicit
                # recording decision follows those packets, not a new song.
                metadata['recording_classification']={**old['recording_classification'], 'input_sha256':metadata['sha256']}
            recording_review.annotate(metadata,metadata['sha256'],False)
            metadata['input_readiness']=input_readiness.observed(metadata,{},None)
            if old.get("publication"):
                metadata["publication"] = old["publication"]
            if result.get("audio_identity") and old.get("audit", {}).get("audio_identity") == result["audio_identity"]:
                metadata["audit"] = {**old["audit"], "sha256": metadata["sha256"], "reused_by_audio_identity": True}
            status = recording_review.catalog_status("accepted" if job["kind"] == "apply" else "indexed",metadata['possible_mix'])
            from . import lyrics_document
            lyrics_document.committed(conn, current, metadata, item.get('proposal', {}) if job['kind'] == 'apply' else {})
            if item.get('cover_only'):
                retained = self.retain_lyrics_draft(conn, current, old, metadata, item, result)
                result['retained_lyrics_proposal_id'] = retained
                if retained:
                    status = recording_review.catalog_status('needs_review', metadata['possible_mix'])
            if item.get('acceptance_mode') == 'confirmed_fields':
                from . import confirmed_fields
                retained = confirmed_fields.retained_draft(conn, current, metadata, item, result)
                result['retained_proposal_id'] = retained
                result.update(acceptance_mode='confirmed_fields', automatic_acceptance=True,
                              confirmed_fields=item['confirmed_fields'])
                if retained: status = recording_review.catalog_status('needs_review', metadata['possible_mix'])
            conn.execute("UPDATE tracks SET sha256=?,metadata=?,status=?,updated_at=? WHERE id=?", (metadata["sha256"],db.encode(metadata),status,db.utcnow(),track_id))
            if item.get('acceptance_mode') == 'confirmed_fields':
                result['publication_followup'] = confirmed_fields.publication_followup(self.settings, conn, current, metadata, item, result, job)
                incoming_result.update(acceptance_mode='confirmed_fields', automatic_acceptance=True,
                                       confirmed_fields=item['confirmed_fields'], retained_proposal_id=retained,
                                       publication_followup=result['publication_followup'])
            effect_id = result.get("operation_id", str(uuid.uuid4()))
            conn.execute("INSERT OR IGNORE INTO history VALUES(?,?,?,?,?,?,?,?)", (effect_id,track_id,job["id"],job["kind"],result.get("before_sha256"),result.get("after_sha256"),db.encode(result),db.utcnow()))
            db.event(conn, "file_committed", {"track_id": track_id, "job_id": job["id"], "kind": job["kind"]})

    def process_item(self, job, item):
        from . import album_gain_policy
        if job['kind'] == 'apply' and album_gain_policy.depends_on_group(item.get('proposal', {})):
            with self.album_gain_mutation_lock:
                return self._process_item(job, item)
        return self._process_item(job, item)

    def _process_item(self, job, item):
        from . import publication
        self.item_action(job,item,'preflight')
        path = self.settings.work_root / item["relative_path"]
        current = db.fetchone(self.settings.db_path, "SELECT * FROM tracks WHERE id=? AND is_current=1", (item["track_id"],))
        if not current or current["sha256"] != item["sha256"]:
            raise media.MediaError("conflict", "Input revision is no longer current")
        meta = json.loads(current['metadata'])
        restoration = item.get(source_title_restore.ITEM) if job['kind'] == 'apply' else None
        if restoration:
            self.authorize(job)
            with db.connect(self.settings.db_path) as connection:
                source_title_restore.assert_current(connection, current, restoration)
            item = {**item, 'proposal': source_title_restore.verified_payload(self.settings, current, restoration)}
        elif job['kind'] in {'apply','publish','publish_sidecars','normalize_audio'} and recording_review.possible_mix(meta,item['sha256']):
            raise media.MediaError('possible_mix_requires_manual_review', 'Составная запись не получает теги отдельной песни; подтвердите тип записи вручную')
        if job['kind'] == 'rollback_ready':
            from . import publication
            return publication.rollback(self.settings, job, item, lambda: self.authorize(job))
        if job['kind'] in {'publish','extract_cue','normalize_audio'}:
            provider_policy.require_track(self.settings,current,'export')
        if job['kind'] in {'extract_cue','normalize_audio'}:
            self.item_action(job,item,'cue_extract' if job['kind']=='extract_cue' else 'normalize')
            self.authorize(job)
            from . import derivatives
            exporter=cue_export if job['kind']=='extract_cue' else derivatives
            def authorize_export():
                self.authorize(job)
                fresh=db.fetchone(self.settings.db_path,'SELECT sha256,metadata FROM tracks WHERE id=? AND is_current=1',(item['track_id'],))
                if not fresh or fresh['sha256']!=item['sha256']:
                    raise media.MediaError('conflict','Source revision changed before derivative commit')
                if job['kind']=='normalize_audio' and recording_review.possible_mix(json.loads(fresh['metadata']),item['sha256']):
                    raise media.MediaError('possible_mix_requires_manual_review','Классификация записи изменилась до создания производной')
            result=exporter.export(path,meta,self.settings,authorize_export)
            derived=[]
            for entry in result['files']:
                indexed=self.scan_one(entry['relative_path'],None)
                with db.transaction(self.settings.db_path) as conn:
                    row=conn.execute('SELECT metadata FROM tracks WHERE id=?',(indexed['track_id'],)).fetchone()
                    data=json.loads(row['metadata']);data['derived_from']={**entry,'parent_track_id':item['track_id'],'parent_sha256':item['sha256'],'export_identity':result['identity']}
                    if job['kind']=='extract_cue':data['derived_from'].update(sheet_id=item['track_id'],sheet_sha256=item['sha256'])
                    conn.execute('UPDATE tracks SET metadata=? WHERE id=?',(db.encode(data),indexed['track_id']))
                derived.append(indexed['track_id'])
            with db.transaction(self.settings.db_path) as conn:
                fresh=conn.execute('SELECT sha256,metadata FROM tracks WHERE id=? AND is_current=1',(item['track_id'],)).fetchone()
                if not fresh or fresh['sha256']!=item['sha256']:
                    raise media.MediaError('conflict','Source revision changed before derivative catalog commit')
                latest=json.loads(fresh['metadata'])
                if job['kind']=='normalize_audio' and recording_review.possible_mix(latest,item['sha256']):
                    # A commit already in progress may finish after the owner
                    # marks its source. The whole-file derivative inherits the
                    # safety flag, never a forged owner confirmation.
                    for derived_id in derived:
                        child=conn.execute('SELECT sha256,metadata,status FROM tracks WHERE id=? AND is_current=1',(derived_id,)).fetchone()
                        if not child:raise media.MediaError('conflict','Derivative catalog revision changed before source bookkeeping')
                        child_meta=json.loads(child['metadata'])
                        if recording_review.decision(child_meta,child['sha256']).get('origin')!='owner':
                            child_meta['possible_mix']=True
                            recording_review.annotate(child_meta,child['sha256'],False)
                            conn.execute('UPDATE tracks SET metadata=?,status=? WHERE id=?',
                                (db.encode(child_meta),recording_review.catalog_status(child['status'],True),derived_id))
                latest['cue_export' if job['kind']=='extract_cue' else 'audio_export']={'identity':result['identity'],'track_ids':derived,'count':len(derived),'gap_policy':result.get('gap_policy')}
                conn.execute('UPDATE tracks SET metadata=?,updated_at=? WHERE id=? AND sha256=?',(db.encode(latest),db.utcnow(),item['track_id'],item['sha256']))
                db.event(conn,'cue_extracted' if job['kind']=='extract_cue' else 'audio_normalized',{'track_id':item['track_id'],'count':len(derived),'export_identity':result['identity']})
            return {'state':'succeeded','derived_track_ids':derived,'reused':result.get('reused',False),'identity':result['identity']}
        if meta.get('format') == 'cue' or (meta.get('cue_album_image') and job['kind'] not in {'audit','analyze'}):
            raise media.MediaError('cue_read_only', 'CUE и альбомные образы открыты только для чтения')
        if job['kind'] == 'publish':
            from . import lyrics_review
            lyrics_review.assert_publication_frozen(self.settings, current, item.get('publication_review'))
        if job["kind"] == "audit":
            self.item_action(job,item,'decode')
            result = media.audit_audio(path, self.settings.roots)
            if result.get("sha256") != item["sha256"]:
                raise media.MediaError("conflict", "File changed before audit")
            result["checked_at"] = db.utcnow()
            with db.transaction(self.settings.db_path) as conn:
                fresh=conn.execute('SELECT sha256,metadata,status FROM tracks WHERE id=? AND is_current=1',(item['track_id'],)).fetchone()
                if not fresh or fresh['sha256']!=item['sha256']:
                    raise media.MediaError('conflict','Input revision changed during audio audit')
                latest=json.loads(fresh['metadata'])
                latest["audit"] = result
                if result.get('hash_verified_at'):
                    latest['hash_verified_at'] = result['hash_verified_at']
                conn.execute("UPDATE tracks SET metadata=?,status=?,updated_at=? WHERE id=? AND sha256=?", (db.encode(latest),"error" if result["state"] == "failed" else fresh["status"],db.utcnow(),item["track_id"],item["sha256"]))
            if result["state"] != "passed":
                raise media.MediaError("audit_failed", "Audio did not pass decoding audit")
            return {"audit": result}
        if job['kind']=='replaygain':
            candidate=loudness.analyze(path,self.settings.roots,item['sha256'])
            if self.cancelled(job['id']) or int(db.setting(self.settings.db_path,'auth_epoch','0'))!=job['auth_epoch']:
                raise media.MediaError('authorization_revoked','Analysis authorization revoked')
            with db.transaction(self.settings.db_path) as conn:
                revision=conn.execute('SELECT sha256 FROM tracks WHERE id=? AND is_current=1',(item['track_id'],)).fetchone()
                if not revision or revision['sha256']!=item['sha256']:raise media.MediaError('conflict','File revision changed')
                previous=conn.execute('SELECT * FROM analyses WHERE track_id=?',(item['track_id'],)).fetchone()
                data=json.loads(previous['payload']) if previous and previous['input_sha256']==item['sha256'] else {'input_sha256':item['sha256'],'candidates':[],'sources':[],'query_source':'local_audio','state':'candidates'}
                data['candidates']=[c for c in data['candidates'] if c.get('provider')!='local_replaygain']+[candidate]
                data['sources']=[s for s in data['sources'] if s.get('provider')!='local_replaygain']+[{'provider':'local_replaygain','state':'candidate'}]
                data['state']='candidates'
                conn.execute('INSERT OR REPLACE INTO analyses VALUES(?,?,?,?)',(item['track_id'],item['sha256'],db.encode(data),db.utcnow()))
                db.event(conn,'loudness_measured',{'track_id':item['track_id'],'sha256':item['sha256']})
            return {'state':'needs_review','tags':candidate['tags'],'audio_unchanged':True}
        self.authorize(job)
        policy_row = source_title_restore.unchanged_fields_row(current) if restoration else current
        provider_policy.require_track(self.settings, policy_row, 'cache')
        backup_dir = self.settings.state_dir / "backups" / item["track_id"] / job["id"]
        commit_announced=False
        def authorize():
            nonlocal commit_announced
            if not commit_announced:
                self.item_action(job,item,'commit');commit_announced=True
            self.authorize(job)
            if job['kind'] in {'apply','publish'}:
                latest=db.fetchone(self.settings.db_path,'SELECT id,sha256,metadata,status FROM tracks WHERE id=? AND is_current=1',(item['track_id'],))
                if not latest or latest['sha256']!=item['sha256']:
                    raise media.MediaError('conflict','Input revision changed before commit')
                if restoration:
                    with db.connect(self.settings.db_path) as connection:
                        source_title_restore.assert_current(connection, latest, restoration)
                elif recording_review.possible_mix(json.loads(latest['metadata']),item['sha256']):
                    raise media.MediaError('possible_mix_requires_manual_review','Классификация записи изменилась до файлового эффекта')
            policy_row = source_title_restore.unchanged_fields_row(latest) if restoration else current
            provider_policy.require_track(self.settings, policy_row, 'cache')
            if job['kind']=='apply':
                from . import automatic_quality
                from . import album_gain_policy
                automatic_quality.assert_frozen(self.settings, current, item, job)
                with db.connect(self.settings.db_path) as connection:
                    if item.get('cover_only'):
                        draft = connection.execute('SELECT id FROM proposals WHERE track_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1',
                                                   (item['track_id'],)).fetchone()
                        if not draft or draft['id'] != item['proposal_id']:
                            raise media.MediaError('conflict', 'Сохранённый черновик изменился до записи')
                    field_policy.assert_apply(self.settings,current,item['proposal'],conn=connection)
                    provider_policy.require_payload(connection,current,item['proposal'],'embed')
                    album_gain_policy.payload(self.settings,connection,current,item['proposal'],verify_files=True)
            elif job['kind']=='publish':
                from . import comparison, lyrics_review
                fresh = db.fetchone(self.settings.db_path, 'SELECT * FROM tracks WHERE id=? AND is_current=1', (item['track_id'],))
                if not fresh or fresh['sha256'] != item['sha256']:
                    raise media.MediaError('conflict', 'Publication input revision changed before commit')
                provider_policy.require_track(self.settings,fresh,'export')
                comparison.assert_publish_allowed(self.settings,item['track_id'])
                lyrics_review.assert_publish_allowed(self.settings,fresh,audit=audit,frozen=item.get('publication_review'))
                publication.assert_target(self.settings, fresh, item.get('publication_target'))
        if job["kind"] == "apply":
            from . import automatic_quality
            automatic_quality.assert_frozen(self.settings, current, item, job)
            self.item_action(job,item,'write_tags')
            proposal = item["proposal"]
            field_policy.assert_apply(self.settings, current, proposal)
            with db.connect(self.settings.db_path) as connection:
                provider_policy.require_payload(connection,current,proposal,'embed')
                from . import album_gain_policy
                album_gain_policy.payload(self.settings,connection,current,proposal,verify_files=True)
            cover = base64.b64decode(proposal["cover"].split(",", 1)[1], validate=True) if proposal.get("cover") else None
            result = media.apply_changes(path, proposal.get("tags", {}), proposal.get("lrc"), item["sha256"], backup_dir, self.settings.roots, cover, authorize=authorize, slot_selection=proposal.get('slot_selection'))
            mode = item.get('acceptance_mode', 'manual')
            result.update(acceptance_mode=mode, automatic_acceptance=mode == 'automatic')
            if mode == 'automatic':
                result['automatic_quality'] = {**item['automatic_quality'], 'state': 'passed'}
        elif job["kind"] == "rollback":
            self.item_action(job,item,'rollback')
            history = db.fetchone(self.settings.db_path, "SELECT * FROM history WHERE id=? AND track_id=?", (item["history_id"],item["track_id"]))
            if not history:
                raise media.MediaError("rollback_unavailable", "Rollback history is unavailable")
            previous = json.loads(history["details"])
            with db.connect(self.settings.db_path) as connection:
                provider_policy.require_sources(connection,provider_policy.references({'field_sources':previous.get('usage_before',{})}),'embed')
            result = media.rollback(path, previous["backup_path"], item["sha256"], self.settings.roots,
                                    backup_sha256=history["before_sha256"], backup_dir=backup_dir, authorize=authorize)
        elif job["kind"] == "publish":
            self.item_action(job,item,'publication')
            from . import comparison, lyrics_review
            comparison.assert_publish_allowed(self.settings, item['track_id'])
            meta = json.loads(current["metadata"])
            audit = media.audit_audio(path, self.settings.roots)
            if audit.get("state") != "passed" or audit.get("sha256") != item["sha256"]:
                raise media.MediaError("audit_failed", "Publication requires a current successful audio audit")
            gate = lyrics_review.assert_publish_allowed(self.settings, current, audit=audit, frozen=item.get('publication_review'))
            previous_pub = meta.get("publication", {})
            publication.assert_target(self.settings,current,item.get('publication_target'))
            destination = self.settings.publication_root / "Ready" / intake.publication_relative(item["relative_path"],meta)
            if previous_pub.get("sha256") == item["sha256"] and previous_pub.get('profile') == gate['profile'] and previous_pub.get('review_version') == gate['review_version'] and destination.is_file() and media.sha256_file(destination) == item["sha256"]:
                return {"skipped": True, "reason": "already_published", "sha256": item["sha256"], 'publication_gate': gate}
            from . import publication
            publication.publish_intent(self.settings, job, item, current, gate, audit)
            result = media.publish(path, destination, item["sha256"], self.settings.roots, self.settings.publication_root,
                                   expected_destination_sha256=item['publication_target']['expected_ready_sha256'], backup_dir=backup_dir, authorize=authorize)
            result["audit"] = audit
            result['publication_gate'] = gate
        else:
            raise media.MediaError("unsupported_job", "Unsupported job")
        self.persist_mutation(job, item, result)
        return {key: val for key, val in result.items() if key not in {"backup_path", "journal_path"}}

    async def analyze_item(self, job, item, *, lyrics_only=False):
        fingerprint = job.get('kind','analyze')=='recognize'
        continuation = item.get('acoustid_continuation')
        if continuation and not fingerprint:
            raise media.MediaError('preparation_invalid', 'Проверка AcoustID требует задания распознавания')
        if not (self.settings.external_fingerprints if fingerprint else self.settings.external_metadata):
            raise media.MediaError('provider_disabled', 'Внешние метаданные отключены')
        row = await self.io(db.fetchone, self.settings.db_path, 'SELECT * FROM tracks WHERE id=? AND is_current=1', (item['track_id'],))
        if not row or row['sha256'] != item['sha256']:
            raise media.MediaError('conflict', 'File revision changed')
        gap_filter = item.get('music_gap_filter')
        if gap_filter and (row['status'] in {'error', 'missing', 'conflict'} or
                not matches_music_gap(row['metadata'], row['sha256'], gap_filter)):
            return {'skipped': True, 'reason': 'music_gap_no_longer_matches', 'sha256': row['sha256']}
        path = self.settings.work_root/item['relative_path']
        await self.io(media._expect, path, item['sha256'])
        meta = json.loads(row['metadata'])
        album_hint = item.get('album_hint')
        embedded_check = item.get('embedded_recording_check')
        if embedded_check:
            from . import enrichment_gaps, metadata_preparation
            if fingerprint or lyrics_only or album_hint or not enrichment_gaps.individual_music(meta, item['sha256']):
                raise media.MediaError('preparation_stale', 'Запись больше не подходит для сверки с MusicBrainz')
        expanded_lyrics = item.get('expanded_lyrics') is True
        if lyrics_only and (fingerprint or album_hint) or expanded_lyrics and not lyrics_only:
            raise media.MediaError('preparation_invalid','Поиск текста не распознаёт аудио и не уточняет альбом')
        if album_hint and not can_search_album(row,meta):
            raise media.MediaError('album_search_ineligible','Запись больше не подходит для уточнения альбома')
        recheck = bool(item.get('review_preparation') and fingerprint)
        if recheck and meta.get('recording_classification') != item['review_preparation'].get('classification'):
            raise media.MediaError('conflict', 'Recording classification changed before recheck')
        if 'duration' in meta and not float(meta['duration'])>0:
            probe=await self.io(media.probe_audio,path);meta['duration']=probe['duration'];meta['duration_source']='ffprobe_fallback'
        if self.providers is None: self.providers = Providers(self.settings,metrics=self.metrics)
        def authorized():
            if db.setting(self.settings.db_path,'recovery_required','false')=='true':raise media.MediaError('recovery_required','Восстановление требует сверки')
            if int(db.setting(self.settings.db_path,'auth_epoch','0'))!=job['auth_epoch'] or self.cancelled(job['id']):
                raise media.MediaError('authorization_revoked','Analysis authorization revoked')
        authorized()
        identified=None; recognition_source=None; segment_result=None
        acoustid_candidates=[]; acoustid_source=None
        acoustid_cache_only_completed=False; acoustid_cache_only_error=None
        if fingerprint:
            def current_audit(value):
                return (isinstance(value,dict) and value.get('state')=='passed'
                        and value.get('sha256')==item['sha256']
                        and value.get('profile')=='full_decode_all_audio_streams'
                        and isinstance(value.get('audio_identity'),str)
                        and media._SHA.fullmatch(value['audio_identity']))
            audit=meta.get('audit')
            if not current_audit(audit):
                await self.io(self.item_action,job,item,'decode')
                audit=dict(await self.io(media.audit_audio,path,self.settings.roots))
                if audit.get('sha256')!=item['sha256']:
                    raise media.MediaError('conflict','File changed before recognition audit')
                audit['checked_at']=db.utcnow()
                if audit.get('state')=='passed' and not current_audit(audit):
                    audit.update(state='unsupported',error='audit_profile_unsupported')
                authorized()
                def save_audit():
                    with db.transaction(self.settings.db_path) as conn:
                        fresh=conn.execute('SELECT metadata,status FROM tracks WHERE id=? AND sha256=? AND is_current=1',
                                           (item['track_id'],item['sha256'])).fetchone()
                        if not fresh:raise media.MediaError('conflict','Input revision changed during recognition audit')
                        data=json.loads(fresh['metadata']);data['audit']=audit
                        if audit.get('hash_verified_at'):data['hash_verified_at']=audit['hash_verified_at']
                        conn.execute('UPDATE tracks SET metadata=?,status=?,updated_at=? WHERE id=? AND sha256=? AND is_current=1',
                            (db.encode(data),'error' if audit.get('state')=='failed' else fresh['status'],db.utcnow(),item['track_id'],item['sha256']))
                        return data
                meta=await self.io(save_audit)
            if not current_audit(audit):
                raise media.MediaError('audit_failed','Полная проверка всех аудиопотоков не пройдена; внешнее распознавание не отправлено')
            # Reuse only server audit evidence for this exact file revision.
            # The packet identity survives tag-only changes; no second packet
            # probe is needed after the full audit.
            audio_identity=audit['audio_identity']
            from . import acoustid
            configured=await self.io(acoustid.public_connection,self.settings)
            previous=await self.io(db.fetchone,self.settings.db_path,'SELECT payload FROM analyses WHERE track_id=? AND input_sha256=?',(item['track_id'],item['sha256']))
            if configured['configured'] and previous and not recording_review.possible_mix(meta,item['sha256']):
                segment_result=recognition.pending_acoustid(json.loads(previous['payload']),item['sha256'],float(meta.get('duration',0)))
            if continuation:
                from . import enrichment_gaps, metadata_preparation
                await self.io(metadata_preparation.authorize, self.settings, job)
                if (not enrichment_gaps.individual_music(meta, item['sha256']) or not segment_result
                        or configured['version'] != continuation.get('connection_version')
                        or provider_policy.digest(segment_result) != continuation.get('proof')):
                    raise media.MediaError('preparation_stale', 'Подключение AcoustID или исходная проверка изменились')
                try:
                    await self.io(provider_attempts.require_recognition_capacity, self.settings, audio_identity)
                except provider_attempts.UsageError as exc:
                    raise media.MediaError(exc.code, 'Лимит запросов для этой записи исчерпан') from exc

            def authorize_acoustid():
                authorized()
                if continuation:
                    metadata_preparation.authorize(self.settings, job)
                    current = acoustid.public_connection(self.settings)
                    if not current['configured'] or current['version'] != continuation['connection_version']:
                        raise media.MediaError('connection_conflict', 'Подключение AcoustID изменилось; запрос не отправлен')

            await self.io(self.item_action,job,item,'fingerprint_sample')
            async def sample_audio(offset):
                await self.io(self.item_action,job,item,'fingerprint_sample')
                value=await self.io(recognition.sample,path,self.settings.roots,float(meta.get('duration',0)),offset)
                await self.io(self.item_action,job,item,'fingerprint_lookup')
                return value
            if segment_result is None:
                segment_result=await recognition.identify_segments(self.providers,sample_audio,float(meta.get('duration',0)),authorized,
                    input_revision=item['sha256'],audio_identity=audio_identity,batch_id=job['id'],
                    **({'review_recheck': True} if recheck else {}))
            matches=[entry['candidate'] for entry in segment_result['segments'] if entry.get('candidate')]
            identified=matches[0] if matches and not segment_result['possible_mix'] else None
            failures=[entry['state'] for entry in segment_result['segments'] if entry['state'] not in {'match','no_match'}]
            cache_only_fallback=bool(failures) and set(failures)=={'recognition_attempt_budget_exhausted'}
            recognition_source={'provider':'shazam','state':failures[0] if failures else 'needs_review' if segment_result['possible_mix'] else 'fingerprint_match' if identified else 'no_match'}
            if segment_result.get('reused_for_acoustid'):recognition_source['reused_for_acoustid']=True
            if segment_result.get('historical_match'):
                recognition_source.update(state='fingerprint_match',historical_result=True)
            if (configured['configured'] and not identified and not segment_result['possible_mix']
                    and not recording_review.possible_mix(meta,item['sha256'])
                    and (cache_only_fallback or not any(state in {'unknown_outcome','recognition_attempt_budget_exhausted','recognition_identity_required','budget_exhausted'} for state in failures))):
                try:
                    authorized()
                    await self.io(self.item_action,job,item,'fingerprint_sample')
                    signature=await self.io(acoustid.fingerprint,path,self.settings.roots)
                    authorized()
                    await self.io(media._expect,path,item['sha256'])
                    await self.io(self.item_action,job,item,'fingerprint_lookup')
                    with provider_attempts.recognition_scope(audio_identity,job['id']), provider_attempts.input_revision(item['sha256']):
                        acoustid_candidates=await acoustid.identify(self.providers,signature,float(meta['duration']),authorize_acoustid,
                            **({'cache_only':True} if cache_only_fallback else {}))
                    acoustid_cache_only_completed=cache_only_fallback
                    if len(acoustid_candidates)==1:identified=acoustid_candidates[0]
                    acoustid_source={'provider':'acoustid','state':'needs_review' if cache_only_fallback and len(acoustid_candidates)>1 else 'fingerprint_match' if acoustid_candidates else 'no_match','count':len(acoustid_candidates)}
                    if cache_only_fallback:acoustid_source['cache_only']=True
                except ProviderError as exc:
                    acoustid_source={'provider':'acoustid','state':exc.code}
                    if cache_only_fallback and exc.code!='recognition_attempt_budget_exhausted':acoustid_cache_only_error=exc
        elif not embedded_check:
            previous=await self.io(db.fetchone,self.settings.db_path,'SELECT payload FROM analyses WHERE track_id=? AND input_sha256=?',(item['track_id'],item['sha256']))
            if previous:
                old_candidates=json.loads(previous['payload']).get('candidates',[])
                identified=next((c for c in old_candidates if c.get('provider')=='shazam' and c.get('tags')),None)
                acoustic=[c for c in old_candidates if c.get('provider')=='acoustid' and c.get('tags')]
                if identified is None and len(acoustic)==1:identified=acoustic[0]
        checked_meta = recording_review.resolve_recheck(meta, item['sha256'], segment_result, float(meta.get('duration', 0))) if recheck and segment_result else meta
        if (segment_result and segment_result['possible_mix']) or recording_review.possible_mix(checked_meta,item['sha256']):
            # Never use the first song of a compilation as a whole-file query.
            result={'input_sha256':item['sha256'],'query_source':'conflicting_audio_segments','candidates':[],
                    'sources':[],'automatic_apply':False,'state':'needs_review'}
        elif embedded_check:
            await self.io(self.item_action,job,item,'metadata_lookup')
            def authorize_catalogue_check():
                self.authorize_grant(job)
                metadata_preparation.authorize(self.settings, job)
            result = await self.providers.check_embedded_recording(meta, item['relative_path'], embedded_check,
                                                                  authorize_catalogue_check)
        elif self.settings.external_metadata:
            await self.io(self.item_action,job,item,'metadata_lookup')
            options = {'album_hint':album_hint} if album_hint else {}
            if expanded_lyrics:
                options['expanded_lyrics'] = True
            if lyrics_only: options['lyrics_only']=True
            # The expanded lyric query was admitted for the embedded artist and title.
            result = await self.providers.analyze(meta, item['relative_path'],None if expanded_lyrics else identified,authorized,**options)
        else:
            result={'input_sha256':item['sha256'],'query_source':'audio_fingerprint','candidates':[],'sources':[],
                    'automatic_apply':False,'state':'incomplete'}
        if recognition_source:
            result['sources'].insert(0,recognition_source)
            if segment_result:
                matches={entry['candidate']['id']:entry['candidate'] for entry in segment_result['segments'] if entry.get('candidate')}
                result['candidates'][:0]=matches.values()
                result['recognition_segments']=[{**{key:value for key,value in entry.items() if key!='candidate'},
                    **({'provider':entry['candidate'].get('provider'),'provider_recording_id':entry['candidate'].get('provider_recording_id') or entry['candidate']['id'],
                        'isrc':entry['candidate'].get('isrc')} if entry.get('candidate') else {})}
                    for entry in segment_result['segments']]
                result['recording_confirmation']=segment_result['state']
                result['possible_mix']=segment_result['possible_mix']
                if matches and not segment_result['possible_mix']:result['state']='candidates'
        if acoustid_source:
            result['sources'].insert(0,acoustid_source)
            result['candidates'][:0]=acoustid_candidates
            if acoustid_candidates:result['state']='candidates'
        # Album artwork already next to the track is a local candidate, never an arbitrary path.
        if not embedded_check and not lyrics_only and not meta.get('has_art'):
            local = await self.io(self.local_cover, path)
            if local:
                result['candidates'].append(local)
                result['state']='candidates'
        await self.io(media._expect, path, item['sha256'])
        if int(db.setting(self.settings.db_path, 'auth_epoch', '0')) != job['auth_epoch'] or self.cancelled(job['id']):
            raise media.MediaError('authorization_revoked','Analysis authorization revoked')
        with db.transaction(self.settings.db_path) as conn:
            current = conn.execute('SELECT sha256,metadata,status FROM tracks WHERE id=? AND is_current=1',(item['track_id'],)).fetchone()
            if not current or current['sha256'] != item['sha256']: raise media.MediaError('conflict','File revision changed')
            previous=conn.execute('SELECT payload FROM analyses WHERE track_id=? AND input_sha256=?',(item['track_id'],item['sha256'])).fetchone()
            if previous:
                old=json.loads(previous['payload'])
                provider_policy.recover_alignment_usage(conn, item['track_id'], item['sha256'], old)
                for key in ('asr','alignment','alignment_usage'):
                    if key in old: result[key]=old[key]
                if embedded_check:
                    new_ids = {c['id'] for c in result['candidates']}
                    result['candidates'].extend(c for c in old.get('candidates',[]) if c.get('id') not in new_ids)
                    result['sources'].extend(s for s in old.get('sources',[]) if s.get('provider')!='musicbrainz')
                elif lyrics_only:
                    # Keep exact-revision metadata evidence and its original
                    # usage/expiry. A lyric query never refreshes other sources.
                    ids = {c['id'] for c in result['candidates']}
                    result['candidates'].extend(c for c in old.get('candidates',[])
                                                if c.get('provider') != 'lrclib' or expanded_lyrics and c['id'] not in ids)
                    result['sources'].extend(s for s in old.get('sources',[]) if s.get('provider')!='lrclib')
                elif album_hint:
                    replaced = {'musicbrainz','coverartarchive','local_cover'}
                    ids = {c['id'] for c in result['candidates']}
                    result['candidates'].extend(c for c in old.get('candidates',[]) if c.get('id') not in ids)
                    result['sources'].extend(s for s in old.get('sources',[]) if s.get('provider') not in replaced)
                else:
                    result['candidates'].extend(c for c in old.get('candidates',[]) if c.get('provider') in {'independent_asr','local_replaygain'})
                    if not fingerprint:
                        result['candidates'].extend(c for c in old.get('candidates',[]) if c.get('provider') in {'shazam','acoustid'})
                        result['sources'].extend(s for s in old.get('sources',[]) if s.get('provider') in {'shazam','acoustid'})
                if not fingerprint:
                    for key in ('recognition_segments','recording_confirmation','possible_mix'):
                        if key in old:result[key]=old[key]
            if segment_result:
                fresh_meta=json.loads(current['metadata'])
                if recheck:
                    if fresh_meta.get('recording_classification') != item['review_preparation'].get('classification'):
                        raise media.MediaError('conflict', 'Recording classification changed during recheck')
                    fresh_meta=recording_review.resolve_recheck(fresh_meta,item['sha256'],segment_result,float(meta.get('duration',0)))
                fresh_meta=recording_review.annotate(fresh_meta,item['sha256'],segment_result['possible_mix'])
                prior_status = 'indexed' if recheck and not fresh_meta['possible_mix'] and current['status']=='needs_review' else current['status']
                conn.execute('UPDATE tracks SET metadata=?,status=?,updated_at=? WHERE id=?',
                    (db.encode(fresh_meta),recording_review.catalog_status(prior_status,fresh_meta['possible_mix']),db.utcnow(),item['track_id']))
            result=provider_policy.prepare_analysis(conn,result)
            conn.execute('INSERT OR REPLACE INTO analyses VALUES(?,?,?,?)',(item['track_id'],item['sha256'],db.encode(result),db.utcnow()))
            db.event(conn,'analysis_completed',{'track_id':item['track_id'],'state':result['state']})
        if acoustid_cache_only_error:
            raise media.MediaError(acoustid_cache_only_error.code,str(acoustid_cache_only_error)) from acoustid_cache_only_error
        retry=[]
        searched = {'musicbrainz'} if embedded_check else {'lrclib'} if lyrics_only else {'shazam','acoustid'} if fingerprint else {'musicbrainz','coverartarchive'}
        if not fingerprint and not album_hint and not embedded_check: searched.add('lrclib')
        for source in result['sources']:
            if source['provider'] not in searched:continue
            if source.get('state') in {'recognition_attempt_budget_exhausted','recognition_identity_required'}:
                if (acoustid_cache_only_completed and source['provider']=='shazam'
                        and source['state']=='recognition_attempt_budget_exhausted'):continue
                raise media.MediaError(source['state'],'Бюджет распознавания этой аудиозаписи исчерпан или не подтверждена аудиоревизия; требуется ручное решение')
            if source['state'] not in {'rate_limited','provider_cooldown','provider_unavailable','budget_exhausted'}:continue
            breaker=json.loads(db.setting(self.settings.db_path,'provider_breaker:'+source['provider'],'{}'))
            due=breaker.get('until',time.time()+60)
            if source['state']=='budget_exhausted':
                first=db.fetchone(self.settings.db_path,'SELECT MIN(at) AS at FROM provider_calls WHERE provider=?',(source['provider'],))
                due=(first['at'] if first and first['at'] else time.time())+86401
            source['retry_at'] = max(time.time()+10,due)
            retry.append(source['retry_at'])
        return {'state':result['state'],'candidates':len(result['candidates']),'sources':result['sources'],**({'retry_at':max(retry)} if retry else {})}

    async def process_youtube(self, job, item):
        def authorized():
            if db.setting(self.settings.db_path,'recovery_required','false')=='true' or self.cancelled(job['id']) or int(db.setting(self.settings.db_path,'auth_epoch','0'))!=job['auth_epoch']:
                raise media.MediaError('authorization_revoked','Разрешение задания отозвано')
        authorized()
        row=await self.io(db.fetchone,self.settings.db_path,'SELECT metadata,sha256 FROM tracks WHERE id=? AND is_current=1',(item['track_id'],))
        if not row or row['sha256']!=item['sha256']:raise media.MediaError('conflict','Версия файла изменилась')
        meta=json.loads(row['metadata']);path=self.settings.work_root/item['relative_path']
        await self.io(media._expect,path,item['sha256'])
        data=youtube.merge(await self.io(youtube.discover,path,self.settings,meta),meta.get('youtube'))
        params=json.loads(job['payload']).get('params',{});retry_at=0
        if params.get('youtube_lookup'):
            if self.providers is None:self.providers=Providers(self.settings,metrics=self.metrics)
            analysis=await self.io(db.fetchone,self.settings.db_path,'SELECT payload FROM analyses WHERE track_id=? AND input_sha256=?',(item['track_id'],item['sha256']))
            try:
                data=await youtube.enrich(self.providers,data,meta,item['relative_path'],json.loads(analysis['payload']) if analysis else {},params.get('youtube_search',False),authorized)
                data['lookup_complete']=True;data.pop('lookup_error',None)
            except ProviderError as exc:
                data.update(lookup_complete=False,lookup_error=exc.code)
                if exc.code=='provider_unavailable':await self.io(self.providers.unavailable,'youtube')
                if exc.code in {'provider_unavailable','rate_limited','provider_cooldown','budget_exhausted'}:
                    breaker=json.loads(db.setting(self.settings.db_path,'provider_breaker:youtube','{}'));retry_at=breaker.get('until',time.time()+60)
                    if exc.code=='budget_exhausted':
                        first=db.fetchone(self.settings.db_path,"SELECT MIN(at) AS at FROM provider_calls WHERE provider='youtube'")
                        retry_at=(first['at'] if first and first['at'] else time.time())+86401
                    retry_at=max(time.time()+10,retry_at)
        await self.io(media._expect,path,item['sha256']);authorized()
        with db.transaction(self.settings.db_path) as conn:
            current=conn.execute('SELECT metadata,sha256 FROM tracks WHERE id=? AND is_current=1',(item['track_id'],)).fetchone()
            if not current or current['sha256']!=item['sha256']:raise media.MediaError('conflict','Версия файла изменилась')
            latest=json.loads(current['metadata']);owner=latest.get('youtube',{})
            # Preserve a link/unlink submitted while the external request was running.
            if owner!=meta.get('youtube',{}) and owner.get('state') in {'owner_confirmed','unlinked'}:
                enriched=data;data=youtube.merge(data,owner)
                for key in ('lookup_complete','lookup_error','query_source','search_state'):
                    if key in enriched:data[key]=enriched[key]
            latest['youtube']=data
            conn.execute('UPDATE tracks SET metadata=?,updated_at=? WHERE id=?',(db.encode(latest),db.utcnow(),item['track_id']))
            db.event(conn,'youtube_sources_updated',{'track_id':item['track_id'],'state':data['state'],'candidates':len(data['candidates'])})
        return {'state':data['state'],'linked_id':data.get('linked_id'),'candidates':len(data['candidates']),**({'retry_at':retry_at} if retry_at else {})}

    def local_cover(self, path):
        for name in ('cover.jpg','folder.jpg','front.jpg','cover.png','folder.png'):
            candidates = [p for p in path.parent.iterdir() if p.name.casefold()==name and not p.is_symlink() and p.is_file()]
            if len(candidates)!=1: continue
            image=media._validate(candidates[0],self.settings.roots)
            if image.stat().st_size>5*1024**2: continue
            raw=image.read_bytes()
            try: mime,_,_=media._cover(raw)
            except media.MediaError: continue
            return {'id':'local:'+media.sha256_file(image),'provider':'local','kind':'cover','cover':'data:'+mime+';base64,'+base64.b64encode(raw).decode(),'source_path':str(image.relative_to(self.settings.work_root)),'match':{'state':'needs_review','reasons':['confirm_album_cover']}}
        return None

    async def process(self, job):
        from .providers import authorization
        from . import metadata_preparation
        metadata_preparation.authorize(self.settings, job)
        with authorization(lambda:self.authorize_grant(job)):
            return await self._process(job)

    async def _process(self, job):
        from . import metadata_preparation
        self.state = job["kind"]
        if job["kind"] == "scan":
            return await self.scan(job)
        if job['kind'] == 'release_audit':
            from . import release_review
            return await release_review.process(self, job)
        if job['kind'] == 'publish_sidecars':
            from . import publication_sidecars
            return await publication_sidecars.process(self, job)
        if job['kind']=='replaygain_album':
            from . import album_loudness, album_gain_policy
            items=json.loads(job['payload'])['items']
            def authorized():
                if self.cancelled(job['id']) or int(db.setting(self.settings.db_path,'auth_epoch','0'))!=job['auth_epoch']:
                    raise media.MediaError('authorization_revoked','Album analysis authorization revoked')
            try:
                values=await self.io(album_loudness.analyze,[{**i,'path':self.settings.work_root/i['relative_path']} for i in items],self.settings.roots,authorized)
                album_context=await self.io(album_gain_policy.build,self.settings,items,json.loads(job['payload']).get('params',{}),authorized)
                with db.transaction(self.settings.db_path) as conn:
                    album_gain_policy.register(conn,album_context)
                    for item,candidate in zip(items,values):
                        candidate['album_gain_group']={'id':album_context['id'],'context_sha256':album_context['context_sha256']}
                        current=conn.execute('SELECT sha256 FROM tracks WHERE id=? AND is_current=1',(item['track_id'],)).fetchone()
                        if not current or current['sha256']!=item['sha256']:raise media.MediaError('conflict','Album input changed')
                        previous=conn.execute('SELECT * FROM analyses WHERE track_id=?',(item['track_id'],)).fetchone()
                        data=json.loads(previous['payload']) if previous and previous['input_sha256']==item['sha256'] else {'candidates':[],'sources':[],'input_sha256':item['sha256'],'query_source':'local_audio'}
                        data['candidates']=[c for c in data['candidates'] if c.get('provider')!='local_replaygain']+[candidate]
                        data['sources']=[s for s in data['sources'] if s.get('provider')!='local_replaygain']+[{'provider':'local_replaygain','state':'candidate'}]
                        data['state']='candidates'
                        conn.execute('INSERT OR REPLACE INTO analyses VALUES(?,?,?,?)',(item['track_id'],item['sha256'],db.encode(data),db.utcnow()))
                    db.event(conn,'album_loudness_measured',{'job_id':job['id'],'files':len(items)})
                for item,candidate in zip(items,values):self.item_result(job['id'],item['track_id'],'succeeded',{'state':'needs_review','tags':candidate['tags']})
                self.finish(job['id'],'succeeded')
            except Exception as exc:
                for item in items:self.item_result(job['id'],item['track_id'],'failed',self.failure(exc))
                self.finish(job['id'],'failed',self.failure(exc)['code'])
            return
        if job['kind']=='export_ready':
            def authorized():
                if self.cancelled(job['id']) or int(db.setting(self.settings.db_path,'auth_epoch','0'))!=job['auth_epoch']:
                    raise media.MediaError('authorization_revoked','Export authorization revoked')
            with db.transaction(self.settings.db_path) as conn:conn.execute('UPDATE jobs SET total=1 WHERE id=?',(job['id'],))
            try:
                last_update = 0.0
                started = time.monotonic()
                def progress(copied,total):
                    nonlocal last_update
                    now = time.monotonic()
                    if copied not in (0,total) and now - last_update < 1:
                        return
                    last_update = now
                    update = {'copied':copied, 'total':total, 'eta_seconds':round((now-started)*(total-copied)/copied) if copied else None}
                    try:
                        with db.transaction(self.settings.db_path) as conn:
                            conn.execute("UPDATE jobs SET payload=json_set(payload,'$.export_progress',json(?)),updated_at=? WHERE id=?",
                                         (db.encode(update),db.utcnow(),job['id']))
                    except sqlite3.OperationalError as exc:
                        if not sqlite_busy(exc):
                            raise
                        # This is only an advisory counter. The transaction has
                        # rolled back; a later sample can publish the new count.
                        # File checks, authorization and snapshot commit still
                        # fail closed and must never be skipped on contention.
                        log('worker_database_busy', logging.WARNING, operation='export_progress')
                result=await self.io(exports.generate,self.settings,authorized,progress,layout=json.loads(job['payload']).get('params',{}).get('layout','source'))
                self.item_result(job['id'],'export','succeeded',result);self.finish(job['id'],'cancelled_partial' if self.cancelled(job['id']) else 'succeeded')
            except Exception as exc:
                failure=self.failure(exc)
                if failure['code']=='insufficient_space' and not self.cancelled(job['id']):
                    retry_at=time.time()+60;payload=json.loads(job['payload']);payload.update(retry_at=retry_at,wait_reason='storage')
                    self.item_result(job['id'],'export','deferred',{**failure,'retry_at':retry_at})
                    with db.transaction(self.settings.db_path) as conn:
                        conn.execute("UPDATE jobs SET state='queued',stage='waiting_storage',payload=?,updated_at=? WHERE id=?",(db.encode(payload),db.utcnow(),job['id']))
                        db.event(conn,'job_waiting',{'job_id':job['id'],'retry_at':retry_at,'reason':'storage'})
                else:
                    self.item_result(job['id'],'export','failed',failure);self.finish(job['id'],'cancelled' if self.cancelled(job['id']) else 'failed',failure['code'])
            return
        payload=json.loads(job['payload']);items=payload['items'];retry_at=0;waiting_storage=False
        done={r['item_key'] for r in db.fetchall(self.settings.db_path,"SELECT item_key FROM job_items WHERE job_id=? AND state IN ('succeeded','failed','conflict','needs_review')",(job['id'],))}
        if job['kind']=='publish' and payload.get('params',{}).get('publication_plan_id'):
            from . import api_facades
            try:
                with db.connect(self.settings.db_path) as conn:
                    plan=api_facades.load(conn,payload['params']['publication_plan_id'])
                await self.io(api_facades.validate_plan,self.settings,plan,skip=done)
            except Exception as exc:
                result=self.failure(exc)
                for item in items:
                    if item['track_id'] not in done:self.item_result(job['id'],item['track_id'],'conflict',result)
                self.finish(job['id'],'conflict',result['code'])
                return
        items=[i for i in items if i['track_id'] not in done]
        halted=False
        async def checkpoint(key, state, result):
            # Retry only the rolled-back catalog transaction. The same local
            # outcome is reused without repeating a media or provider operation.
            for delay in (.5, 1.5):
                try:
                    await self.io(self.item_result,job['id'],key,state,result)
                    return
                except sqlite3.OperationalError as exc:
                    if not sqlite_busy(exc):
                        raise
                    log('worker_database_busy', logging.WARNING, operation='item_checkpoint',
                        job_id=job['id'], state=state)
                    await asyncio.sleep(delay)
            await self.io(self.item_result,job['id'],key,state,result)
        def stop_admission():
            nonlocal halted
            if not halted:
                if retry_at:
                    halted=True
                else:
                    control=self.job_control(job['id'])
                    halted=self.control_cancelled(control) or bool(control and control['pause_requested'])
            return halted
        async def one_inner(item):
            nonlocal retry_at,waiting_storage
            if stop_admission():
                return
            key = item["track_id"]
            await checkpoint(key, 'running', {})
            try:
                if job['kind'] in {'transcribe','align'}:
                    result = await inference_client.process(self,job,item)
                elif job['kind'] == 'collection_evidence':
                    from . import collection_evidence
                    result = await collection_evidence.check_item(self, job, item)
                elif job['kind']=='youtube':result=await self.process_youtube(job,item)
                else:
                    if job['kind'] in {'analyze','recognize'} and payload.get('trigger') == metadata_preparation.CONTRACT:
                        result = await metadata_preparation.search(self, job, item)
                    else:
                        result = await self.analyze_item(job, item) if job['kind'] in {'analyze','recognize'} else await self.io(self.process_item, job, item)
                if result.get('retry_at'):
                    retry_at=max(retry_at,result['retry_at'])
                    await checkpoint(key,'deferred',result)
                else:
                    await checkpoint(key,'succeeded',result)
            except Exception as exc:
                result = self.failure(exc)
                journals = self.settings.state_dir / "backups" / key / job["id"]
                has_intent = job["kind"] in {"apply", "rollback", "publish", "rollback_ready"} and journals.exists() and any(journals.glob("*.json"))
                reason=self.authorization_reason(job['id']) if not self.user_cancelled(job['id']) else None
                if has_intent and reason and result['code'] in automation.AUTHORIZATION_REASONS:
                    try:
                        # Only a proven unbegun prepared write can wait for a
                        # fresh grant. An uncertain rename/fsync remains recovery.
                        retired=[await self.io(media.retire_authorization_intent,path,self.settings.roots,reason)
                                 for path in journals.glob('*.json')]
                        has_intent=not retired or not all(retired)
                    except Exception:
                        LOG.exception('Could not prove an unbegun authorization-denied intent',extra={'event':'authorization_intent_reconciliation_failed'})
                        has_intent=True
                if result['code']=='insufficient_space' and not has_intent:
                    # Only a failed reservation before any journal/effect may
                    # resume automatically. ENOSPC after intent stays recovery.
                    waiting_storage=True;retry_at=max(retry_at,time.time()+60)
                    await checkpoint(key,'deferred',{**result,'retry_at':retry_at,'wait_reason':'storage'})
                    return
                state = "interrupted" if has_intent else "conflict" if result["code"] in {"conflict", "revision_conflict"} else "needs_review" if result["code"] in {"needs_review", "invalid_lyrics", "unsupported_format", "authorization_revoked", "publication_snapshot_required", "publication_review_stale", "lyrics_document_stale", "lyrics_line_locked", "lyrics_document_conflict", "partial_lyrics", "recognition_attempt_budget_exhausted", "recognition_identity_required", "possible_mix_requires_manual_review"} else "failed"
                if has_intent:
                    with db.transaction(self.settings.db_path) as conn:
                        conn.execute("UPDATE tracks SET status='needs_review' WHERE id=?", (key,))
                    result["recovery_required"] = True
                await checkpoint(key,state,result)
        async def one(item):
            if stop_admission(): return
            with context(track_id=opaque_id(item['track_id'])), processing_activity.attempt(
                    self.settings.db_path, job['id'], item['track_id'], self.activity_generation,
                    json.loads(job['payload']).get('_trace')):
                await one_inner(item)
        await self.bounded_items(items, one, should_stop=stop_admission)
        current=db.fetchone(self.settings.db_path,'SELECT * FROM jobs WHERE id=?',(job['id'],))
        paused=json.loads(current['payload']).get('pause_requested')
        if paused and current['completed']+current['failed']<current['total'] and not self.cancelled(job['id']):
            with db.transaction(self.settings.db_path) as conn:
                conn.execute("UPDATE jobs SET state='paused',stage='paused',updated_at=? WHERE id=?",(db.utcnow(),job['id']))
                db.event(conn,'job_paused',{'job_id':job['id']})
            log('job_paused',job_id=job['id'],kind=job['kind'])
            return
        if retry_at and not self.cancelled(job['id']):
            payload=json.loads(current['payload']);payload['retry_at']=retry_at;payload['wait_reason']='storage' if waiting_storage else 'provider'
            stage='waiting_storage' if waiting_storage else 'waiting_provider'
            with db.transaction(self.settings.db_path) as conn:
                conn.execute("UPDATE jobs SET state='queued',stage=?,payload=?,updated_at=? WHERE id=?",(stage,db.encode(payload),db.utcnow(),job['id']))
                db.event(conn,'job_waiting',{'job_id':job['id'],'retry_at':retry_at,'reason':payload['wait_reason']})
            log('job_'+stage,logging.WARNING,job_id=job['id'],kind=job['kind'],retry_at=retry_at)
            return
        stats = db.fetchone(self.settings.db_path, "SELECT * FROM jobs WHERE id=?", (job["id"],))
        interrupted = db.fetchone(self.settings.db_path, "SELECT COUNT(*) AS n FROM job_items WHERE job_id=? AND state='interrupted'", (job["id"],))["n"]
        if interrupted:
            state = "interrupted"
            # Reconciliation happens only at startup while holding both locks.
            # Do not allow a later scan/job to reinterpret an uncertain file first.
            self.stopping = True
        elif self.cancelled(job["id"]):
            state = "cancelled_partial" if stats["completed"] else "cancelled"
        elif stats["failed"]:
            if stats['completed']:
                state='completed_with_errors'
            else:
                failures={row['state'] for row in db.fetchall(self.settings.db_path,"SELECT DISTINCT state FROM job_items WHERE job_id=? AND state IN ('failed','conflict','needs_review')",(job['id'],))}
                state=next(iter(failures)) if len(failures)==1 else 'failed'
        else:
            state = "succeeded"
        self.finish(job["id"], state)

    def recover_jobs(self):
        """Mark interrupted before inspecting journals; never replay a mutation."""
        rows = db.fetchall(self.settings.db_path, "SELECT * FROM jobs WHERE state IN ('running','interrupted')")
        for job in rows:
            if job['kind'] in {'analyze', 'recognize', 'audit', 'transcribe', 'align', 'replaygain', 'youtube', 'collection_evidence'}:
                # A dead process cannot still execute an item. Preserve spent
                # provider attempts and completed results; require explicit
                # resume rather than replaying network/ASR work at startup.
                with db.transaction(self.settings.db_path) as conn:
                    job = conn.execute('SELECT * FROM jobs WHERE id=?', (job['id'],)).fetchone()
                    if job['state'] not in {'running', 'interrupted'}:
                        continue
                    for item in conn.execute("SELECT item_key,result FROM job_items WHERE job_id=? AND state='running'", (job['id'],)).fetchall():
                        result = json.loads(item['result'])
                        # Job state describes the restart. Keep an existing
                        # per-field result and its original retry classification.
                        if job['kind'] != 'collection_evidence' or not (result.get('group') and result.get('revision')):
                            result.update(code='worker_restarted', recovery='awaiting_resume')
                        conn.execute("UPDATE job_items SET state='deferred',result=? WHERE job_id=? AND item_key=?", (db.encode(result),job['id'],item['item_key']))
                    payload = json.loads(job['payload'])
                    payload['pause_requested'] = True
                    state = ('cancelled_partial' if job['completed'] else 'cancelled') if job['cancel_requested'] else 'paused'
                    conn.execute("UPDATE jobs SET state=?,stage=?,payload=?,error='worker_restarted',updated_at=? WHERE id=?", (state,state,db.encode(payload),db.utcnow(),job['id']))
                    db.event(conn, 'job_paused' if state == 'paused' else 'job_finished', {'job_id':job['id'], 'state':state, 'reason':'worker_restarted'})
                log('job_recovered', job_id=job['id'], kind=job['kind'], state=state, reason='worker_restarted')
                continue
            self.finish(job["id"], "interrupted", "worker_restarted")
            if job['kind'] == 'publish_sidecars' and self.settings.writable:
                # The owner grants a fresh retry before any uncommitted effect.
                # That retry reconciles existing per-object journals first.
                from . import publication_sidecars
                plan_id = json.loads(job['payload'])['params']['plan_id']
                plan = publication_sidecars.load_plan(self.settings, plan_id)
                if plan['state'] == 'complete':
                    self.finish(job['id'], 'succeeded', 'sidecar_plan_already_committed')
                else:
                    publication_sidecars.update_plan(self.settings, plan_id, state='partial' if plan['results'] else 'interrupted', error='worker_restarted')
                    self.finish(job['id'], 'needs_review', 'sidecar_recovery_required')
                continue
            if not self.settings.writable or job["kind"] not in {"apply", "publish", "rollback", "rollback_ready"}:
                continue
            for item in json.loads(job["payload"]).get("items", []):
                directory = self.settings.state_dir / "backups" / item["track_id"] / job["id"]
                for journal in directory.glob("*.json") if directory.exists() else []:
                    try:
                        known = db.fetchone(self.settings.db_path,
                            'SELECT id,after_sha256,details FROM history WHERE id=? AND track_id=? AND job_id=? AND kind=?',
                            (journal.stem,item['track_id'],job['id'],job['kind']))
                        if known:
                            result = {
                                'recovered':True, 'history_id':known['id'], 'operation_id':known['id'],
                                'sha256':known['after_sha256']}
                            if item.get(source_title_restore.ITEM):
                                result[source_title_restore.ITEM] = json.loads(known['details'])[source_title_restore.ITEM]
                            self.item_result(job['id'], item['track_id'], 'succeeded', result)
                            continue
                        restored = media.recover(journal, self.settings.roots)
                        if restored.get("state") == "committed":
                            result = {"operation_id": restored["operation_id"], "before_sha256": restored.get("before_sha256"),
                                      "after_sha256": restored["after_sha256"], "sha256": restored["after_sha256"],
                                      "backup_path": restored.get("backup"), "journal_path": str(journal), "state": "committed", "recovered": True}
                            if 'metadata_slot_targets' in restored: result['metadata_slot_targets'] = restored['metadata_slot_targets']
                            audio = restored.get('audio_identity')
                            if isinstance(audio, str) and media._SHA.fullmatch(audio):
                                result['audio_identity'] = audio
                            self.persist_mutation(job, item, result)
                            public_result = {'recovered':True, 'operation_id':result['operation_id'], 'sha256':result['sha256']}
                            if item.get(source_title_restore.ITEM):
                                public_result[source_title_restore.ITEM] = result[source_title_restore.ITEM]
                            self.item_result(job['id'], item['track_id'], 'succeeded', public_result)
                    except Exception as exc:
                        self.item_result(job["id"], item["track_id"], "conflict", self.failure(exc))
            totals = db.fetchone(self.settings.db_path, "SELECT total,completed FROM jobs WHERE id=?", (job["id"],))
            if totals["total"] and totals["total"] == totals["completed"]:
                self.finish(job["id"], "succeeded", "recovered_after_restart")

    async def background_job(self, job):
        self.metrics.jobs_active.labels(job['kind']).inc()
        token = context(job_id=job['id'],kind=job['kind']); token.__enter__()
        log('job_started',job_id=job['id'],kind=job['kind'],total=job['total'])
        try:
            await self.process(job)
        except Exception as exc:
            state = 'interrupted' if job['kind'] in {'apply','rollback','publish','rollback_ready','publish_sidecars'} else 'failed'
            self.finish(job['id'],state,self.failure(exc)['code'])
            if state=='interrupted': self.stopping=True
        finally:
            self.state='idle'
            self.metrics.jobs_active.labels(job['kind']).dec()
            token.__exit__(None,None,None)

    async def run(self, once=False):
        self.loop = asyncio.get_running_loop()
        self.settings.validate()
        db.initialize(self.settings.db_path, settings=self.settings)
        with ExitStack() as stack:
            stack.enter_context(scheduler_guard(self.settings.state_dir))
            verify_storage(self.settings)
            if self.settings.writable:
                stack.enter_context(media.writer_guard(self.settings.storage_guard_dir, self.settings.instance_id))
            # Keep WAL/SHM alive between events without holding a read
            # transaction. Close/checkpoint before releasing the storage guards.
            stack.enter_context(db.connect(self.settings.db_path))
            publication_signal.initialize()
            async with AsyncExitStack() as async_stack:
                # Subscribe before the startup scan: a commit during recovery
                # must remain pending until the first admission pass completes.
                watch = await async_stack.enter_async_context(db_watch.Watch(self.settings.db_path))
                heartbeat_task = None
                try:
                    await self.io(self.recover_jobs)
                    if await asyncio.to_thread(self.attempts_due):
                        await self.io(provider_attempts.recover_stale,self.settings)
                    liveness = await async_stack.enter_async_context(worker_liveness.Server(self.liveness_snapshot))
                    self.runtime_liveness = liveness.enabled
                    self.state = "idle"
                    await asyncio.to_thread(self.heartbeat)
                    heartbeat_task = asyncio.create_task(self.heartbeats())
                    maintenance_pending = False
                    schedule_checked = False
                    while not self.stopping:
                        if heartbeat_task.done():
                            heartbeat_task.result()
                        for name in ('normal_task','inference_task'):
                            task = getattr(self,name)
                            if task is not None and task.done():
                                task.result()
                                setattr(self,name,None)
                        try:
                            cleanup, attempts = await asyncio.to_thread(self.maintenance_requested)
                            started = False
                            # A one-shot drain takes one initial scheduler pass.
                            # The daemon advances newly eligible stages on events.
                            if not once or not schedule_checked:
                                if await asyncio.to_thread(self.scheduling_due):
                                    started = await self.io(scheduling.tick,self.settings)
                                schedule_checked = True
                            if attempts or (started and await asyncio.to_thread(self.attempts_due)):
                                await self.io(provider_attempts.recover_stale,self.settings)
                            if maintenance_pending or cleanup or (started and await asyncio.to_thread(self.cleanup_due)):
                                cleaned = await self.io(provider_policy.cleanup_batch,self.settings)
                                maintenance_pending = cleaned['pending']
                            # SQLite's busy_timeout can wait 15s. Keep this wait
                            # off both the event loop and bounded media I/O pool.
                            job = await asyncio.to_thread(self.claim_job)
                            deadline = None
                            if not job:
                                times = await asyncio.gather(
                                    asyncio.to_thread(self.next_job_deadline),
                                    asyncio.to_thread(scheduling.next_deadline,self.settings))
                                values = [value for value in times if value is not None]
                                deadline = min(values) if values else None
                        except sqlite3.OperationalError as exc:
                            if not sqlite_busy(exc):
                                raise
                            # Retry only actual contention, never a quiet queue.
                            log('worker_database_busy', logging.WARNING, operation='scheduler')
                            self.authorization_cursor = ''
                            try:
                                await asyncio.wait_for(self.stop_requested.wait(),DB_BUSY_RETRY_SECONDS)
                            except asyncio.TimeoutError:
                                pass
                            continue
                        if job:
                            task=asyncio.create_task(self.background_job(job))
                            if job['kind'] in {'transcribe','align'}: self.inference_task=task
                            else: self.normal_task=task
                            continue
                        # A lane may finish while the threaded claim samples it
                        # busy. Recheck once before parking or --once completion.
                        if any(task is not None and task.done() for task in (self.normal_task,self.inference_task)):
                            continue
                        if maintenance_pending or self.authorization_more:
                            continue
                        pending = self.active_lanes()
                        if once and not pending:
                            break
                        timeout = max(0,deadline-time.time()) if deadline is not None else None
                        wake = asyncio.create_task(watch.wait(timeout=timeout))
                        stop = asyncio.create_task(self.stop_requested.wait())
                        try:
                            done,_ = await asyncio.wait([wake,stop,heartbeat_task,*pending],return_when=asyncio.FIRST_COMPLETED)
                            for task in done:
                                task.result()
                            # Each new event/deadline validates every waiting
                            # grant, even when new IDs sort after the previous
                            # pass. Internal bounded batches keep their cursor.
                            self.authorization_cursor = ''
                        finally:
                            for task in (wake,stop):
                                if not task.done():task.cancel()
                            await asyncio.gather(wake,stop,return_exceptions=True)
                finally:
                    self.stopping = True
                    try:
                        for task in (self.normal_task,self.inference_task):
                            if task and not task.done():
                                try: await asyncio.wait_for(task,timeout=20)
                                except (asyncio.TimeoutError,asyncio.CancelledError): pass
                    finally:
                        if heartbeat_task is not None:heartbeat_task.cancel()
                        self.state = "stopped"
                        # Drain even if a lane or heartbeat raises on shutdown.
                        # Executor writes can outlive a cancelled asyncio future;
                        # no await may release either guard before this returns.
                        self.pool.shutdown(wait=True, cancel_futures=True)
                        self.close_idle_probe()
                        if heartbeat_task is not None:
                            await asyncio.gather(heartbeat_task,return_exceptions=True)
                        try:
                            self.heartbeat()
                        except Exception:
                            LOG.warning('Could not persist the final worker heartbeat',exc_info=True,extra={'event':'heartbeat_persist_failed'})
                        if self.providers is not None:
                            await self.providers.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Drain queued jobs, then stop")
    parser.add_argument("--health", action="store_true", help="Check worker heartbeat")
    args = parser.parse_args()
    if args.health:
        return worker_liveness.health()
    configure_logging('worker')
    from . import tracing
    tracing.configure('worker')
    settings = Settings.from_env()
    worker = Worker(settings)
    server = worker_server(worker.metrics,settings.metrics_token_file,9000) if settings.metrics_token_file else None
    log('worker_starting',count=settings.file_workers)
    def stop(*_):
        worker.stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try: asyncio.run(worker.run(args.once))
    except Exception:
        LOG.exception('Worker failed', extra={'event':'worker_failed'})
        return 1
    finally:
        if server: server.shutdown(); server.server_close()
        log('worker_stopped')
        tracing.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
