"""A throwaway Postgres 18 for the PostgreSQL tests on Windows: no Docker, no installer, no service, no window.

    python scripts/local_postgres.py install          once per computer: download, check and unpack it (338 MB download,
                                                      about 150 MB on disk, outside the repo)
    python scripts/local_postgres.py check            is it there, and does it start?
    python scripts/local_postgres.py run COMMAND ...  run a command with VALO_TEST_DATABASE_URL set to a new, empty server

The tests need none of these after `install`: `pytest --require-postgres` starts a server by itself when
VALO_TEST_DATABASE_URL is not set, and stops it at the end (tests/conftest.py). It listens on 127.0.0.1 only, on a free
port, and its data lives in a temporary folder that goes with it. If the tests are killed, Windows ends the server too.

It is unpacked to ~/.claude/build-kit/tools/postgres-<version>; set VALO_TEST_POSTGRES_HOME to use another folder.
To move to a newer version, change VERSION and SHA256 together. CI does not use this file: it has its own service.
"""

import contextlib
import hashlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
import zipfile
from pathlib import Path, PurePosixPath

VERSION = "18.2"
URL = f"https://get.enterprisedb.com/postgresql/postgresql-{VERSION}-1-windows-x64-binaries.zip"
# EnterpriseDB publishes no checksum. This is the file as downloaded from URL on 2026-12-29.
SHA256 = "92f501a2a2d3282dfe5bbbf8c823c551c4c08949b8db6b7cabe86ce82dad838c"
FOLDERS = ("bin", "lib", "share")  # the rest of the zip is pgAdmin, documentation and headers
NEEDED = ("bin/postgres.exe", "bin/initdb.exe", "bin/pg_ctl.exe", "bin/createdb.exe", "share/postgres.bki")
DATABASE = "valo_local_test"  # tests/_postgres.py only accepts names that end in _test
INSTALL = "python scripts/local_postgres.py install"
START_SECONDS = 60


class PostgresError(Exception):
    """What went wrong, in words for the person running the tests."""


def home() -> Path:
    chosen = os.environ.get("VALO_TEST_POSTGRES_HOME", "").strip()
    return Path(chosen) if chosen else Path.home() / ".claude/build-kit/tools" / f"postgres-{VERSION}"


def installed(folder: Path) -> bool:
    return all((folder / name).is_file() for name in NEEDED)


def wanted(name: str) -> PurePosixPath | None:
    """Where a file of the zip goes, relative to the install folder; None for one that is not needed."""
    parts = PurePosixPath(name).parts
    if name.endswith("/") or len(parts) < 2 or parts[0] != "pgsql" or ".." in parts or ":" in name or "\\" in name:
        return None
    if parts[1] in FOLDERS or (len(parts) == 2 and "license" in parts[1].lower()):
        return PurePosixPath(*parts[1:])
    return None


def unpack(archive: Path, folder: Path, sha256: str = SHA256) -> None:
    """Check the archive's fingerprint, then put its server files in `folder`, whole or not at all."""
    with open(archive, "rb") as f:
        found = hashlib.file_digest(f, "sha256").hexdigest()
    if found != sha256:
        raise PostgresError(f"the download is not the expected file (sha256 {found}, expected {sha256}); nothing was unpacked")
    folder.parent.mkdir(parents=True, exist_ok=True)
    fresh = folder.with_name(f"{folder.name}.{uuid.uuid4().hex[:8]}.new")
    try:
        with zipfile.ZipFile(archive) as z:
            for item in z.infolist():
                target = wanted(item.filename)
                if target is None:
                    continue
                path = fresh / target
                path.parent.mkdir(parents=True, exist_ok=True)
                with z.open(item) as source, open(path, "wb") as out:
                    shutil.copyfileobj(source, out)
        if not installed(fresh):
            raise PostgresError("the archive does not hold a whole Postgres server; nothing was installed")
        if folder.exists():
            raise PostgresError(f"{folder} exists but is not a whole Postgres server: move it away, then install again")
        fresh.rename(folder)
    finally:
        shutil.rmtree(fresh, ignore_errors=True)


def install() -> None:
    folder = home()
    if installed(folder):
        print(f"already installed: {folder}")
        return
    if sys.platform != "win32":
        raise PostgresError("this download is for Windows. Elsewhere, start any Postgres 18 and set VALO_TEST_DATABASE_URL "
                            "to a database whose name ends in _test")
    with tempfile.TemporaryDirectory(prefix="valo-pg-zip-") as temp:
        archive = Path(temp) / "postgres.zip"
        print(f"downloading {URL}", flush=True)
        with urllib.request.urlopen(URL, timeout=60) as reply, open(archive, "wb") as out:
            shutil.copyfileobj(reply, out, 1 << 20)
        unpack(archive, folder)
    print(f"installed: {folder}")


def _hidden() -> dict:
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


def _end_with_us(process):
    """Put a child in a Windows job that ends when this process does, however it ends. Keep the returned handle."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("Basic", Basic), ("Io", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job = kernel32.CreateJobObjectW(None, None)
    limits = Extended()
    limits.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (not job or not kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            or not kernel32.AssignProcessToJobObject(job, int(process._handle))):
        raise ctypes.WinError(ctypes.get_last_error())
    return job


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _clear_old(temp: Path) -> None:
    """Data folders of runs that were killed; a day old, so never one in use by a test run of today."""
    for old in temp.glob("valo-pg-data-*"):
        with contextlib.suppress(OSError):
            if time.time() - old.stat().st_mtime > 86400:
                shutil.rmtree(old, ignore_errors=True)


@contextlib.contextmanager
def server():
    """Start an empty server and give the URL of its database; stop it and remove its data afterwards."""
    folder = home()
    if not installed(folder):
        raise PostgresError(f"Postgres for the tests is not in {folder}. Install it once, from webapp: {INSTALL}")
    _clear_old(Path(tempfile.gettempdir()))
    root = Path(tempfile.mkdtemp(prefix="valo-pg-data-"))
    data, log, process, job = root / "data", root / "server.log", None, None
    tool = lambda name, *args: subprocess.run([str(folder / "bin" / f"{name}.exe"), *map(str, args)], capture_output=True,
                                              text=True, errors="replace", timeout=START_SECONDS, **_hidden())
    try:
        made = tool("initdb", "-D", data, "-U", "postgres", "-E", "UTF8", "--locale=C", "--auth=trust", "--no-sync")
        if made.returncode:
            raise PostgresError(f"initdb failed:\n{made.stdout}{made.stderr}")
        port = _free_port()
        with open(log, "wb") as out:
            # Nothing here has to survive a power cut, so the server never waits for the disk.
            process = subprocess.Popen(
                [str(folder / "bin/postgres.exe"), "-D", str(data), "-p", str(port), "-c", "listen_addresses=127.0.0.1",
                 "-c", "fsync=off", "-c", "synchronous_commit=off", "-c", "full_page_writes=off"],
                stdin=subprocess.DEVNULL, stdout=out, stderr=out, **_hidden())
        job = _end_with_us(process)
        deadline = time.monotonic() + START_SECONDS
        while (tried := tool("createdb", "-h", "127.0.0.1", "-p", port, "-U", "postgres", DATABASE)).returncode:
            if process.poll() is not None or time.monotonic() > deadline:
                raise PostgresError(f"the server did not start:\n{log.read_text(errors='replace')}\n{tried.stderr}")
            time.sleep(0.1)
        yield f"postgresql+psycopg2://postgres@127.0.0.1:{port}/{DATABASE}"
    finally:
        if process is not None:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                tool("pg_ctl", "stop", "-D", data, "-m", "immediate", "-w", "-t", "20")
            if process.poll() is None:
                process.kill()
            process.wait(30)
        if job is not None:
            import ctypes
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(job))
        shutil.rmtree(root, ignore_errors=True)


def main(argv: list[str]) -> int:
    what, rest = (argv[0], argv[1:]) if argv else ("", [])
    try:
        if what == "install" and not rest:
            install()
        elif what == "check" and not rest:
            began = time.monotonic()
            with server():
                print(f"ok: {home()} starts in {time.monotonic() - began:.1f} s")
        elif what == "run" and rest:
            with server() as url:
                return subprocess.run(rest, env={**os.environ, "VALO_TEST_DATABASE_URL": url}).returncode
        else:
            print(__doc__)
            return 2
    except (PostgresError, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
