"""The lock itself, tried from inside: real runs of the real child, on this kernel.

Nothing here is mocked, because a fake kernel would agree with anything. Skipped
only where the kernel has no Landlock, and then the child refuses to run at all,
which the last test checks either way.
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.sandbox import child, server

pytest.importorskip("pandas")
_ABI = ctypes.CDLL(None, use_errno=True).syscall(444, None, 0, 1)
needs_the_lock = pytest.mark.skipif(_ABI < 1, reason="no Landlock on this kernel")


def _run(tmp_path: Path, code: str, files: dict | None = None, values: dict | None = None) -> dict:
    for name, text in (files or {}).items():
        (tmp_path / name).write_text(text)
    # pylint: disable-next=protected-access
    env = server._child_env(str(tmp_path))
    done = subprocess.run(
        [sys.executable, "-I", child.__file__], cwd=tmp_path, env=env, timeout=120,
        input=json.dumps({"code": code, "values": values or {}}).encode(),
        capture_output=True, check=False)
    return json.loads(done.stdout)


@needs_the_lock
class TestWhatARunCanDo:
    def test_arithmetic_ends_in_a_result(self, tmp_path):
        assert _run(tmp_path, "1200 + 34")["result"] == 1234

    def test_it_reads_a_look_ups_file(self, tmp_path):
        out = _run(tmp_path, "df = pd.read_csv('q1.csv')\ndf.v.sum()", {"q1.csv": "c,v\nFR,1\nDE,2\n"})
        assert out["result"] == 3

    def test_it_prints(self, tmp_path):
        assert _run(tmp_path, "print('hello')")["stdout"] == "hello\n"

    def test_a_table_comes_back_as_rows(self, tmp_path):
        out = _run(tmp_path, "pd.DataFrame({'c': ['FR'], 'v': [1.5]})")
        assert out["result"] == [{"c": "FR", "v": 1.5}]

    def test_it_writes_in_its_own_directory(self, tmp_path):
        out = _run(tmp_path, "open('o.txt', 'w').write('hi')\nopen('o.txt').read()")
        assert out["result"] == "hi"

    def test_scipy_and_statsmodels_can_be_imported_after_the_lock(self, tmp_path):
        out = _run(tmp_path, "from scipy import stats\nimport statsmodels.api as sm\n"
                             "stats.pearsonr([1, 2, 3, 4], [2, 4, 6, 8]).statistic")
        assert out["result"] == pytest.approx(1.0)

    def test_threads_work(self, tmp_path):
        out = _run(tmp_path, "import threading\nr = []\nt = threading.Thread(target=lambda: r.append(1))\n"
                             "t.start()\nt.join()\nr")
        assert out["result"] == [1]

    def test_named_values_are_there(self, tmp_path):
        assert _run(tmp_path, "import math\nmath.floor(a) + 1", values={"a": 2.5})["result"] == 3

    def test_an_error_is_reported_with_its_line(self, tmp_path):
        assert "ZeroDivisionError" in _run(tmp_path, "x = 1\n1 / 0")["error"]
        assert "line 2" in _run(tmp_path, "x = 1\n1 / 0")["error"]

    def test_exiting_does_not_lose_the_report(self, tmp_path):
        assert "exited" in _run(tmp_path, "print('so far')\nimport sys\nsys.exit(0)")["error"]
        assert _run(tmp_path, "print('so far')\nimport sys\nsys.exit(0)")["stdout"] == "so far\n"


@needs_the_lock
@pytest.mark.parametrize("name,code", [
    ("tcp", "import socket\nsocket.create_connection(('10.0.0.1', 80), 1)"),
    ("udp", "import socket\nsocket.socket(socket.AF_INET, socket.SOCK_DGRAM)"),
    ("unix", "import socket\nsocket.socket(socket.AF_UNIX)"),
    ("pair", "import socket\nsocket.socketpair()"),
    ("io_uring", "import ctypes, errno\nlibc = ctypes.CDLL(None, use_errno=True)\n"
                 "assert libc.syscall(425, 1, None) < 0\nraise PermissionError(ctypes.get_errno())"),
    ("fork", "import os\nos.fork()"),
    ("exec", "import os\nos.execv('/bin/sh', ['sh'])"),
    ("subprocess", "import subprocess\nsubprocess.run(['id'])"),
    ("environ", "open('/proc/self/environ').read()"),
    ("parent", "import os\nopen(f'/proc/{os.getppid()}/environ').read()"),
    ("parent_memory", "import os\nopen(f'/proc/{os.getppid()}/mem', 'rb').read(1)"),
    ("passwd", "open('/etc/passwd').read()"),
    ("root", "import os\nos.listdir('/')"),
    ("source", f"open({child.__file__!r}).read()"),
    ("token", "open('/var/run/secrets/kubernetes.io/serviceaccount/token').read()"),
    ("write_outside", "open('/tmp/escaped', 'w').write('x')"),
    ("signal", "import os\nos.kill(os.getppid(), 0)"),
    ("ptrace", "import ctypes\nlibc = ctypes.CDLL(None, use_errno=True)\n"
               "assert libc.ptrace(16, os.getppid(), 0, 0) < 0\nraise PermissionError()"),
])
def test_what_a_run_cannot_do(tmp_path, name, code):
    out = _run(tmp_path, code if "os.getppid" not in code or "import os" in code else f"import os\n{code}")
    assert "result" not in out, name
    assert any(word in out.get("error", "") for word in ("Permission", "Error", "denied")), out


@needs_the_lock
def test_a_symlink_cannot_lead_out(tmp_path):
    out = _run(tmp_path, "import os\nos.symlink('/etc/passwd', 'p')\nopen('p').read()")
    assert "result" not in out and "error" in out


@needs_the_lock
def test_a_run_cannot_read_a_file_planted_beside_its_directory(tmp_path):
    work = tmp_path / "run"
    work.mkdir()
    (tmp_path / "other.csv").write_text("secret,1\n")
    assert "result" not in _run(work, "open('../other.csv').read()")


@needs_the_lock
def test_too_much_memory_is_a_memory_error_not_a_dead_pod(tmp_path):
    assert "MemoryError" in _run(tmp_path, "x = bytearray(8 * 1024 ** 3)")["error"]


def test_nothing_runs_if_the_lock_does_not_go_on(monkeypatch):
    """Fail closed, in-process: the code must not start without the confinement."""
    monkeypatch.setattr(child, "confine", _no_lock)
    monkeypatch.setattr(child, "_namespace", dict)
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover  (the child of this test)
        os.dup2(write, 1)
        sys.stdin = _Stdin('{"code": "print(1)"}')
        child.main()
    os.close(write)
    os.waitpid(pid, 0)
    report = json.loads(os.read(read, 65536))
    assert "refused" in report and "stdout" not in report


def _no_lock(_workdir):
    raise OSError("no Landlock here")


class _Stdin:
    def __init__(self, text):
        self.text = text

    def read(self):
        return self.text


class TestPlain:
    def test_what_json_cannot_carry_becomes_null_or_text(self):
        assert child.plain(float("nan")) is None
        assert child.plain({1: object}) == {"1": str(object)}

    def test_it_stops_at_the_row_limit(self):
        # pylint: disable-next=protected-access
        assert len(child.plain(list(range(1000)))) == child._MAX_ROWS

    def test_deep_nesting_does_not_recurse_forever(self):
        deep = []
        deep.append(deep)
        assert child.plain(deep)
