import fcntl
import os
import threading
from pathlib import Path
from unittest.mock import MagicMock, Mock, call

import mock
import psutil
import pytest
from pytest_patterns.plugin import PatternsLib

import fc.qemu.util as util
from fc.qemu.agent import Agent, host_feature_flag_cache
from fc.qemu.exc import EnvironmentChanged, VMStateInconsistent
from fc.qemu.flags import FeatureFlagSet, UnsupportedVMFeatureFlags
from fc.qemu.hazmat.ceph import Ceph, VMFeatureFlagStore
from fc.qemu.hazmat.qemu import (
    Qemu,
    detect_current_machine_type,
    get_running_qemu_processes,
)
from fc.qemu.logging import NULL_LOGGER
from tests.conftest import get_log, vm_cmdline_matches, write_unique_vm_cfg


def named_vm_cfg(name, ident):
    # The Qemu prefix gets adjusted automatically in the synhetic_root
    # auto-use fixture that checks whether this is a live test or not.
    config_dir = Qemu.prefix / "etc/qemu/vm"
    config_dir.mkdir(parents=True, exist_ok=True)
    actual_name = write_unique_vm_cfg(name, config_dir, ident)
    yield actual_name
    a = Agent(actual_name)
    a.system_config_template.unlink(missing_ok=True)


@pytest.fixture
def simplevm_cfg(ident):
    yield from named_vm_cfg("simplevm", ident)


@pytest.fixture
def simplevm_linktype_cfg(ident):
    yield from named_vm_cfg("simplevmlinktype", ident)


@pytest.fixture
def simplepubvm_cfg(ident):
    yield from named_vm_cfg("simplepubvm", ident)


def test_builtin_config_template(simplevm_cfg, ceph_inst):
    a = Agent(simplevm_cfg)
    with a:
        a.ceph.start()
        a.generate_config()
    # machine type must match Qemu version
    current_machine_type = detect_current_machine_type(a.machine_type)
    assert current_machine_type.count("-") == 2
    assert f'type = "{current_machine_type}"' in a.qemu.config


def test_userdefined_config_template(simplevm_cfg, ceph_inst):
    a = Agent(simplevm_cfg)
    with a.system_config_template.open("w") as f:
        f.write("# user defined config template\n")
    with a:
        a.ceph.start()
        a.generate_config()
    assert "user defined config template" in a.qemu.config


def test_config_template_netscripts(simplevm_cfg, ceph_inst):
    a = Agent(simplevm_cfg)
    with a:
        a.ceph.start()
        a.generate_config()
    assert 'script = "/etc/kvm/kvm-ifup"' in a.qemu.config


def test_config_template_netscripts_linktype(simplevm_linktype_cfg, ceph_inst):
    a = Agent(simplevm_linktype_cfg)
    with a:
        a.ceph.start()
        a.generate_config()
    assert 'script = "/etc/kvm/kvm-ifup-vrf"' in a.qemu.config


def test_config_template_vrf_netscripts(simplepubvm_cfg, ceph_inst):
    a = Agent(simplepubvm_cfg)
    with a:
        a.ceph.start()
        a.generate_config()
    assert 'script = "/etc/kvm/kvm-ifup-vrf"' in a.qemu.config


def test_consistency_vm_running(simplevm_cfg, ceph_inst):
    a = Agent(simplevm_cfg)
    with a:
        a.qemu.is_running = mock.Mock(return_value=True)
        a.qemu.proc = mock.Mock(return_value=psutil.Process(1))
        a.ceph.locked_by_me = mock.Mock(return_value=True)
        a.raise_if_inconsistent()


def test_consistency_vm_not_running(simplevm_cfg, ceph_inst):
    a = Agent(simplevm_cfg)
    with a:
        a.qemu.is_running = mock.Mock(return_value=False)
        a.qemu.proc = mock.Mock(return_value=None)
        a.ceph.locked_by_me = mock.Mock(return_value=False)
        a.raise_if_inconsistent()


def test_consistency_process_dead(simplevm_cfg, ceph_inst):
    a = Agent(simplevm_cfg)
    with a:
        a.qemu.is_running = mock.Mock(return_value=True)
        a.qemu.proc = mock.Mock(return_value=None)
        a.ceph.locked_by_me = mock.Mock(return_value=True)
        with pytest.raises(VMStateInconsistent):
            a.raise_if_inconsistent()


def test_consistency_pid_file_missing(simplevm_cfg, ceph_inst):
    a = Agent(simplevm_cfg)
    with a:
        a.qemu.is_running = mock.Mock(return_value=True)
        a.qemu.proc = mock.Mock(return_value=None)
        a.ceph.locked_by_me = mock.Mock(return_value=True)
        with pytest.raises(VMStateInconsistent):
            a.raise_if_inconsistent()


def test_consistency_ceph_lock_missing(simplevm_cfg, ceph_inst):
    a = Agent(simplevm_cfg)
    with a:
        a.qemu.is_running = mock.Mock(return_value=True)
        a.qemu.proc = mock.Mock(return_value=psutil.Process(1))
        a.ceph.locked_by_me = mock.Mock(return_value=False)
        with pytest.raises(VMStateInconsistent):
            a.raise_if_inconsistent()


def test_ensure_inconsistent_state_detected(simplevm_cfg, ceph_inst):
    a = Agent(simplevm_cfg)
    with a:
        a.qemu.is_running = mock.Mock(return_value=True)
        a.qemu.proc = mock.Mock(return_value=psutil.Process(1))
        a.ceph.locked_by_me = mock.Mock(return_value=False)
        with pytest.raises(VMStateInconsistent):
            a.raise_if_inconsistent()


def test_ensure_environment_changed(
    simplevm_cfg, ceph_inst, patterns: PatternsLib
):
    a = Agent(simplevm_cfg)
    a.ensure_ = mock.Mock(side_effect=[EnvironmentChanged(), None])
    with a:
        a.ensure()

    ensure = patterns.ensure
    # `EnvironmentChanged` sends `ensure()` around its loop a second time
    # before it settles.
    ensure.in_order(
        """
check-staging-config machine=simplevm result=none
running-ensure generation=0 machine=simplevm
check-staging-config machine=simplevm result=none
running-ensure generation=0 machine=simplevm
check-staging-config machine=simplevm result=none
changes-settled machine=simplevm
"""
    )
    assert ensure == get_log()


@pytest.mark.live
def test_maintenance():
    with pytest.raises(SystemExit, match="0"):
        Agent.maintenance_enter()
    Agent.maintenance_leave()


@pytest.mark.live
def test_live_count_running_qemu_processes(vm, vm_with_pub, ident):
    ####
    # WARNING!
    # If this test ever fails with new platform or qemu versions, keep in mind
    # the migration scenarios of old VM processes when adjusting the process
    # match heuristics! Still need to match old process patterns!
    ###

    # Each running VM has a real qemu process plus a python
    # `supervised-qemu` parent; the helper must count only the qemu
    # processes regardless of whether qemu rewrites argv[0] to its
    # absolute path (qemu 6.x) or leaves it as the bare basename
    # (qemu 10.x). PL-130990, PL-134257.
    #
    # Other tests may be running VMs at the same time, so only count the
    # processes of this test.
    def mine():
        return [
            p
            for p in get_running_qemu_processes()
            if vm_cmdline_matches(p, ident.token)
        ]

    assert len(mine()) == 0
    vm.start()
    assert len(mine()) == 1
    vm_with_pub.start()
    assert len(mine()) == 2
    vm_with_pub.stop()
    assert len(mine()) == 1
    vm.stop()
    assert len(mine()) == 0


def test_ensure_lock_contention_returns_ex_tempfail(
    simplevm_cfg, ceph_inst, monkeypatch
):
    """Test that fc-qemu ensure returns EX_TEMPFAIL (75) when lock is held.

    This is an end-to-end test from main.py:main() to verify that when
    another process holds the VM lock, the ensure command exits with
    EX_TEMPFAIL, allowing supervisor or other retry mechanisms to function.
    """
    import fcntl
    import sys

    import fc.qemu.logging
    import fc.qemu.main

    # Mock system-level functions that aren't available in test environment
    monkeypatch.setattr("fc.qemu.main.ensure_separate_cgroup", lambda: None)

    # Mock init_logging to use test's log file instead of /var/log/fc-qemu.log
    def mock_init_logging(verbose, console_target=sys.stdout):
        # Keep test's structlog configuration - don't reconfigure
        pass

    monkeypatch.setattr("fc.qemu.logging.init_logging", mock_init_logging)

    # Configure logging to show the main-exit event
    util.test_log_options["show_events"] = ["exit"]

    # Create agent and determine lock file path
    agent = Agent(simplevm_cfg)
    lock_file = agent.lock_file

    # Ensure lock file exists
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    if not lock_file.exists():
        lock_file.touch()

    # Acquire the lock in non-blocking mode to simulate another process holding it
    lock_fd = os.open(lock_file, os.O_RDONLY)
    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    try:
        # Mock sys.argv to simulate: fc-qemu ensure simplevm
        monkeypatch.setattr(sys, "argv", ["fc-qemu", "ensure", simplevm_cfg])

        # Call main() and expect it to exit with EX_TEMPFAIL
        with pytest.raises(SystemExit) as exc_info:
            fc.qemu.main.main()

        # Verify the exit code is EX_TEMPFAIL (75)
        assert exc_info.value.code == os.EX_TEMPFAIL, (
            f"Expected exit code {os.EX_TEMPFAIL} (EX_TEMPFAIL), "
            f"but got {exc_info.value.code}"
        )

        # Verify that main-exit log message was emitted with correct exit code
        log_output = get_log()
        assert "exit" in log_output, (
            f"Expected 'exit' log message to be emitted, but got: {log_output}"
        )
        assert "status=75" in log_output, (
            f"Expected 'exitcode=75' in log message, but got: {log_output}"
        )

    finally:
        # Release the lock
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    # second test, piggybacking here due to the huge mock setup that I don't want to refactor right now.

    def maintenance_enter_weird_sysexit():
        sys.exit(42)

    monkeypatch.setattr(
        Agent, "maintenance_enter", maintenance_enter_weird_sysexit
    )

    # Call main() and expect it to exit with the specified "weird" exit code
    monkeypatch.setattr(sys, "argv", ["fc-qemu", "maintenance", "enter"])

    with pytest.raises(SystemExit) as exc_info:
        fc.qemu.main.main()

    assert exc_info.value.code == 42

    # Verify that main-exit log message was emitted with correct exit code
    log_output = get_log()  # only returns logs since previous invocation
    assert "exit" in log_output
    assert "status=42" in log_output


def test_id_to_name(capsys, simplevm_cfg, simplepubvm_cfg):
    vm_id = Agent(simplevm_cfg).enc["parameters"]["id"]
    assert Agent.id_to_name(str(vm_id)) == 0
    e = capsys.readouterr()
    assert e.out.strip() == simplevm_cfg

    vm_id = Agent(simplepubvm_cfg).enc["parameters"]["id"]
    assert Agent.id_to_name(str(vm_id)) == 0
    e = capsys.readouterr()
    assert e.out.strip() == simplepubvm_cfg

    assert Agent.id_to_name("9999") == 1
    e = capsys.readouterr()
    assert e.out.strip() == ""
    assert e.err.strip() == "No VM with id 9999 known."


@pytest.fixture
def directory_mock(monkeypatch):
    """Register a MagicMock that records all directory calls.
    Returns the ServerProxy used for all `connect`s."""
    directory = Mock()
    connectedProxy = MagicMock()
    directory.connect = Mock(return_value=connectedProxy)

    monkeypatch.setattr("fc.qemu.agent.directory", directory)
    return connectedProxy


def test_report_cpu_models(directory_mock, patterns: PatternsLib):
    Agent.report_supported_cpu_models()
    assert directory_mock.report_supported_cpu_models.called

    patterns.cpu_models.in_order("""
test-cpu architecture=... description=... id=...
supported-cpu-model architecture=... description=... id=...
""")
    # scan_cpus emits multiple variants of these log lines. Consume them.
    patterns.cpu_models.optional("""
test-cpu architecture=... description=... id=...
supported-cpu-model architecture=... description=... id=...
""")
    full = patterns.full
    full.merge("feature_flags", "cpu_models")
    assert full == get_log()


def test_host_reports_supported_vm_feature_flags_on_cold_cache(
    directory_mock, patterns: PatternsLib
):
    cache = host_feature_flag_cache(Agent.prefix)
    assert not cache.path.exists()

    Agent.report_supported_vm_feature_flags()

    assert directory_mock.report_supported_vm_feature_flags.call_args_list == [
        call(["lockv2"])
    ]
    # The successful report is cached for the next run.
    assert cache.path.read_text() == '["lockv2"]'

    patterns.feature_flags.continuous("""
acquire-feature-flag-cache-lock path=...run/qemu.host.flags result=locked
release-feature-flag-cache-lock path=...run/qemu.host.flags result=released
supported-vm-feature-flags flags=['lockv2']
acquire-feature-flag-cache-lock path=...run/qemu.host.flags result=locked
release-feature-flag-cache-lock path=...run/qemu.host.flags result=released
""")
    assert patterns.feature_flags == get_log()


def test_host_reports_supported_vm_feature_flags_on_cache_mismatch(
    directory_mock, patterns: PatternsLib
):
    cache = host_feature_flag_cache(Agent.prefix)
    cache.path.write_text('["somethingelse"]')

    Agent.report_supported_vm_feature_flags()

    assert directory_mock.report_supported_vm_feature_flags.call_args_list == [
        call(["lockv2"])
    ]
    assert cache.path.read_text() == '["lockv2"]'

    patterns.feature_flags.continuous("""
acquire-feature-flag-cache-lock path=...run/qemu.host.flags result=locked
release-feature-flag-cache-lock path=...run/qemu.host.flags result=released
supported-vm-feature-flags flags=['lockv2']
acquire-feature-flag-cache-lock path=...run/qemu.host.flags result=locked
release-feature-flag-cache-lock path=...run/qemu.host.flags result=released
""")
    assert patterns.feature_flags == get_log()


def test_host_does_not_report_supported_vm_feature_flags_on_cache_match(
    directory_mock, patterns: PatternsLib
):
    # initial cache seed, drop logs
    seed_cache = host_feature_flag_cache(Agent.prefix)
    seed_cache.save(FeatureFlagSet(Agent.SUPPORTED_VM_FEATURE_FLAGS))
    get_log()

    Agent.report_supported_vm_feature_flags()

    # No RPC at all, not just no flag report.
    assert not directory_mock.method_calls
    patterns.just_cache_access.continuous("""
acquire-feature-flag-cache-lock path=...run/qemu.host.flags result=locked
release-feature-flag-cache-lock path=...run/qemu.host.flags result=released
""")
    assert patterns.just_cache_access == get_log()


def test_host_feature_flag_cache_serialises_concurrent_access():
    """The cache file is used as a lock for itself to prevent concurrent I/O."""
    cache = host_feature_flag_cache(Agent.prefix, NULL_LOGGER)
    cache.path.write_text('["lockv2"]')

    started = threading.Event()
    finished = threading.Event()
    loaded: list[FeatureFlagSet | None] = []

    def load():
        started.set()
        loaded.append(cache.load())
        finished.set()

    # Hold the lock from the outside, standing in for a concurrent accessor.
    blocker_fd = os.open(cache.path, os.O_RDONLY)
    fcntl.flock(blocker_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    loader = threading.Thread(target=load)
    try:
        loader.start()
        # Separate events for "running" and "done" so that a slow thread
        # start cannot be mistaken for the thread blocking on the lock.
        assert started.wait(5), "loader thread did not start"
        assert not finished.wait(0.3), "load() did not wait for the lock"
        assert loaded == []
    finally:
        # cleanup to not interfere with other tests
        fcntl.flock(blocker_fd, fcntl.LOCK_UN)
        os.close(blocker_fd)
        loader.join(5)

    assert not loader.is_alive()
    assert loaded == [FeatureFlagSet(Agent.SUPPORTED_VM_FEATURE_FLAGS)]


########################################################
# VM feature flags: local enforcement and directory sync


def test_vm_without_recorded_flags_passes_the_check(simplevm_cfg, ceph_inst):
    a = Agent(simplevm_cfg)
    with a:
        assert a.ceph.vm_flags.load() == frozenset()
        a.check_vm_feature_flags()


def test_vm_with_supported_flags_passes_the_check(simplevm_cfg, ceph_inst):
    a = Agent(simplevm_cfg)
    with a:
        a.ceph.vm_flags.add("lockv2")
        a.check_vm_feature_flags()


@pytest.mark.parametrize("action", ["start", "inmigrate"])
def test_vm_with_unknown_flags_is_refused(simplevm_cfg, ceph_inst, action):
    """A VM requiring a flag this host does not know about must not run here.

    This fails closed: a flag written by a newer fc.qemu is unknown to us
    by definition.
    """
    a = Agent(simplevm_cfg)
    with a:
        a.ceph.vm_flags.add("lockv2", "frobnicate")
        get_log()
        with pytest.raises(UnsupportedVMFeatureFlags, match="frobnicate"):
            getattr(a, action)()
        # Refused before touching any locks.
        assert a.ceph.vm_lock.locker() is None
    assert (
        "unsupported-vm-feature-flags machine=simplevm "
        "required=['frobnicate', 'lockv2'] unsupported=['frobnicate']"
    ) in get_log()


def test_vm_flag_check_does_not_need_the_directory(
    simplevm_cfg, ceph_inst, directory_mock
):
    directory_mock.report_supported_vm_feature_flags.side_effect = OSError(
        "directory down"
    )
    directory_mock.report_vm_feature_flags.side_effect = OSError(
        "directory down"
    )
    a = Agent(simplevm_cfg)
    with a:
        a.ceph.vm_flags.add("lockv2")
        a._prepare_running_vm()
    assert not directory_mock.method_calls


def test_sync_vm_feature_flags_reports_lazily(
    simplevm_cfg, ceph_inst, directory_mock
):
    a = Agent(simplevm_cfg)
    with a:
        a.ceph.vm_flags.add("lockv2")
        a.sync_vm_feature_flags()
        a.sync_vm_feature_flags()
    assert directory_mock.method_calls == [
        call.report_supported_vm_feature_flags(["lockv2"]),
        call.report_vm_feature_flags(a.name, ["lockv2"]),
    ]
    assert a.vm_feature_flag_cache.path.read_text() == '["lockv2"]'


def test_sync_vm_feature_flags_reports_changes(
    simplevm_cfg, ceph_inst, directory_mock
):
    a = Agent(simplevm_cfg)
    with a:
        a.sync_vm_feature_flags()
        a.ceph.vm_flags.add("lockv2")
        a.sync_vm_feature_flags()
    assert directory_mock.report_vm_feature_flags.call_args_list == [
        call(a.name, []),
        call(a.name, ["lockv2"]),
    ]


def test_sync_vm_feature_flags_survives_directory_outage(
    simplevm_cfg, ceph_inst, directory_mock
):
    directory_mock.report_vm_feature_flags.side_effect = OSError(
        "directory down"
    )
    a = Agent(simplevm_cfg)
    with a:
        a.ceph.vm_flags.add("lockv2")
        get_log()
        a.sync_vm_feature_flags()
        # Not cached: we try again next time.
        assert a.vm_feature_flag_cache.load() is None
        assert (
            "report-feature-flags machine=simplevm reason=directory down "
            "result=failed"
        ) in get_log()

        directory_mock.report_vm_feature_flags.side_effect = None
        a.sync_vm_feature_flags()
        assert a.vm_feature_flag_cache.load() == FeatureFlagSet(
            frozenset({"lockv2"})
        )


def test_activation_reports_to_the_directory_before_recording(
    simplevm_cfg, ceph_inst, directory_mock
):
    """The directory has to know about a new restriction before it takes
    effect, so it never places the VM on a host that can't run it."""
    a = Agent(simplevm_cfg)
    seen_in_ceph_at_report = []

    def report(name, flags):
        seen_in_ceph_at_report.append(VMFeatureFlagStore(a.ceph.vm_lock).load())

    directory_mock.report_vm_feature_flags.side_effect = report
    with a:
        a.activate_vm_feature_flags()
        assert a.ceph.vm_flags.load() == {"lockv2"}
    assert directory_mock.method_calls == [
        call.report_supported_vm_feature_flags(["lockv2"]),
        call.report_vm_feature_flags(a.name, ["lockv2"]),
    ]
    assert seen_in_ceph_at_report == [frozenset()]
    assert (
        "activate-vm-feature-flags flags=['lockv2'] machine=simplevm "
        "result=activated"
    ) in get_log()


def test_activation_is_a_noop_once_activated(
    simplevm_cfg, ceph_inst, directory_mock
):
    a = Agent(simplevm_cfg)
    with a:
        a.ceph.vm_flags.add("lockv2")
        a.activate_vm_feature_flags()
    assert not directory_mock.method_calls


@pytest.mark.parametrize(
    "failing",
    ["report_supported_vm_feature_flags", "report_vm_feature_flags"],
)
def test_activation_is_postponed_without_the_directory(
    simplevm_cfg, ceph_inst, directory_mock, failing
):
    """Host flags not effective, or the VM's new requirement not
    acknowledged: either way the VM keeps its current flags."""
    getattr(directory_mock, failing).side_effect = OSError("directory down")
    a = Agent(simplevm_cfg)
    with a:
        get_log()
        a.activate_vm_feature_flags()
        assert a.ceph.vm_flags.load() == frozenset()
        assert VMFeatureFlagStore(a.ceph.vm_lock).load() == frozenset()
    assert (
        "activate-vm-feature-flags flags=['lockv2'] machine=simplevm "
        "reason=directory down result=postponed"
    ) in get_log()
