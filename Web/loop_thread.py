"""Ending an asyncio loop that ran in its own thread, so nothing of it is left behind."""
from __future__ import annotations

import asyncio
import logging

log = logging.getLogger("loop_thread")


def close_loop(loop: asyncio.AbstractEventLoop) -> None:
    """For the loop's own thread, after run_forever() returned: cancel what is still pending (which closes its
    connections), end the resolver threads and close the loop."""
    try:
        tasks = asyncio.all_tasks(loop)
        for task in tasks:
            task.cancel()
        if tasks:
            loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())  # DNS lookups run in these threads
    except Exception:  # noqa: BLE001
        log.exception("closing an event loop")
    finally:
        loop.close()
