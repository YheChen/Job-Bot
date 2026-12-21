"""Publisher protocol: destinations other than Discord."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from jobbot.listing.build import Listing


@runtime_checkable
class Publisher(Protocol):
    name: str

    async def publish(self, listing: Listing) -> bool:
        """Publish the listing. Returns True when something was written.

        Must return False (not raise) when the destination is unchanged or
        temporarily unavailable. Publishing is best-effort and must never
        abort a scan.
        """
        ...
