"""The sandbox's front door. The runs behind it are real; see test_child."""
from __future__ import annotations

import ctypes
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from src.sandbox import server

pytest.importorskip("pandas")
_ABI = ctypes.CDLL(None, use_errno=True).syscall(444, None, 0, 1)
needs_the_lock = pytest.mark.skipif(_ABI < 1, reason="no Landlock on this kernel")


@pytest.fixture(name="client")
def _client(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "SCRATCH", str(tmp_path))
    with TestClient(server.app) as client:
        yield client


def _run(client, **body):
    return client.post("/run", json=body)


def test_health(client):
    assert client.get("/healthz").json() == {"status": "ok"}


@needs_the_lock
def test_a_run_gets_its_files_and_they_are_gone_after(client, tmp_path):
    res = _run(client, code="pd.read_csv('q1.csv').v.sum()", files={"q1.csv": "v\n1\n2\n"})
    assert res.status_code == 200 and res.json()["result"] == 3
    assert not list(Path(tmp_path).iterdir())


@needs_the_lock
def test_a_run_does_not_inherit_the_servers_environment(client, monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "do-not-show")
    res = _run(client, code="import os\ndict(os.environ)")
    assert "JWT_SECRET" not in res.json()["result"]


@needs_the_lock
def test_two_runs_do_not_share_a_directory(client):
    _run(client, code="open('left.txt', 'w').write('x')")
    assert "result" not in _run(client, code="open('left.txt').read()").json()


@needs_the_lock
def test_a_run_that_never_ends_is_stopped(client, monkeypatch):
    monkeypatch.setattr(server, "WALL_SECONDS", 2.0)
    res = _run(client, code="while True:\n    pass")
    assert "limit" in res.json()["error"]


@needs_the_lock
def test_a_run_that_writes_forever_does_not_fill_the_server(client, monkeypatch):
    monkeypatch.setattr(server, "WALL_SECONDS", 20.0)
    res = _run(client, code="import os\nb = b'x' * 65536\nwhile True:\n"
                            "    for fd in range(3, 20):\n"
                            "        try:\n            os.write(fd, b)\n"
                            "        except OSError:\n            pass")
    assert "error" in res.json()


@pytest.mark.parametrize("files", [{"../evil": "x"}, {"a/b": "x"}, {".hidden": "x"}, {"": "x"},
                                   {"ok.csv": 3}])
def test_a_file_name_cannot_lead_out(client, files):
    assert _run(client, code="1", files=files).status_code == 400


@pytest.mark.parametrize("body", [{}, {"code": ""}, {"code": 3}, {"code": "1", "files": ["a"]},
                                  {"code": "1", "values": ["a"]},
                                  {"code": "x" * (server.MAX_CODE + 1)}])
def test_a_bad_request_is_refused(client, body):
    assert _run(client, **body).status_code == 400


def test_not_json_is_refused(client):
    assert client.post("/run", content=b"nope").status_code == 400


def test_too_much_is_refused(client, monkeypatch):
    monkeypatch.setattr(server, "MAX_BODY", 10)
    assert _run(client, code="1 + 1 + 1 + 1 + 1").status_code == 413


def test_the_child_environment_names_no_secret():
    # pylint: disable-next=protected-access
    env = server._child_env("/x")
    assert set(env) == {"HOME", "TMPDIR", "PATH", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS",
                        "MKL_NUM_THREADS", "PYTHONDONTWRITEBYTECODE"}


def test_why_a_run_died_is_said():
    # pylint: disable-next=protected-access
    assert "not allowed" in server._why_it_died(-31)
    # pylint: disable-next=protected-access
    assert "CPU or memory" in server._why_it_died(-9)
    # pylint: disable-next=protected-access
    assert "status 7" in server._why_it_died(7)
