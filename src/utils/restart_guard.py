"""Work that a bot restart or shutdown must not cut in half.

A ``/pull`` swap has moments when the original is stopped and renamed and no
replacement exists yet. ``os.execv`` or an event-loop teardown at that point
leaves the service down under a name the user does not recognise.
"""

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager

logger = logging.getLogger(__name__)

_POLL_SECONDS = 0.1
_active: list[str] = []


@contextmanager
def hold_restart(label: str) -> Iterator[None]:
    """Keep ``wait_until_safe()`` waiting while the block runs."""
    _active.append(label)
    try:
        yield
    finally:
        _active.remove(label)


async def wait_until_safe(timeout: float) -> bool:
    """Wait for every held block to finish. False when *timeout* ran out first.

    Returns without yielding to the loop when nothing is held, so a caller
    can act on the answer before anything else runs.
    """
    if not _active:
        return True
    logger.info(f"Waiting for {', '.join(_active)} before stopping")
    deadline = asyncio.get_running_loop().time() + timeout
    while _active:
        if asyncio.get_running_loop().time() >= deadline:
            logger.error(f"Stopping while still busy with {', '.join(_active)}")
            return False
        await asyncio.sleep(_POLL_SECONDS)
    return True
