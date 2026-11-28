"""Wspólne fikstury testów vultron.py (eduVULCAN): moduł pod testem, baza, publikacja.

vultron.py przy imporcie czyta /data/options.json, pisze log do /data i wymaga
tokena HA. W CI plik przygotowuje gdansk-tests.yml, lokalnie scripts/ci-local.sh.
Testy NIGDY nie zapisują /data/options.json."""
import importlib.util
import os
import sqlite3
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "vultron" / "vultron.py"
# Jak `python vultron.py`: katalog skryptu w sys.path, też dla `import edu_*` w testach.
if str(SRC.parent) not in sys.path:
    sys.path.insert(0, str(SRC.parent))


@pytest.fixture(scope="module")
def v():
    if not (os.path.isfile("/data/options.json") and os.access("/data", os.W_OK)):
        msg = "brak /data/options.json lub /data niezapisywalne (CI: krok w gdansk-tests.yml)"
        if os.getenv("GITHUB_ACTIONS"):
            pytest.fail(msg)
        pytest.skip(msg)
    env = {"HA_TOKEN": "test-token", "HA_URL": "http://127.0.0.1:9/api",
           "HA_WS_URL": "ws://127.0.0.1:9/api/websocket"}
    saved = {k: os.environ.get(k) for k in [*env, "SUPERVISOR_TOKEN"]}
    os.environ.update(env)
    os.environ.pop("SUPERVISOR_TOKEN", None)
    # Jak `python vultron.py`: katalog skryptu w sys.path (edu_util, hebe, gdansk).
    if str(SRC.parent) not in sys.path:
        sys.path.insert(0, str(SRC.parent))
    try:
        spec = importlib.util.spec_from_file_location("vultron_under_test", SRC)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        for k, val in saved.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val
    mod._edu_bind()   # jak main_loop (część eduVULCAN)
    return mod


# Moduły z kodem przeniesionym z vultron.py (faza 4). Każdy ma własne nazwy
# (datetime, publish_sensor, funkcje importowane), więc podmiana tylko w
# vultron.py ich nie dotyczy. EDU_FETCH_MODULES: moduły z init()/_DEPS.
EDU_FETCH_MODULES = ("edu_preschool", "edu_school", "edu_messages", "edu_auth", "edu_mobile", "edu_loop")
EDU_MODULES = EDU_FETCH_MODULES


@pytest.fixture(autouse=True)
def _fresh_timetable_details():
    """Pamięć szczegółów terminarza (edu_school) od zera w każdym teście."""
    import edu_school
    edu_school._timetable_details.clear()
    yield
    edu_school._timetable_details.clear()


def patch_edu(monkeypatch, v, name, value):
    """monkeypatch.setattr na vultron.py i na każdym module edu_*, który ma tę nazwę."""
    targets = [m for m in (v, *(sys.modules[n] for n in EDU_MODULES)) if hasattr(m, name)]
    assert targets, f"nigdzie nie ma {name}"
    for mod in targets:
        monkeypatch.setattr(mod, name, value)


def edu_attr(v, name):
    """Funkcja z vultron.py albo z modułu edu_*, do którego trafiła."""
    for mod in (v, *(sys.modules[n] for n in EDU_MODULES)):
        if hasattr(mod, name):
            return getattr(mod, name)
    raise AttributeError(name)


@pytest.fixture
def db(v, tmp_path, monkeypatch):
    """Świeża baza z pełnym schematem; DB_PATH modułu wskazuje na nią."""
    path = str(tmp_path / "vultron.db")
    monkeypatch.setattr(v, "DB_PATH", path)
    monkeypatch.setattr(v, "_cache_conn", None)
    conn = sqlite3.connect(path)
    v.db_init(conn)
    conn.commit()
    yield conn
    conn.close()
    if v._cache_conn is not None:
        v._cache_conn.close()


@pytest.fixture
def published(v, monkeypatch, db):
    out = {}

    async def fake_publish(ha, entity, state, name, attrs):
        out[entity] = (state, attrs)
    patch_edu(monkeypatch, v, "publish_sensor", fake_publish)
    return out


@pytest.fixture(scope="module")
def eu():
    """Czyste funkcje eduVULCAN (vultron/edu_util.py); bez /data i bez importu vultron.py."""
    if str(SRC.parent) not in sys.path:
        sys.path.insert(0, str(SRC.parent))
    import edu_util
    return edu_util


@pytest.fixture(scope="module")
def edb():
    """Warstwa bazy eduVULCAN (vultron/edu_db.py); bez importu vultron.py."""
    if str(SRC.parent) not in sys.path:
        sys.path.insert(0, str(SRC.parent))
    import edu_db
    return edu_db
