"""Diagnoza: ta sama wiadomość (apiGlobalKey) w skrzynkach rodzeństwa.

Klucz tabeli to samo `key`, więc druga kopia nadpisałaby pierwszą. Nie wiemy,
czy eduVULCAN tak robi - Vultron ma to zgłosić w logu (bez kluczy i nazwisk)."""
import logging

import httpx
import pytest

import edu_messages
from conftest import patch_edu

JAN = {"slug": "jan_kowalski", "key": "k1", "uczen": "Jan Kowalski", "idDziennik": 1,
       "city": "warszawa", "domain": "eduvulcan.pl", "globalKeySkrzynka": "box-1"}
ANNA = {"slug": "anna_kowalska", "key": "k2", "uczen": "Anna Kowalska", "idDziennik": 2,
        "city": "warszawa", "domain": "eduvulcan.pl", "globalKeySkrzynka": "box-2"}


def _msg(key):
    return {"apiGlobalKey": key, "data": "2026-11-20T10:00:00", "korespondenci": "Sekretariat",
            "temat": "Zebranie", "przeczytana": False}


def _session(boxes):
    def handler(req):
        if req.url.path.endswith("/OdebraneSkrzynka"):
            return httpx.Response(200, json=boxes[req.url.params["globalKeySkrzynka"]])
        return httpx.Response(200, json={"tresc": "Treść testowa"})
    return lambda: httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def run(v, db, monkeypatch, caplog):
    patch_edu(monkeypatch, v, "publish_sensor_sync", lambda *a, **k: None)
    caplog.set_level(logging.WARNING, logger="Vultron")

    def go(boxes, students=(JAN, ANNA)):
        caplog.clear()
        edu_messages.run_messages_sync(list(students), _session(boxes))
        return [r.getMessage() for r in caplog.records if "ten sam klucz" in r.getMessage()]
    return go


def test_shared_key_reported_without_keys_or_names(run):
    boxes = {"box-1": [_msg("wspolna"), _msg("tylko-jan")], "box-2": [_msg("wspolna")]}
    first = run(boxes)                    # obie kopie w jednym cyklu
    second = run(boxes)                   # kolejny cykl: kopia w bazie u drugiego ucznia
    for lines in (first, second):
        assert len(lines) == 1 and lines[0].startswith("[MESS] 1 ")
        assert not any(s in lines[0] for s in ("wspolna", "Jan", "Anna", "kowalsk", "box-"))


def test_no_report_for_separate_keys(run):
    boxes = {"box-1": [_msg("a1")], "box-2": [_msg("b1")]}
    assert run(boxes) == [] and run(boxes) == []


def test_preschool_shared_key_reported(v, db, monkeypatch, caplog):
    patch_edu(monkeypatch, v, "publish_sensor_sync", lambda *a, **k: None)
    caplog.set_level(logging.WARNING, logger="Vultron")
    boxes = {"box-1": [_msg("wspolna")], "box-2": [_msg("wspolna")]}
    patch_edu(monkeypatch, v, "_build_wiadomosci_session", lambda *a: _session(boxes)())
    edu_messages._fetch_przedszkole_wiadomosci(JAN)
    assert not [r for r in caplog.records if "ten sam klucz" in r.getMessage()]
    edu_messages._fetch_przedszkole_wiadomosci(ANNA)
    lines = [r.getMessage() for r in caplog.records if "ten sam klucz" in r.getMessage()]
    assert len(lines) == 1 and "wspolna" not in lines[0] and "Anna" not in lines[0]
