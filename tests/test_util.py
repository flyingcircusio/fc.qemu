import os
import signal
import time
import unittest.mock
from subprocess import CalledProcessError, TimeoutExpired

import structlog
from pydantic import BaseModel, ValidationError

from fc.qemu.util import cmd, model_from_json_cmd, parse_export_format
from tests.conftest import get_log
from tests.test_agent import pytest


def test_export_format():
    data = """DEVNAME="test"
    UUID='a5370804-c9b1-4610-8f99-02a7841b8393'
    BLOCK_SIZE=512
    TYPE=xfs
    """
    assert parse_export_format(data) == {
        "BLOCK_SIZE": "512",
        "TYPE": "xfs",
        "UUID": "a5370804-c9b1-4610-8f99-02a7841b8393",
        "DEVNAME": "test",
    }


class DummyModel(BaseModel):
    value: int


def test_json_cmd_call_ok():
    log = unittest.mock.Mock()
    m = model_from_json_cmd(DummyModel, "echo '{\"value\": 1}'", log)
    assert isinstance(m, DummyModel)
    assert m.value == 1


def test_json_cmd_call_validation_error():
    log = unittest.mock.Mock()
    with pytest.raises(ValidationError) as e:
        model_from_json_cmd(DummyModel, "echo '{\"wrong\": 1}'", log)


def test_json_cmd_call_cmd_error():
    log = unittest.mock.Mock()
    with pytest.raises(CalledProcessError) as e:
        model_from_json_cmd(DummyModel, "notfound", log)


NOISY_JSON = "echo 'some warning' >&2; echo '{\"value\": 1}'"


def test_json_cmd_ignores_stderr():
    log = unittest.mock.Mock()
    m = model_from_json_cmd(DummyModel, NOISY_JSON, log)
    assert m.value == 1
    # ... but it still shows up in the logs.
    log.debug.assert_any_call("echo", output_line="some warning\n")


def test_cmd_combines_stderr_by_default():
    log = unittest.mock.Mock()
    assert cmd("echo out; echo err >&2", log) == "out\nerr"


def test_cmd_merge_stderr_is_part_of_the_error():
    log = unittest.mock.Mock()
    with pytest.raises(CalledProcessError) as e:
        cmd("echo out; echo err >&2; false", log, merge_stderr=False)
    assert e.value.output == "out\nerr"


def test_log_is_emptied():
    from fc.qemu import util

    util.log_data.append("asdf")
    util.log_data.append("bsdf")
    assert get_log() == "asdf\nbsdf"
    assert get_log() == ""
    assert get_log() == ""


########################################################
# cmd timeouts


def test_cmd_timeout_raises():
    log = structlog.get_logger()
    start = time.time()
    with pytest.raises(TimeoutExpired):
        cmd("sleep 30", log, timeout=0.5)
    # Generous bound: we only want to know we did not wait for the sleep.
    assert time.time() - start < 10


def test_cmd_timeout_keeps_partial_output():
    log = structlog.get_logger()
    with pytest.raises(TimeoutExpired) as e:
        cmd("echo one; sleep 30; echo two", log, timeout=0.5)
    assert "one" in e.value.output
    assert (
        get_log()
        == """\
echo args=one; sleep 30; echo two
echo>\tone
echo result=timeout"""
    )


def test_cmd_timeout_kills_the_whole_process_group():
    """A `shell=True` command can outlive the shell we started.

    Killing just the shell process may leave its child processes running. To
    counter this, we invoke inside a process group and kill the whole group.

    The background child redirects its own output: otherwise it keeps the
    stdout pipe open and the drain after the kill blocks until it exits on its
    own, which would make this test pass no matter what we killed.
    """
    log = structlog.get_logger()
    with pytest.raises(TimeoutExpired) as e:
        # Report the background child's pid, then block in the shell.
        cmd("sleep 300 > /dev/null 2>&1 & echo $!; wait", log, timeout=0.5)
    child_pid = int(e.value.output.strip())

    # The child is reparented to init on the shell's death, so give it a moment
    # to be reaped before concluding it survived.
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            os.kill(child_pid, 0)  # null signal is a process liveness check
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(child_pid, signal.SIGKILL)
        pytest.fail(f"process {child_pid} survived the timeout")


def test_cmd_logging_without_timeout():
    log = structlog.get_logger()
    assert cmd("echo one; echo two", log) == "one\ntwo"
    assert (
        get_log()
        == """\
echo args=one; echo two
echo>\tone
echo>\ttwo
echo returncode=0"""
    )


def test_cmd_within_timeout_logs_the_same_transcript():
    log = structlog.get_logger()
    assert cmd("echo one; echo two", log, timeout=30) == "one\ntwo"
    assert (
        get_log()
        == """\
echo args=one; echo two
echo>\tone
echo>\ttwo
echo returncode=0"""
    )
