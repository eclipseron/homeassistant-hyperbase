"""Reconcile each collection independently, preferring fresh traffic."""
import asyncio
from datetime import datetime, timezone
import json
import logging
import time

from dateutil.parser import isoparse
from .const import RECOVERY_SLOW_SECONDS

_LOG = logging.getLogger(__name__)


def key(entity, stamp):
    return entity, isoparse(stamp).replace(microsecond=0)


class RecoveryWorker:
    def __init__(self, task):
        self.task = task
        self.db = task.recorder
        self.job = task.hass.async_add_executor_job
        self.network = asyncio.Lock()
        self.retry_lock = asyncio.Lock()
        self.fresh = asyncio.Lock()
        self.last_cycle = None
        self.slow = False

    def end(self, tick):
        now = tick.timestamp() if tick else self.task._now()
        return int(now // 60) * 60 - 60

    async def current(self, tick):
        async with self.fresh:
            windows = await self.job(self.db.schedule, self.end(tick), False, self.task._now())
            await self.task.hass.services.async_call(
                "recorder", "purge_entities", service_data={"entity_globs": "event.hyperbase_*"})
            for window in windows:
                await self.process(window)

    async def backlog(self, tick):
        end = self.end(tick)
        if self.retry_lock.locked() or (self.last_cycle and end < self.last_cycle + 180):
            return
        async with self.retry_lock:
            self.last_cycle = end
            windows = await self.job(self.db.schedule, end, True, self.task._now())
            for window in windows:
                async with self.fresh:
                    pass  # Give the current cycle priority between old windows.
                started = time.monotonic()
                ok = await self.process(window)
                slow = time.monotonic() - started > RECOVERY_SLOW_SECONDS
                limit = self.slow or slow
                self.slow = slow
                if limit or not ok:
                    break

    async def process(self, window):
        slot, cid = window
        async with self.network:
            rows = await self.job(self.db.pending, slot, cid, self.task._now())
            if not rows:
                return True
            try:
                return await self.reconcile(slot, cid, rows)
            except Exception:
                _LOG.exception("Reconciliation failed for %s", cid)
                await self.job(self.db.failure, cid, self.task._now())
                return False

    async def reconcile(self, slot, cid, rows):
        start, end = [datetime.fromtimestamp(t, timezone.utc).isoformat()
                      for t in (slot, slot+180)]
        manager = self.task.project_manager
        if any(r[4] == "published" for r in rows):
            await self.job(self.db.mark, [r[0] for r in rows], "awaiting_verification")
        for delay in (0, .25, 1, 3):
            if delay:
                await asyncio.sleep(delay)
            result = await manager.async_fetch_records_consistency(cid, start, end)
            if not result.get("success"):
                await self.job(self.db.mark, [r[0] for r in rows], "retry_verification")
                await self.job(self.db.failure, "*" if result.get("global") else cid,
                               self.task._now())
                return False
            found = {key(r["hass_connector_entity"], r["hass_record_date"])
                     for r in result["data"]}
            missing = {}
            verified = []
            sent = {}
            for row in rows:
                k = key(row[1], row[2])
                if k in found:
                    verified.append(row[0])
                    if row[5]:
                        sent[k] = json.loads(row[3])
                else:
                    missing.setdefault(k, []).append(row)
            await self.job(self.db.mark, verified, "verified")
            if sent:
                try:
                    await manager.async_create_bucket_object({
                        "timestamp": datetime.fromtimestamp(slot+240, timezone.utc).isoformat(),
                        "length": len(sent), "data": list(sent.values())})
                except Exception:
                    _LOG.exception("Cannot upload retry log for %s", cid)
            if not missing:
                await self.job(self.db.success, cid)
                return True
            rows = [r for group in missing.values() for r in group]
            if delay:
                continue
            # Only a complete read can authorize a resend. Always read first
            # after a crash, including when MQTT acceptance was ambiguous.
            for group in missing.values():
                ids = [r[0] for r in group]
                raw = group[0][3]
                await self.job(self.db.mark, ids, "retry_publish")
                await self.task._async_retry_failed(raw)
                await self.job(self.db.mark, ids, "published")
            await self.job(self.db.mark, [r[0] for r in rows], "awaiting_verification")
            rows = [(*r[:4], "awaiting_verification", True) for r in rows]
        await self.job(self.db.mark, [r[0] for r in rows], "retry_verification")
        await self.job(self.db.failure, cid, self.task._now())
        return False
