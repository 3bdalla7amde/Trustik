"""SQLite queue and replay handles for asynchronous analyses."""
import asyncio
from contextlib import contextmanager
import hashlib
import json
import sqlite3
import time
import uuid

from .models import AnalyzeResponse


ACTIVE = ('queued', 'running', 'retry_wait')
LEASE_SECONDS = 25
RETENTION_SECONDS = 86400


class QueueFull(Exception):
    pass


class Checkpoint(dict):
    def __init__(self, queue, job_id, values, deadline, generation):
        super().__init__(values)
        self.queue, self.job_id, self.deadline = queue, job_id, deadline
        self.analysis_id = 'analysis_' + job_id[:16]
        self.generation = generation

    def persist(self):
        with self.queue.transaction():
            self.queue.db.execute("""UPDATE analysis_jobs SET checkpoint=? WHERE id=? AND lease_owner=?
                                     AND lease_generation=? AND state IN ('running','retry_wait','cancelled')
                                     AND lease_until>? AND deadline>?""",
                                  (json.dumps(self, ensure_ascii=False), self.job_id, self.queue.owner,
                                   self.generation, time.time(), time.time()))

    def begin(self, stage):
        self.queue.update(self.job_id, self.generation, stage=stage)

    def save_result(self, storage, key, result):
        with self.queue.transaction():
            if self.queue.interested(self.job_id, self.generation):
                storage.write(key, result)
            elif self.queue.db.execute("""SELECT 1 FROM analysis_jobs WHERE id=? AND state='cancelled'
                AND lease_owner=? AND lease_generation=? AND lease_until>? AND deadline>?""",
                (self.job_id, self.queue.owner, self.generation, time.time(), time.time())).fetchone():
                storage.write(key + ':skipped', result)


class DurableJobs:
    def __init__(self, storage, *, capacity=4, queue_limit=32, degraded=lambda: False):
        self.db = storage.db
        self.db.row_factory = sqlite3.Row
        self.owner = uuid.uuid4().hex
        self.capacity, self.queue_limit = capacity, queue_limit
        self.degraded = degraded
        self.running = {}
        self.changed = asyncio.Event()
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS analysis_jobs (
                id TEXT PRIMARY KEY, content_key TEXT NOT NULL, session TEXT,
                payload TEXT NOT NULL, video_id TEXT NOT NULL, transcript_hash TEXT NOT NULL, variant TEXT NOT NULL,
                configuration TEXT NOT NULL DEFAULT '{}',
                state TEXT NOT NULL, priority INTEGER NOT NULL, created REAL NOT NULL,
                updated REAL NOT NULL, deadline REAL NOT NULL,
                lease_owner TEXT, lease_until REAL, lease_generation INTEGER NOT NULL DEFAULT 0,
                checkpoint TEXT NOT NULL DEFAULT '{}',
                stage TEXT, retry_count INTEGER NOT NULL DEFAULT 0, retry_at REAL,
                result TEXT, failure TEXT
            );
            CREATE INDEX IF NOT EXISTS durable_active ON analysis_jobs(state, deadline, lease_until);
            CREATE TABLE IF NOT EXISTS analysis_handles (
                id TEXT PRIMARY KEY, replay_key TEXT UNIQUE NOT NULL, job_id TEXT NOT NULL,
                request_id TEXT NOT NULL, version TEXT NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS durable_handles ON analysis_handles(job_id);
            CREATE TABLE IF NOT EXISTS analysis_cancellations (
                session TEXT NOT NULL, request_id TEXT NOT NULL, video_id TEXT NOT NULL,
                created REAL NOT NULL, PRIMARY KEY (session,request_id,video_id)
            );
        """)
        with self.transaction():
            columns = {column[1] for column in self.db.execute('PRAGMA table_info(analysis_jobs)')}
            if 'video_id' not in columns:
                self.db.execute("ALTER TABLE analysis_jobs ADD COLUMN video_id TEXT NOT NULL DEFAULT ''")
            if 'configuration' not in columns:
                self.db.execute("ALTER TABLE analysis_jobs ADD COLUMN configuration TEXT NOT NULL DEFAULT '{}'")
            if 'lease_generation' not in columns:
                self.db.execute('ALTER TABLE analysis_jobs ADD COLUMN lease_generation INTEGER NOT NULL DEFAULT 0')
            self.db.execute('CREATE INDEX IF NOT EXISTS durable_updated ON analysis_jobs(updated)')
            self.db.execute('CREATE INDEX IF NOT EXISTS provider_attempt_job ON provider_attempts(job_id, outcome)')
        self.next_cleanup = 0

    @contextmanager
    def transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        with self.db:
            yield

    def expire(self, now):
        self.db.execute("""UPDATE analysis_jobs SET state='expired', failure='deadline_exceeded',
                           payload='{}', checkpoint='{}', updated=?
                           WHERE state IN ('queued','running','retry_wait') AND deadline<=?""", (now, now))
        if now < self.next_cleanup:
            return
        self.next_cleanup = now + 60
        self.db.execute("""UPDATE analysis_jobs SET checkpoint='{}'
                           WHERE state='cancelled' AND deadline<=? AND checkpoint!='{}'""", (now,))
        self.db.execute("""UPDATE provider_attempts SET outcome='interrupted_unknown',finished=?
                           WHERE outcome='started' AND (job_id IN
                           (SELECT id FROM analysis_jobs WHERE state IN ('expired','cancelled','failed','completed','partial')
                            AND coalesce(lease_until,0)<=?) OR started<?)""", (now, now, now-86400))
        self.db.execute("DELETE FROM provider_attempts WHERE started<? AND outcome!='started'", (now-30*86400,))
        cutoff = now - RETENTION_SECONDS
        self.db.execute('DELETE FROM analysis_cancellations WHERE created<?', (cutoff,))
        self.db.execute('DELETE FROM analysis_handles WHERE job_id IN (SELECT id FROM analysis_jobs WHERE updated<?)', (cutoff,))
        self.db.execute('DELETE FROM analysis_jobs WHERE updated<?', (cutoff,))

    def submit(self, request, content_key, session, variant, priority, configuration):
        payload = request.model_dump_json()
        replay = hashlib.sha256(json.dumps([content_key, session, request.request_id,
                                            request.options.deadline_ms]).encode()).hexdigest()
        with self.transaction():
            now = time.time()
            self.expire(now)
            found = self.db.execute('SELECT id FROM analysis_handles WHERE replay_key=?', (replay,)).fetchone()
            if found:
                self.db.execute("""UPDATE analysis_jobs SET priority=max(priority,?)
                                   WHERE id=(SELECT job_id FROM analysis_handles WHERE id=?)""", (priority, found['id']))
                return found['id']
            existing = self.db.execute("""SELECT id FROM analysis_jobs WHERE content_key=? AND session IS ?
                                          AND state IN ('queued','running','retry_wait') AND deadline>?
                                          AND abs((deadline-created)-?)<0.001 ORDER BY created LIMIT 1""",
                                       (content_key, session, now, request.options.deadline_ms/1000)).fetchone()
            if existing:
                job_id = existing['id']
                self.db.execute('UPDATE analysis_jobs SET priority=max(priority,?) WHERE id=?', (priority, job_id))
            else:
                waiting = self.db.execute("SELECT count(*) FROM analysis_jobs WHERE state IN ('queued','running','retry_wait')").fetchone()[0]
                if waiting >= self.queue_limit and priority >= 3:
                    self.db.execute("""UPDATE analysis_jobs SET state='cancelled',failure='preempted',
                        payload='{}',checkpoint='{}',updated=? WHERE id=(
                        SELECT id FROM analysis_jobs WHERE state='queued' AND priority<3 ORDER BY priority,created DESC LIMIT 1
                    )""", (now,))
                    waiting -= self.db.execute('SELECT changes()').fetchone()[0]
                if waiting >= self.queue_limit:
                    raise QueueFull
                job_id = uuid.uuid4().hex
                previous = self.db.execute("""SELECT checkpoint FROM analysis_jobs WHERE content_key=? AND session IS ?
                    AND state='cancelled' AND deadline>? ORDER BY updated DESC LIMIT 1""", (content_key, session, now)).fetchone()
                self.db.execute("""INSERT INTO analysis_jobs
                    (id,content_key,session,payload,video_id,transcript_hash,variant,configuration,state,priority,created,updated,deadline,checkpoint)
                    VALUES (?,?,?,?,?,?,?,?,'queued',?,?,?,?,?)""",
                    (job_id, content_key, session, payload, request.video_id,
                     hashlib.sha256(request.transcript.text.encode()).hexdigest(),
                     json.dumps(variant), json.dumps(configuration), priority, now, now, now + request.options.deadline_ms / 1000,
                     previous['checkpoint'] if previous else '{}'))
            handle = uuid.uuid4().hex
            cancelled = self.db.execute("""SELECT 1 FROM analysis_cancellations
                                           WHERE session=? AND request_id=? AND video_id=?""",
                                        (session, request.request_id, request.video_id)).fetchone() is not None
            self.db.execute('INSERT INTO analysis_handles VALUES (?,?,?,?,?,?)',
                            (handle, replay, job_id, request.request_id, request.contract_version, cancelled))
            if cancelled:
                self.cancel_unobserved_job(job_id, now)
        self.changed.set()
        return handle

    def get(self, handle):
        return self.db.execute("""SELECT j.*,h.request_id,h.version,h.cancelled FROM analysis_handles h
                               JOIN analysis_jobs j ON j.id=h.job_id
                               WHERE h.id=? AND j.updated>=?""", (handle, time.time() - RETENTION_SECONDS)).fetchone()

    def counts(self):
        return {row['state']: row['n'] for row in self.db.execute(
            'SELECT state,count(*) AS n FROM analysis_jobs GROUP BY state')}

    def cancel(self, handle):
        with self.transaction():
            row = self.get(handle)
            if not row:
                return
            self.db.execute('UPDATE analysis_handles SET cancelled=1 WHERE id=?', (handle,))
            self.cancel_unobserved_job(row['id'], time.time())
        self.changed.set()

    def cancel_unobserved_job(self, job_id, now):
        self.db.execute("""UPDATE analysis_jobs SET state='cancelled',failure='visit_skipped',payload='{}',updated=?
                           WHERE id=? AND state IN ('queued','running','retry_wait')
                           AND NOT EXISTS (SELECT 1 FROM analysis_handles WHERE job_id=? AND cancelled=0)""",
                        (now, job_id, job_id))

    def cancel_submission(self, session, request_id, video_id):
        with self.transaction():
            self.db.execute('INSERT OR IGNORE INTO analysis_cancellations VALUES (?,?,?,?)',
                            (session, request_id, video_id, time.time()))
            handles = self.db.execute("""SELECT h.id,h.job_id FROM analysis_handles h JOIN analysis_jobs j ON j.id=h.job_id
                                   WHERE j.session=? AND h.request_id=? AND j.video_id=? AND h.cancelled=0""",
                                  (session, request_id, video_id)).fetchall()
            for handle in handles:
                self.db.execute('UPDATE analysis_handles SET cancelled=1 WHERE id=?', (handle['id'],))
                self.cancel_unobserved_job(handle['job_id'], time.time())
        self.changed.set()

    def promote(self, row, priority):
        if row['state'] in ACTIVE and priority > row['priority']:
            with self.db:
                self.db.execute('UPDATE analysis_jobs SET priority=max(priority,?) WHERE id=?', (priority, row['id']))
            self.changed.set()

    def claim(self):
        with self.transaction():
            now = time.time()
            self.expire(now)
            leased = self.db.execute("""SELECT count(*) FROM analysis_jobs WHERE state IN ('running','retry_wait')
                                        AND lease_until>?""", (now,)).fetchone()[0]
            if leased >= self.capacity:
                return None
            row = self.db.execute("""SELECT * FROM analysis_jobs WHERE priority>=? AND (state='queued' OR
                        (state IN ('running','retry_wait') AND lease_until<=?))
                        ORDER BY priority+min(3,(?-created)/8) DESC, deadline, created LIMIT 1""",
                                  (3 if self.degraded() else 0, now, now)).fetchone()
            if row:
                self.db.execute("""UPDATE analysis_jobs SET state='running',lease_owner=?,lease_until=?,updated=?,
                                   lease_generation=lease_generation+1
                                   WHERE id=?""", (self.owner, now + LEASE_SECONDS, now, row['id']))
                self.db.execute("""UPDATE provider_attempts SET outcome='interrupted_unknown',finished=?
                                   WHERE job_id=? AND outcome='started'""", (now, row['id']))
        return {**dict(row), 'lease_generation': row['lease_generation']+1} if row else None

    def update(self, job_id, generation, **values):
        with self.transaction():
            now = time.time()
            values['updated'] = now
            changed = self.db.execute(f"UPDATE analysis_jobs SET {','.join(key+'=?' for key in values)} "
                            "WHERE id=? AND lease_owner=? AND lease_generation=? AND state IN ('running','retry_wait') "
                            "AND lease_until>? AND (deadline>? OR ?)",
                            (*values.values(), job_id, self.owner, generation, now, now,
                             values.get('state') == 'expired')).rowcount
        self.changed.set()
        return bool(changed)

    def interested(self, job_id, generation):
        return self.db.execute("""SELECT 1 FROM analysis_jobs WHERE id=? AND lease_owner=? AND lease_generation=? AND state IN
                             ('running','retry_wait') AND deadline>? AND lease_until>?""",
                             (job_id, self.owner, generation, time.time(), time.time())).fetchone() is not None

    async def run(self, row, operation):
        job_id = row['id']
        generation = row['lease_generation']
        runner = asyncio.current_task()
        async def heartbeat():
            while True:
                await asyncio.sleep(5)
                if not self.update(job_id, generation, lease_until=time.time() + LEASE_SECONDS):
                    # A cancelled visit may finish its current stage and retain its checkpoint.
                    current = self.db.execute('SELECT state FROM analysis_jobs WHERE id=?', (job_id,)).fetchone()
                    if not current or current['state'] != 'cancelled':
                        runner.cancel()
                    return

        pulse = asyncio.create_task(heartbeat())
        try:
            checkpoint = Checkpoint(self, job_id, json.loads(row['checkpoint']), row['deadline'], generation)
            async with asyncio.timeout(max(0, row['deadline'] - time.time())):
                result = await operation(row, checkpoint)
            state = 'completed' if result.status == 'no_checkable_claims' else result.status
            self.update(job_id, generation, state=state, result=result.model_dump_json(), payload='{}', checkpoint='{}',
                        failure=result.error.code if result.error else None)
        except TimeoutError:
            self.update(job_id, generation, state='expired', failure='deadline_exceeded', payload='{}', checkpoint='{}')
        except Exception:
            self.update(job_id, generation, state='failed', failure='internal', payload='{}', checkpoint='{}')
            raise
        finally:
            pulse.cancel()
            await asyncio.gather(pulse, return_exceptions=True)
            self.changed.set()

    def pump(self, operation):
        while len(self.running) < self.capacity and (row := self.claim()):
            job_id = row['id']
            task = asyncio.create_task(self.run(row, operation))
            self.running[job_id] = task
            def finished(done, job_id=job_id):
                self.running.pop(job_id, None)
                if not done.cancelled():
                    done.exception()
                self.changed.set()
            task.add_done_callback(finished)

    async def serve(self, operation):
        while True:
            self.pump(operation)
            await self.wait(0.5)

    async def wait(self, seconds):
        event = self.changed
        if event.is_set():
            self.changed = asyncio.Event()
            return
        try:
            await asyncio.wait_for(event.wait(), seconds)
        except TimeoutError:
            pass
        if event is self.changed:
            self.changed = asyncio.Event()

    async def close(self):
        tasks = list(self.running.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with self.db:
            self.db.execute("UPDATE analysis_jobs SET lease_until=0 WHERE lease_owner=? AND state IN ('running','retry_wait')",
                            (self.owner,))

    @staticmethod
    def result(row):
        response = AnalyzeResponse.model_validate_json(row['result'])
        response.request_id = row['request_id']
        return response
