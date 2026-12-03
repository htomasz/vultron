"""Odporność fetcherów eduVULCAN na nietypowe odpowiedzi API (faza 3 refaktoru).

Dla każdego pola w danych z golden mastera (pierwsze 2 wpisy każdej listy)
podmieniamy wartość na null / liczbę / tekst / listę / obiekt i sprawdzamy:
1. fetcher nie rzuca wyjątku (wyjątek = cała sekcja przepada w tym cyklu),
2. zepsuty pojedynczy wpis nie opróżnia sekcji: reszta wpisów się zapisuje,
3. cała odpowiedź lub lista wpisów w złym typie nie zmienia zapisanych danych
   (sekcja pominięta jak przy błędzie HTTP, a nie potraktowana jak pusta lista).
Poprawne dane pilnuje golden master (tests/test_golden_master.py).

Lista ROBUST rośnie z każdym poprawionym fetcherem. Osiągnięć tu nie ma: pomiar
nie znalazł problemów, a dane testowe mają jeden poprawny wpis (drugi to celowo
nie-obiekt), więc sprawdzenie "reszta wpisów zostaje" nie ma na czym działać.
"""
from __future__ import annotations

import asyncio
import copy
import shutil
import sqlite3

import httpx
import pytest

from conftest import edu_attr, patch_edu
from test_golden_master import (BASE, CALENDAR, KID, PRESCHOOL_API, SCHOOL_API, STUDENT, _FixedDatetime, _Ha,
                                _transport)

BAD = {"null": None, "liczba": 7, "tekst": "x", "lista": [], "obiekt": {}}
WRONG_TYPE = ("liczba", "tekst")   # na pewno nie "brak danych" (null i [] bywają legalnie puste)

# fetcher -> (dane API, endpointy do psucia, tabela wyniku)
ROBUST = {
    "_fetch_przedszkole_plan": (PRESCHOOL_API, ["PlanZajec"], "przedszkole_plan"),
    "_fetch_przedszkole_jadlospis": (PRESCHOOL_API, ["Jadlospis"], "przedszkole_jadlospis"),
    "_fetch_przedszkole_oplaty": (PRESCHOOL_API, ["Oplaty"], "przedszkole_oplaty"),
    "_fetch_przedszkole_nauczyciele": (PRESCHOOL_API, ["Nauczyciele"], "przedszkole_nauczyciele"),
    "_fetch_przedszkole_obecnosc": (PRESCHOOL_API, ["EwidencjaObecnosciTablica", "EwidencjaObecnosci"],
                                    "przedszkole_obecnosc"),
    "_fetch_grades": (SCHOOL_API, ["Oceny?idOkresKlasyfikacyjny=10"], "grades"),
    "_fetch_schedule": (SCHOOL_API, ["PlanZajec", "DniWolne"], "schedule"),
    "_fetch_timetable": (SCHOOL_API, ["SprawdzianyZadaniaDomowe", "SprawdzianSzczegoly"], "timetable"),
    "_fetch_remarks": (SCHOOL_API, ["Uwagi"], "remarks"),
    "_fetch_frequency": (SCHOOL_API, ["Frekwencja", "Przedmioty", "FrekwencjaStatystyki?idPrzedmiot=-1"], "frequency"),
    "_fetch_meetings": (SCHOOL_API, ["Zebrania"], "meetings"),
}


def _paths(value, at=()):
    yield at
    if isinstance(value, dict):
        for k, item in value.items():
            yield from _paths(item, at + (k,))
    elif isinstance(value, list):
        for i, item in enumerate(value[:2]):
            yield from _paths(item, at + (i,))


def _get(value, at):
    for k in at:
        value = value[k]
    return value


def _with(value, at, new):
    if not at:
        return new
    root = copy.deepcopy(value)
    node = root
    for k in at[:-1]:
        node = node[k]
    node[at[-1]] = new
    return root


@pytest.fixture
def run_fetch(v, db, monkeypatch, tmp_path):
    """Uruchamia fetcher na kopii bazy; zwraca (wyjątek, wiersze tabeli)."""
    patch_edu(monkeypatch, v, "datetime", _FixedDatetime)

    async def _no_publish(*args, **kwargs):
        return None
    patch_edu(monkeypatch, v, "publish_sensor", _no_publish)
    template = tmp_path / "pusta.db"
    shutil.copy(v.DB_PATH, template)

    def run(name, api, table, start_from=None, ha=None):
        shutil.copy(start_from or template, v.DB_PATH)
        # Po nazwie, nie po `api is PRESCHOOL_API`: zepsute dane to nowy słownik.
        student = KID if name.startswith("_fetch_przedszkole") else STUDENT

        async def go():
            async with httpx.AsyncClient(transport=_transport(api)) as client:
                args = (client, ha or _Ha(), BASE, student) + ((set(),) if name == "_fetch_schedule" else ())
                await edu_attr(v, name)(*args)
        error = None
        try:
            asyncio.run(go())
        except Exception as e:  # wyjątek to wynik testu, nie błąd uruchomienia
            error = f"{type(e).__name__}: {e}"
        conn = sqlite3.connect(v.DB_PATH)
        try:
            rows = sorted(map(repr, conn.iterdump()))
            rows = [r for r in rows if f'INSERT INTO "{table}"' in r]
        finally:
            conn.close()
        return error, rows
    return run


@pytest.mark.parametrize("name", sorted(ROBUST))
def test_fetcher_survives_malformed_api(name, run_fetch, tmp_path, v):
    api, endpoints, table = ROBUST[name]
    error, good_rows = run_fetch(name, api, table)
    assert error is None and len(good_rows) >= 2, (error, good_rows)
    seeded = tmp_path / "z_danymi.db"
    shutil.copy(v.DB_PATH, seeded)

    problems = []
    for endpoint in endpoints:
        for at in _paths(api[endpoint]):
            entry_level = any(isinstance(k, int) for k in at)
            original = _get(api[endpoint], at)
            container = not at or isinstance(original, (list, dict))
            for label, bad in BAD.items():
                broken = dict(api, **{endpoint: _with(api[endpoint], at, bad)})
                where = f"{endpoint}{''.join(f'[{k}]' for k in at)}={label}"
                error, rows = run_fetch(name, broken, table)
                if error:
                    problems.append(f"wyjątek {where}: {error[:80]}")
                elif entry_level and not rows:
                    problems.append(f"pusta sekcja po złym wpisie {where}")
                if not entry_level and container and label in WRONG_TYPE:
                    error, rows = run_fetch(name, broken, table, start_from=seeded)
                    if not error and rows != good_rows:
                        problems.append(f"zmienione zapisane dane po złej odpowiedzi {where}")
    assert not problems, f"{name}: {len(problems)} problemów\n" + "\n".join(problems)


class _CalendarHa(_Ha):
    """Atrapa HA z podaną odpowiedzią kalendarza."""

    def __init__(self, calendar):
        self.calendar = calendar

    async def get(self, url, **kwargs):
        req = httpx.Request("GET", url)
        if "/calendars/" in url:
            return httpx.Response(200, json=self.calendar, request=req)
        return await super().get(url, **kwargs)


def test_schedule_survives_malformed_calendar(run_fetch, tmp_path, v):
    """Kalendarz HA jest opcjonalny: zła odpowiedź nie może zepsuć planu z Vulcana,
    a zła cała odpowiedź nie może skasować zapisanych własnych zajęć."""
    def split(rows):
        own = [r for r in rows if "VALUES(\\'cal_" in r]   # id własnych zajęć: cal_...
        return [r for r in rows if r not in own], own

    error, good_rows = run_fetch("_fetch_schedule", SCHOOL_API, "schedule")
    vulcan_rows, own_rows = split(good_rows)
    assert error is None and vulcan_rows and own_rows, (error, good_rows)
    seeded = tmp_path / "z_danymi.db"
    shutil.copy(v.DB_PATH, seeded)

    problems = []
    for at in _paths(CALENDAR):
        for label, bad in BAD.items():
            where = f"kalendarz{''.join(f'[{k}]' for k in at)}={label}"
            ha = _CalendarHa(_with(CALENDAR, at, bad))
            error, rows = run_fetch("_fetch_schedule", SCHOOL_API, "schedule", ha=ha)
            if error:
                problems.append(f"wyjątek {where}: {error[:80]}")
                continue
            if split(rows)[0] != vulcan_rows:
                problems.append(f"zmieniony plan z Vulcana po {where}")
            # Zepsuty wpis rodzeństwa (indeks 1) nie może zabrać zajęć ucznia.
            if at[:1] == (1,) and split(rows)[1] != own_rows:
                problems.append(f"zniknęły własne zajęcia ucznia po {where}")
            if not at and label in WRONG_TYPE:
                error, rows = run_fetch("_fetch_schedule", SCHOOL_API, "schedule", start_from=seeded, ha=ha)
                if error or split(rows)[1] != own_rows:
                    problems.append(f"skasowane zapisane własne zajęcia po {where}")
    assert not problems, f"{len(problems)} problemów\n" + "\n".join(problems)
