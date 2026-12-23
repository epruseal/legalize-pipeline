"""Fail every test that opens a connection or resolves a name outside this machine (#193).

An audit hook sees the call even when a test replaces a function of the socket module. The hook covers this
process only. A Python process that a test starts has no guard.
"""

import ipaddress
import os
import socket
import sys
import traceback
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_ADDRESS_EVENTS = {"socket.connect", "socket.sendto", "socket.sendmsg"}
_NAME_EVENTS = {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo"}
_attempts: list[str] = []


def _is_local(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host in (None, "", "localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _caller() -> str:
    for frame in reversed(traceback.extract_stack()):
        path = Path(frame.filename)
        if path.is_relative_to(_ROOT) and path != Path(__file__) and ".venv" not in path.parts:
            return f"{path.relative_to(_ROOT)}:{frame.lineno}"
    return "unknown"


def _audit(event: str, args: tuple) -> None:
    if not event.startswith("socket."):
        return
    if event in _ADDRESS_EVENTS:
        target = args[1]
        # sendmsg on a connected socket has no address. Its connect call was already checked.
        if args[0].family not in (socket.AF_INET, socket.AF_INET6) or target is None:
            return
        host = target[0]
    elif event in _NAME_EVENTS:
        target = args[0]
        host = target[0] if isinstance(target, tuple) else target
    else:
        return
    if _is_local(host):
        return
    test = os.environ.get("PYTEST_CURRENT_TEST", "outside a test")
    message = f"{event} {target!r} from {_caller()} during {test}"
    _attempts.append(message)
    # This exception is not an Exception, so a retry loop does not catch it.
    pytest.fail(f"network access is blocked: {message}")


def _report() -> None:
    if _attempts:
        found = list(_attempts)
        _attempts.clear()
        pytest.fail("network access is blocked:\n  " + "\n  ".join(found), pytrace=False)


@pytest.fixture(autouse=True)
def network_guard():
    """Fail the test when the code or another thread hid the first failure."""
    yield
    _report()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session):
    """Fail the run for an attempt that a thread made after the last test or in the end of a fixture."""
    if _attempts:
        print("\nnetwork access is blocked:\n  " + "\n  ".join(_attempts))
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


sys.addaudithook(_audit)
