"""Faza 5 (opcja): szczegóły terminarza tylko dla nowych lub zmienionych wpisów.

Pamięć w procesie (bez zmiany schematu bazy): wpis z niezmienionymi danymi
z listy i szczegółami młodszymi niż TIMETABLE_DETAILS_MAX_AGE nie robi zapytania.
"""
import asyncio
import copy

import httpx

import edu_school
from conftest import patch_edu
from test_golden_master import BASE, SCHOOL_API, STUDENT, _FixedDatetime, _Ha, _response, _route

DETAILS = ("SprawdzianSzczegoly", "ZadanieDomoweSzczegoly")


def _run(v, api) -> int:
    """Jeden przebieg _fetch_timetable; zwraca liczbę zapytań o szczegóły."""
    seen = []

    def handler(r):
        endpoint = str(r.url).split("?")[0].rsplit("/api/", 1)[-1]
        seen.append(endpoint)
        return _response(_route(api, str(r.url).split("?")[0], dict(r.url.params)), r)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await edu_school._fetch_timetable(client, _Ha(), BASE, STUDENT)
    asyncio.run(go())
    return sum(e in DETAILS for e in seen)


def _rows(db):
    return sorted(db.execute("SELECT * FROM timetable").fetchall())


def test_unchanged_entries_skip_details(v, db, published, monkeypatch):
    patch_edu(monkeypatch, v, "datetime", _FixedDatetime)
    assert _run(v, SCHOOL_API) == 2          # pierwszy cykl: wszystko
    first = _rows(db)
    assert _run(v, SCHOOL_API) == 0          # bez zmian: bez zapytań
    assert _rows(db) == first                # i te same dane w bazie


def test_changed_entry_fetches_again(v, db, published, monkeypatch):
    patch_edu(monkeypatch, v, "datetime", _FixedDatetime)
    _run(v, SCHOOL_API)
    api = copy.deepcopy(SCHOOL_API)
    api["SprawdzianyZadaniaDomowe"][0]["przedmiotNazwa"] = "Fizyka"
    assert _run(v, api) == 1                 # tylko zmieniony wpis


def test_details_refresh_after_max_age(v, db, published, monkeypatch):
    patch_edu(monkeypatch, v, "datetime", _FixedDatetime)
    now = [1000.0]
    monkeypatch.setattr(edu_school, "_clock", lambda: now[0])
    _run(v, SCHOOL_API)
    now[0] += edu_school.TIMETABLE_DETAILS_MAX_AGE - 1
    assert _run(v, SCHOOL_API) == 0
    now[0] += 2
    assert _run(v, SCHOOL_API) == 2          # po czasie: świeże opisy


def test_failed_details_are_not_cached(v, db, published, monkeypatch):
    patch_edu(monkeypatch, v, "datetime", _FixedDatetime)
    api = copy.deepcopy(SCHOOL_API)
    api["SprawdzianSzczegoly"] = (500, {})
    assert _run(v, api) == 2
    assert _run(v, SCHOOL_API) == 1          # nieudane szczegóły: próba w następnym cyklu
