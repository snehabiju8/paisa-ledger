"""Background worker: one nightly job that reconciles the books, explains new fraud flags
and drops expired keys.

The steps are independent: a failure in one is logged and the next still runs.
"""

import asyncio
import logging
import signal

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app import __version__, idempotency, outbox
from app.config import Settings, get_settings
from app.db import close_pool, get_pool, open_pool
from app.explain import flags
from app.llm import get_llm
from app.recon import runner

log = logging.getLogger("paisa.worker")


async def nightly() -> None:
    try:
        await runner.reconcile("scheduler")
    except runner.AlreadyRunning:
        log.warning("reconciliation skipped: a run is already in progress")
    except Exception:
        log.exception("reconciliation failed")

    try:
        log.info("explained %s fraud flag(s)", await flags.explain_pending(get_llm()))
    except Exception:
        log.exception("explaining fraud flags failed")

    try:
        async with get_pool().connection() as conn:
            log.info(
                "deleted %s expired idempotency key(s)", await idempotency.delete_expired(conn)
            )
    except Exception:
        log.exception("idempotency key cleanup failed")


def build_scheduler(s: Settings) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=s.scheduler_timezone)
    scheduler.add_job(
        nightly,
        CronTrigger.from_crontab(s.recon_cron, timezone=s.scheduler_timezone),
        id="nightly",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,  # a busy or briefly suspended host still runs tonight's job
    )
    return scheduler


async def main() -> None:
    s = get_settings()
    logging.basicConfig(level=s.log_level)
    await open_pool()
    scheduler = build_scheduler(s)
    scheduler.start()
    publisher = asyncio.create_task(outbox.publisher_loop(), name="outbox-publisher")
    consumer = asyncio.create_task(outbox.consumer_loop(), name="outbox-consumer")
    log.info(
        "worker %s started; nightly cron=%r tz=%s", __version__, s.recon_cron, s.scheduler_timezone
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    publisher.cancel()
    consumer.cancel()
    await asyncio.gather(publisher, consumer, return_exceptions=True)
    scheduler.shutdown(wait=False)
    await close_pool()


if __name__ == "__main__":
    asyncio.run(main())
