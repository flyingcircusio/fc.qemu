import itertools
import os
import subprocess
from typing import Iterable, Optional

from fc.qemu.util import log

from .qemu import CPUSCAN_NAME, Qemu

FNULL = open(os.devnull, "w")


class Model(object):
    def __init__(self, architecture: str, identifier: str, description: str):
        self.architecture = architecture
        self.identifier = identifier
        self.description = description


class Variation(object):
    def __init__(self, model: Model, flags: Iterable[str]):
        self.model = model
        self.flags = tuple(sorted(set(flags)))

    @property
    def cpu_arg(self) -> str:
        return ",".join((self.model.identifier,) + self.flags)


class QemuHost(object):
    vendor: str
    CPU_MODELS: list[str] = []
    BUG_FLAGS: list[str] = []

    @classmethod
    def detect(cls) -> "QemuHost":
        for line in open("/proc/cpuinfo"):
            if not line.startswith("vendor_id"):
                continue
            _, vendor = line.split(":")
            vendor = vendor.strip()
            for host in [AMDHost, IntelHost]:
                if host.vendor == vendor:
                    return host()
            break
        raise RuntimeError("Could not determine CPU vendor.")


class AbstractHost(QemuHost):
    CPU_MODELS = ["qemu64-v1"]
    BUG_FLAGS = []


class AMDHost(QemuHost):
    vendor = "AuthenticAMD"

    CPU_MODELS = [
        "qemu64-v1",
        "EPYC-v1",
        "EPYC-v2",
        "EPYC-v3",
        "EPYC-Rome-v1",
    ]

    BUG_FLAGS = [
        "ibpb",
        "virt-ssbd",
        "amd-ssbd",
        "amd-no-ssb",
        "pdpe1gb",
    ]


class IntelHost(QemuHost):
    vendor = "GenuineIntel"

    CPU_MODELS = [
        "Broadwell-v1",
        "Broadwell-v2",
        "Broadwell-v3",
        "Broadwell-v4",
        "Cascadelake-Server-v1",
        "Cascadelake-Server-v2",
        "Haswell-v1",
        "Haswell-v2",
        "Haswell-v3",
        "Haswell-v4",
        "IvyBridge-v1",
        "IvyBridge-v2",
        "Nehalem-v1",
        "Nehalem-v2",
        "SandyBridge-v1",
        "SandyBridge-v2",
        "Skylake-Server-v1",
        "Skylake-Server-v2",
        "Westmere-v1",
        "Westmere-v2",
        "qemu64-v1",
    ]

    BUG_FLAGS = [
        "pcid",
        "spec-ctrl",
        "ssbd",
        "pdpe1gb",
    ]


def scan_cpus(host: Optional["QemuHost"] = None) -> list[Variation]:
    if host is None:
        host = QemuHost.detect()

    models: list[Model] = []
    for identifier in host.CPU_MODELS:
        models.append(Model("x86", identifier, ""))

    # Determine combinations with additional desirable flags
    desirable_flags = host.BUG_FLAGS
    desirable_combinations: list[tuple[str, ...]] = []
    for L in range(0, len(desirable_flags) + 1):
        desirable_combinations.extend(
            itertools.combinations(desirable_flags, L)
        )

    variations: list[Variation] = []

    for model in models:
        for combination in desirable_combinations:
            variations.append(Variation(model, combination))

    valid_models: list[Variation] = []

    for variation in variations:
        log.debug(
            "test-cpu",
            id=variation.cpu_arg,
            description=variation.model.description,
            architecture=variation.model.architecture,
        )
        task = subprocess.Popen(
            [
                Qemu.executable,
                "-name",
                CPUSCAN_NAME,
                "-cpu",
                variation.cpu_arg + ",enforce",
                "-machine",
                "pc,accel=kvm",
                "-enable-kvm",
                "-monitor",
                "stdio",
                "-display",
                "none",
                "-nodefaults",
            ],
            stdin=subprocess.PIPE,
            stdout=FNULL,
            stderr=FNULL,
            encoding="ascii",
            errors="replace",
        )
        task.communicate(input="quit\n")
        if not task.wait():
            valid_models.append(variation)

    return valid_models
