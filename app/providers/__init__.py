import logging
from collections.abc import Awaitable, Callable

from app.models import Member, ProviderResult

logger = logging.getLogger(__name__)


async def gather_members(
    members: list[Member], worker: Callable[[Member], Awaitable[ProviderResult]]
) -> tuple[list[ProviderResult], list[str]]:
    """Run ``worker`` for each member; one member's failure never blocks the others.

    Members are synced sequentially to stay within provider rate limits.
    """
    results: list[ProviderResult] = []
    failed: list[str] = []
    for member in members:
        try:
            results.append(await worker(member))
        except Exception:
            logger.exception("Sync failed for member %s", member.name)
            failed.append(member.name)
    return results, failed
