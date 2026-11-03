"""One run of the model's Python, locked down by the kernel before it starts.

Run as a script by `server.py`, one process per run, in a directory holding only
the files that run was given. It reads {"code", "values"} from stdin and writes
one JSON object to stdout.

Nothing here tries to judge the code. It is arbitrary Python, written by a model
that a visitor or a scraped web page can talk into anything, and the rules say
what it can touch rather than what it may say:

* Files: Landlock. Read and write its own directory, read the Python libraries,
  and nothing else, /proc included.
* Network: seccomp refuses every socket call, and Landlock refuses TCP again.
* Processes: seccomp refuses fork and exec, so a run is one process. Threads are
  allowed; the address-space limit bounds them.
* Other processes: Landlock's scopes stop signals leaving the run, and seccomp
  refuses ptrace and process_vm_*.
* Size: rlimits on memory, CPU, file size and open files. The server adds a wall
  clock.

If any of this fails to apply, the run stops before the code does. Everything is
ctypes on purpose: a library that wraps these calls is one more thing to trust,
and this is about a hundred lines that can be read in one sitting.
"""
from __future__ import annotations

import ast
import contextlib
import ctypes
import errno
import io
import json
import math
import os
import platform
import resource
import struct
import sys
import traceback

MEMORY_BYTES = 1536 * 1024 * 1024
CPU_SECONDS = 20
FILE_BYTES = 64 * 1024 * 1024
OPEN_FILES = 64

_LIBRARIES = ("/usr/lib", "/usr/lib64", "/lib", "/lib64", "/etc/ld.so.cache",
              "/usr/share/zoneinfo")

# ── Landlock ──────────────────────────────────────────────────────────
_SYS_CREATE_RULESET, _SYS_ADD_RULE, _SYS_RESTRICT_SELF = 444, 445, 446
_FS_EXECUTE, _FS_WRITE, _FS_READ, _FS_READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
_FS_REMOVE_DIR, _FS_REMOVE_FILE = 1 << 4, 1 << 5
_FS_MAKE_DIR, _FS_MAKE_REG = 1 << 7, 1 << 8
#: Every right of Landlock's first version, including the ones never granted.
_FS_V1 = (1 << 13) - 1
_FS_REFER, _FS_TRUNCATE, _FS_IOCTL_DEV = 1 << 13, 1 << 14, 1 << 15
_NET_BIND_TCP, _NET_CONNECT_TCP = 1 << 0, 1 << 1
_SCOPE_ABSTRACT_UNIX, _SCOPE_SIGNAL = 1 << 0, 1 << 1
_RULE_PATH_BENEATH = 1


_libc = ctypes.CDLL(None, use_errno=True)


def _checked(result: int, what: str) -> int:
    if result < 0:
        raise OSError(ctypes.get_errno(), f"{what}: {os.strerror(ctypes.get_errno())}")
    return result


def _landlock(workdir: str) -> None:
    abi = _checked(_libc.syscall(_SYS_CREATE_RULESET, None, 0, 1), "landlock")
    handled_fs = _FS_V1 | (_FS_REFER if abi >= 2 else 0) | (_FS_TRUNCATE if abi >= 3 else 0)
    handled_fs |= _FS_IOCTL_DEV if abi >= 5 else 0
    # struct landlock_ruleset_attr: three u64s.
    attr = struct.pack("QQQ", handled_fs,
                       (_NET_BIND_TCP | _NET_CONNECT_TCP) if abi >= 4 else 0,
                       (_SCOPE_ABSTRACT_UNIX | _SCOPE_SIGNAL) if abi >= 6 else 0)
    ruleset = _checked(_libc.syscall(_SYS_CREATE_RULESET, attr, len(attr), 0), "landlock ruleset")
    read = _FS_READ | _FS_READ_DIR
    own = (read | _FS_WRITE | _FS_MAKE_REG | _FS_MAKE_DIR | _FS_REMOVE_FILE | _FS_REMOVE_DIR
           | (_FS_TRUNCATE if abi >= 3 else 0))
    grants = [(path, read) for path in (sys.prefix, sys.base_prefix, sys.exec_prefix, *_LIBRARIES)]
    grants.append((workdir, own))
    for path, access in grants:
        if not os.path.exists(path):
            continue
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        # A file can't be granted what only a directory can have.
        allowed = access if os.path.isdir(path) else access & (_FS_READ | _FS_WRITE)
        # struct landlock_path_beneath_attr: packed, a u64 then an s32.
        rule = struct.pack("=Qi", allowed, fd)
        _checked(_libc.syscall(_SYS_ADD_RULE, ruleset, _RULE_PATH_BENEATH, rule, 0),
                 f"landlock rule {path}")
        os.close(fd)
    _checked(_libc.syscall(_SYS_RESTRICT_SELF, ruleset, 0), "landlock restrict")
    os.close(ruleset)


# ── seccomp ───────────────────────────────────────────────────────────
_AUDIT_ARCH_X86_64 = 0xC000003E
_X32_SYSCALL_BIT = 0x40000000
_RET_ALLOW, _RET_KILL = 0x7FFF0000, 0x80000000
_RET_ERRNO = 0x00050000
_CLONE, _CLONE3 = 56, 435
_CLONE_THREAD = 0x00010000
#: x86-64 numbers. Refused rather than killed: `import socket` still works, and a
#: run that tries gets a PermissionError it can report.
_REFUSED = (
    # every way to a socket
    41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55, 288, 299, 307,
    # io_uring opens sockets without calling socket()
    425, 426, 427,
    # new processes
    57, 58, 59, 322,
    # other processes' memory and descriptors
    101, 310, 311, 434, 438,
    # namespaces and mounts
    155, 161, 165, 166, 272, 308, 428, 429, 430, 431, 432, 433,
    # the kernel's own attack surface, none of it needed for arithmetic
    175, 176, 246, 248, 249, 250, 298, 313, 320, 321, 323,
)


class _FilterProgram(ctypes.Structure):
    """struct sock_fprog."""
    _fields_ = [("length", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


def _seccomp_program() -> bytes:
    """A classic BPF program, as the kernel reads it."""
    load_abs, jump_eq, jump_ge, jump_set, ret = 0x20, 0x15, 0x35, 0x45, 0x06

    def step(code, k=0, jt=0, jf=0):
        return struct.pack("HBBI", code, jt, jf, k)
    refuse = step(ret, _RET_ERRNO | errno.EPERM)
    program = [step(load_abs, 4), step(jump_eq, _AUDIT_ARCH_X86_64, 1, 0), step(ret, _RET_KILL),
               step(load_abs, 0), step(jump_ge, _X32_SYSCALL_BIT, 0, 1), step(ret, _RET_KILL),
               # Older glibc falls back to clone(), whose flags can be read.
               step(jump_eq, _CLONE3, 0, 1), step(ret, _RET_ERRNO | errno.ENOSYS)]
    for number in _REFUSED:
        program += [step(jump_eq, number, 0, 1), refuse]
    program += [step(jump_eq, _CLONE, 0, 3), step(load_abs, 16),
                step(jump_set, _CLONE_THREAD, 1, 0), refuse,
                step(ret, _RET_ALLOW)]
    return b"".join(program)


def _seccomp() -> None:
    if platform.machine() != "x86_64":
        raise OSError(errno.ENOSYS, "the syscall filter knows x86-64 only")
    code = _seccomp_program()
    filters = ctypes.create_string_buffer(code)
    prog = _FilterProgram(len(code) // 8, ctypes.cast(filters, ctypes.c_void_p))
    pr_set_seccomp, mode_filter = 22, 2
    _checked(_libc.prctl(pr_set_seccomp, mode_filter, ctypes.byref(prog), 0, 0), "seccomp")


def _rlimits() -> None:
    for which, value in ((resource.RLIMIT_AS, MEMORY_BYTES),
                         (resource.RLIMIT_CPU, CPU_SECONDS),
                         (resource.RLIMIT_FSIZE, FILE_BYTES),
                         (resource.RLIMIT_NOFILE, OPEN_FILES),
                         (resource.RLIMIT_CORE, 0)):
        resource.setrlimit(which, (value, value))


def confine(workdir: str) -> None:
    """Everything above, in the order that lets each step still work."""
    pr_set_no_new_privs = 38
    _checked(_libc.prctl(pr_set_no_new_privs, 1, 0, 0, 0), "no_new_privs")
    _landlock(workdir)
    _rlimits()
    _seccomp()


# ── the run ───────────────────────────────────────────────────────────
#: Rows of a table in a result: enough to read, not a way to fill the context.
_MAX_ROWS = 200
#: The file name the code's tracebacks carry, to tell its frames from ours.
_RUN_FILE = "<run>"


def plain(value, depth: int = 0):  # pylint: disable=too-many-return-statements
    """Something JSON can carry, whatever the code left behind."""
    if depth > 8:
        return str(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if hasattr(value, "to_dict") and hasattr(value, "index"):  # pandas
        if hasattr(value, "columns"):
            return [plain(row, depth + 1)
                    for row in value.head(_MAX_ROWS).to_dict(orient="records")]
        return {str(k): plain(v, depth + 1) for k, v in value.head(_MAX_ROWS).to_dict().items()}
    if hasattr(value, "tolist"):  # numpy, scalars and arrays both
        return plain(value.tolist(), depth + 1)
    if isinstance(value, dict):
        return {str(k): plain(v, depth + 1) for k, v in list(value.items())[:_MAX_ROWS]}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [plain(v, depth + 1) for v in list(value)[:_MAX_ROWS]]
    return str(value)


def _namespace(values: dict) -> dict:
    """What the code starts with. Imported before the lock goes on, so the usual
    libraries cost nothing here and need nothing from it."""
    import numpy  # pylint: disable=import-outside-toplevel
    import pandas  # pylint: disable=import-outside-toplevel
    return {"__name__": "__main__", "np": numpy, "pd": pandas, "math": math, **values}


def execute(code: str, names: dict, stdout: io.StringIO) -> dict:
    """Run it like a notebook cell: the last expression is the result."""
    outcome: dict = {}
    try:
        tree = ast.parse(code)
        last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stdout):
            exec(compile(tree, _RUN_FILE, "exec"), names)  # pylint: disable=exec-used  # noqa: S102
            value = (eval(compile(ast.Expression(last.value), _RUN_FILE, "eval"), names)  # pylint: disable=eval-used  # noqa: S307
                     if last is not None else names.get("result"))
        if value is not None:
            outcome["result"] = plain(value)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        # MemoryError included: the report still has to go out.
        lines = traceback.format_exception_only(type(exc), exc)
        frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename == _RUN_FILE]
        where = f" (line {frames[-1].lineno})" if frames else ""
        outcome["error"] = "".join(lines).strip() + where
    return outcome


def main() -> None:
    request = json.load(sys.stdin)
    report_fd = os.dup(1)
    # Anything a C library writes must not land in the report.
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    os.close(devnull)
    try:
        names = _namespace(request.get("values") or {})
        confine(os.getcwd())
    except Exception as exc:  # pylint: disable=broad-exception-caught
        # Fail closed: without the lock, the code does not run at all.
        os.write(report_fd, json.dumps({"refused": f"could not confine the run: {exc}"}).encode())
        os._exit(3)
    stdout = io.StringIO()
    # What stands if the code ends the process its own way, such as sys.exit().
    outcome = {"error": "the code exited before it finished"}
    try:
        outcome = execute(str(request.get("code") or ""), names, stdout)
    finally:
        outcome["stdout"] = stdout.getvalue()
        os.write(report_fd, json.dumps(outcome, default=str).encode())
        os._exit(0)


if __name__ == "__main__":
    main()
