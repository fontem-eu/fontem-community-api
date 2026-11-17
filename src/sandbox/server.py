"""The sandbox's front door: hand a run its files, start it, read its report.

This pod is deployed with nothing worth stealing, and that is the first line of
defence, ahead of anything in `child.py`. A run's output goes back to the model
and from there to whoever asked, so a run that can read a secret can publish it
without a single socket. Hence its own pod rather than a process next to the API:
no environment secrets, no service account token, no route anywhere (see
deployment/templates/sandbox.yaml). It also can't take the API down with it.

No state between runs: each gets a fresh directory, gone when it ends.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import sys
import tempfile
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

logger = logging.getLogger(__name__)

CHILD = str(Path(__file__).with_name("child.py"))
SCRATCH = os.environ.get("SANDBOX_SCRATCH") or tempfile.gettempdir()
#: Runs at once. Each can use a good part of the pod's memory limit.
MAX_RUNS = int(os.environ.get("SANDBOX_MAX_RUNS") or 2)
#: How long a run waits for its turn before the caller is told to come back.
QUEUE_SECONDS = 20.0
WALL_SECONDS = float(os.environ.get("SANDBOX_WALL_SECONDS") or 30)
MAX_BODY = 32 * 1024 * 1024
MAX_CODE = 64 * 1024
#: What a run may say. The model can't use more, and the server must not hold more.
MAX_REPORT = 256 * 1024
_FILE_NAME = re.compile(r"\w[\w.-]{0,63}", re.ASCII)
_slots = asyncio.Semaphore(MAX_RUNS)


def _child_env(workdir: str) -> dict:
    """Not the server's: nothing is inherited. One thread for the maths, or the
    libraries reserve an arena per CPU of the node against the memory limit."""
    return {"HOME": workdir, "TMPDIR": workdir, "PATH": "", "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1", "PYTHONDONTWRITEBYTECODE": "1"}


def _refused(code: object, values: object, files: object) -> str | None:
    if not isinstance(code, str) or not code.strip():
        return "there is no code to run"
    if len(code) > MAX_CODE:
        return f"the code is over {MAX_CODE} characters"
    if not isinstance(values, dict):
        return "values must map names to values"
    if not isinstance(files, dict):
        return "files must map names to text"
    for name, text in files.items():
        if not _FILE_NAME.fullmatch(name) or not isinstance(text, str):
            return f"{name!r} is not a usable file"
    return None


async def _read_report(proc) -> bytes:
    """Up to the limit, however much the run writes."""
    report = b""
    while len(report) <= MAX_REPORT:
        chunk = await proc.stdout.read(65536)
        if not chunk:
            break
        report += chunk
    return report


def _kill(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


async def _discard_the_rest(proc) -> int:
    """Read what is left of a killed run's output, and throw it away.

    A run that wrote past the limit stops being read with its pipe full, and
    asyncio pauses reading it. The pipe's end then never arrives, and since
    Python 3.12 `proc.wait()` waits for the pipes as well as the process, so it
    waited forever (one run in six, in test_server.py). The run is dead by now,
    so what is left is at most a pipe's worth. Returns how many bytes that was.
    """
    discarded = 0
    while chunk := await proc.stdout.read(65536):
        discarded += len(chunk)
    return discarded


async def _run(code: str, values: dict, files: dict) -> dict:
    workdir = tempfile.mkdtemp(prefix="run-", dir=SCRATCH)
    try:
        for name, text in files.items():
            Path(workdir, name).write_text(text, encoding="utf-8")
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", CHILD, cwd=workdir, env=_child_env(workdir),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
        try:
            proc.stdin.write(json.dumps({"code": code, "values": values}).encode())
            await proc.stdin.drain()
            proc.stdin.close()
            report = await asyncio.wait_for(_read_report(proc), WALL_SECONDS)
        except (TimeoutError, asyncio.TimeoutError):
            _kill(proc)
            await _discard_the_rest(proc)
            await proc.wait()
            return {"error": f"the run was stopped at the {WALL_SECONDS:.0f} s limit"}
        finally:
            _kill(proc)
        await _discard_the_rest(proc)
        status = await proc.wait()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    try:
        return json.loads(report)
    except ValueError:
        return {"error": _why_it_died(status)}


def _why_it_died(status: int) -> str:
    if status in (-signal.SIGXCPU, -signal.SIGKILL):
        return "the run was stopped: it used too much CPU or memory"
    if status == -signal.SIGSYS:
        return "the run was stopped: it made a system call that is not allowed"
    return f"the run ended without a report (exit status {status})"


async def run(request: Request) -> JSONResponse:
    body = await request.body()
    if len(body) > MAX_BODY:
        return JSONResponse({"error": "the files are too large"}, status_code=413)
    try:
        spec = json.loads(body)
        code, values, files = spec.get("code"), spec.get("values") or {}, spec.get("files") or {}
    except (ValueError, AttributeError):
        return JSONResponse({"error": "not a JSON object"}, status_code=400)
    refused = _refused(code, values, files)
    if refused:
        return JSONResponse({"error": refused}, status_code=400)
    try:
        await asyncio.wait_for(_slots.acquire(), QUEUE_SECONDS)
    except (TimeoutError, asyncio.TimeoutError):
        return JSONResponse({"error": "the sandbox is busy"}, status_code=503)
    try:
        return JSONResponse(await _run(code, values, files))
    finally:
        _slots.release()


def healthz(_request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


app = Starlette(routes=[Route("/run", run, methods=["POST"]),
                        Route("/healthz", healthz, methods=["GET"])])
