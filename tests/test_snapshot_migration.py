"""Run with python -m unittest discover -s tests in a Home Assistant environment."""
import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from custom_components.hyperbase import recorder


class SnapshotMigrationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = tmp.name + "/snapshot.db"
        self.enterContext(patch.object(recorder, "DEFAULT_SNAPSHOT_PATH", path))
        self.db = sqlite3.connect(path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE snapshot(id INTEGER PRIMARY KEY, timestamp TEXT,
                connector_entity_id TEXT, payload TEXT, collection_id TEXT, project_id TEXT);
            CREATE TABLE failed(id INTEGER PRIMARY KEY, start_snapshot_time TEXT,
                end_snapshot_time TEXT);
        """)
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.end = int(self.now.timestamp())
        hass = SimpleNamespace(async_add_executor_job=asyncio.to_thread)
        self.rec = recorder.SnapshotRecorder(hass, "p")

    def stamp(self, minutes):
        return (self.now - timedelta(minutes=minutes)).isoformat()

    def add(self, cid, minutes):
        self.rec.write_recorder([dict(timestamp=self.stamp(minutes), collection_id=cid,
                                      connector_entity_id="sensor.test", payload="{}")], "p")

    def queued(self):
        return {cid for old in (True, False)
                for slot, cid in self.rec.schedule(self.end, old, self.end)
                if self.rec.pending(slot, cid, self.end)}

    async def test_upgrade_and_cleanup(self):
        self.add("history", 300)
        self.add("start", 250)
        self.add("end", 247)
        self.add("outside", 5)
        self.add("recent", 3)
        with self.db:
            self.db.execute("INSERT INTO failed VALUES(NULL,?,?)",
                            (self.stamp(250), self.stamp(247)))
        await self.rec.async_validate_table()
        self.assertEqual(self.queued(), {"start", "recent"})
        self.add("late", 300)
        await self.rec.async_validate_table()
        self.assertEqual(self.queued(), {"start", "recent", "late"})
        self.rec.delete_old_snapshots()
        self.assertEqual(self.db.execute("SELECT count(*) FROM failed").fetchone(), (0,))
        self.assertEqual(dict(self.db.execute("SELECT collection_id,confirmed FROM snapshot")),
                         {"start": 0, "outside": 0, "recent": 0, "late": 0})
        await self.rec.async_validate_table()
        self.assertEqual(self.queued(), {"start", "recent", "late"})

    async def test_rollout_upgrade(self):
        self.add("old", 300)
        self.add("managed", 300)
        self.add("done", 300)
        self.db.executescript("""
            ALTER TABLE snapshot ADD COLUMN confirmed INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE snapshot ADD COLUMN canary INTEGER NOT NULL DEFAULT 0;
            UPDATE snapshot SET canary=1 WHERE collection_id='managed';
            UPDATE snapshot SET confirmed=1 WHERE collection_id='done';
        """)
        await self.rec.async_validate_table()
        self.add("new", 2)
        await self.rec.async_validate_table()
        self.assertEqual(self.queued(), {"managed", "new"})
        self.rec.delete_old_snapshots()
        self.assertEqual(self.queued(), {"managed", "new"})

    async def test_existing_queue_without_rollout_flag(self):
        self.add("pending", 300)
        self.db.execute("ALTER TABLE snapshot ADD COLUMN confirmed INTEGER NOT NULL DEFAULT 0")
        await self.rec.async_validate_table()
        self.assertEqual(self.queued(), {"pending"})
