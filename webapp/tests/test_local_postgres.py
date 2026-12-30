"""scripts/local_postgres.py: the download is checked before it is used, and the server goes when its run does.

The first tests need no Postgres. The last two start the real one where it is installed (CI has its own service).
"""

import hashlib
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from scripts import local_postgres

WEBAPP = Path(__file__).resolve().parents[1]


def archive(path, names):
    with zipfile.ZipFile(path, "w") as z:
        for name in names:
            z.writestr(name, name)
    return hashlib.sha256(path.read_bytes()).hexdigest()


WHOLE = [f"pgsql/{name}" for name in local_postgres.NEEDED]


def test_local_postgres__unpacks_only_the_server_files(tmp_path):
    zipped, folder = tmp_path / "pg.zip", tmp_path / "tools/postgres"
    sha = archive(zipped, [*WHOLE, "pgsql/share/timezonesets/Default", "pgsql/pgAdmin 4/big.dll", "pgsql/doc/a.html"])
    local_postgres.unpack(zipped, folder, sha)
    assert local_postgres.installed(folder)
    assert (folder / "share/timezonesets/Default").is_file()
    assert sorted(p.name for p in folder.iterdir()) == ["bin", "share"]
    assert [p.name for p in folder.parent.iterdir()] == ["postgres"]


def test_local_postgres__refuses_a_download_with_another_fingerprint(tmp_path):
    zipped, folder = tmp_path / "pg.zip", tmp_path / "tools/postgres"
    archive(zipped, WHOLE)
    with pytest.raises(local_postgres.PostgresError, match="not the expected file"):
        local_postgres.unpack(zipped, folder)
    assert not folder.parent.exists()


def test_local_postgres__leaves_nothing_behind_when_the_archive_is_not_whole(tmp_path):
    zipped, folder = tmp_path / "pg.zip", tmp_path / "tools/postgres"
    sha = archive(zipped, WHOLE[:-1])
    with pytest.raises(local_postgres.PostgresError, match="whole Postgres server"):
        local_postgres.unpack(zipped, folder, sha)
    assert list(folder.parent.iterdir()) == []


@pytest.mark.parametrize("name", ["pgsql/bin/../../evil.exe", "other/bin/a.exe", "pgsql/bin/c:evil", "pgsql/bin/"],
                         ids=["parent-folder", "other-root", "drive", "folder"])
def test_local_postgres__ignores_paths_outside_the_server(name):
    assert local_postgres.wanted(name) is None


def test_local_postgres__says_how_to_install_when_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("VALO_TEST_POSTGRES_HOME", str(tmp_path / "none"))
    with pytest.raises(local_postgres.PostgresError, match="local_postgres.py install"):
        with local_postgres.server():
            pytest.fail("no server can start")


def starts_the_real_one(test):
    missing = not local_postgres.installed(local_postgres.home())
    return pytest.mark.slow(pytest.mark.skipif(missing, reason="no local Postgres: local_postgres.py install")(test))


def answers(url):
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import OperationalError
    engine = create_engine(url, connect_args={"connect_timeout": 3})
    try:
        with engine.connect() as conn:
            return conn.execute(text("SHOW server_version_num")).scalar()
    except OperationalError:
        return None
    finally:
        engine.dispose()


@starts_the_real_one
def test_local_postgres__server_and_its_data_go_after_use(tmp_path, monkeypatch):
    monkeypatch.setattr(local_postgres.tempfile, "tempdir", str(tmp_path))
    with local_postgres.server() as url:
        assert answers(url).startswith("18")
    assert answers(url) is None
    assert list(tmp_path.iterdir()) == []


@starts_the_real_one
def test_local_postgres__server_ends_when_its_run_is_killed(tmp_path):
    code = ("import time\nfrom scripts import local_postgres\n"
            "with local_postgres.server() as url:\n    print(url, flush=True)\n    time.sleep(600)\n")
    child = subprocess.Popen([sys.executable, "-c", code], cwd=WEBAPP, stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "TEMP": str(tmp_path), "TMP": str(tmp_path)},
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        url = child.stdout.readline().strip()
        assert answers(url)
    finally:
        child.kill()
        child.wait(30)
        child.stdout.close()
    deadline = time.monotonic() + 30
    while answers(url) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert answers(url) is None
