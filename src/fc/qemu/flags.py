"""VM feature flags.

Feature flags express that a VM depends on a capability of the fc.qemu host
it runs on, e.g. a new locking protocol. They have two sides:

- *supported* flags are a property of the fc.qemu code running on a host,

- *required* flags are a property of a VM: once a VM has *activated* a flag
  it can only run on hosts supporting it.

Safety is enforced locally: a VM's required flags are stored in Ceph, next to
the VM, and every host refuses to start or accept a VM requiring flags that it
does not support - including flags it does not know about (fail closed). This
check does not involve the directory, so VMs keep being startable and movable
while the directory is unavailable.

The directory is informed about both sides so that it can place VMs on hosts
that will accept them. Its view may lag behind, which at worst results in a
refused start or migration, never in a VM running on an unsuitable host.

Life cycle of a flag:

1. The host reports its supported flags to the directory. Once the directory
   has acknowledged that report the flag is *effective* for the host. We
   remember the acknowledged report in a local cache.

2. A VM on that host may *activate* a flag only if it is effective for the
   host *and* the directory has acknowledged that the VM now requires it.
   Only then the flag is recorded in Ceph and the state change that depends
   on it (e.g. the lock protocol transition) may happen.

   If the directory is unavailable, the activation is postponed and the VM
   keeps running with the flags it already has.

New restrictions (adding a VM flag) are reported to the directory *before*
they take effect, so the directory's view is always at least as strict as
reality.
"""

import contextlib
import fcntl
import json
import os
from collections.abc import Generator, Iterable
from enum import StrEnum
from pathlib import Path

from pydantic import RootModel, ValidationError
from structlog import BoundLogger

from fc.qemu.util import log


class VMFeatureFlags(StrEnum):
    # The VM uses the per-VM sidecar rados lock and has the `exclusive-lock`
    # rbd feature enabled on its volumes (PL-134255).
    LOCK_V2 = "lockv2"


# The flags *this* version of fc.qemu supports.
SUPPORTED_VM_FEATURE_FLAGS: frozenset[str] = frozenset(
    {VMFeatureFlags.LOCK_V2.value}
)

# The flags *this* version of fc.qemu activates for the VMs it runs.
ACTIVATE_VM_FEATURE_FLAGS: frozenset[str] = frozenset(
    {VMFeatureFlags.LOCK_V2.value}
)


class UnsupportedVMFeatureFlags(Exception):
    """The VM requires flags that this host does not support."""

    def __init__(self, vm: str, unsupported: Iterable[str]):
        self.vm = vm
        self.unsupported = sorted(unsupported)
        super().__init__(
            f"VM {vm} requires unsupported feature flags: "
            f"{', '.join(self.unsupported)}"
        )


class FeatureFlagSet(RootModel[frozenset[str]]):
    """A set of feature flags as plain strings.

    Plain strings instead of `VMFeatureFlags` members, because flags written
    by a newer fc.qemu must survive being read by an older one: unknown flags
    are exactly what the fail-closed check has to see.
    """

    def as_strings(self) -> list[str]:
        # xmlrpc cannot marshal sets or str subclasses (i.e. StrEnum members).
        return sorted(str(flag) for flag in self.root)


def unsupported(
    required: Iterable[str], supported: Iterable[str]
) -> frozenset[str]:
    return frozenset(required) - frozenset(supported)


class FeatureFlagReportCache:
    """Remembers the flags last acknowledged by the directory.

    Used for the host's supported flags (which makes them *effective*) and to
    report a VM's required flags lazily, i.e. only on changes.

    Reports are in several call paths that may run concurrently. We use the
    file itself as lock object and keep the lock phases short. A caller
    receiving stale outdated cache data or corrupted invalid cache data
    (non-atomic write) is fine, because this at most causes an additional
    report to the directory. These reports are idempotent.
    """

    def __init__(self, path: Path, log: BoundLogger = log) -> None:
        self.path = path
        self.log = log

    @contextlib.contextmanager
    def _locked(self) -> Generator[None]:
        self.path.touch()
        lock_fd = os.open(self.path, os.O_RDONLY)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        self.log.debug(
            "acquire-feature-flag-cache-lock",
            path=str(self.path),
            result="locked",
        )
        try:
            yield
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
            self.log.debug(
                "release-feature-flag-cache-lock",
                path=str(self.path),
                result="released",
            )

    def load(self) -> FeatureFlagSet | None:
        try:
            with self._locked():
                cache_raw = self.path.read_text()
        except (
            FileNotFoundError
        ):  # covers also the FileNotFoundErrors from the lock implementation
            return None
        try:
            return FeatureFlagSet.model_validate_json(cache_raw)
        except ValidationError:
            return None

    def save(self, flags: FeatureFlagSet) -> None:
        with self._locked():
            # Sorted for a stable file content.
            self.path.write_text(json.dumps(flags.as_strings()))

    def invalidate(self) -> None:
        self.path.unlink(missing_ok=True)
