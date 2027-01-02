from datetime import datetime, timedelta, timezone
import sqlite3

from .const import BACKOFF_SECONDS, RECOVERY_LIMIT
from homeassistant.core import HomeAssistant

from .const import get_storage_directory

DEFAULT_SNAPSHOT_PATH = get_storage_directory() + "/hyperbase-snapshot.db"

class SnapshotRecorder:
    def __init__(self, hass: HomeAssistant, project=None):
        self.project = project
        self.hass = hass
    
    async def async_validate_table(self):
        await self.hass.async_add_executor_job(self.__create_table)
    
    def __create_table(self):
        db = sqlite3.connect(DEFAULT_SNAPSHOT_PATH)
        cur = db.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS snapshot(
            "id" INTEGER PRIMARY KEY,
            "timestamp" TEXT,
            connector_entity_id TEXT,
            payload TEXT,
            collection_id TEXT,
            project_id TEXT)
            """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS failed(
            "id" INTEGER PRIMARY KEY,
            start_snapshot_time TEXT,
            end_snapshot_time TEXT)
            """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS check_history(
            "id" INTEGER PRIMARY KEY,
            "timestamp" TEXT
            )""")
        try:
            db.execute("BEGIN IMMEDIATE")
            columns = {r[1] for r in db.execute("PRAGMA table_info(snapshot)")}
            if "confirmed" not in columns:
                db.execute("ALTER TABLE snapshot ADD COLUMN confirmed INTEGER NOT NULL DEFAULT 0")
            if "state" not in columns:
                db.execute("ALTER TABLE snapshot ADD COLUMN state TEXT DEFAULT 'pending'")
                db.execute("ALTER TABLE snapshot ADD COLUMN slot INTEGER")
                db.execute("UPDATE snapshot SET state='verified' WHERE confirmed=1")
            if "resent" not in columns:
                db.execute("ALTER TABLE snapshot ADD COLUMN resent INTEGER NOT NULL DEFAULT 0")
            if "reconcile" not in columns:
                # Classify legacy history once. New writes and existing managed
                # queues stay eligible even after a long shutdown.
                db.execute("ALTER TABLE snapshot ADD COLUMN reconcile INTEGER NOT NULL DEFAULT 1")
                if "confirmed" not in columns or "canary" in columns:
                    # The staged rollout already owns rows with canary=1.
                    legacy = "canary=0" if "canary" in columns else "1"
                    db.execute(f"""UPDATE snapshot SET reconcile=0
                        WHERE {legacy} AND confirmed=0 AND slot IS NULL AND state='pending'
                        AND julianday(timestamp) < julianday('now','-4 minutes')
                        AND NOT EXISTS (
                            SELECT 1 FROM failed
                            WHERE julianday(timestamp) >= julianday(start_snapshot_time)
                              AND julianday(timestamp) < julianday(end_snapshot_time)
                        )""")
            db.execute("""CREATE INDEX IF NOT EXISTS outstanding ON snapshot(
                project_id,slot,collection_id) WHERE confirmed=0""")
            db.execute("""CREATE TABLE IF NOT EXISTS retry_scope(
                project TEXT, scope TEXT, failures INTEGER, due REAL,
                PRIMARY KEY(project,scope))""")
            db.commit()
        finally:
            db.close()

    def write_recorder(self, stored_data, project_id):
        data = [(
            message.get("timestamp"),
            message.get("connector_entity_id"),
            message.get("collection_id"),
            message.get("payload"),
            project_id) for message in stored_data]
        with sqlite3.connect(DEFAULT_SNAPSHOT_PATH) as db:
            cur = db.cursor()
            cur.executemany("""
                INSERT INTO snapshot("timestamp", connector_entity_id, collection_id, payload, project_id)
                VALUES (?, ?, ?, ?, ?)
                """, data)
            db.commit()
            cur.close()
    
    
    def delete_old_snapshots(self):
        cutoff = datetime.now(timezone.utc) - timedelta(hours=3)
        with sqlite3.connect(DEFAULT_SNAPSHOT_PATH) as db:
            db.execute("""DELETE FROM snapshot WHERE (confirmed=1 OR reconcile=0)
                          AND julianday(timestamp) <= julianday(?)""", (cutoff.isoformat(),))
            db.execute("""DELETE FROM failed
                          WHERE julianday(start_snapshot_time) <= julianday(?)""", (cutoff.isoformat(),))

    def schedule(self, end, old, now):
        # Freeze the original half-open interval. Also pick up late writes and
        # unassigned rows after downtime, without widening any existing interval.
        with sqlite3.connect(DEFAULT_SNAPSHOT_PATH) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""UPDATE snapshot SET slot=? - 180 * (1 + ((? - 1 -
                          CAST(strftime('%s',timestamp) AS INTEGER)) / 180))
                          WHERE project_id=? AND reconcile=1 AND confirmed=0 AND slot IS NULL
                          AND CAST(strftime('%s',timestamp) AS INTEGER) < ?""",
                       (end, end, self.project, end))
            return db.execute("""SELECT DISTINCT slot,collection_id FROM snapshot s
                WHERE project_id=? AND reconcile=1 AND confirmed=0 AND slot < ? AND (slot < ?) = ?
                AND NOT EXISTS (SELECT 1 FROM retry_scope r WHERE r.project=s.project_id
                    AND r.scope IN ('*',s.collection_id) AND r.due>?)
                ORDER BY slot,collection_id LIMIT ?""",
                (self.project, end, end-180, old, now, RECOVERY_LIMIT if old else -1)).fetchall()

    def pending(self, slot, cid, now):
        with sqlite3.connect(DEFAULT_SNAPSHOT_PATH) as db:
            return db.execute("""SELECT id,connector_entity_id,timestamp,payload,state,resent
                FROM snapshot WHERE project_id=? AND slot=? AND collection_id=? AND reconcile=1 AND confirmed=0
                AND NOT EXISTS (SELECT 1 FROM retry_scope WHERE project=? AND
                scope IN ('*',?) AND due>?)""", (self.project,slot,cid,self.project,cid,now)).fetchall()

    def mark(self, ids, state):
        with sqlite3.connect(DEFAULT_SNAPSHOT_PATH) as db:
            db.executemany("""UPDATE snapshot SET state=?,confirmed=?,resent=MAX(resent,?)
                WHERE project_id=? AND id=? AND reconcile=1 AND confirmed=0""",
                ((state, state=='verified', state=='published', self.project, i) for i in ids))

    def failure(self, scope, now):
        with sqlite3.connect(DEFAULT_SNAPSHOT_PATH) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT failures FROM retry_scope WHERE project=? AND scope=?",
                             (self.project,scope)).fetchone()
            n = min(len(BACKOFF_SECONDS), (row[0] if row else 0)+1)
            db.execute("INSERT OR REPLACE INTO retry_scope VALUES(?,?,?,?)",
                       (self.project,scope,n,now+BACKOFF_SECONDS[n-1]))

    def success(self, scope):
        with sqlite3.connect(DEFAULT_SNAPSHOT_PATH) as db:
            db.execute("DELETE FROM retry_scope WHERE project=? AND scope IN ('*',?)",
                       (self.project,scope))
