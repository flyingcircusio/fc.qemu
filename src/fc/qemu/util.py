"""Global helper functions and utilites for fc.qemu."""

import contextlib
import datetime
import filecmp
import json
import os
import os.path
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any, Literal, TypedDict

import consulate
import structlog
from pydantic import BaseModel
from structlog import get_logger

type UnicodeErrorStrategy = Literal["replace", "strict", "ignore"]


MiB = 2**20
GiB = 2**30

log: structlog.BoundLogger = get_logger()

# Test harnesses
log_data: list[str]
test_log_start: float
test_log_options: dict[str, list[str]]
test_log_print: Callable[..., None]


# workaround for ValueError: can't have unbuffered text I/O
class FlushingStream(IO[Any]):
    def __init__(self, stream: IO[Any]) -> None:
        self.stream = stream

    def write(self, s: Any, /) -> int:
        written = self.stream.write(s)
        self.stream.flush()
        return written

    def __getattribute__(self, name: str) -> Any:
        if name in ["write", "stream"]:
            return super().__getattribute__(name)
        return getattr(self.stream, name)


class ControlledRuntimeException(RuntimeError):
    """An exception that is used for flow control but doesn't have to be logged
    as it is handled properly inside.

    """


def parse_address(addr: str) -> tuple[str, int]:
    if addr.startswith("["):
        host, port = addr[1:].split("]:")
    else:
        host, port = addr.split(":")
    return host, int(port)


def locate_live_service(
    consul: consulate.Consul, service_id: str
) -> dict[str, Any] | None:
    """Locate Consul service with at least one passing health check.

    It is an error if multiple live services with the same service name
    are found.
    """

    def passing(checks: list[dict[str, Any]]):
        return any(
            check["Status"] == "passing" for check in checks
        ) and not any(check["Status"] == "critical" for check in checks)

    live = [
        svc
        for svc in consul.health.service(service_id)
        if passing(svc["Checks"])
    ]
    if len(live) > 1:
        raise RuntimeError(
            "multiple services with passing checks found", service_id
        )
    return live[0]["Service"] if len(live) else None


def remove_empty_dirs(d: Path):
    """Remove all empty directories from d up.

    Stops on the first non-empty directory and does not
    delete any directories on root level.

    """
    while d.parent != Path("/"):
        try:
            d.rmdir()
        except OSError:
            return
        d = d.parent


class CmdOptions(TypedDict, total=False):
    """The optional keyword arguments of `cmd`.

    Callers that wrap `cmd` with an already-bound `log` can forward their
    `**kwargs` to it as `Unpack[CmdOptions]` and stay fully type checked.
    """

    encoding: str
    errors: UnicodeErrorStrategy
    log_error_verbose: bool
    merge_stderr: bool
    timeout: float | None


def cmd(
    cmdline: str,
    log: structlog.BoundLogger,
    encoding: str = "ascii",
    errors: UnicodeErrorStrategy = "replace",
    log_error_verbose: bool = True,
    merge_stderr: bool = True,
    timeout: float | None = None,
) -> str:
    """Execute cmdline with stdin closed to avoid questions on terminal

    Returns stdout and stderr combined. With `merge_stderr` set to `False`
    only stdout is returned, so that warnings cannot corrupt machine readable
    output (JSON). Stderr is still logged and is part of a
    `CalledProcessError`'s output.
    If `timeout` (seconds) is given, the command is killed after that many seconds and
    `subprocess.TimeoutExpired` is raised.
    """
    prefix = cmdline.split()[0]
    args = " ".join(cmdline.split()[1:])
    log.debug(prefix, args=args)

    def log_output_lines(output: str) -> None:
        for line in output.splitlines(keepends=True):
            log.debug(os.path.basename(prefix), output_line=line)

    # unique tracer to allow the logger to only show output_line and output once
    with (
        open("/dev/null") as null,
        # A file instead of a pipe: we read stdout until it closes, so a
        # command filling up a stderr pipe meanwhile would block forever.
        tempfile.TemporaryFile(
            "w+", encoding=encoding, errors=errors
        ) as stderr_file,
    ):
        proc = subprocess.Popen(
            cmdline,
            stdin=null,
            stdout=subprocess.PIPE,
            stderr=stderr_file if not merge_stderr else subprocess.STDOUT,
            encoding=encoding,
            errors=errors,
            shell=True,
            # invoking via shell => the process to kill on timeout is not
            # necessarily `proc` itself: give the whole invocation its
            # own process group so we can take all of it down at once.
            start_new_session=True,
        )
        if timeout is not None:
            # There are alternative approaches of implementing the timeout, e.g.
            # using asyncio or threading.Timer and killing the subprocess group:
            # https://stackoverflow.com/a/34114767
            # The implementation below trades lower complexity for the price of
            # not having interactive log capturing. We can only bound the read
            # by handing it to `Popen.communicate`, which returns all output at once.
            try:
                stdout, _ = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                # The processes are gone but still need to be reaped and their
                # output drained. Killing the whole group above is what makes
                # this terminate: any surviving child would keep the stdout
                # pipe open and we would block here until it exits by itself.
                stdout, _ = proc.communicate()
                log_output_lines(stdout)
                log.debug(prefix, result="timeout")
                raise subprocess.TimeoutExpired(cmdline, timeout, output=stdout)
            log_output_lines(stdout)
        else:
            # This allows for more interactive logging and capturing
            # stdout in unit tests even if we get stuck.
            assert proc.stdout is not None
            stdout = ""
            while True:
                line = proc.stdout.readline()
                if line:
                    # This ensures we get partial output in case of test
                    # failures
                    log.debug(
                        os.path.basename(prefix),
                        output_line=line,
                    )
                    stdout += line
                else:
                    break
        returncode = proc.wait()
        stderr = ""
        stderr_file.seek(0)
        for line in stderr_file:
            log.debug(os.path.basename(prefix), output_line=line)
            stderr += line
    # Keep this here for compatibility with tests
    output = stdout.strip()
    log.debug(prefix, returncode=returncode)
    if returncode:
        output = (stdout + stderr).strip()
        if log_error_verbose:
            log.warning(prefix, output=output)
        else:
            log.debug(prefix, output=output)
        raise subprocess.CalledProcessError(
            returncode=returncode, cmd=cmdline, output=output
        )
    return output


@contextlib.contextmanager
def timeit(label: str):
    start = time.time()
    yield
    print(
        f"run time for {label}: {time.time() - start}",
        file=sys.stderr,
    )


def today():
    return datetime.date.today()


def ensure_separate_cgroup():
    "Move this process to a separate fc-qemu cgroup."
    CGROUP = "/sys/fs/cgroup/fc-qemu"
    if not os.path.exists(CGROUP):
        try:
            os.mkdir(CGROUP)
        except OSError:
            if not os.path.isdir(CGROUP):
                raise
            # The directory exists now. We've run into a race condition.
            # Keep going.
    with open(f"{CGROUP}/cgroup.procs", "w") as f:
        f.write(str(os.getpid()))


def parse_export_format(data: str) -> dict[str, str]:
    """Parses formats intended for shell exports into a dict.

    ASDF=foo
    BSDF=bar

    Introduced to support output from `blkid`.

    """
    result: dict[str, str] = {}
    for line in data.splitlines():
        try:
            k, v = line.strip().split("=")
        except ValueError:
            continue
        k = k.strip()
        if not k:
            continue
        v = v.strip("'\"")
        result[k] = v
    return result


def conditional_update(
    filename: str, data: Any, mode: int = 0o640, encode_json: bool = True
):
    """Updates JSON file on disk only if there is different content."""
    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".tmp",
        prefix=os.path.basename(filename),
        dir=os.path.dirname(filename),
        delete=False,
    ) as tf:
        if encode_json:
            json.dump(data, tf, ensure_ascii=False, indent=1, sort_keys=True)
        else:
            tf.write(data)
        tf.write("\n")
        os.chmod(tf.fileno(), mode)
    if not (os.path.exists(filename)) or not (filecmp.cmp(filename, tf.name)):
        with open(tf.name, "a") as f:
            os.fsync(f.fileno())
        os.rename(tf.name, filename)
    else:
        os.unlink(tf.name)


def inplace_update(filename: str, data: Any):
    """Last-resort JSON update for added robustness.

    If there is no free disk space, `conditional_update` will fail
    because it is not able to create tempfiles. As an emergency measure,
    we fall back to rewriting the file in-place.
    """
    with open(filename, "r+") as f:
        f.seek(0)
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        f.truncate()
        os.fsync(f.fileno())


def generate_cloudinit_ssh_keyfile(
    users: list[dict[str, Any]], resource_group: str
) -> str:
    authorized_ssh_keys: list[str] = [
        u["ssh_pubkey"]
        for u in users
        if set(u["permissions"][resource_group]) & {"sudo-srv", "manager"}
    ]
    start: list[str] = []
    flattened_ssh_keys = sum(authorized_ssh_keys, start)
    return (
        "### managed by Flying Circus - do not edit! ###\n"
        + "\n".join(flattened_ssh_keys)
        + "\n"
    )


def model_from_json_cmd[T: BaseModel](
    model: type[T], *args: Any, **kw: Any
) -> T:
    output = cmd(*args, merge_stderr=False, **kw)
    return model.model_validate_json(output)
