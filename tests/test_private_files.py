"""Baza i logi zawierają dane dzieci - tylko właściciel może je czytać (0600)."""
import logging
import os
import stat


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def test_db_connect_makes_db_and_wal_private(v, monkeypatch, tmp_path):
    db = tmp_path / "vultron.db"
    db.write_bytes(b"")
    os.chmod(db, 0o644)                       # baza ze starszej wersji
    monkeypatch.setattr(v, "DB_PATH", str(db))
    conn = v.db_connect()
    try:
        conn.execute("CREATE TABLE t (a)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        for suffix in ("", "-wal", "-shm"):
            assert _mode(f"{db}{suffix}") == 0o600, suffix
    finally:
        conn.close()


def test_db_connect_new_db_private(v, monkeypatch, tmp_path):
    db = tmp_path / "nowa.db"
    monkeypatch.setattr(v, "DB_PATH", str(db))
    v.db_connect().close()
    assert _mode(db) == 0o600


def test_log_files_private_after_rotation(v, tmp_path):
    path = tmp_path / "vultron.log"
    path.write_text("stary\n", encoding="utf-8")
    os.chmod(path, 0o644)                     # log ze starszej wersji
    h = v._PrivateRotatingFileHandler(str(path), maxBytes=50, backupCount=2)
    try:
        log = logging.getLogger("test_private_log")
        log.propagate = False
        log.addHandler(h)
        for _ in range(10):
            log.warning("x" * 30)
        log.removeHandler(h)
    finally:
        h.close()
    files = sorted(os.listdir(tmp_path))
    assert files == ["vultron.log", "vultron.log.1", "vultron.log.2"]
    assert all(_mode(tmp_path / f) == 0o600 for f in files)
