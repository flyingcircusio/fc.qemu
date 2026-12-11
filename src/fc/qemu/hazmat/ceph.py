"""High-level handling of Ceph volumes."""

import hashlib
import ipaddress
import json
import os
import xmlrpc.client
from abc import ABC
from pathlib import Path
from types import TracebackType
from typing import Any, Unpack

import yaml
from structlog import BoundLogger

import fc.qemu.directory
from fc.qemu.config import LinkType
from fc.qemu.flags import FeatureFlagSet, VMFeatureFlags
from fc.qemu.hazmat import libceph
from fc.qemu.typing import (
    EncDict,
    EncParametersDict,
    VolumeSizeKey,
    VolumeSuffix,
)
from fc.qemu.util import (
    CmdOptions,
    conditional_update,
    generate_cloudinit_ssh_keyfile,
    inplace_update,
)

from ..sysconfig import sysconfig
from ..timeout import TimeoutError
from ..util import cmd, log, parse_export_format
from .volume import Volume

# These values need to be kept in sync with the KVM role in fc-nixos
# to ensure that the virtual gateway addresses inside and outside of
# VMs match each other.
ROUTED_VIRTUAL_GATEWAY_V4 = "169.254.83.168"
ROUTED_VIRTUAL_GATEWAY_V6 = "fe80::1"
ROUTED_VIRTUAL_NAMESERVER_V4 = "169.254.83.168"

ENC_SEED_PARAMETERS = ["cpu_model", "rbd_pool"]


def seed_enc(
    spec: "VolumeSpecification",
    enc: EncDict,
    generation: int,
    compatibility_mode: bool = False,
):
    spec.log.info("seed-fc")
    assert spec.volume
    with spec.volume.mounted() as target:
        if compatibility_mode:
            target.chmod(0o1777)
        fc_data = target / "fc-data"
        fc_data.mkdir()
        fc_data.chmod(0o750)
        enc_json = fc_data / "enc.json"
        enc_json.touch(0o640)
        with enc_json.open("w") as f:
            json.dump(enc, f)
            f.write("\n")
        # Seed boot-time VM properties which require a reboot to
        # change. While some of these properties are copied from
        # the ENC data, a separate file allows properties which
        # are not exposed to guests through ENC to be added in the
        # future.
        properties = {}
        properties["binary_generation"] = generation
        for key in ENC_SEED_PARAMETERS:
            if key in enc["parameters"]:
                properties[key] = enc["parameters"][key]
        spec.log.debug("guest-properties", properties=properties)
        guest_properties = fc_data / "qemu-guest-properties-booted"
        with guest_properties.open("w") as f:
            json.dump(properties, f)

        if compatibility_mode:
            # For backwards compatibility with old fc-agent versions,
            # write the Qemu binary generation into a separate file.
            spec.log.debug("binary-generation", generation=generation)
            generation_marker = fc_data / "qemu-binary-generation-booted"
            with generation_marker.open("w") as f:
                f.write(str(generation) + "\n")


def valid_rbd_pool_name(name: str):
    if name == "rbd":
        return True
    if ".rgw." in name:
        return False
    return bool(name.startswith("rbd."))


# This is an additional abstraction layer on top of generic Ceph volume
# handling. When introducing the ability to migrate root volumes we had to
# start differentiating between the abstract concept of "I need a
# root/tmp/swap" volume and the specific volume objects in Ceph that may or
# may not exist.


class VolumeSpecification(ABC):
    """This is a specification of a disk attached to a VM.

    This will correlate to specific RBD volumes but exists
    independent of any specific one to allow easier state
    reconciliation and life cycle management.

    """

    # Used for internal book-keeping, suffixing the rbd image name, and for
    # labels on partitions and/or file systems.
    suffix: VolumeSuffix

    # specify in order to ensure dependencies and a flag whether it can be
    # ensured online.
    #
    # The order is significant and models dependencies.
    expected_features: tuple[tuple[str, bool], ...] = (
        ("exclusive-lock", True),
        ("object-map", True),
        ("fast-diff", True),
    )

    # The ENC parameter holding this volume's size. Always `f"{suffix}_size"`,
    # but spelled out because TypedDicts can only be indexed with literals.
    size_key: VolumeSizeKey

    current_pool: str | None

    def __init__(self, ceph: "Ceph"):
        self.ceph = ceph
        self._log = ceph.log
        self.name = f"{ceph.cfg['name']}.{self.suffix}"

        ceph.register_volume_spec(self)

    def cmd(self, cmdline: str, **args: Unpack[CmdOptions]) -> str:
        # `self.log` is a property that re-binds itself depending on whether a
        # volume is attached, so it has to be looked up per call. `cmd` here is
        # the module-level helper from `..util`, not this method.
        return cmd(cmdline, log=self.log, **args)

    @property
    def desired_pool(self) -> str:
        return self.ceph.cfg["rbd_pool"]

    @desired_pool.setter
    def desired_pool(self, value: str):
        self.ceph.cfg["rbd_pool"] = value

    @property
    def desired_size(self) -> int:
        return int(self.ceph.cfg[self.size_key])

    @desired_size.setter
    def desired_size(self, value: int):
        self.ceph.cfg[self.size_key] = value

    @property
    def log(self):
        if self.volume:
            return self._log.bind(volume=self.volume.fullname)
        return self._log.bind(volume=self.name)

    @property
    def volume(self):
        return self.ceph.volumes.get(self.suffix)

    def exists_in_pools(self) -> list[str]:
        result: list[str] = []

        for pool, ioctx in self.ceph.ioctxs.items():
            try:
                libceph.Image(ioctx, self.name)
            except libceph.ImageNotFound:
                continue
            result.append(pool)
        return result

    def exists_in_desired_pool(self):
        """Check whether the image exists in the desired pool.

        This should be used preferably in situations where we really don't
        want to do anything to look around whether it exists in any other
        pools, as this can be a performance issue to always check
        all pools all the time.

        This also doesn't do a consistency check whether the image
        also exists in other pools.

        """
        ioctx = self.ceph.ioctxs[self.desired_pool]
        try:
            libceph.Image(ioctx, self.name)
        except libceph.ImageNotFound:
            return False
        return True

    def exists_in_pool(self):
        """Show which pool the image currently exists in, independent
        of whether it's in the desired pool or elsewhere.

        This also performs a consistency check and raises an error
        if it exists in multiple pools.

        """
        pools = self.exists_in_pools()
        if len(pools) > 1:
            raise RuntimeError(f"Inconsistent pools: {pools}")
        if pools:
            return pools[0]
        return None

    def pre_start(self):
        pass

    def start(self):
        pass

    def status(self):
        if self.volume:
            locker = self.volume.lock_status()
            # Never the whole locker: its client id is meaningless, it changes
            # on every reconnect.
            status: dict[str, Any] = {"present": True, "locker": None}
            if locker:
                status["locker"] = locker.host
                if locker.is_exclusive_lock:
                    status["exclusive_lock"] = locker.address
            self.log.info(
                "rbd-status",
                volume=self.volume.fullname,
                **status,
            )
        else:
            self.log.info(
                "rbd-status",
                volume=f"{self.desired_pool}/{self.name}",
                presence="missing",
            )

    def ensure(self):
        self.ensure_features(online=True)
        # XXX: for this to run in the background, qemu needs to be running and
        # hold the lock. At time of implementation this is always the case here
        self.ensure_object_map()

    def ensure_presence(self):
        self.ceph.ensure_volume_presence(
            self.name, self.desired_pool, self.desired_size
        )
        self.ceph.get_volume(self)

    def ensure_features(self, *, online: bool) -> None:
        assert self.volume
        for feature, allowed_online in self.expected_features:
            if feature == "exclusive-lock":
                # A volume with `exclusive-lock` ties the VM to hosts
                # supporting LOCK_V2: this is the point of no return of the
                # LOCK_V2 transition.
                if feature in self.volume.features:
                    # Backfill the flag for VMs that have been switched
                    # before we started to record flags.
                    self.ceph.vm_flags.add(VMFeatureFlags.LOCK_V2.value)
                elif (
                    VMFeatureFlags.LOCK_V2.value
                    not in self.ceph.vm_flags.load()
                ):
                    # Not activated (yet), see `Agent.activate_vm_feature_flags`.
                    # Keep the legacy rbd lock protocol. All other expected
                    # features depend on `exclusive-lock`.
                    self.log.debug(
                        "skip-rbd-features",
                        reason="lockv2 not activated",
                    )
                    return
            if online and not allowed_online:
                continue
            if feature in self.volume.features:
                # necessary pre-check because some features also implicitly
                # pull in and enable another feature. And `ensure_feature` is not idempotent.
                continue
            self.log.info("enable-rbd-feature", feature=feature)
            if feature == "exclusive-lock":
                # Release the advisory rbd lock *before* enabling the feature:
                # once it is enabled, `Volume.unlock()` returns early and the
                # lock - ours, or the one a pre-upgrade fc.qemu placed - would
                # stay on the image forever. Callers have to hold the per-VM
                # rados lock at this point, which is what protects the volume
                # from here on.
                self.volume.unlock()
            self.volume.rbdimage.ensure_feature(feature)

    def ensure_object_map(self):
        """Enabling the object-map feature on existing images requires the map
        to be (re-)built initially. This is indicated by `"flags":["object map invalid"]`.
        """
        assert self.volume
        self.volume.rbdimage.ensure_object_map()
        # snapshots need to be considered as well, but we handle this separately
        # PL-135885


class RootSpec(VolumeSpecification):
    suffix = "root"
    size_key = "root_size"

    def start(self):
        assert self.volume
        self.log.info("start-root")

        if self.exists_in_desired_pool():
            self.log.debug("root-found-in", current_pool=self.desired_pool)
            return

        current_pool = self.exists_in_pool()
        self.log.debug("root-found-in", current_pool=current_pool)

        # Image needs migration.
        if self.ensure_migration(allow_execute=False):
            # Variation 1: The image that exists is itself being migrated
            # currently, so postpone the migration and keep running with
            # the existing disk.
            # If there was a migration in progress, give it a chance to
            # commit. but do not start executing it as that seems to create
            # exclusive-locking issues result in VMs stuck booting until
            # the execution phase has finished.
            self.log.info(
                "migrate-vm-root-disk",
                action="postpone",
                reason="A different migration is currently in progress.",
            )
        else:
            # Variation 2: The image is ready to be migrated, so let's go.
            self.log.info(
                "migrate-vm-root-disk",
                action="start",
                pool_from=current_pool,
                pool_to=self.desired_pool,
            )
            # rados lock: locking of this specific volume is irrelevant,
            # because the same host keeps using the old and new volume (pool migration, not live migration)
            self.volume.unlock()
            self.volume.close()
            self.cmd(
                f"rbd migration prepare {current_pool}/{self.name} "
                f"{self.desired_pool}/{self.name}"
            )
            # Ensure we now expose the correct volume.
            self.ceph.get_volume(self)

    def ensure_presence(self):
        # This is a lazy evaluation to prefer only checking the desired pool
        # but fall back to any pool.
        if self.exists_in_desired_pool() or self.exists_in_pool():
            self.ceph.get_volume(self)
            return

        self.log.info("create-vm")
        # We rely on the image being created in the CREATE_VM script as this
        # will perform necessary cloning (or other) operations from whatever
        # source it considers best.
        self.cmd(self.ceph.CREATE_VM.format(**self.ceph.cfg))
        self.ceph.get_volume(self)
        self.regen_xfs_uuid()

    def ensure(self):
        super().ensure()
        self.ensure_migration()

    def ensure_migration(
        self, allow_execute: bool = True, allow_commit: bool = True
    ):
        assert self.volume
        if "exclusive-lock" not in self.volume.features:
            return
        migration = self.migration_status()
        if not migration:
            return
        elif migration["state"] == "prepared" and allow_execute:
            self.log.info("root-migration-execute")
            self.cmd(
                f"ceph rbd task add migration execute {self.volume.fullname}"
            )
            return migration
        elif migration["state"] == "executed" and allow_commit:
            self.log.info("root-migration-commit")
            self.cmd(
                f"rbd --no-progress migration commit {self.volume.fullname}",
            )
            return
        # Indicate that there is a migration pending.
        return migration

    def status(self):
        super().status()
        self.migration_status()

    def migration_status(self):
        if not self.volume:
            return
        output = self.cmd(
            f"rbd status --format json {self.volume.fullname}",
            encoding="utf-8",
            merge_stderr=False,
        )
        migration = json.loads(output).get("migration", None)
        if not migration:
            return
        self.log.info(
            "root-migration-status",
            status=migration["state"],
            pool_from=migration["source_pool_name"],
            pool_to=migration["dest_pool_name"],
            progress=migration["state_description"],
        )
        return migration

    def regen_xfs_uuid(self):
        """Regenerate the UUID of the XFS filesystem on partition 1."""
        assert self.volume
        with self.volume.mapped():
            try:
                self.volume.wait_for_part1dev()
            except TimeoutError:
                self.log.warning(
                    "regenerate-xfs-uuid",
                    status="skipped",
                    reason="no partition found",
                )
                return
            partition = self.volume.part1dev
            output = self.cmd(f"blkid {partition} -o export")
            values = parse_export_format(output)
            fs_type = values.get("TYPE")
            if fs_type != "xfs":
                self.log.info(
                    "regenerate-xfs-uuid",
                    device=partition,
                    status="skipped",
                    fs_type=fs_type,
                    reason="filesystem type != xfs",
                )
                return
            with self.volume.mounted():
                # Mount once to ensure a clean log.
                pass
            self.log.info("regenerate-xfs-uuid", device=partition)
            self.cmd(f"xfs_db -x -c 'uuid generate' {partition}")


class TmpSpec(VolumeSpecification):
    suffix = "tmp"
    size_key = "tmp_size"

    def pre_start(self):
        for pool in self.exists_in_pools():
            if pool != self.desired_pool:
                self.log.info("delete-outdated-tmp", pool=pool, image=self.name)
                self.ceph.remove_volume(self.name, pool)

    def start(self):
        self.log.info("start-tmp")
        assert self.volume
        with self.volume.mapped():
            self.mkfs()
            # XXX remove when all machines can read from cidata
            seed_enc(
                self,
                self.ceph.enc,
                self.ceph.cfg["binary_generation"],
                compatibility_mode=True,
            )

    def mkfs(self):
        self.log.debug("create-fs")
        assert self.volume
        device = self.volume.device
        assert device, f"volume must be mapped first: {device}"
        self.cmd(f'sgdisk -o "{device}"')
        self.cmd(
            f'sgdisk -a 8192 -n 1:8192:0 -c "1:{self.suffix}" '
            f'-t 1:8300 "{device}"'
        )
        # XXX remove when all machines can read from cidata
        self.volume.wait_for_part1dev()
        options = self.ceph.MKFS_XFS
        self.cmd(
            f'mkfs.xfs {options} -L "{self.suffix}" {self.volume.part1dev}'
        )


class CloudInitSpec(VolumeSpecification):
    suffix = "cidata"
    size_key = "cidata_size"

    # PL-134255 - we do not enable fast lock here to allow fencing
    # against behaviour pre-exclusive locking and pre side-car locks.
    # This can be removed at some point in the future if backwards compatibility
    # is no longer a concern.
    expected_features = ()

    def pre_start(self):
        for pool in self.exists_in_pools():
            if pool != self.desired_pool:
                self.log.info(
                    "delete-outdated-cloud-init", pool=pool, image=self.name
                )
                self.ceph.remove_volume(self.name, pool)

    def start(self):
        self.log.info("start-cloud-init")
        assert self.volume
        with self.volume.mapped():
            self.mkfs()
            self.seed(self.ceph.enc, self.ceph.cfg["binary_generation"])

    def mkfs(self):
        self.log.debug("create-fs")
        assert self.volume
        device = self.volume.device
        assert device, f"volume must be mapped first: {device}"
        self.cmd(f'sgdisk -o "{device}"')
        self.cmd(f'sgdisk -n 1:: -c "1:{self.suffix}" -t 1:8300 "{device}"')

        self.volume.wait_for_part1dev()
        options = self.ceph.MKFS_VFAT
        self.cmd(
            f'mkfs.vfat {options} -n "{self.suffix}" {self.volume.part1dev}'
        )

    def seed(self, enc: EncDict, generation: int):
        seed_enc(self, enc, generation)
        if enc["parameters"]["environment_class_type"] == "cloudinit":
            self.seed_cloud_init(enc)

    def seed_cloud_init(self, enc: EncDict):
        self.log.info("seed-cloud-init")
        assert self.volume
        managed_files = [
            {
                "path": "/etc/ssh/sshd_config.d/10-cloud-init-fc.conf",
                "content": "AuthorizedKeysFile .ssh/authorized_keys .ssh/authorized_keys_fc\n",
                "permissions": "0644",
            }
        ]

        rg = enc["parameters"]["resource_group"]
        users_file = Path(f"/etc/qemu/users/{rg}.json")
        if not users_file.exists():
            directory = fc.qemu.directory.connect(ring="max")
            try:
                users = directory.list_users(rg)
                Path("/etc/qemu/users").mkdir(exist_ok=True)
                try:
                    conditional_update(
                        f"/etc/qemu/users/{rg}.json", users, 0o640
                    )
                except OSError:
                    inplace_update(f"/etc/qemu/users/{rg}.json", users)
            except (Exception, xmlrpc.client.Fault):
                self.log.warning("retrieve-all-rg-users-failed", exc_info=True)

        ssh_authorized_keys_content = ""
        try:
            with Path(f"/etc/qemu/users/{rg}.json").open() as f:
                users = json.load(f)
                ssh_authorized_keys_content = generate_cloudinit_ssh_keyfile(
                    users, rg
                )
        except OSError:
            self.log.error("users-file-not-existing")
        managed_files.append(
            {
                "path": "/root/.ssh/authorized_keys_fc",
                "content": ssh_authorized_keys_content,
                "permissions": "0600",
            }
        )

        with self.volume.mounted() as target:
            metadata = target / "meta-data"
            metadata.touch()
            with metadata.open("w") as f:
                yaml.safe_dump({"instance-id": enc["name"]}, f)
            userdata = target / "user-data"
            userdata.touch()
            with userdata.open("w") as f:
                f.write("#cloud-config\n")
                yaml.safe_dump(
                    {
                        "allow_public_ssh_keys": True,
                        "ssh_pwauth": False,
                        "disable_root": False,
                        "package_update": True,
                        "package_upgrade": True,
                        "packages": ["qemu-guest-agent"],
                        "hostname": enc["name"],
                        "updates": {
                            "network": {
                                "when": ["boot-new-instance", "boot"],
                            },
                        },
                        # don't create ubuntu user, but only root
                        "users": [{"name": "root"}],
                        "write_files": managed_files,
                        "runcmd": [
                            "systemctl enable --now qemu-guest-agent",
                            "systemctl restart ssh",
                        ],
                    },
                    f,
                )
            networkconfig_path = target / "network-config"
            networkconfig_path.touch()
            networkconfig: dict[str, Any] = {"version": 1, "config": []}
            for ifacename, ifaceconfig in enc["parameters"][
                "interfaces"
            ].items():
                cfg: dict[str, Any] = {
                    "type": "physical",
                    "name": "eth" + ifacename,
                    "mac_address": ifaceconfig["mac"],
                    "accept-ra": False,
                    "subnets": [],
                }
                for net, netconfig in ifaceconfig["networks"].items():
                    if not netconfig:
                        continue
                    ip_network = ipaddress.ip_network(net)
                    type_ = "static" if ip_network.version == 4 else "static6"
                    linktype = ifaceconfig.get("linktype")
                    if not linktype:
                        linktype = (
                            LinkType.routed.value
                            if ifaceconfig["routed"]
                            else LinkType.bridged.value
                        )
                    prefixlen = (
                        ip_network.max_prefixlen
                        if linktype == LinkType.routed.value
                        else ip_network.prefixlen
                    )
                    gateway = None
                    nameservers = []
                    match (linktype, ip_network.version):
                        case (LinkType.bridged.value, 4):
                            gateway = ifaceconfig["gateways"][net]
                            nameservers = ["9.9.9.9", "8.8.8.8"]
                        case (LinkType.bridged.value, 6):
                            gateway = ifaceconfig["gateways"][net]
                            nameservers = [
                                "2620:fe::fe",
                                "2001:4860:4860::8888",
                            ]
                        case (LinkType.routed.value, 4):
                            gateway = ROUTED_VIRTUAL_GATEWAY_V4
                            nameservers = [ROUTED_VIRTUAL_NAMESERVER_V4]
                        case (LinkType.routed.value, 6):
                            gateway = ROUTED_VIRTUAL_GATEWAY_V6
                            nameservers = (
                                [str(ip_network[1])]
                                if ip_network.num_addresses >= 4
                                else []
                            )
                        case (LinkType.dynamic.value, _):
                            # dynamic interfaces do not have gateways
                            # configured.
                            pass
                        case _:
                            pass
                    for address in netconfig:
                        subnet: dict[str, Any]
                        subnet = {
                            "type": type_,
                            "address": f"{address}/{prefixlen}",
                        }
                        if gateway:
                            subnet["gateway"] = gateway
                        if nameservers:
                            subnet["dns_nameservers"] = nameservers
                        cfg["subnets"].append(subnet)
                networkconfig["config"].append(cfg)
            with networkconfig_path.open("w") as f:
                yaml.safe_dump(networkconfig, f)


class SwapSpec(VolumeSpecification):
    suffix = "swap"
    size_key = "swap_size"

    def pre_start(self):
        for pool in self.exists_in_pools():
            if pool != self.desired_pool:
                self.log.info(
                    "delete-outdated-swap", pool=pool, image=self.name
                )
                self.ceph.remove_volume(self.name, pool)

    def start(self):
        self.log.info("start-swap")
        assert self.volume
        with self.volume.mapped():
            self.cmd(f'mkswap -f -L "{self.suffix}" {self.volume.device}')


class VMLockManager:
    """Manages the advisory sidecar rados lock object of a particular VM.

    utilised for orchestration-level access
    locking on volume images. Locks are created *per VM*, not per disk.
    While the ceph exclusive-lock only protects lower level RADOS I/O,
    these additional advisory locks also signal
    the general assignment of volumes to hosts."""

    NAMESPACE = "node"
    LOCK_NAME = "kvm"

    vm_name: str
    pool: str

    ceph: "Ceph"
    rados: libceph.Rados
    log: BoundLogger

    _lock_created: bool = False

    def __init__(self, ceph: "Ceph") -> None:
        self.ceph = ceph
        self.vm_name = ceph.cfg["name"]
        self.pool = ceph.orchestration_pool
        assert ceph.rados, "Ceph rados connection is not active"
        self.rados = ceph.rados
        self.log = ceph.log

    def ensure_object(self):
        """Ensure the sidecar object exists. Gratuitous, idempotent."""
        self._ensure_lock_object()

    def _ensure_lock_object(self):
        if self._lock_created:
            return
        # gratuitous, idempotent
        try:
            self.rados.create_obj(
                self.pool, self.vm_name, namespace=self.NAMESPACE
            )
            self._lock_created = True
        except libceph.ImageExists:
            self._lock_created = True

    def lock(self) -> None:
        # The event names here are all prefixed `rados-`, because `Volume`
        # emits `lock`/`unlock`/`break-lock`/`assume-lock-failed` for the rbd
        # path too and the two would otherwise only be told apart by the
        # presence of a `volume=` key.
        self.log.info("rados-lock")

        locker = self.locker()
        if locker and locker.cookie == self.ceph.CEPH_LOCK_HOST:
            return

        retry = 3
        while retry:
            try:
                self.rados.lock_exclusive(
                    self.pool,
                    self.vm_name,
                    self.LOCK_NAME,
                    self.ceph.CEPH_LOCK_HOST,
                    namespace=self.NAMESPACE,
                )
                return
            except libceph.ImageBusy:
                # libceph's lock_exclusive already looks up the lock after
                # initial failure and checks whether this host owns it.
                # The rbd lock implementation used to check again whether the
                # lock is gone here. I see no point in doing this, all of these
                # can be racy.
                retry -= 1
                self.log.warning("rados-lock-retry")
        self.log.error("rados-lock-failed", competing=self.locker())
        raise libceph.ImageBusy(
            "Could not acquire lock - tried multiple times. "
            "Someone seems to be racing me."
        )

    def unlock(self, force: bool = False) -> None:
        locker = self.locker()

        if not locker:
            return

        if locker.cookie == self.ceph.CEPH_LOCK_HOST:
            self.log.info("rados-unlock")
        elif force:
            self.log.info("rados-break-lock")
        else:
            # Someone else holds the lock and we were not asked to break it.
            # Stay silent, like `Volume.unlock()` does for rbd locks: this is
            # the normal tail of an outgoing migration, where the destination
            # has already taken the lock, so logging it would warn on every
            # successful migration.
            return

        self.rados.break_lock(
            self.pool,
            self.vm_name,
            self.LOCK_NAME,
            locker.cookie,
            locker.name,
            namespace=self.NAMESPACE,
        )

    def locker(self) -> libceph.RadosLocker | None:
        """Return RadosLocker if locked, None otherwise."""
        self._ensure_lock_object()

        lockers = self.rados.lock_info(
            self.pool, self.vm_name, self.LOCK_NAME, namespace=self.NAMESPACE
        ).lockers
        if not lockers:
            return
        if len(lockers) > 1:
            raise NotImplementedError("I'm not prepared for shared locks")
        return lockers[0]


class VMFeatureFlagStore:
    """The feature flags a VM requires, see `fc.qemu.flags`.

    Stored as an xattr on the VM's sidecar rados object: this is shared
    between all hosts of a cluster, travels with the VM and does not depend
    on the directory being available.

    The flags are kept as plain strings so that flags written by newer
    fc.qemu versions are visible to (and refused by) older ones.
    """

    XATTR = "fc.qemu.vm_feature_flags"

    _cache: frozenset[str] | None = None

    def __init__(self, vm_lock: VMLockManager) -> None:
        self.vm_lock = vm_lock
        self.rados = vm_lock.rados
        self.log = vm_lock.log

    def load(self) -> frozenset[str]:
        if self._cache is not None:
            return self._cache
        raw = self.rados.getxattr(
            self.vm_lock.pool,
            self.vm_lock.vm_name,
            self.XATTR,
            namespace=self.vm_lock.NAMESPACE,
        )
        flags: frozenset[str] = frozenset()
        if raw:
            # Raises on invalid data, which fails closed: we can't tell what
            # this VM requires.
            flags = FeatureFlagSet.model_validate_json(raw).root
        self._cache = flags
        return flags

    def add(self, *new: str) -> frozenset[str]:
        """Record additional flags. Flags are never removed here."""
        current = self.load()
        flags = current | frozenset(new)
        if flags == current:
            return current
        self.log.info(
            "record-vm-feature-flags",
            flags=sorted(flags),
            added=sorted(flags - current),
        )
        self.vm_lock.ensure_object()
        self.rados.setxattr(
            self.vm_lock.pool,
            self.vm_lock.vm_name,
            self.XATTR,
            json.dumps(sorted(flags)),
            namespace=self.vm_lock.NAMESPACE,
        )
        self._cache = flags
        return flags


class Ceph:
    # Attributes on this class can be overriden in a controlled fashion
    # from the sysconfig module. See __init__(). The defaults are here to
    # support testing.

    CREATE_VM: str = ""

    # Injected from sysconfig.ceph in __init__().
    CEPH_CLIENT: str
    CEPH_CLUSTER: str
    CEPH_CONF: str
    CEPH_LOCK_HOST: str
    MKFS_VFAT: str
    MKFS_XFS: str
    orchestration_pool: str

    # Those are two different representations of the disks/volumes we manage.
    # The can be treated from client code as well-known structures, so that
    # when the context manager is active then the keys 'root', 'tmp','swp'
    # etc. always exist. The specs will always carry a proper object, but the
    # volumes may be None, as that depends on the bootstrapping of a VM which
    # may not have happened.
    # Otherwise, this code takes care that the volume
    # objects are available to client code as long as a real Ceph volume does
    # exist.
    specs: dict[str, VolumeSpecification]

    # rados locks are the way forward, we always ensure them irrespectively of
    # the specific VM already using them
    vm_lock: VMLockManager
    vm_flags: VMFeatureFlagStore

    # Volumes and ioctxs are attached lazily: they are opened on first access
    # of `volumes`, `ioctxs` or `opened_volumes`. This keeps `ensure` for VMs
    # that are (and should be) offline free of Ceph round-trips. Code in this
    # class that runs *while* attaching must use `_ioctxs`/`_volumes`.
    attached = False

    rados: libceph.Rados | None = None

    def __init__(self, cfg: EncParametersDict, enc: EncDict) -> None:
        # Update configuration values from system or test config.
        self.__dict__.update(sysconfig.ceph)
        self.log = log.bind(subsystem="ceph", machine=cfg["name"])

        # enc `parameters` plus additional configs not included in the enc
        self.cfg = cfg
        # the original enc data
        self.enc = enc

        self._ioctxs: dict[str, libceph.Ioctx] = {}
        self.rbd = libceph.RBD()

        self.specs = {}
        self._volumes: dict[str, Volume | None] = {}

    def register_volume_spec(self, spec: VolumeSpecification):
        # XXX i'd prefer to assert here against adding suffixes again,
        # but __enter__ can be called multiple times.
        self.specs[spec.suffix] = spec
        self._volumes.setdefault(spec.suffix, None)

    def __enter__(self):
        # Not sure whether it makes sense that we configure the client ID
        # without 'client.': qemu doesn't want to see this, whereas the
        # Rados binding does ... :/
        os.environ["CEPH_ARGS"] = f"--id {self.CEPH_CLIENT} -c {self.CEPH_CONF}"
        self.rados = libceph.Rados(
            conffile=self.CEPH_CONF,
            name="client." + self.CEPH_CLIENT,
            log=self.log,
        )
        self.vm_lock = VMLockManager(self)
        self.vm_flags = VMFeatureFlagStore(self.vm_lock)
        RootSpec(self)
        SwapSpec(self)
        TmpSpec(self)
        CloudInitSpec(self)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ):
        # not using opened_volumes as that will implicitly
        # open them, which is silly here.
        for volume in filter(None, self._volumes.values()):
            volume.close()
        self._volumes.clear()
        for ioctx in self._ioctxs.values():
            ioctx.close()
        self._ioctxs.clear()
        self.attached = False

    @property
    def ioctxs(self) -> dict[str, libceph.Ioctx]:
        self.attach_volumes()
        return self._ioctxs

    @property
    def volumes(self) -> dict[str, Volume | None]:
        self.attach_volumes()
        return self._volumes

    def attach_volumes(self):
        """Open ioctxs and volumes. Idempotent; called implicitly on access."""
        if self.attached:
            return
        assert self.rados is not None, "Ceph context manager is not active"
        # Mark as attached early: the lookups below go through the public
        # properties. Roll back if anything fails.
        self.attached = True
        try:
            # Keep open ioctx handles to all relevant pools.
            for pool_name in self.rados.list_pools():
                if not valid_rbd_pool_name(pool_name):
                    continue
                self._ioctxs[pool_name] = self.rados.open_ioctx(pool_name)
            for spec in self.specs.values():
                self.get_volume(spec)
        except BaseException:
            self.attached = False
            raise

    def start(self):
        """Perform Ceph-related tasks before starting a VM."""
        self.vm_lock.lock()

        for spec in self.specs.values():
            # The pre-start phase guarantees that volumes are not locked and
            # have no watchers, so that they can be deleted if needed, and so
            # that `ensure_features` below starts from a clean slate. The rados
            # lock does not affect the ability to delete volumes, which is why
            # we only drop the per-volume locks here.
            if spec.volume:
                spec.volume.unlock()
                spec.volume.close()
            self.log.debug("pre-start", volume_spec=spec.suffix)
            spec.pre_start()

            self.log.debug("ensure-presence", volume_spec=spec.suffix)
            spec.ensure_presence()
            spec.ensure_features(online=False)

        for spec in self.specs.values():
            # The start phase guarantees the locks again.
            assert spec.volume
            spec.volume.lock()

            self.log.debug("ensure-size", volume_spec=spec.suffix)
            spec.volume.ensure_size(spec.desired_size)

            self.log.debug("start", volume_spec=spec.suffix)
            spec.start()

    def stop(self):
        """Perform Ceph-related tasks after a VM has been stopped."""
        self.unlock()

    def ensure(self):
        """Perform Ceph-related tasks to maintain a running VM."""
        for spec in self.specs.values():
            spec.ensure()

    def ensure_volume_presence(self, name: str, pool: str, size: int):
        for ioctx in self.ioctxs.values():
            try:
                libceph.Image(ioctx, name)
            except libceph.ImageNotFound:
                continue
            else:
                return
        self.rbd.create(self.ioctxs[pool], name, size)

    def remove_volume(self, name: str, pool: str):
        self.rbd.remove(self.ioctxs[pool], name)

    def get_volume(self, spec: VolumeSpecification):
        """(Re-)Attach a volume object for a spec."""
        if volume := self.volumes[spec.suffix]:
            volume.close()
        if spec.exists_in_desired_pool():
            # Performance: prefer the desired pool and avoid superfluous
            # checks. This doesn't trigger the consistency check, but that's
            # way too expensive if we're doing it all the time.
            current_pool = spec.desired_pool
        else:
            current_pool = spec.exists_in_pool()
        if not current_pool:
            return
        self.volumes[spec.suffix] = volume = Volume(
            self, self.ioctxs[current_pool], spec.name
        )
        return volume

    @property
    def opened_volumes(self):
        return filter(None, self.volumes.values())

    def clean_volume(self, volume: Volume):
        for key, candidate in self.volumes.items():
            if candidate is volume:
                self.volumes[key] = None

    def status(self):
        # Report status for CLI usage
        locker = self.vm_lock.locker()
        self.log.info("vm-lock-status", locker=locker.host if locker else None)
        for spec in self.specs.values():
            spec.status()

    def is_unlocked(self) -> bool:
        """Returns True if no fc.qemu advisory lock for this VM is held anywhere.
        (both per-volume rbd and per-VM rados lock)

        qemu's own automatic exclusive locks are ignored here, they claim no
        ownership but just serialise low-level I/O.
        """
        if self.vm_lock.locker():
            return False
        for volume in self.opened_volumes:
            locker = volume.lock_status()
            if locker and not locker.is_exclusive_lock:
                return False
        return True

    def locked_by_me(self) -> bool:
        """Returns True if CEPH_LOCK_HOST holds locks for all volumes."""
        locker = self.vm_lock.locker()
        if not locker:
            return False
        return locker.cookie == self.CEPH_LOCK_HOST

    def locked_by(self) -> str | None:
        """Returns a hostname holding all locks or None if not locked.

        Raises ValueError if not all locks are held by same owner.

        """
        locker = self.vm_lock.locker()
        if locker:
            return locker.cookie

    def lock(self):
        self.vm_lock.lock()
        for volume in self.opened_volumes:
            volume.lock()

    def unlock(self):
        """Remove all of *our* volume locks.

        We try to agressively get rid of as many locks as we can, but propagate
        an exception if it occurs.

        This leaves other hosts' locks in place.

        """
        exception = False
        for volume in self.opened_volumes:
            try:
                volume.unlock()
            except Exception:
                volume.log.warning("unlock-failed", exc_info=True)
                exception = True
        if exception:
            raise RuntimeError(
                "Failed to unlock all locks. See log for specific exceptions."
            )
        self.vm_lock.unlock()

    def force_unlock(self):
        for volume in self.opened_volumes:
            volume.unlock(force=True)
        self.vm_lock.unlock(force=True)

    def auth_cookie(self):
        """This is a cookie that can be used to validate that a party
        has access to Ceph.

        Used to authenticate migration requests.

        """
        c = hashlib.sha1()

        # If this is set then the image has been migrated already
        # we now only accept migrations between up-to-date hosts.
        vm_locker = self.vm_lock.locker()
        if vm_locker:
            c.update(f"vm-lock\0{vm_locker.addr}\0".encode())
        else:
            # BBB this is deprecated but needed for the upgrade path and
            # can be retired at some point.
            for key in ["root", "swap", "tmp"]:
                # This order needs to stay stable to support the auth cookie
                # between old and new versions of fc.qemu
                vol = self.volumes[key]
                assert vol is not None, f"volume {key} does not exist"
                status = [vol.name]
                lock = vol.lock_status()
                if lock:
                    status.extend((lock.locker, lock.id))
                status = ("\0".join(status) + "\0").encode("ascii")
                c.update(status)
        return c.hexdigest()
