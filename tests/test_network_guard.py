"""Tests for tests/network_guard.py (#193). The addresses are reserved, so no real server gets a request."""

import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
HEADER = """
import socket, threading, time
from concurrent.futures import ThreadPoolExecutor
import requests
from core import attachments, http
def request(url):
    return http.make_request(url, {}, throttle=http.Throttle(0), api_key="", max_retries=2, backoff_base=0)
def swallow(call, *args):
    try:
        return call(*args)
    except BaseException:
        return None
"""
CASES = {
    "address": ("socket.socket().connect(('192.0.2.1', 80))", "socket.connect ('192.0.2.1', 80)"),
    "connect_ex": ("socket.socket().connect_ex(('192.0.2.1', 80))", "socket.connect ('192.0.2.1', 80)"),
    "ipv6": ("socket.socket(socket.AF_INET6).connect(('2001:db8::1', 80))", "socket.connect ('2001:db8::1', 80"),
    "datagram": ("socket.socket(type=socket.SOCK_DGRAM).sendto(b'x', ('192.0.2.1', 53))", "socket.sendto ('192.0.2.1', 53)"),
    "name": ("socket.getaddrinfo('source.invalid', 80)", "socket.getaddrinfo 'source.invalid'"),
    "old_name": ("socket.gethostbyname('source.invalid')", "socket.gethostbyname 'source.invalid'"),
    "retry": ("request('http://192.0.2.1/')", "from core/http.py"),
    "swallowed_retry": ("swallow(request, 'http://source.invalid/')", "socket.getaddrinfo 'source.invalid'"),
    "attachment": ("swallow(attachments.Fetcher(delay=0).download, 'http://192.0.2.1/')", "from core/attachments.py"),
    "worker": ("ThreadPoolExecutor(1).submit(request, 'http://192.0.2.1/').exception()", "from core/http.py"),
    "thread": ("t = threading.Thread(target=request, args=('http://192.0.2.1/',)); t.start(); t.join()", "from core/http.py"),
    "replaced": ("socket.getaddrinfo = lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('192.0.2.1', 80))]; "
                 "swallow(request, 'http://source.invalid/')", "socket.connect ('192.0.2.1', 80)"),
}
LATE = "threading.Thread(target=lambda: (time.sleep(.3), request('http://192.0.2.1/'))).start()"


# This thread starts its request after the end of all tests and fixtures.
LATE_CONFTEST = """
import threading
import pytest
from core import http
event = threading.Event()
def request():
    event.wait()
    try:
        http.make_request("http://192.0.2.1/", {}, throttle=http.Throttle(0), api_key="", max_retries=0)
    except BaseException:
        pass
thread = threading.Thread(target=request)
@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish():
    thread.start()
    event.set()
    thread.join()
"""


def run_pytest(folder, bodies):
    path = folder / "test_case.py"
    path.write_text(HEADER + "".join(f"\ndef test_{name}():\n    {body}\n" for name, body in bodies.items()))
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", "-p", "no:cacheprovider", "-p", "tests.network_guard",
         "--rootdir", str(folder), "--basetemp", str(folder / "base"), str(path)],
        cwd=folder, capture_output=True, text=True, timeout=120,
        env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"})


@pytest.fixture(scope="module")
def blocked(tmp_path_factory):
    result = run_pytest(tmp_path_factory.mktemp("blocked"), {name: body for name, (body, _) in CASES.items()})
    assert result.returncode == 1, result.stdout + result.stderr
    return result.stdout


@pytest.mark.parametrize("case", CASES)
def test_external_access_fails_the_test(blocked, case):
    reports = [line for line in blocked.splitlines() if f"during test_case.py::test_{case} (call)" in line]
    assert any(CASES[case][1] in line for line in reports), blocked
    # The error at the end of the test does not depend on the code that caught the first exception.
    assert f"ERROR test_case.py::test_{case} - Failed: network access is blocked" in blocked


@pytest.mark.parametrize("next_test", [{}, {"next": "time.sleep(.6)"}])
def test_late_thread_fails_the_run(tmp_path, next_test):
    result = run_pytest(tmp_path, {"late": LATE + ("" if next_test else "; time.sleep(.6)"), **next_test})
    assert result.returncode == 1 and "socket.getaddrinfo '192.0.2.1'" in result.stdout, result.stdout + result.stderr


def test_thread_after_the_last_fixture_fails_the_run(tmp_path):
    (tmp_path / "conftest.py").write_text(LATE_CONFTEST)
    result = run_pytest(tmp_path, {"pass": "pass"})
    assert result.returncode == 1 and "socket.getaddrinfo '192.0.2.1'" in result.stdout, result.stdout + result.stderr


def test_run_without_external_access_passes(tmp_path):
    result = run_pytest(tmp_path, {"local": "socket.getaddrinfo('localhost', 80)"})
    assert result.returncode == 0, result.stdout + result.stderr


def test_loopback_and_unix_sockets_work(tmp_path, monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        for host in ("127.0.0.1", "localhost"):
            assert requests.get(f"http://{host}:{server.server_port}/", timeout=10).status_code == 204
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    monkeypatch.chdir(tmp_path)  # A Unix socket path has a short length limit.
    with socket.socket(socket.AF_UNIX) as listener, socket.socket(socket.AF_UNIX) as client:
        listener.bind("s")
        listener.listen()
        client.connect("s")
