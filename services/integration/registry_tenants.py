"""The tenants a platform process serves, the listed ones joined with the tenant registry.

A platform process, one that TENANT does not place on a tenant, reads the records under
platform/tenants/ of TENANT_CONFIG_BUCKET and joins them with the tenants TENANTS names, a record
winning for the name it holds and a removed tenant's record keeping its name out of the list. A
tenant process, which may not read the registry, and a process without TENANT_CONFIG_BUCKET, as in
the local stack whose tenants are directories, read no registry and serve every listed tenant as
active.

The records are read again once TENANT_CONFIG_REFRESH_SECONDS have passed since the last read. A
read that fails leaves the last list in force, so a registry outage never drops an active tenant.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Collection, Iterable
from typing import TYPE_CHECKING

from scripts.tenant_registry import (
    TOMBSTONE_STATES,
    MergedTenant,
    RegistryStore,
    State,
    TenantRecord,
)

if TYPE_CHECKING:
    from scripts.config import Settings

log = logging.getLogger(__name__)

ACTIVE = frozenset({State.ACTIVE})
LISTED = frozenset({State.ACTIVE, State.DISABLED})


def reads_registry(settings: Settings) -> bool:
    return bool(settings.tenant_config_bucket) and not settings.tenant


def registry_store(settings: Settings) -> RegistryStore:
    from services.integration.tenant_config import config_bucket_client

    return RegistryStore(config_bucket_client(settings), settings.tenant_config_bucket)


class RegistryTenants:
    """The listed tenants joined with the registry records, refreshed on the config interval."""

    def __init__(
        self,
        settings: Settings,
        listed: Iterable[str],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._listed = [{"name": name} for name in dict.fromkeys(listed)]
        self._store = registry_store(settings) if reads_registry(settings) else None
        self._interval = float(settings.tenant_config_refresh_seconds)
        self._clock = clock
        self._merged = [
            MergedTenant(entry["name"], State.ACTIVE, None, entry) for entry in self._listed
        ]
        self._read_at: float | None = None
        self._lock = threading.Lock()

    def merged(self) -> list[MergedTenant]:
        """Return every tenant that is not removed, read again once the interval has passed."""
        self._refresh()
        return list(self._merged)

    def tenants(self, states: Collection[State] = ACTIVE) -> list[str]:
        """Return the names of the tenants whose desired state is one of the states."""
        return [tenant.name for tenant in self.merged() if tenant.desired_state in states]

    def records(self) -> list[TenantRecord]:
        """Return the registry record of each tenant that has one and is not removed."""
        return [tenant.record for tenant in self.merged() if tenant.record is not None]

    def removed(self) -> list[str]:
        """Return the tenants whose record is a tombstone, read on every call.

        A read that fails returns no tenant, so nothing is collected until the next read.
        """
        if self._store is None:
            return []
        try:
            return [record.name for record in self._store.list_records(TOMBSTONE_STATES)]
        except Exception as exc:  # noqa: BLE001
            log.error("cannot read the removed tenants from the tenant registry: %s", exc)
            return []

    def _refresh(self) -> None:
        if self._store is None:
            return
        with self._lock:
            now = self._clock()
            if self._read_at is not None and now - self._read_at < self._interval:
                return
            self._read_at = now
            try:
                self._merged = self._store.merged_tenants(self._listed)
            except Exception as exc:  # noqa: BLE001
                log.error("cannot read the tenant registry, keeping the last tenant list: %s", exc)
