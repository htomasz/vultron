"""Testy czystych funkcji vultron.py (eduVULCAN): przycinanie atrybutów, daty,
kasowanie wpisów usuniętych w dzienniku, retencja, czyszczenie HTML.

vultron.py przy imporcie czyta /data/options.json, pisze log do /data i wymaga
tokena HA. W CI plik przygotowuje gdansk-tests.yml. Testy NIGDY nie zapisują
/data/options.json (w prawdziwym kontenerze to konfiguracja użytkownika), a
każdy test bazy działa na własnym pliku tymczasowym (podmieniony DB_PATH)."""
import asyncio
import base64
import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import edu_auth
import edu_loop
import edu_messages
import edu_mobile
import edu_preschool
import edu_school
import edu_util
from conftest import edu_attr, patch_edu

SRC = Path(__file__).resolve().parents[1] / "vultron" / "vultron.py"


# Stałe zapytania (bez SQL sklejanego w locie, żeby skanery nie wymagały wyjątków).
_INSERT_SQL = {
    "remarks": "INSERT INTO remarks VALUES (?,?,?,?,?,?,?,?)",
    "messages": "INSERT INTO messages VALUES (?,?,?,?,?,?,?)",
    "achievements": "INSERT INTO achievements VALUES (?,?,?)",
    "grades": "INSERT INTO grades VALUES (?,?,?,?,?,?,?)",
}


def _insert(conn, table, values_by_col):
    cols = [r[0] for r in conn.execute("SELECT name FROM pragma_table_info(?)", (table,))]
    sql = _INSERT_SQL[table]
    assert sql.count("?") == len(cols), f"schemat {table} się zmienił: {cols}"
    conn.execute(sql, [values_by_col.get(c, "x") for c in cols])


# ── proste funkcje pomocnicze ──────────────────────────────────────────────

def test_slugify(v):
    assert edu_util.slugify("Zażółć Gęślą Jaźń") == "zazolc_gesla_jazn"
    assert edu_util.slugify("  Jan-Kowalski 2b ") == "jan_kowalski_2b"
    assert edu_util.slugify("") == "unknown"
    assert edu_util.slugify(None) == "unknown"


def test_safe_int(eu):
    assert eu._safe_int("5") == 5
    assert eu._safe_int(None) == 0
    assert eu._safe_int("abc") == 0
    assert eu._safe_int(None, default=-1) == -1


@pytest.mark.parametrize("raw, expected", [
    ("2026-09-09", "2026-09-09"),
    ("2026-10-29T07:38:50.85+01:00", "2026-10-29"),
    ("9.9.2026", "2026-09-09"),
    ("09.09.26", "2026-09-09"),
    ("29.02.2024", "2024-02-29"),
    ("29.02.2025", None),      # nie ma takiego dnia
    ("2026-13-45", None),      # niepoprawna kalendarzowo
    ("09.09.", None),          # brak roku - nie zgadujemy
    ("zła data", None),
    ("", None),
    (None, None),
    (20260909, None),
])
def test_normalize_date_prefix(v, raw, expected):
    assert edu_util._normalize_date_prefix(raw) == expected


def test_min_api_date(eu):
    items = [{"data": "2026-11-05T10:00"}, {"data": "3.11.2026"}, {"data": None},
             {"data": "śmieci"}, "nie-słownik"]
    assert eu._min_api_date(items, "data") == "2026-11-03"
    assert eu._min_api_date([{"data": None}], "data") is None
    assert eu._min_api_date([], "data") is None


def test_date_or_empty(eu):
    assert eu._date_or_empty("2026-11-05T10:00:00") == "2026-11-05"
    assert eu._date_or_empty("5.11.2026") == "5.11.2026"
    assert eu._date_or_empty("<b>x</b>") == ""
    assert eu._date_or_empty(None) == ""


def test_clean_text(eu):
    assert eu.clean_text("a\nb\r") == "a b"
    assert eu.clean_text("x" * 300) == "x" * 197 + "..."
    assert eu.clean_text(None) == ""


def test_clean_html_text_and_unsafe_links(v):
    out = edu_util.clean_html("<p>Pierwszy</p><p>Drugi</p>")
    assert "Pierwszy" in out and "Drugi" in out and "\n" in out
    out = edu_util.clean_html('<a href="javascript:alert(1)">klik</a> <img src="data:image/png;base64,AAA">')
    assert "klik" in out
    assert "javascript:" not in out and "data:" not in out
    out = edu_util.clean_html('<a href="https://example.com/x">link</a>')
    assert "https://example.com/x" in out
    assert edu_util.clean_html("") == "Brak opisu"
    assert edu_util.clean_html("<p> </p>") == "Brak opisu"


# ── limity rozmiaru atrybutów HA ───────────────────────────────────────────

def _size(obj):
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def test_fit_attr_list_small_list_unchanged(eu):
    items = [{"id": i, "t": "krótko"} for i in range(5)]
    kept, skipped = eu._fit_attr_list(items)
    assert kept == items and skipped == 0


def test_fit_attr_list_keeps_order_and_limit(eu):
    items = [{"id": i, "t": "ż" * 500} for i in range(60)]
    kept, skipped = eu._fit_attr_list(items)
    assert kept == items[:len(kept)]          # obcina od końca (najmniej ważne)
    assert skipped == len(items) - len(kept) > 0
    assert _size(kept) <= eu.ATTR_LIST_MAX_BYTES


def _msgs(n_unread):
    body = ("Zażółć gęślą jaźń " * 120)[:1997] + "..."
    return [{"data": f"2026-11-{10 - i:02d} 08:00", "nadawca": "N", "temat": f"T{i}",
             "tresc": body if i < n_unread else "", "przeczytana": i >= n_unread}
            for i in range(10)]


def _headers(msgs):
    return [(m["data"], m["nadawca"], m["temat"], m["przeczytana"]) for m in msgs]


def test_fit_messages_small_inbox_unchanged(v):
    msgs = _msgs(2)
    kept, cut = edu_util._fit_messages(json.loads(json.dumps(msgs)))
    assert kept == msgs and cut == 0


def test_fit_messages_clears_oldest_bodies_keeps_headers(eu):
    msgs = _msgs(10)
    kept, cut = eu._fit_messages(json.loads(json.dumps(msgs)))
    assert len(kept) == 10
    assert _size(kept) <= eu.ATTR_LIST_MAX_BYTES
    # Nagłówki bez zmian (po nich automatyzacje wykrywają nowe wiadomości).
    assert _headers(kept) == _headers(msgs)
    # Czyszczone od najstarszych: najpierw pełne treści, potem puste.
    has_body = [bool(m["tresc"]) for m in kept]
    assert has_body == sorted(has_body, reverse=True)
    assert cut == has_body.count(False) > 0 and has_body[0]


# ── kasowanie wpisów usuniętych w dzienniku ────────────────────────────────

def test_delete_missing(edb, db):
    for slug in ("jan", "ola"):
        for rid, d in [("r1", "2026-10-01"), ("r2", "2026-10-15"), ("r3", "2026-09-01"),
                       ("r4", "zła data"), ("r5", "2026-11-20")]:
            _insert(db, "remarks", {"remark_id": f"{slug}{rid}", "student_slug": slug, "data": d})
    db.commit()
    cur = db.cursor()
    # API zwróciło tylko r1 w zakresie 2026-10-01..2026-10-31.
    n = edb._delete_missing(cur, "remarks", "remark_id", "jan", {"janr1"}, "2026-10-01", "2026-10-31")
    db.commit()
    assert n == 1
    left = {r[0] for r in db.execute("SELECT remark_id FROM remarks WHERE student_slug='jan'")}
    # r2 skasowana; r3/r5 poza zakresem dat i r4 (nierozpoznana data) zostają.
    assert left == {"janr1", "janr3", "janr4", "janr5"}
    assert db.execute("SELECT COUNT(*) FROM remarks WHERE student_slug='ola'").fetchone()[0] == 5


def test_delete_missing_unknown_table(edb, db):
    with pytest.raises(KeyError):
        edb._delete_missing(db.cursor(), "grades", "id", "jan", set())


# ── retencja ───────────────────────────────────────────────────────────────

def test_prune_old_data(v, db):
    # Lokalna data, jak w _prune_old_data (astimezone: ta sama data, ale ze strefą).
    now = datetime.now().astimezone()
    old = (now - timedelta(days=edu_loop.RETENTION_DAYS + 30)).strftime("%Y-%m-%d")
    new = (now - timedelta(days=10)).strftime("%Y-%m-%d")
    y, m, d = old.split("-")
    old_dotted = f"{d}.{m}.{y}"
    for i, d in enumerate([old, new, old_dotted, "zła data"]):
        _insert(db, "remarks", {"remark_id": f"r{i}", "student_slug": "jan", "data": d})
        _insert(db, "messages", {"key": f"m{i}", "student_slug": "jan", "data": d + "T08:00:00"})
    _insert(db, "achievements", {"achievement_id": "a1", "student_slug": "jan"})
    _insert(db, "grades", {"student_slug": "jan", "data": old})   # grades: retencja pomija
    db.commit()
    grades_before = db.execute("SELECT COUNT(*) FROM grades").fetchone()[0]

    edu_loop._prune_old_data()

    remarks = {r[0] for r in db.execute("SELECT remark_id FROM remarks")}
    assert remarks == {"r1", "r3"}            # stare (ISO i kropkowe) skasowane, nierozpoznana zostaje
    messages = {r[0] for r in db.execute("SELECT key FROM messages")}
    assert messages == {"m1", "m3"}
    assert db.execute("SELECT COUNT(*) FROM achievements").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM grades").fetchone()[0] == grades_before


# ── fetchery na nietypowych danych z API (null, zły typ) ───────────────────
# Atrapa klienta zwraca odpowiedź po fragmencie adresu; publish_sensor jest
# przechwycony, więc nic nie wychodzi do HA.


class _Res:
    def __init__(self, data, status=200):
        self._data, self.status_code, self.text = data, status, json.dumps(data)

    def json(self):
        return self._data


class _Client:
    def __init__(self, routes):
        self.routes = routes

    async def get(self, url, params=None, **kwargs):
        for part, data in self.routes.items():
            if part in url:
                return data if isinstance(data, _Res) else _Res(data)
        return _Res({}, 404)


STUDENT = {"slug": "jan", "key": "k", "uczen": "Jan Kowalski", "idDziennik": 1}


def _today_iso():
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def test_schedule_null_hours_skip_only_that_lesson(v, published):
    day = _today_iso() + "T00:00:00"
    lessons = [
        {"data": day, "godzinaOd": None, "godzinaDo": day[:11] + "08:45:00", "przedmiot": "Zły"},
        {"data": day, "godzinaOd": day[:11] + "09:00:00", "godzinaDo": None, "przedmiot": "Zły2"},
        {"data": day, "godzinaOd": day[:11] + "10:00:00", "godzinaDo": day[:11] + "10:45:00",
         "przedmiot": "Matematyka", "prowadzacy": "N", "sala": "1"},
    ]
    free = [{"dataOd": day, "dataDo": day, "nazwa": "Wolne bez jednostek",
             "wszystkieSkladowe": False, "jednostkiSkladowe": None},
            {"dataOd": day, "dataDo": day, "nazwa": "Wolne dla wszystkich",
             "wszystkieSkladowe": True, "jednostkiSkladowe": None}]
    client = _Client({"/api/PlanZajec": lessons, "/api/DniWolne": free})
    asyncio.run(edu_school._fetch_schedule(client, _Client({}), "https://x", STUDENT))
    _, attrs = published["sensor.vultron_plan_jan_curr"]
    assert [lekcja["p"] for lekcja in attrs["lekcje"]] == ["Matematyka"]
    assert [d["n"] for d in attrs["dni_wolne"]] == ["Wolne dla wszystkich"]


def test_preschool_plan_null_hours_skip_only_that_entry(v, published):
    day = _today_iso() + "T00:00:00"
    zajecia = [{"data": day, "godzinaOd": None, "godzinaDo": None, "przedmiot": "Zły"},
               {"data": day, "godzinaOd": day[:11] + "08:00:00", "godzinaDo": day[:11] + "09:00:00",
                "przedmiot": "Rytmika", "prowadzacy": "N"}]
    asyncio.run(edu_preschool._fetch_przedszkole_plan(_Client({"/api/PlanZajec": zajecia}), None, "https://x", STUDENT))
    _, attrs = published["sensor.vultron_przedszkole_plan_jan_curr"]
    assert [z["z"] for z in attrs["zajecia"]] == ["Rytmika"]


def test_achievements_unexpected_shapes(v, published):
    asyncio.run(edu_school._fetch_achievements(_Client({"/api/Osiagniecia": {"blad": "x"}}), None, "https://x", STUDENT))
    assert "sensor.vultron_osiagniecia_jan" not in published   # nie lista: bez publikacji, bez wyjątku
    items = ["tekst", None, {"id": 7, "tresc": "Konkurs"}]
    asyncio.run(edu_school._fetch_achievements(_Client({"/api/Osiagniecia": items}), None, "https://x", STUDENT))
    state, attrs = published["sensor.vultron_osiagniecia_jan"]
    assert state == 1 and attrs["osiagniecia"] == [{"id": "7", "tresc": "Konkurs"}]


def test_menu_without_preschool_diet_is_logged(v, published, caplog):
    day = _today_iso() + "T00:00:00"
    menu = [{"id": 1, "data": day, "dieta": "Dzieci szkoła", "posilki": [{"nazwa": "Obiad"}]}]
    with caplog.at_level("INFO", logger=v.logger.name):
        asyncio.run(edu_preschool._fetch_przedszkole_jadlospis(_Client({"/api/Jadlospis": menu}), None, "https://x", STUDENT))
    assert "dzieci szkoła" in caplog.text
    state, attrs = published["sensor.vultron_przedszkole_jadlospis_jan"]
    assert state == 0 and attrs["dni"] == {}


def test_menu_with_preschool_diet_not_logged(v, published, caplog):
    day = _today_iso() + "T00:00:00"
    menu = [{"id": 1, "data": day, "dieta": "Dzieci przedszkole", "posilki": [{"nazwa": "Obiad"}]},
            {"id": 2, "data": day, "dieta": "Dzieci szkoła", "posilki": [{"nazwa": "Obiad2"}]}]
    with caplog.at_level("INFO", logger=v.logger.name):
        asyncio.run(edu_preschool._fetch_przedszkole_jadlospis(_Client({"/api/Jadlospis": menu}), None, "https://x", STUDENT))
    assert "żadna dieta" not in caplog.text
    state, attrs = published["sensor.vultron_przedszkole_jadlospis_jan"]
    assert state == 1 and [p["nazwa"] for p in attrs["dni"][_today_iso()]] == ["Obiad"]


# ── terminarz: błąd szczegółów nie nadpisuje zapisanego wpisu ─────────────


class _Raise:
    """Trasa atrapy, która zamiast odpowiedzi rzuca błąd sieci."""


class _FlakyClient(_Client):
    async def get(self, url, params=None, **kwargs):
        for part, data in self.routes.items():
            if part in url and isinstance(data, _Raise):
                raise httpx.ConnectError("brak sieci")
        return await super().get(url, params, **kwargs)



def _timetable_run(v, published, details):
    day = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%dT00:00:00")
    lista = [{"id": 11, "typ": 1, "data": day, "przedmiotNazwa": "Fizyka", "nauczycielImieNazwisko": "Anna Nowak"}]
    client = _FlakyClient({"/api/SprawdzianyZadaniaDomowe": lista, "/api/SprawdzianSzczegoly": details})
    asyncio.run(edu_school._fetch_timetable(client, None, "https://x", STUDENT))
    return published["sensor.vultron_terminarz_jan"][1]["lista"]


def test_timetable_detail_error_keeps_saved_entry(v, published, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(edu_school, "_clock", lambda: now[0])
    ok = {"opis": "Dział 3: Ruch", "przedmiotNazwa": "Fizyka", "nauczycielImieNazwisko": "Anna Nowak"}
    assert [w["opis"] for w in _timetable_run(v, published, ok)] == ["Dział 3: Ruch"]
    # Odpowiedź inna niż 200 i błąd sieci (np. po restarcie, pusta pamięć szczegółów):
    # wpis zostaje z pełnym opisem z bazy.
    for err in (_Res({}, 500), _Raise()):
        edu_school._timetable_details.clear()
        assert [w["opis"] for w in _timetable_run(v, published, err)] == ["Dział 3: Ruch"]
    # Szczegóły znów działają, nauczyciel zmienił sam opis (lista bez zmian):
    # zmiana trafia do encji najpóźniej po TIMETABLE_DETAILS_MAX_AGE (faza 5).
    ok2 = dict(ok, opis="Dział 3 i 4")
    assert [w["opis"] for w in _timetable_run(v, published, ok2)] == ["Dział 3 i 4"]   # pamięć pusta po błędach
    ok3 = dict(ok, opis="Dział 5")
    assert [w["opis"] for w in _timetable_run(v, published, ok3)] == ["Dział 3 i 4"]   # w pamięci < 6 h
    now[0] += edu_school.TIMETABLE_DETAILS_MAX_AGE
    assert [w["opis"] for w in _timetable_run(v, published, ok3)] == ["Dział 5"]


def test_timetable_new_entry_without_details_still_listed(v, published):
    # Nowy wpis bez szczegółów pojawia się od razu (z danych listy), a pełny opis
    # dochodzi, gdy szczegóły się pobiorą.
    assert [(w["przedmiot"], w["opis"]) for w in _timetable_run(v, published, _Raise())] == [("Fizyka", "Brak opisu")]
    ok = {"opis": "Dział 3: Ruch"}
    assert [w["opis"] for w in _timetable_run(v, published, ok)] == ["Dział 3: Ruch"]


# ── GPE: odrzucone logowanie (Docker nie może logować się w kółko) ──

def test_gpe_grade_publication_retries_failed_batch_without_repeating_accepted_writes(v, monkeypatch):
    monkeypatch.syspath_prepend(str(SRC.parent))
    from gdansk import GradePublication, Reading

    entity = "sensor.test_gpe_grades"
    page = entity + "_page_1"
    subjects = [{"przedmiot": "Test", "oceny": [{"w": "5"}, {"w": "4"}]}]
    publication = GradePublication([
        Reading(page, 1, "Test page", {}),
        Reading(entity, 2, "Test grades", {"nowe_oceny": [{"w": "5"}]}),
        Reading(entity, 2, "Test grades", {"nowe_oceny": [{"w": "4"}]}),
    ], subjects)
    pending = {entity: publication}
    history = {entity: ([], False)}
    requests = []
    cached = []
    errors = []

    def handler(request):
        attrs = json.loads(request.content)["attributes"]
        requests.append((request.url.path.rsplit("/", 1)[-1], attrs.get("nowe_oceny")))
        return httpx.Response(503 if len(requests) == 3 else 200)

    monkeypatch.setattr(v, "_sent_hashes", {})
    monkeypatch.setattr(v, "_save_to_cache", lambda entity, state, attrs: cached.append(attrs.get("nowe_oceny")))

    async def verify():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as ha:
            await v.publish_gdansk_grades(ha, pending, history, errors, asyncio.Event())
            assert publication.next_reading == 2 and history == {entity: ([], False)}
            assert cached == [None, [{"w": "5"}]] and errors
            await v.publish_gdansk_grades(ha, pending, history, [], asyncio.Event())

    asyncio.run(verify())
    assert requests == [(page, None), (entity, [{"w": "5"}]), (entity, [{"w": "4"}]), (entity, [{"w": "4"}])]
    assert history == {entity: (subjects, False)} and pending == {}


def _run_gpe_loop(v, monkeypatch, published, *, is_addon, outcomes, expect_calls):
    """Uruchamia gdansk_main_loop z podmienionym logowaniem GPE. outcomes:
    kolejne wyniki authenticate() ("auth" = AuthenticationError, "ok" = sukces).
    Zwraca (liczba wywołań authenticate, czy pętla skończyła się sama)."""
    monkeypatch.syspath_prepend(str(SRC.parent))
    import gdansk
    real_asyncio = asyncio
    events = []
    calls = []

    def fake_auth(config, driver_factory, cleanup):
        calls.append(1)
        if outcomes[len(calls) - 1] == "auth":
            raise gdansk.AuthenticationError("Logowanie GPE nie powiodło się.")
        return [], None

    class _Event(real_asyncio.Event):
        def __init__(self):
            super().__init__()
            events.append(self)

    async def fake_wait_for(aw, timeout):
        # Odliczanie przerwy między cyklami (timeout=10) bez czekania 40-60 min.
        if timeout == 10:
            aw.close()
            await real_asyncio.sleep(0)
            if events and events[0].is_set():
                return None
            raise real_asyncio.TimeoutError
        return await real_asyncio.wait_for(aw, timeout)

    proxy = SimpleNamespace(Event=_Event, wait_for=fake_wait_for, to_thread=real_asyncio.to_thread,
                            get_running_loop=real_asyncio.get_running_loop,
                            TimeoutError=real_asyncio.TimeoutError)

    async def anoop(*a, **k):
        return None

    monkeypatch.setattr(gdansk, "authenticate", fake_auth)
    monkeypatch.setattr(gdansk, "snapshot", lambda modules, messages, config, **kwargs: ([], [], []))
    # Pętla GPE jest w vultron.py: podmiana tylko tam.
    monkeypatch.setattr(v, "_kanal_stop", v.threading.Event())
    monkeypatch.setattr(v.GdanskMessageChannel, "_delete_response", lambda self: True)
    monkeypatch.setattr(v, "start_message_channel", lambda handler: None)
    monkeypatch.setattr(v, "asyncio", proxy)
    monkeypatch.setattr(v, "IS_ADDON", is_addon)
    monkeypatch.setattr(v, "_test_mode", True)
    for name in ("_become_child_subreaper", "_log_timezone_info", "copy_resources", "run_setup_ui"):
        monkeypatch.setattr(v, name, lambda *a, **k: None)
    for name in ("restore_entities_from_cache", "_run_size_monitor", "check_and_restore"):
        monkeypatch.setattr(v, name, anoop)

    async def ha_ready(*a, **k):
        return True
    monkeypatch.setattr(v, "wait_for_ha_api", ha_ready)

    async def scenario():
        task = real_asyncio.create_task(v.gdansk_main_loop())
        for _ in range(300):
            await real_asyncio.sleep(0.01)
            if task.done() or len(calls) >= expect_calls:
                break
        await real_asyncio.sleep(0.2)   # czas na ewentualną kolejną (błędną) próbę
        finished = task.done()
        if not finished:
            events[0].set()             # SIGTERM / docker compose restart
            await real_asyncio.wait_for(task, 5)
        return len(calls), finished

    return real_asyncio.run(scenario())


def test_gpe_addon_stops_after_first_rejection(v, monkeypatch, published):
    # Dodatek HA: bez zmian - pierwsze odrzucenie kończy pętlę (Supervisor nie restartuje).
    n, finished = _run_gpe_loop(v, monkeypatch, published, is_addon=True,
                                outcomes=["auth"] * 5, expect_calls=1)
    assert (n, finished) == (1, True)
    assert published["sensor.vultron_gdansk_status"][0] == "authentication_error"


def test_gpe_docker_waits_after_two_rejections(v, monkeypatch, published):
    # Docker: druga próba w następnym cyklu, potem czekanie na SIGTERM zamiast
    # wyjścia z procesu (restart: unless-stopped logowałby złym hasłem w kółko).
    n, finished = _run_gpe_loop(v, monkeypatch, published, is_addon=False,
                                outcomes=["auth"] * 5, expect_calls=2)
    assert (n, finished) == (2, False)
    assert published["sensor.vultron_gdansk_status"][0] == "authentication_error"


def test_gpe_docker_success_resets_rejection_counter(v, monkeypatch, published):
    # Udane logowanie pomiędzy zeruje licznik: pojedynczy błąd nie zatrzymuje kontenera.
    n, finished = _run_gpe_loop(v, monkeypatch, published, is_addon=False,
                                outcomes=["auth", "ok", "auth", "auth", "auth"], expect_calls=4)
    assert (n, finished) == (4, False)


def test_ha_restart_republishes_entity_missing_from_cache(v, db, monkeypatch):
    # Encja bez zmian przez HA_CACHE_RETENTION_DAYS znika z ha_cache. Po restarcie HA
    # nie ma jej czym odtworzyć, więc następny cykl musi ją opublikować mimo
    # niezmienionych danych (wcześniej blokował to zapamiętany hash).
    posts = []

    class _Resp:
        def __init__(self, code):
            self.status_code = code
            self.text = ""

    class _HA:
        async def post(self, url, **kwargs):
            posts.append(url.rsplit("/", 1)[-1])
            return _Resp(200)

        async def get(self, url, **kwargs):
            return _Resp(404)  # HA po restarcie nie zna encji

    monkeypatch.setattr(v, "_sent_hashes", {})
    ha = _HA()
    entity, attrs = "sensor.vultron_uwagi_jan", {"uwagi": []}
    asyncio.run(v.publish_sensor(ha, entity, 0, "Uwagi", attrs))

    stale = json.dumps({"friendly_name": "Uwagi", "last_update": "2020-01-01 00:00:00", **attrs})
    db.execute("UPDATE ha_cache SET attributes_json=? WHERE entity_id=?", (stale, entity))
    db.commit()
    assert edu_loop._prune_stale_ha_cache(db.cursor()) == 1
    db.commit()

    posts.clear()
    asyncio.run(v.check_and_restore(ha))
    assert posts == []  # nie było czego odtworzyć
    asyncio.run(v.publish_sensor(ha, entity, 0, "Uwagi", attrs))
    assert posts == [entity]



# --- eksperyment API mobilnego (_mobile_api_probe) ---

def _ap_jwt(claims):
    def part(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{part({'alg': 'RS256'})}.{part(claims)}.c2ln"


_AP_TOKEN = _ap_jwt({"name": "Jan Kowalski", "tenant": "warszawa", "service": "False",
                     "caps": "[]", "iat": 1000, "exp": 4600})
_AP_RAW = json.dumps({"Tokens": [_AP_TOKEN], "Email": "jan@example.com", "Surname": "Kowalski",
                      "IsConsentAccepted": True, "Success": True})


class _ApDriver:
    def __init__(self, value):
        self.value, self.visited = value, []

    def get(self, url):
        self.visited.append(url)

    def find_element(self, by, value):
        assert value == "ap"
        return SimpleNamespace(get_attribute=lambda name: self.value)


@pytest.fixture
def probe(v, tmp_path, monkeypatch):
    """Uruchamia _mobile_api_probe z atrapą serwera; zwraca (wywołania, logi)."""
    monkeypatch.syspath_prepend(str(SRC.parent))
    patch_edu(monkeypatch, v, "HEBE_DEVICE_PATH", str(tmp_path / "hebe_device.json"))
    real_client = httpx.Client

    def run(handler, raw=_AP_RAW):
        calls = []

        def recording(request):
            calls.append(request.url.path.rsplit("/", 2)[-2:])
            return handler(request, len(calls))

        monkeypatch.setattr(v.httpx, "Client",
                            lambda **kw: real_client(transport=httpx.MockTransport(recording)))
        edu_auth._mobile_api_probe(_ApDriver(raw))
        return calls
    return run


def _env(code=0, envelope=None):
    return httpx.Response(200, json={"Status": {"Code": code, "Message": "m"}, "Envelope": envelope})


def _no_secrets(text):
    for secret in ("Jan Kowalski", "Kowalski", "jan@example.com", _AP_TOKEN, "PRIVATE KEY"):
        assert secret not in text


def test_mobile_probe_registers_once_and_lists_accounts(v, probe, tmp_path, caplog):
    def handler(request, n):
        if request.method == "POST":
            return _env(envelope={})
        return _env(envelope=[{"Unit": {"RestURL": "https://lekcjaplus.vulcan.net.pl/warszawa/1/api"}}])

    with caplog.at_level("INFO", logger=v.logger.name):
        assert probe(handler) == [["register", "jwt"], ["register", "hebe"]]
        assert probe(handler) == [["register", "hebe"]]          # klucz zapisany: bez ponownej rejestracji
    assert "kont w API mobilnym: 1 (hosty danych: lekcjaplus.vulcan.net.pl)" in caplog.text
    assert "nieudany" not in caplog.text
    _no_secrets(caplog.text)
    path = tmp_path / "hebe_device.json"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert json.loads(path.read_text())["registrations"] == {
        "warszawa": "https://lekcjaplus.vulcan.net.pl/warszawa/api"}


def test_mobile_probe_reregisters_once_when_certificate_gone(v, probe, caplog):
    probe(lambda r, n: _env(envelope={} if r.method == "POST" else []))   # urządzenie zarejestrowane

    def handler(request, n):
        if request.method == "POST":
            return _env(envelope={})
        return _env(code=154) if n == 1 else _env(envelope=[])
    with caplog.at_level("INFO", logger=v.logger.name):
        assert probe(handler) == [["register", "hebe"], ["register", "jwt"], ["register", "hebe"]]
    assert "rejestruję ponownie" in caplog.text and "nieudany" not in caplog.text


@pytest.mark.parametrize("raw,handler", [
    ("<html>logowanie</html>", None),                                       # sesja wygasła
    (json.dumps({"Success": True, "IsConsentAccepted": False, "Tokens": [_AP_TOKEN]}), None),
    (_AP_RAW, lambda r, n: httpx.Response(500)),                            # serwer padł
    (_AP_RAW, lambda r, n: _env(code=202)),                                 # zły token
])
def test_mobile_probe_never_breaks_login(v, probe, tmp_path, caplog, raw, handler):
    with caplog.at_level("INFO", logger=v.logger.name):
        calls = probe(handler or (lambda r, n: pytest.fail("bez rejestracji")), raw=raw)
    assert "Eksperyment API mobilnego nieudany (logowanie działa dalej)" in caplog.text
    _no_secrets(caplog.text)
    if handler is None:
        assert calls == [] and not (tmp_path / "hebe_device.json").exists()


def test_mobile_api_option_requires_explicit_true(v):
    assert v.MOBILE_API is False   # w testowym options.json opcji nie ma


def test_remark_row(eu):
    assert eu._remark_row({"id": 0}, "jan") is None
    row = eu._remark_row({"id": 7, "data": "2026-10-01T00:00:00", "tresc": "<b>Pochwała</b> za pomoc",
                         "autor": "A", "kategoria": "K", "liczbaPunktow": 5}, "jan")
    assert row == ("7", "jan", "2026-10-01", "**Pochwała** za pomoc", "A", "K", "5", "pozytywna")


# --- faza 3: dane z API mobilnego przez istniejące fetchery (hebe_web) ---

class _FakeHebe:
    def __init__(self, data):
        self.data = data

    def get_all(self, rest_url, endpoint, pupil_id, *, last_sync=None, **query):
        rows = self.data.get(endpoint, [])
        if endpoint == "mobile/grade/byPupil":   # oceny tylko z żądanego okresu, jak serwer
            rows = [g for g in rows if g["Column"]["PeriodId"] == query.get("periodId")]
        return rows

    def call(self, method, rest_url, endpoint, **kwargs):
        return self.data.get(endpoint)


class _NoCalendar:
    async def get(self, url, **kwargs):
        return _Res({}, 404)


def _mobile_bridge(v, monkeypatch, data, known=None):
    monkeypatch.syspath_prepend(str(SRC.parent))
    import hebe
    import hebe_web
    hebe_web._year_lessons_cache.clear()   # pamięć między cyklami nie może przeciekać między testami
    account = {"Pupil": {"Id": 7, "FirstName": "Jan", "Surname": "Kowalski"},
               "Unit": {"Id": 3, "RestURL": "https://lekcjaplus.vulcan.net.pl/warszawa/1/api"},
               "ConstituentUnit": {"Id": 5}, "Journal": {"Id": 1}, "State": 0,
               "MessageBox": {"GlobalKey": "box-1"},
               "Periods": [{"Id": 10, "Number": 1, "Level": 2, "Current": True,
                            "Start": f"{datetime.now().year - 1}-09-01", "End": f"{datetime.now().year + 1}-06-25"},
                           {"Id": 11, "Number": 2, "Level": 2, "Current": False,
                            "Start": f"{datetime.now().year + 1}-06-26", "End": f"{datetime.now().year + 1}-08-31"}]}
    bridge = hebe_web.PupilBridge(_FakeHebe(data), hebe.pupil_from_account(account), account,
                                  datetime.now().date(), known)
    student = {"slug": "jan_kowalski", "key": "", "uczen": "Jan Kowalski", "idDziennik": 0, "periodId": 10,
               "city": "warszawa", "domain": "eduvulcan.pl", "globalKeySkrzynka": "box-1"}
    return hebe_web, bridge, student


def test_mobile_data_through_web_fetchers(v, published, db, monkeypatch):
    today = datetime.now().date()
    d = lambda n: (today + timedelta(days=n)).isoformat()   # noqa: E731
    teacher = {"Name": "Anna", "Surname": "Nowak", "DisplayName": "Anna Nowak"}
    data = {
        "mobile/note/byPupil": [{"Id": 77, "ValidAt": d(-3), "Content": "Pochwała za pomoc", "Points": 5,
                                 "Creator": teacher, "Category": {"Name": "Zachowanie"}}],
        "mobile/grade/byPupil": [{"Id": 1, "ContentRaw": "47 (%)", "Content": "47", "ModifiedAt": f"{d(-2)}T10:00:00",
                                  "Column": {"Id": 100, "PeriodId": 10, "Name": "Kartkówka 1", "Weight": 1.0,
                                             "Subject": {"Id": 1, "Name": "Chemia"}, "Category": {"Name": "Kartkówki"}}}],
        "mobile/grade/summary/byPupil": [{"Subject": {"Name": "Chemia"}, "Entry_1": "4", "Entry_2": None}],
        "mobile/schedule/withchanges/byPupil": [{"Id": 5, "DateAt": d(1), "TimeSlot": {"Start": "08:00", "End": "08:45"},
                                                 "Subject": {"Name": "Matematyka"}, "Room": {"Code": "12"},
                                                 "TeacherPrimary": teacher, "Substitution": None}],
        "mobile/exam/byPupil": [{"Id": 12345678, "TypeId": 2, "DeadlineAt": d(4), "Subject": {"Name": "Biologia"},
                                 "Content": "Dział 3", "Creator": teacher}],
        "mobile/lesson/byPupil": [{"Id": 9, "DayAt": d(-1), "TimeSlot": {"Start": "08:00"},
                                   "Subject": {"Id": 1, "Name": "Chemia"}, "PresenceType": {"CategoryId": 2}},
                                  {"Id": 10, "DayAt": d(-1), "TimeSlot": {"Start": "08:55"},
                                   "Subject": {"Id": 1, "Name": "Chemia"}, "PresenceType": {"CategoryId": 1}}],
        "mobile/school/lucky": {"Number": 13},
        "mobile/meetings/byPupil": [{"Id": 3, "DateAt": f"{d(5)}T17:00:00", "Where": "s. 12", "Why": "Wywiadówka"}],
    }
    # Wpis terminarza zapisany wcześniej ze stron WWW (inne id): ma je zachować.
    db.execute("INSERT INTO timetable VALUES (?,?,?,?,?,?,?)",
               ("1234567", "jan_kowalski", f"{d(4)}T00:00:00+01:00", "Biologia", "Kartkówka", "Dział 3", "Anna Nowak"))
    db.commit()
    known = asyncio.run(edu_mobile._mobile_known_timetable_ids("jan_kowalski"))
    hebe_web, bridge, s = _mobile_bridge(v, monkeypatch, data, known)
    client, ha, base = hebe_web.AsyncBridgeClient(bridge), _NoCalendar(), "https://uczen.eduvulcan.pl/warszawa"

    async def run():
        await asyncio.gather(edu_school._fetch_remarks(client, ha, base, s), edu_school._fetch_grades(client, ha, base, s),
                             edu_school._fetch_schedule(client, ha, base, s, set()), edu_school._fetch_timetable(client, ha, base, s),
                             edu_school._fetch_frequency(client, ha, base, s), edu_school._fetch_lucky_number(client, ha, base, s),
                             edu_school._fetch_meetings(client, ha, base, s))
    asyncio.run(run())

    q = lambda sql: db.execute(sql).fetchall()   # noqa: E731
    assert q("SELECT * FROM remarks") == [("77", "jan_kowalski", d(-3), "Pochwała za pomoc", "Anna Nowak",
                                           "Zachowanie", "5", "pozytywna")]
    dotted = f"{d(-2)[8:10]}.{d(-2)[5:7]}.{d(-2)[:4]}"
    assert q("SELECT * FROM grades") == [("100", "jan_kowalski", "Chemia", "47 (%)", dotted,
                                          "Kartkówki: Kartkówka 1", "10")]
    assert q("SELECT data, godzina, przedmiot, sala, prowadzacy, status FROM schedule") == [
        (d(1), "08:00-08:45", "Matematyka", "12", "Nowak Anna", "")]
    tt = q("SELECT id, substr(data, 1, 10), przedmiot, typ, opis, autor FROM timetable")
    assert tt == [("1234567", d(4), "Biologia", "Kartkówka", "Dział 3", "Anna Nowak")]   # stare id zachowane
    assert q("SELECT data, godzina, kategoria FROM frequency ORDER BY godzina") == [(d(-1), "08:00", 2),
                                                                                  (d(-1), "08:55", 1)]
    assert q("SELECT numer FROM lucky_number") == [("13",)]
    assert q("SELECT data, godzina, sala, opis FROM meetings") == [(d(5), "17:00", "s. 12", "Wywiadówka")]

    oceny = published["sensor.vultron_oceny_jan_kowalski_p1"][1]["lista_przedmiotow"][0]
    assert (oceny["przedmiot"], oceny["proponowana"], oceny["srednia_proc"]) == ("Chemia", "4", 47.0)
    assert published["sensor.vultron_uwagi_jan_kowalski"][0] == 1
    assert published["sensor.vultron_freq_jan_kowalski"][0] == 1                # 1 nieobecność
    assert published["sensor.vultron_stats_jan_kowalski"][0] == 50.0
    assert published["sensor.vultron_stats_jan_kowalski_chemia"][0] == 50.0
    assert published["sensor.vultron_szczesliwy_numerek_jan_kowalski"][0] == "13"
    assert published["sensor.vultron_terminarz_jan_kowalski"][0] >= 0


def test_mobile_messages_through_web_sync(v, db, monkeypatch):
    msgs = [{"Id": "m-1", "SentAt": "2026-11-01T10:00:00", "ReadAt": None, "Subject": "T",
             "Sender": {"Name": "Nowak Anna"}, "Content": "<p>Treść</p>"}]
    hebe_web, bridge, s = _mobile_bridge(v, monkeypatch, {"mobile/messages/received/byBox": msgs})
    sent = {}
    patch_edu(monkeypatch, v, "publish_sensor_sync", lambda e, st, n, a: sent.update({e: (st, a)}))
    edu_messages.run_messages_sync([s], lambda: hebe_web.MessagesBridgeSession({"box-1": bridge}))
    assert db.execute("SELECT key, nadawca, temat, tresc, przeczytana FROM messages").fetchall() == [
        ("m-1", "Nowak Anna", "T", "<p>Treść</p>", 0)]
    state, attrs = sent["sensor.vultron_wiadomosci_jan_kowalski"]
    assert state == 1 and attrs["wiadomosci"][0]["tresc"] == "Treść"


def test_mobile_relogin_is_rate_limited(v, monkeypatch):
    monkeypatch.setattr(edu_mobile, "_mobile_relogin_at", None)
    assert edu_mobile._mobile_relogin() == "relogin"
    assert edu_mobile._mobile_relogin() == "web"
    monkeypatch.setattr(edu_mobile, "_mobile_relogin_at", v.time.monotonic() - edu_mobile.MOBILE_RELOGIN_EVERY - 1)
    assert edu_mobile._mobile_relogin() == "relogin"


def test_mobile_cycle_end_to_end(v, published, db, monkeypatch, caplog):
    hebe_web, bridge, s = _mobile_bridge(v, monkeypatch, {
        "mobile/note/byPupil": [{"Id": 1, "ValidAt": _today_iso(), "Content": "Uwaga", "Creator": None}],
        "mobile/messages/received/byBox": [{"Id": "m-1", "SentAt": "2026-11-01T10:00:00", "ReadAt": None,
                                            "Subject": "T", "Sender": {"Name": "N"}, "Content": "x"}]})
    pupils = [(bridge.client, bridge.pupil, bridge.account, "warszawa")]
    monkeypatch.setattr(edu_mobile, "_mobile_prepare", lambda http, *_: ("ok", pupils))
    patch_edu(monkeypatch, v, "_try_reuse_cached_session", lambda **_: None)
    monkeypatch.setattr(edu_mobile, "_mobile_web_refresh_at", v.time.monotonic())   # przeglądarka już była dziś
    monkeypatch.setattr(edu_mobile, "_mobile_web_had_session", None)
    sent = {}
    patch_edu(monkeypatch, v, "publish_sensor_sync", lambda e, st, n, a: sent.update({e: st}))
    with caplog.at_level("INFO", logger=v.logger.name):
        assert asyncio.run(edu_mobile._mobile_cycle(None)) == "ok"
    assert published["sensor.vultron_uwagi_jan_kowalski"][0] == 1
    assert "sensor.vultron_osiagniecia_jan_kowalski" not in published     # bez sesji WWW: bez osiągnięć
    assert sent["sensor.vultron_wiadomosci_jan_kowalski"] == 1
    assert "Sesja stron WWW wygasła" in caplog.text and "za ok. 24 h" in caplog.text
    assert "Sekcja" not in caplog.text


@pytest.mark.parametrize("state", ["web", "relogin"])
def test_mobile_cycle_passes_through_fallback_states(v, monkeypatch, state):
    monkeypatch.syspath_prepend(str(SRC.parent))
    monkeypatch.setattr(edu_mobile, "_mobile_prepare", lambda http, *_: (state, []))
    assert asyncio.run(edu_mobile._mobile_cycle(None)) == state


def test_mobile_prepare_states(v, tmp_path, monkeypatch):
    import hebe
    monkeypatch.syspath_prepend(str(SRC.parent))
    patch_edu(monkeypatch, v, "HEBE_DEVICE_PATH", str(tmp_path / "hebe_device.json"))
    monkeypatch.setattr(edu_mobile, "_mobile_relogin_at", None)
    assert edu_mobile._mobile_prepare(None)[0] == "relogin"                  # brak urządzenia
    assert edu_mobile._mobile_prepare(None)[0] == "web"                      # drugi raz w 6 h: bez Chromium
    device = hebe.Device.new()
    device.registrations["warszawa"] = "https://lekcjaplus.vulcan.net.pl/warszawa/api"
    device.save(edu_auth.HEBE_DEVICE_PATH)
    active = {"Pupil": {"Id": 7, "FirstName": "Jan", "Surname": "Kowalski"},
              "Unit": {"Id": 3, "RestURL": "https://lekcjaplus.vulcan.net.pl/warszawa/1/api"},
              "ConstituentUnit": {"Id": 5}, "Journal": {"Id": 1}, "Periods": [{"Id": 1, "Current": True}]}
    inactive = {**active, "Journal": None, "Periods": []}

    def http_with(handler):
        return httpx.Client(transport=httpx.MockTransport(handler))
    state, pupils = edu_mobile._mobile_prepare(http_with(lambda r: _env(envelope=[inactive, active, {"Pupil": None}])))
    assert state == "ok" and [p[1].pupil_id for p in pupils] == [7]
    assert edu_mobile._mobile_prepare(http_with(lambda r: _env(envelope=[inactive])))[0] == "web"
    assert edu_mobile._mobile_prepare(http_with(lambda r: httpx.Response(500)))[0] == "web"
    monkeypatch.setattr(edu_mobile, "_mobile_relogin_at", None)
    assert edu_mobile._mobile_prepare(http_with(lambda r: _env(code=154)))[0] == "relogin"


def test_mobile_web_session_refreshes_at_most_daily(v, monkeypatch):
    calls = []
    fresh = ([{"slug": "jan_kowalski"}], [], [{"name": "c", "value": "1"}])
    patch_edu(monkeypatch, v, "_try_reuse_cached_session", lambda **_: None)
    patch_edu(monkeypatch, v, "run_diary_auth", lambda: (calls.append(1), fresh)[1])
    monkeypatch.setattr(edu_mobile, "_mobile_web_refresh_at", None)
    assert asyncio.run(edu_mobile._mobile_web_session()) == fresh
    assert asyncio.run(edu_mobile._mobile_web_session()) is None          # w ciągu doby: bez przeglądarki
    assert len(calls) == 1
    patch_edu(monkeypatch, v, "_try_reuse_cached_session", lambda **_: ("zapisana",))
    assert asyncio.run(edu_mobile._mobile_web_session()) == ("zapisana",)   # ważna sesja: zawsze, bez logowania
    assert len(calls) == 1


@pytest.mark.parametrize("outcome", ["rejected", "error", "empty"])
def test_mobile_web_session_failures_do_not_stop(v, monkeypatch, outcome):
    def auth():
        if outcome == "rejected":
            raise edu_auth.LoginRejected("złe hasło")
        if outcome == "error":
            raise RuntimeError("chromedriver")
        return None, None, None
    patch_edu(monkeypatch, v, "_try_reuse_cached_session", lambda **_: None)
    patch_edu(monkeypatch, v, "run_diary_auth", auth)
    monkeypatch.setattr(edu_mobile, "_mobile_web_refresh_at", None)
    assert asyncio.run(edu_mobile._mobile_web_session()) is None


def test_mobile_web_session_expired_file_probed_once(v, tmp_path, monkeypatch):
    # Wygasłe ciasteczka sprawdzamy raz; kolejne cykle bez zapytań, aż plik sesji się zmieni.
    pkl = tmp_path / "vul.json"
    pkl.write_text("{}")
    probes = []
    patch_edu(monkeypatch, v, "VUL_PKL", str(pkl))
    monkeypatch.setattr(edu_mobile, "_mobile_web_expired", None)
    monkeypatch.setattr(edu_mobile, "_mobile_web_refresh_at", v.time.monotonic())
    patch_edu(monkeypatch, v, "_try_reuse_cached_session", lambda **kw: probes.append(kw) and None)
    for _ in range(3):
        assert asyncio.run(edu_mobile._mobile_web_session()) is None
    assert probes == [{"quiet": True}]
    pkl.write_text('{"nowy": 1}')                       # nowe logowanie zapisało plik
    assert asyncio.run(edu_mobile._mobile_web_session()) is None
    assert len(probes) == 2


def test_mobile_web_refresh_disabled_never_starts_browser(v, monkeypatch, caplog):
    patch_edu(monkeypatch, v, "MOBILE_WEB_REFRESH", False)
    monkeypatch.setattr(edu_mobile, "_mobile_web_refresh_at", None)
    monkeypatch.setattr(edu_mobile, "_mobile_web_had_session", None)
    patch_edu(monkeypatch, v, "_try_reuse_cached_session", lambda **_: None)
    patch_edu(monkeypatch, v, "run_diary_auth", lambda: pytest.fail("przeglądarka mimo mobile_web_refresh: false"))
    assert asyncio.run(edu_mobile._mobile_web_session()) is None
    with caplog.at_level("INFO", logger=v.logger.name):
        edu_mobile._log_mobile_web_state(False)
        edu_mobile._log_mobile_web_state(False)                  # bez zmiany stanu: bez drugiego wpisu
    assert caplog.text.count("mobile_web_refresh: false") == 1


def test_mobile_web_state_logged_on_change_only(v, monkeypatch, caplog):
    patch_edu(monkeypatch, v, "MOBILE_WEB_REFRESH", True)
    monkeypatch.setattr(edu_mobile, "_mobile_web_had_session", None)
    monkeypatch.setattr(edu_mobile, "_mobile_web_refresh_at", v.time.monotonic() - 20 * 3600)
    with caplog.at_level("INFO", logger=v.logger.name):
        for state in (True, True, False, False, True):
            edu_mobile._log_mobile_web_state(state)
    assert caplog.text.count("Sesja stron WWW ważna") == 2
    assert caplog.text.count("Sesja stron WWW wygasła") == 1 and "za ok. 4 h" in caplog.text


def test_try_reuse_cached_session_quiet_logs_debug(v, tmp_path, monkeypatch, caplog):
    pkl = tmp_path / "vul.json"
    pkl.write_text(json.dumps({"saved_at": "2020-01-01T00:00:00+00:00", "students": [{"slug": "x"}],
                               "cookies": [{"name": "c", "value": "1"}]}))
    patch_edu(monkeypatch, v, "VUL_PKL", str(pkl))
    with caplog.at_level("INFO", logger=v.logger.name):
        assert edu_auth._try_reuse_cached_session(quiet=True) is None
        assert "wymuszam" not in caplog.text
        assert edu_auth._try_reuse_cached_session() is None
    assert "wymuszam pełne logowanie" in caplog.text


def test_cached_kindergarten_slugs(v, tmp_path, monkeypatch):
    pkl = tmp_path / "vul.json"
    patch_edu(monkeypatch, v, "VUL_PKL", str(pkl))
    assert edu_mobile._cached_kindergarten_slugs() == frozenset()                 # brak pliku
    pkl.write_text("nie json")
    assert edu_mobile._cached_kindergarten_slugs() == frozenset()
    pkl.write_text(json.dumps({"przedszkolaki": [{"slug": "ala_kowalska"}, {"slug": 5}, "x"]}))
    assert edu_mobile._cached_kindergarten_slugs() == frozenset({"ala_kowalska"})


def test_mobile_prepare_moves_kindergarten_accounts_aside(v, tmp_path, monkeypatch):
    import hebe
    monkeypatch.syspath_prepend(str(SRC.parent))
    patch_edu(monkeypatch, v, "HEBE_DEVICE_PATH", str(tmp_path / "hebe_device.json"))
    device = hebe.Device.new()
    device.registrations["warszawa"] = "https://lekcjaplus.vulcan.net.pl/warszawa/api"
    device.save(edu_auth.HEBE_DEVICE_PATH)
    unit = {"Unit": {"Id": 3, "RestURL": "https://lekcjaplus.vulcan.net.pl/warszawa/1/api"},
            "ConstituentUnit": {"Id": 5}, "Journal": {"Id": 1}, "Periods": [{"Id": 1, "Current": True}]}
    school = {"Pupil": {"Id": 7, "FirstName": "Jan", "Surname": "Kowalski"}, **unit}
    kid = {"Pupil": {"Id": 8, "FirstName": "Ala", "Surname": "Kowalska"}, **unit, "Periods": []}
    http = httpx.Client(transport=httpx.MockTransport(lambda r: _env(envelope=[school, kid])))
    kids = []
    state, pupils = edu_mobile._mobile_prepare(http, frozenset({"ala_kowalska"}), kids)
    assert state == "ok" and [p[1].pupil_id for p in pupils] == [7]
    assert [k[1].pupil_id for k in kids] == [8]


def test_mobile_prepare_skips_second_account_with_same_name(v, tmp_path, monkeypatch, caplog):
    # To samo dziecko w dwóch szkołach: drugie konto pomijane jak na stronach WWW (bez mieszania danych).
    import hebe
    monkeypatch.syspath_prepend(str(SRC.parent))
    patch_edu(monkeypatch, v, "HEBE_DEVICE_PATH", str(tmp_path / "hebe_device.json"))
    device = hebe.Device.new()
    device.registrations["warszawa"] = "https://lekcjaplus.vulcan.net.pl/warszawa/api"
    device.save(edu_auth.HEBE_DEVICE_PATH)

    def account(pid, unit_id):
        return {"Pupil": {"Id": pid, "FirstName": "Jan", "Surname": "Kowalski"},
                "Unit": {"Id": unit_id, "RestURL": "https://lekcjaplus.vulcan.net.pl/warszawa/1/api"},
                "ConstituentUnit": {"Id": unit_id}, "Journal": {"Id": 1}, "Periods": [{"Id": 1, "Current": True}]}
    http = httpx.Client(transport=httpx.MockTransport(lambda r: _env(envelope=[account(7, 3), account(9, 4)])))
    with caplog.at_level("WARNING", logger=v.logger.name):
        state, pupils = edu_mobile._mobile_prepare(http)
    assert state == "ok" and [p[1].pupil_id for p in pupils] == [7]
    assert "pomijam drugie aktywne konto" in caplog.text and "Kowalski" not in caplog.text


def test_school_match_report_logs_only_yes_no(v, monkeypatch, caplog):
    monkeypatch.setattr(edu_mobile, "_school_match_reported", False)
    account = {"Pupil": {"FirstName": "Jan", "Surname": "Kowalski"}, "Journal": {"Id": 987654},
               "ConstituentUnit": {"Name": "Szkoła Podstawowa nr 1", "Short": "SP1"},
               "Unit": {"Name": "Zespół Szkół", "Short": "ZS"}, "ClassDisplay": "3a"}
    web = {"jan_kowalski": {"idDziennik": "987654", "jednostka": "szkoła podstawowa nr 1", "klasa": "3b"}}
    with caplog.at_level("INFO", logger=v.logger.name):
        edu_mobile._school_match_report([(None, None, account, "warszawa")], web)
        edu_mobile._school_match_report([(None, None, account, "warszawa")], web)    # raz na uruchomienie
    assert caplog.text.count("[MOBILE][SZKOŁA]") == 1
    assert "idDziennik = Journal.Id: tak" in caplog.text
    assert "ConstituentUnit.Name: podobne" in caplog.text and "Unit.Short: nie" in caplog.text
    assert "ClassDisplay: nie" in caplog.text
    for value in ("Kowalski", "SP1", "Podstawowa", "3a", "987654"):
        assert value not in caplog.text


def test_kindergarten_shadow_once_a_day(v, monkeypatch, caplog):
    monkeypatch.syspath_prepend(str(SRC.parent))
    import hebe_web
    monkeypatch.setattr(edu_mobile, "_kindergarten_shadow_at", None)
    monkeypatch.setattr(hebe_web, "kindergarten_shadow", lambda client, pupil, today: ["obecność: 2 rek."])
    monkeypatch.setattr(hebe_web, "account_shape", lambda account, pupil: "dziennik: tak")
    kid = (None, None, {}, "warszawa")
    with caplog.at_level("INFO", logger=v.logger.name):
        edu_mobile._kindergarten_shadow([kid], 2)
        edu_mobile._kindergarten_shadow([kid], 2)
    assert caplog.text.count("przedszkolak 1: obecność: 2 rek.") == 1
    assert "Przedszkolaków ze stron WWW: 2, w kontach API mobilnego: 1" in caplog.text


@pytest.mark.parametrize("value,expected", [(None, 15), ("", 15), (15, 15), ("30", 30), (5, 10), (0, 10),
                                            ("abc", 15), (120, 120)])
def test_mobile_interval(v, value, expected):
    assert v._mobile_interval(value) == expected


def test_cycle_wait(v, monkeypatch):
    monkeypatch.setattr(edu_loop, "MOBILE_INTERVAL", 15)
    waits = {edu_loop._cycle_wait(True) for _ in range(300)}
    assert min(waits) >= 15 * 60 - 120 and max(waits) <= 15 * 60 + 120
    monkeypatch.setattr(edu_loop, "MOBILE_INTERVAL", 10)
    assert min(edu_loop._cycle_wait(True) for _ in range(300)) >= 600          # nigdy poniżej minimum
    web = {edu_loop._cycle_wait(False) for _ in range(300)}
    assert min(web) >= 2400 and max(web) <= 3600


# --- oceny: wartość liczbowa i średnie (_grade_value, _subject_summary) ---

@pytest.mark.parametrize("wpis,expected", [
    ("5", ("num", 5.0)),
    ("4+", ("num", 4.5)),
    ("3-", ("num", 2.75)),
    ("4,5", ("num", 4.5)),
    ("1 (23%)", ("num", 1.0)),        # liczy się ocena, procent to tylko informacja
    ("47 (%)", ("pct", 47.0)),
    ("47,5%", ("pct", 47.5)),
    ("150%", None),                    # procent spoza 0-100
    ("np", None), ("nb", None), ("bz", None),
    ("A", None), ("+", None), ("0", None), ("7", None), ("10", None),
])
def test_grade_value(eu, wpis, expected):
    assert eu._grade_value(wpis) == expected


def test_grade_value_long_input_is_fast(eu):
    # Przed 7.2.2 wyrażenia miały koszt kwadratowy: ok. 16 s dla tych trzech wpisów.
    pad = " " * 50000
    start = time.monotonic()
    for wpis in (f"1{pad}x", f"3{pad}(", f"1{pad}(x"):
        eu._grade_value(wpis)
    assert time.monotonic() - start < 1.0


def _przedmiot(**extra):
    return {
        "kolumnyOcenyCzastkowe": [
            {"kategoriaKolumny": "Sprawdzian", "nazwaKolumny": "Dział 1", "oceny": [
                {"wpis": "2", "dataOceny": "01.10.2026", "waga": 2, "idOcenaPoprawiona": 7},
                {"wpis": "5", "dataOceny": "08.10.2026", "waga": 2},
            ]},
            {"kategoriaKolumny": "Kartkówka", "nazwaKolumny": "", "oceny": [
                {"wpis": "4+", "dataOceny": "02.10.2026", "waga": 1},
            ]},
            {"kategoriaKolumny": "", "nazwaKolumny": "Test", "oceny": [
                {"wpis": "47 (%)", "dataOceny": "03.10.2026", "waga": 1},
                {"wpis": "np", "dataOceny": "04.10.2026", "waga": 1},
            ]},
        ],
        **extra,
    }


def test_subject_summary_grades_and_correction(eu):
    s = eu._subject_summary(_przedmiot())
    assert s["oceny"] == [
        {"w": "5", "d": "08.10", "i": "Sprawdzian: Dział 1", "waga": 2.0, "pop": ["2"]},
        {"w": "4+", "d": "02.10", "i": "Kartkówka", "waga": 1.0},
        {"w": "47 (%)", "d": "03.10", "i": "Test", "waga": 1.0},
        {"w": "np", "d": "04.10", "i": "Test", "waga": 1.0},
    ]
    assert s["srednia_proc"] == 47.0


@pytest.mark.parametrize("waga,expected", [
    (2, 2.0), ("1,5", 1.5), ("0.00", 0.0), (None, None), ("abc", None), (-1, None), (True, None),
    ("inf", None), ("1e999", None), (float("inf"), None), ("nan", None),
])
def test_weight_value(eu, waga, expected):
    assert eu._weight_value(waga) == expected


def test_subject_summary_zero_weights_hidden_when_averages_disabled(eu):
    # isSredniaAndPunkty = false i wagi 0.00 (nieustawione): pola "waga" nie ma.
    p = {"kolumnyOcenyCzastkowe": [{"kategoriaKolumny": "Sprawdzian", "nazwaKolumny": "", "oceny": [
        {"wpis": "5", "dataOceny": "01.10.2026", "waga": 0.0},
        {"wpis": "3", "dataOceny": "02.10.2026", "waga": "0,00"},
    ]}]}
    s = eu._subject_summary(p, srednie_wlaczone=False)
    assert all("waga" not in o for o in s["oceny"])


def test_subject_summary_set_weights_kept_when_averages_disabled(eu):
    # Szkoła z wyłączonymi średnimi, ale z ustawionymi wagami: niezerowe zostają.
    s = eu._subject_summary(_przedmiot(), srednie_wlaczone=False)
    assert [o.get("waga") for o in s["oceny"]] == [2.0, 1.0, 1.0, 1.0]
    # średnia dalej bez wag, jak dotąd: (5 + 4.5) / 2
    assert (s["srednia"], s["srednia_zrodlo"]) == (4.75, "wyliczona")


def test_subject_summary_average_from_api(eu):
    s = eu._subject_summary(_przedmiot(srednia="4,25"))
    assert (s["srednia"], s["srednia_zrodlo"]) == (4.25, "vulcan")


def test_subject_summary_api_zero_means_no_average(eu):
    # 0.0 z API przy włączonych średnich = brak ocen liczonych; nie liczymy własnej.
    s = eu._subject_summary(_przedmiot(srednia=0.0))
    assert (s["srednia"], s["srednia_zrodlo"]) == (None, None)


def test_subject_summary_weighted_without_api_field(eu):
    # Poprawiona "2" nie liczy się: (5*2 + 4.5*1) / 3 = 4.83.
    s = eu._subject_summary(_przedmiot())
    assert (s["srednia"], s["srednia_zrodlo"]) == (4.83, "wyliczona")


def test_subject_summary_averages_disabled_ignores_weights(eu):
    # Szkoła bez średnich: API daje 0.0, liczymy zwykłą średnią: (5 + 4.5) / 2.
    s = eu._subject_summary(_przedmiot(srednia=0.0), srednie_wlaczone=False)
    assert (s["srednia"], s["srednia_zrodlo"]) == (4.75, "wyliczona")


def test_subject_summary_bad_and_zero_weights(eu):
    p = {"kolumnyOcenyCzastkowe": [{"kategoriaKolumny": "K", "nazwaKolumny": "", "oceny": [
        {"wpis": "6", "dataOceny": "01.10.2026", "waga": "abc"},   # zła waga -> 1.0
        {"wpis": "1", "dataOceny": "02.10.2026", "waga": 0},       # waga 0 -> pomijana
        {"wpis": "3", "dataOceny": "03.10.2026", "waga": None},    # brak wagi -> 1.0
    ]}]}
    s = eu._subject_summary(p)
    assert (s["srednia"], s["srednia_zrodlo"]) == (4.5, "wyliczona")
    assert s["srednia_proc"] is None


# --- adres dziennika: domena trafia do adresów z ciasteczkami sesji ---

@pytest.mark.parametrize("url,expected", [
    ("https://uczen.eduvulcan.pl/warszawa/App/x", ("eduvulcan.pl", "warszawa")),
    ("https://uczen.edu.lublin.eu/lublin", ("edu.lublin.eu", "lublin")),
    ("https://uczen.eduvulcan.pl:443/gdynia/", ("eduvulcan.pl", "gdynia")),
    ("http://uczen.eduvulcan.pl/warszawa", None),           # tylko https
    ("https://uczen.eduvulcan.pl:8443/warszawa", None),     # obcy port
    ("https://uczen.eduvulcan.pl:99999/warszawa", None),    # port nie do sparsowania
    ("https://u:p@uczen.eduvulcan.pl/warszawa", None),      # dane logowania w URL
    ("https://eduvulcan.pl/warszawa", None),                # bez "uczen."
    ("https://uczen.eduvulcan.pl/", None),                  # brak miasta
    ("https://uczen.eduvulcan.pl/war%20szawa", None),       # niedozwolone znaki
    ("", None),
    (None, None),
])
def test_diary_location(v, url, expected):
    assert edu_auth._diary_location(url) == expected


@pytest.mark.parametrize("url, expected", [
    ("https://eduvulcan.pl/logowanieDwuskladnikowe?returnTo=SEKRET",
     "https://eduvulcan.pl/logowanieDwuskladnikowe"),
    ("https://uczen.eduvulcan.pl/miasto/App?x=1#frag", "https://uczen.eduvulcan.pl/miasto/App"),
    ("https://user:haslo@eduvulcan.pl/a", "https://eduvulcan.pl/a"),
    ("", ""),
])
def test_url_for_log_drops_query_and_credentials(v, url, expected):
    assert edu_util._url_for_log(url) == expected


@pytest.mark.parametrize("params, expected", [
    ({"key": "SEKRET", "idDziennik": "7"}, {"key": "***", "idDziennik": "7"}),
    ({"Key": "SEKRET"}, {"Key": "***"}),
    ([("key", "SEKRET"), ("x", 1)], [("key", "***"), ("x", 1)]),
    ({"dataOd": "2026-12-01"}, {"dataOd": "2026-12-01"}),
    (None, None),
    ("key=SEKRET", "***"),  # gotowy tekst zapytania: nie parsujemy, ukrywamy całość
])
def test_params_for_log_hides_session_key(v, params, expected):
    assert v._params_for_log(params) == expected


@pytest.mark.parametrize("body, expected", [
    ('{"uczniowie":[{"key":"SEKRET","uczen":"Jan Kowalski"}]}',
     '{"uczniowie":[{"key":"***","uczen":"Jan Kowalski"}]}'),
    ('{"Key" : "SEKRET", "keyX": "zostaje"}', '{"Key" : "***", "keyX": "zostaje"}'),
    ('{"globalKeySkrzynka":"zostaje"}', '{"globalKeySkrzynka":"zostaje"}'),
    ('zwykły tekst', 'zwykły tekst'),
])
def test_body_for_log_hides_session_key(v, body, expected):
    assert v._body_for_log(body) == expected


# Wektory RFC 6238 (SHA1, klucz ASCII "12345678901234567890"), 6 ostatnich cyfr.
_RFC6238_B32 = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"


@pytest.mark.parametrize("t, expected", [
    (59, "287082"), (1111111109, "081804"), (1111111111, "050471"),
    (1234567890, "005924"), (2000000000, "279037"),
])
def test_totp_rfc6238_vectors(v, t, expected):
    assert edu_auth._totp(v._totp_key(_RFC6238_B32), t) == expected


@pytest.mark.parametrize("raw, ok", [
    (_RFC6238_B32, True),
    (_RFC6238_B32.lower(), True),
    ("GEZD GNBV GY3T QOJQ GEZD GNBV GY3T QOJQ", True),
    ("", False), (None, False), (123, False),
    ("ABC1", False),          # 1 nie należy do alfabetu base32
    ("otpauth://totp/x?secret=" + _RFC6238_B32, False),
    ("A" * 24, False),        # poprawny base32, ale za krótki: ucięte wklejenie
    ("A" * 26, True),
])
def test_totp_key_validation(v, raw, ok):
    assert (v._totp_key(raw) is not None) is ok


@pytest.mark.parametrize("url, expected", [
    ("https://eduvulcan.pl/logowanieDwuskladnikowe?returnTo=x", True),
    ("https://eduvulcan.pl/logowaniedwuskladnikowe", True),
    ("https://eduvulcan.pl/logowanie?ReturnUrl=x", False),
    ("https://uczen.eduvulcan.pl/miasto/App", False),
    ("https://evil.example/logowanieDwuskladnikowe", False),
    ("", False),
])
def test_is_2fa_url(v, url, expected):
    assert edu_auth._is_2fa_url(url) is expected


class _FakeClock:
    def __init__(self, now):
        self.now = now
        self.slept = []

    def time(self):
        return self.now

    def sleep(self, s):
        self.slept.append(s)
        self.now += s


class _FakeField:
    def __init__(self):
        self.typed = []

    def clear(self):
        self.typed.append(None)

    def send_keys(self, k):
        self.typed.append(k)


class _FakeButton:
    clicked = False

    def click(self):
        self.clicked = True


def _run_submit(v, monkeypatch, start, antibot_s, result="left"):
    """_submit_totp na atrapach: antybot (czekanie na btLogOn) trwa antibot_s sekund."""
    key = v._totp_key(_RFC6238_B32)
    monkeypatch.setattr(edu_auth, "TOTP_KEY", key)
    clock = _FakeClock(start)
    monkeypatch.setattr(edu_auth, "time", clock)
    field, button = _FakeField(), _FakeButton()

    def wait_button():
        clock.now += antibot_s
        return button

    def wait_result():
        if result == "timeout":
            raise edu_auth.TimeoutException()
        return result

    steps = [lambda: field, wait_button, wait_result]

    class _Wait:
        def until(self, _cond):
            return steps.pop(0)()

    edu_auth._submit_totp(driver=None, wait=_Wait())
    return key, field, button, clock


def test_submit_totp_same_window_types_once(v, monkeypatch):
    # Antybot krótki: kod nadal ważny, wpisany raz.
    key, field, button, clock = _run_submit(v, monkeypatch, 3000, 5)
    assert field.typed == [None, edu_auth._totp(key, 3000)]
    assert button.clicked and not clock.slept


def test_submit_totp_retypes_after_slow_antibot(v, monkeypatch):
    # Antybot trwał dłużej niż okno 30 s: przed kliknięciem wpisany nowy kod.
    key, field, button, _ = _run_submit(v, monkeypatch, 3000, 40)
    assert edu_auth._totp(key, 3000) != edu_auth._totp(key, 3040)
    assert field.typed == [None, edu_auth._totp(key, 3000), None, edu_auth._totp(key, 3040)]
    assert button.clicked


def test_submit_totp_waits_at_window_end(v, monkeypatch):
    # 1 s do końca okna: czekamy na następne, zamiast wysyłać gasnący kod.
    key, field, _, clock = _run_submit(v, monkeypatch, 3029, 0)
    assert clock.slept == [pytest.approx(1.5)]
    assert field.typed == [None, edu_auth._totp(key, 3030.5)]


class _FakeMsg:
    def __init__(self, text):
        self.text = text


class _FakeDriver:
    def __init__(self, url, messages=(), ready="complete"):
        self.current_url = url
        self.messages = [_FakeMsg(t) for t in messages]
        self.ready = ready

    def execute_script(self, script):
        assert script == "return document.readyState"
        return self.ready

    def find_elements(self, _by, selector):
        assert selector == ".message-error"
        return self.messages


_URL_2FA = "https://eduvulcan.pl/logowanieDwuskladnikowe?returnTo=x"


@pytest.mark.parametrize("url, messages, ready, expected", [
    ("https://uczen.eduvulcan.pl/miasto/App", (), "complete", "left"),
    ("https://uczen.eduvulcan.pl/miasto/End/NieaktywnyUczen", (), "loading", "left"),
    (_URL_2FA, (), "loading", None),           # nowa strona jeszcze się ładuje
    (_URL_2FA, (), "complete", "rejected"),    # serwer znów dał ekran 2FA
    # Komunikat antybota z ekranu 2FA eduVULCAN (próbka 11.2026).
    (_URL_2FA, ("Poczekaj przed przejściem dalej, aż sprawdzanie zabezpieczenia "
                "przed robotami osiągnie 100%.",), "complete", "captcha"),
])
def test_2fa_result(v, url, messages, ready, expected):
    assert edu_auth._2fa_result(_FakeDriver(url, messages, ready)) == expected


def test_submit_totp_rejected_code_is_login_rejected(v, monkeypatch):
    with pytest.raises(edu_auth.LoginRejected):
        _run_submit(v, monkeypatch, 3000, 5, result="rejected")


@pytest.mark.parametrize("result", ["captcha", "timeout"])
def test_submit_totp_no_answer_is_not_login_rejected(v, monkeypatch, result):
    # Wolny host albo nieskończony antybot to nie zły kod: bez licznika zatrzymania.
    with pytest.raises(RuntimeError) as exc:
        _run_submit(v, monkeypatch, 3000, 5, result=result)
    assert not isinstance(exc.value, edu_auth.LoginRejected)


def test_submit_totp_without_secret_fails_clearly(v, monkeypatch):
    monkeypatch.setattr(edu_auth, "TOTP_KEY", None)
    with pytest.raises(edu_auth.LoginRejected, match="totp_secret"):
        edu_auth._submit_totp(driver=None, wait=None)


def test_zebrania_attrs(eu):
    small = [{"data": "2026-11-20", "temat": "Wywiadówka"}]
    assert eu._zebrania_attrs(small) == {"zebrania": small, "icon": "mdi:account-group"}
    big = [{"data": "2026-11-20", "temat": "ż" * 500} for _ in range(60)]
    attrs = eu._zebrania_attrs(big)
    assert attrs["pominiete"] == len(big) - len(attrs["zebrania"]) > 0


# ── wiadomości na żądanie karty (input_text → Vultron → sensor) ─────────

_MSG_SZKOLA = "klucz-szkola-1"
_MSG_PRZEDSZKOLE = "klucz-przedszkole-1"


@pytest.fixture
def kanal(v, db, monkeypatch):
    """Baza z wiadomością szkolną i przedszkolną; zbiera publikacje sensorów."""
    db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?)",
               (_MSG_SZKOLA, "jan_kowalski", "2026-11-09T10:00:00", "Nauczyciel A",
                "Wycieczka", "<p>Zbiórka o <b>8:00</b></p>", 1))
    db.execute("INSERT INTO przedszkole_wiadomosci VALUES (?,?,?,?,?,?,?)",
               (_MSG_PRZEDSZKOLE, "jan_kowalski", "2026-11-08T09:00:00", "Wychowawczyni",
                "Bal", "Stroje na piątek", 0))
    db.commit()
    sent = []
    patch_edu(monkeypatch, v, "publish_sensor_sync",
                        lambda e, st, n, a: sent.append((e, st, n, a)))
    return sent


@pytest.mark.parametrize("value", [
    None, 5, "", "otworz:abc:12345678", "otworz:" + "a" * 16 + ":1234567",
    "OTWORZ:" + "a" * 16 + ":12345678", "otworz:" + "g" * 16 + ":12345678",
    "status:" + "a" * 16 + ":2:12345678", "status:" + "a" * 16 + ":1",
    "otworz:" + "a" * 16 + ":12345678\n", "otworz:" + "a" * 16 + ":12345678;DROP",
])
def test_parse_zadanie_rejects_bad_format(v, value):
    assert edu_messages.parse_zadanie(value) is None


def test_parse_zadanie_accepts_open_and_status(v):
    mid = "0123456789abcdef"
    assert edu_messages.parse_zadanie(f"otworz:{mid}:a1b2c3d4") == ("otworz", mid, "a1b2c3d4", None)
    assert edu_messages.parse_zadanie(f"status:{mid}:0:a1b2c3d4") == ("status", mid, "a1b2c3d4", 0)


def test_message_list_has_hashed_id_not_raw_key(v, db):
    db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?)",
               (_MSG_SZKOLA, "jan_kowalski", "2026-11-09T10:00:00", "A", "T", "x", 1))
    unread, attrs = edu_messages._messages_sensor(db.cursor(), "messages", "jan_kowalski")
    (msg,) = attrs["wiadomosci"]
    assert msg["id"] == edu_messages.message_id(_MSG_SZKOLA) and len(msg["id"]) == 16
    assert _MSG_SZKOLA not in json.dumps(attrs)
    assert unread == 0 and msg["tresc"] == "" and msg["przeczytana"] is True


def test_open_read_message_from_local_db(v, kanal):
    edu_messages.handle_zadanie(f"otworz:{edu_messages.message_id(_MSG_SZKOLA)}:a1b2c3d4")
    ((entity, state, _, attrs),) = kanal
    assert entity == "sensor.vultron_wiadomosc_otwarta" and state == edu_messages.message_id(_MSG_SZKOLA)
    assert attrs["nonce"] == "a1b2c3d4" and attrs["temat"] == "Wycieczka"
    assert "8:00" in attrs["tresc"] and "<p>" not in attrs["tresc"]
    assert attrs["przeczytana"] is True and "blad" not in attrs


def test_open_kindergarten_message(v, kanal):
    edu_messages.handle_zadanie(f"otworz:{edu_messages.message_id(_MSG_PRZEDSZKOLE)}:00000000")
    ((_, _, _, attrs),) = kanal
    assert attrs["tresc"] == "Stroje na piątek" and attrs["przeczytana"] is False


def test_open_unknown_id_answers_with_error(v, kanal):
    edu_messages.handle_zadanie("otworz:" + "f" * 16 + ":12345678")
    ((entity, _, _, attrs),) = kanal
    assert entity == "sensor.vultron_wiadomosc_otwarta"
    assert attrs == {"nonce": "12345678", "id": "f" * 16, "blad": "brak wiadomości"}


def test_bad_request_publishes_nothing(v, kanal):
    edu_messages.handle_zadanie("otworz:../../etc:12345678")
    assert kanal == []


def test_open_long_body_fits_attribute_limit(v, db, kanal):
    db.execute("UPDATE messages SET tresc=? WHERE key=?", ("żółć " * 10000, _MSG_SZKOLA))
    db.commit()
    edu_messages.handle_zadanie(f"otworz:{edu_messages.message_id(_MSG_SZKOLA)}:12345678")
    ((_, _, _, attrs),) = kanal
    assert len(json.dumps(attrs, ensure_ascii=False).encode("utf-8")) < 16384
    assert attrs["tresc"].endswith("...")


def test_local_status_overrides_vulcan_and_survives_sync(v, db, kanal):
    mid = edu_messages.message_id(_MSG_SZKOLA)
    edu_messages.handle_zadanie(f"status:{mid}:0:12345678")
    ((entity, unread, _, attrs),) = kanal
    assert entity == "sensor.vultron_wiadomosci_jan_kowalski" and unread == 1
    assert attrs["wiadomosci"][0]["przeczytana"] is False
    assert attrs["wiadomosci"][0]["tresc"]          # nieprzeczytana: treść w sensorze
    # Synchronizacja z eduVULCAN nadpisuje tylko messages.przeczytana, nie status lokalny.
    db.execute("UPDATE messages SET przeczytana=1 WHERE key=?", (_MSG_SZKOLA,))
    db.commit()
    unread, _ = edu_messages._messages_sensor(db.cursor(), "messages", "jan_kowalski")
    assert unread == 1
    # Nic nie idzie do eduVULCAN: jedyna publikacja to sensor HA.
    assert [e for e, *_ in kanal] == ["sensor.vultron_wiadomosci_jan_kowalski"]


def test_status_change_keeps_friendly_name_from_cache(v, db, kanal):
    db.execute("INSERT INTO ha_cache VALUES (?,?,?)",
               ("sensor.vultron_przedszkole_wiadomosci_jan_kowalski", "1",
                json.dumps({"friendly_name": "Wiadomości (przedszkole): Jan Kowalski"})))
    db.commit()
    edu_messages.handle_zadanie(f"status:{edu_messages.message_id(_MSG_PRZEDSZKOLE)}:1:12345678")
    ((entity, unread, name, _),) = kanal
    assert entity == "sensor.vultron_przedszkole_wiadomosci_jan_kowalski" and unread == 0
    assert name == "Wiadomości (przedszkole): Jan Kowalski"


def test_status_unknown_id_changes_nothing(v, db, kanal):
    edu_messages.handle_zadanie("status:" + "f" * 16 + ":1:12345678")
    assert kanal == []
    assert db.execute("SELECT COUNT(*) FROM wiadomosci_status").fetchone()[0] == 0


def test_status_orphans_removed_with_message(v, db, kanal):
    edu_messages.handle_zadanie(f"status:{edu_messages.message_id(_MSG_SZKOLA)}:0:12345678")
    db.execute("DELETE FROM messages WHERE key=?", (_MSG_SZKOLA,))
    for sql in edu_loop._STATUS_ORPHANS_SQL:
        db.execute(sql)
    db.commit()
    assert db.execute("SELECT COUNT(*) FROM wiadomosci_status").fetchone()[0] == 0


@pytest.mark.parametrize("msg,expected", [
    ({"type": "event", "event": {"c": {"input_text.vultron_zadanie": {"+": {"s": "x"}}}}}, "x"),
    ({"type": "event", "event": {"a": {"input_text.vultron_zadanie": {"s": "stare"}}}}, None),
    ({"type": "event", "event": {"c": {"input_text.inny": {"+": {"s": "x"}}}}}, None),
    ({"type": "event", "event": {"c": {"input_text.vultron_zadanie": {"+": {"lu": 1}}}}}, None),
    ({"type": "result", "success": True}, None),
])
def test_zadanie_from_event_only_changes(v, msg, expected):
    assert edu_messages._zadanie_from_event(msg) == expected


class _FakeWS:
    """Atrapa websocketu HA: auth, wynik komend, potem podane zdarzenia."""

    def __init__(self, v, events, create_ok=True):
        self.v, self.sent, self.create_ok = v, [], create_ok
        self.inbox = [json.dumps({"type": "auth_required"})]
        self.events = events

    def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        if msg.get("type") == "auth":
            self.inbox.append(json.dumps({"type": "auth_ok"}))
        elif msg.get("type") == "input_text/create":
            self.inbox.append(json.dumps({"id": msg["id"], "type": "result", "success": self.create_ok,
                                          **({} if self.create_ok else {"error": {"code": "unauthorized"}})}))
        elif msg.get("type") == "subscribe_entities":
            self.inbox.append(json.dumps({"id": msg["id"], "type": "result", "success": True}))
            self.inbox.extend(json.dumps(e) for e in self.events)

    def recv(self):
        if not self.inbox:
            self.v._kanal_stop.set()
            raise ConnectionError("koniec atrapy")
        return self.inbox.pop(0)

    def ping(self):
        pass

    def close(self):
        pass


def _run_loop(v, monkeypatch, ws, helper_exists, handler=None):
    patch_edu(monkeypatch, v, "create_connection", lambda url, timeout: ws)
    monkeypatch.setattr(v.httpx, "get", lambda *a, **k: SimpleNamespace(
        status_code=200 if helper_exists else 404))
    handled = []
    monkeypatch.setattr(edu_messages, "handle_zadanie", handled.append)
    v._kanal_stop.clear()
    try:
        edu_messages._kanal_loop(handler)
    finally:
        v._kanal_stop.clear()
    return handled


def test_channel_loop_creates_helper_subscribes_and_handles_changes(v, monkeypatch, caplog):
    events = [{"id": 2, "type": "event", "event": {"a": {"input_text.vultron_zadanie": {"s": "stare"}}}},
              {"id": 2, "type": "event", "event": {"c": {"input_text.vultron_zadanie": {"+": {"s": "nowe"}}}}}]
    ws = _FakeWS(v, events)
    with caplog.at_level("INFO", logger=v.logger.name):
        handled = _run_loop(v, monkeypatch, ws, helper_exists=False)
    assert handled == ["nowe"]
    types_sent = [m["type"] for m in ws.sent]
    assert types_sent == ["auth", "input_text/create", "subscribe_entities"]
    assert ws.sent[2]["entity_ids"] == ["input_text.vultron_zadanie"]
    assert "Utworzono pomocnik" in caplog.text and "test-token" not in caplog.text


def test_channel_loop_passes_requests_to_given_handler(v, monkeypatch):
    # GPE podaje własną obsługę żądań; handle_zadanie (eduVULCAN) nie może jej dostać.
    events = [{"id": 2, "type": "event", "event": {"c": {"input_text.vultron_zadanie": {"+": {"s": "gpe"}}}}}]
    gpe = []
    handled = _run_loop(v, monkeypatch, _FakeWS(v, events), helper_exists=True, handler=gpe.append)
    assert gpe == ["gpe"] and handled == []


def test_channel_loop_existing_helper_and_missing_rights(v, monkeypatch, caplog):
    ws = _FakeWS(v, [])
    _run_loop(v, monkeypatch, ws, helper_exists=True)
    assert "input_text/create" not in [m["type"] for m in ws.sent]
    ws = _FakeWS(v, [], create_ok=False)
    with caplog.at_level("WARNING", logger=v.logger.name):
        _run_loop(v, monkeypatch, ws, helper_exists=False)
    assert "Utwórz go ręcznie" in caplog.text


# ── znacznik źródła w logu i ostrzeżenie o braku wiadomości w API mobilnym ──

def _record(v, msg="x"):
    return v.logger.makeRecord(v.logger.name, logging.INFO, __file__, 1, msg, (), None)


def test_log_source_tag(v):
    assert "] [INFO] x" in v._fmt.format(_record(v))
    with v._log_source("API"):
        assert "] [INFO/API] x" in v._fmt.format(_record(v))
        with v._log_source("WWW"):
            assert "] [INFO/WWW] x" in v._fmt.format(_record(v))
        assert "] [INFO/API] x" in v._fmt.format(_record(v))
    record = _record(v)
    with v._log_source("API"):
        v._fmt.format(record)
    assert record.levelname == "INFO"                 # rekord bez zmian dla innych handlerów


def test_in_source_tags_only_its_task(v):
    async def level():
        await asyncio.sleep(0)
        return v._LOG_SOURCE.get()

    async def cycle():
        with v._log_source("API"):
            return await asyncio.gather(level(), v._in_source("WWW", level()),
                                        asyncio.to_thread(v._LOG_SOURCE.get))
    assert asyncio.run(cycle()) == ["API", "WWW", "API"]
    assert v._LOG_SOURCE.get() == ""


def test_mobile_messages_warning_after_repeats_and_once_a_day(v, monkeypatch, caplog):
    monkeypatch.setattr(edu_mobile, "_mobile_messages_failed_cycles", 0)
    monkeypatch.setattr(edu_mobile, "_mobile_messages_warned_at", None)
    clock = [1000.0]
    monkeypatch.setattr(v.time, "monotonic", lambda: clock[0])
    with caplog.at_level("WARNING", logger=v.logger.name):
        edu_mobile._note_mobile_messages(["Jan Kowalski"])
        edu_mobile._note_mobile_messages([])                        # udany cykl zeruje licznik
        for _ in range(edu_mobile.MOBILE_MESSAGES_WARN_AFTER - 1):
            edu_mobile._note_mobile_messages(["Jan Kowalski"])
        assert "Wiadomości niedostępne" not in caplog.text
        edu_mobile._note_mobile_messages(["Jan Kowalski"])
        assert caplog.text.count("Wiadomości niedostępne") == 1
        assert "Jan Kowalski" in caplog.text and "wyłącz API mobilne" in caplog.text
        clock[0] += 3600
        edu_mobile._note_mobile_messages(["Jan Kowalski"])
        assert caplog.text.count("Wiadomości niedostępne") == 1
        clock[0] += edu_mobile.MOBILE_MESSAGES_WARN_EVERY
        edu_mobile._note_mobile_messages(["Jan Kowalski"])
        assert caplog.text.count("Wiadomości niedostępne") == 2


def test_channel_loop_reports_closed_connection_clearly(v, monkeypatch, caplog):
    """HA zamyka połączenie (restart): websocket-client zwraca pusty odczyt."""
    ws = _FakeWS(v, [])
    real_recv = ws.recv

    def recv():
        if not ws.inbox and any(m.get("type") == "subscribe_entities" for m in ws.sent):
            v._kanal_stop.set()
            return ""
        return real_recv()
    ws.recv = recv
    with caplog.at_level("WARNING", logger=v.logger.name):
        _run_loop(v, monkeypatch, ws, helper_exists=True)
    assert "HA zamknął połączenie" in caplog.text and "JSONDecodeError" not in caplog.text


# --- sesja HTTP: przekierowania i ciasteczka tylko w domenie dziennika ---

def _redirect_client(routes, seen):
    """Klient httpx z atrapą serwera: routes[url] -> (status, location)."""
    def handler(request):
        seen.append(str(request.url))
        status, location = routes.get(str(request.url), (200, None))
        headers = {"location": location} if location else {}
        return httpx.Response(status, headers=headers)
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_get_same_site_follows_redirect_within_domain(v):
    seen = []
    routes = {"https://uczen.eduvulcan.pl/miasto/App": (302, "https://eduvulcan.pl/dostep"),
              "https://eduvulcan.pl/dostep": (302, "/koniec")}
    with _redirect_client(routes, seen) as client:
        r = edu_auth._get_same_site(client, "https://uczen.eduvulcan.pl/miasto/App", "eduvulcan.pl")
    assert r.status_code == 200
    assert seen == ["https://uczen.eduvulcan.pl/miasto/App", "https://eduvulcan.pl/dostep",
                    "https://eduvulcan.pl/koniec"]


@pytest.mark.parametrize("location", [
    "https://evil.example/zbior",            # obca domena
    "https://evileduvulcan.pl/zbior",        # ta sama końcówka bez kropki
    "https://eduvulcan.pl.evil.example/x",   # domena jako poddomena obcej
    "http://uczen.eduvulcan.pl/miasto/App",  # bez https
])
def test_get_same_site_stops_at_foreign_redirect(v, location, caplog):
    seen = []
    routes = {"https://uczen.eduvulcan.pl/miasto/App": (302, location)}
    with caplog.at_level("WARNING", logger=v.logger.name), _redirect_client(routes, seen) as client:
        r = edu_auth._get_same_site(client, "https://uczen.eduvulcan.pl/miasto/App", "eduvulcan.pl")
    # 3xx wraca do wywołującego (nieważna sesja), obcy adres nie dostaje zapytania.
    assert r.status_code == 302 and seen == ["https://uczen.eduvulcan.pl/miasto/App"]
    assert "Pominięto przekierowanie" in caplog.text
    assert "zbior" not in caplog.text and "/x" not in caplog.text  # w logu sam host, bez ścieżki


def test_get_same_site_redirect_limit(v):
    seen = []
    url = "https://uczen.eduvulcan.pl/a"
    with _redirect_client({url: (302, url)}, seen) as client:
        r = edu_auth._get_same_site(client, url, "eduvulcan.pl", max_redirects=3)
    assert r.status_code == 302 and len(seen) == 4  # pierwsze zapytanie + 3 przekierowania


@pytest.mark.parametrize("cookies", [
    {"sesja": "S1", "inne": "S2"},
    [{"name": "sesja", "value": "S1", "domain": "uczen.eduvulcan.pl"},
     {"name": "inne", "value": "S2", "domain": "eduvulcan.pl"}],
])
def test_session_cookies_only_go_to_diary_domain(v, cookies):
    jar = edu_auth._session_cookies(cookies, "eduvulcan.pl")
    sent = {}

    def handler(request):
        sent[request.url.host] = request.headers.get("cookie", "")
        return httpx.Response(200)
    with httpx.Client(cookies=jar, transport=httpx.MockTransport(handler)) as client:
        for url in ("https://uczen.eduvulcan.pl/miasto", "https://wiadomosci.eduvulcan.pl/miasto/App",
                    "https://evil.example/", "https://evileduvulcan.pl/"):
            client.get(url)
    assert "sesja=S1" in sent["uczen.eduvulcan.pl"] and "inne=S2" in sent["uczen.eduvulcan.pl"]
    assert "sesja=S1" in sent["wiadomosci.eduvulcan.pl"]
    assert sent["evil.example"] == "" and sent["evileduvulcan.pl"] == ""


def test_session_cookies_path_covers_city_without_trailing_slash(v):
    jar = edu_auth._session_cookies({"sesja": "S1"}, "eduvulcan.pl")
    sent = []

    def handler(request):
        sent.append(request.headers.get("cookie", ""))
        return httpx.Response(200)
    with httpx.Client(cookies=jar, transport=httpx.MockTransport(handler)) as client:
        client.get("https://uczen.eduvulcan.pl/miasto")
    assert sent == ["sesja=S1"]


# --- rozpoznanie formularza logowania (od niego zależy LoginRejected) ---

class _LoginField:
    def __init__(self, shown):
        self.shown = shown

    def is_displayed(self):
        return self.shown


class _LoginDriver:
    def __init__(self, url, fields=None, broken=False):
        self.current_url = url
        self.fields = fields or {}
        self.broken = broken

    def find_elements(self, _by, field_id):
        if self.broken:
            raise RuntimeError("przeglądarka nie odpowiada")
        return self.fields.get(field_id, [])


@pytest.mark.parametrize("driver, expected", [
    (_LoginDriver("https://eduvulcan.pl/logowanie?ReturnUrl=x", {"Password": [_LoginField(True)]}), True),
    (_LoginDriver("https://eduvulcan.pl/Logowanie", {"UserName": [_LoginField(True)]}), True),
    # Pola w DOM, ale ukryte (np. przejście do kroku hasła): to nie jest formularz.
    (_LoginDriver("https://eduvulcan.pl/logowanie", {"Password": [_LoginField(False)]}), False),
    (_LoginDriver("https://eduvulcan.pl/logowanie", {}), False),
    # Ekran 2FA (próbka 11.2026) ma tylko pole Token: to nie odrzucone hasło.
    (_LoginDriver("https://eduvulcan.pl/logowanieDwuskladnikowe", {"Token": [_LoginField(True)]}), False),
    (_LoginDriver("https://eduvulcan.pl/dostep-do-dziennika/", {"Password": [_LoginField(True)]}), False),
    (_LoginDriver("https://evil.example/logowanie", {"Password": [_LoginField(True)]}), False),
    (_LoginDriver("https://eduvulcan.pl/logowanie", broken=True), False),
])
def test_on_login_form(v, driver, expected):
    assert edu_auth._on_login_form(driver) is expected


# --- daty wydarzeń kalendarza HA (własne zajęcia w planie) ---

@pytest.mark.parametrize("raw, expected", [
    ({"dateTime": "2026-09-07T07:00:00+02:00"}, "2026-09-07T07:00:00+02:00"),
    ("2026-09-07T07:00:00+02:00", "2026-09-07T07:00:00+02:00"),
    ("2026-09-07T05:00:00Z", "2026-09-07T05:00:00+00:00"),
    ("2026-09-07T07:00:00", "2026-09-07T07:00:00"),
    ({"date": "2026-09-07"}, None),           # całodniowe
    ("2026-09-07", None),                     # całodniowe jako string
    ({"dateTime": None, "date": "2026-09-07"}, None),
    ("jutro o ósmej", None),
    (None, None), ("", None), ({}, None), (20260907, None),
])
def test_parse_cal_dt(eu, raw, expected):
    got = eu._parse_cal_dt(raw)
    assert (got.isoformat() if got else None) == expected


# --- ponowne użycie zapisanej sesji (od tego zależy, czy uruchamiać Selenium) ---

def _write_session(tmp_path, monkeypatch, v, data, raw=None):
    pkl = tmp_path / "vul.json"
    pkl.write_text(raw if raw is not None else json.dumps(data))
    patch_edu(monkeypatch, v, "VUL_PKL", str(pkl))


def _fresh(hours=1.0, tz=True):
    t = datetime.now(timezone.utc) - timedelta(hours=hours)
    return t.isoformat() if tz else t.replace(tzinfo=None).isoformat()


_STUDENT = {"slug": "jan_kowalski", "uczen": "Jan Kowalski", "city": "miasto", "domain": "eduvulcan.pl",
            "city_cookies": {"c": "1"}, "wiadomosci_cookies": {"w": "1"}}


@pytest.mark.parametrize("data, raw", [
    (None, "{nie json"),
    ({"students": [_STUDENT], "cookies": [{"name": "c"}]}, None),                      # brak saved_at
    ({"saved_at": "wczoraj", "students": [_STUDENT], "cookies": [{"name": "c"}]}, None),
    ({"saved_at": "FRESH", "students": [], "przedszkolaki": [], "cookies": [{"name": "c"}]}, None),
    ({"saved_at": "FRESH", "students": [_STUDENT], "cookies": []}, None),
    ({"saved_at": "OLD", "students": [_STUDENT], "cookies": [{"name": "c"}]}, None),
])
def test_try_reuse_cached_session_rejects_unusable_cache(v, tmp_path, monkeypatch, data, raw):
    if data and data.get("saved_at") == "FRESH":
        data["saved_at"] = _fresh()
    if data and data.get("saved_at") == "OLD":
        data["saved_at"] = _fresh(hours=edu_auth.SESSION_CACHE_MAX_AGE_HOURS + 0.5)
    _write_session(tmp_path, monkeypatch, v, data, raw)
    monkeypatch.setattr(edu_auth, "_probe_dziennik_session", lambda *a: pytest.fail("probe mimo złego cache"))
    assert edu_auth._try_reuse_cached_session() is None


def test_try_reuse_cached_session_missing_file(v, tmp_path, monkeypatch):
    patch_edu(monkeypatch, v, "VUL_PKL", str(tmp_path / "brak.json"))
    assert edu_auth._try_reuse_cached_session() is None


class _WiadSession:
    closed = False

    def close(self):
        self.closed = True


@pytest.mark.parametrize("tz", [True, False])  # znacznik bez strefy = UTC, bez TypeError
def test_try_reuse_cached_session_probes_each_city_once(v, tmp_path, monkeypatch, tz):
    other = dict(_STUDENT, slug="anna_kowalska")                      # to samo miasto
    kid = dict(_STUDENT, slug="ola_kowalska", city="inne")            # miasto tylko z przedszkolakiem
    cookies = [{"name": "c", "value": "1"}]
    _write_session(tmp_path, monkeypatch, v, {"saved_at": _fresh(tz=tz), "students": [_STUDENT, other],
                                              "przedszkolaki": [kid], "cookies": cookies})
    probes, sessions = [], []
    monkeypatch.setattr(edu_auth, "_probe_dziennik_session", lambda d, c, ck: probes.append((d, c)) or True)

    def wiad(d, c, ck):
        sessions.append(_WiadSession())
        return sessions[-1]
    patch_edu(monkeypatch, v, "_build_wiadomosci_session", wiad)
    students, przedszkolaki, got_cookies = edu_auth._try_reuse_cached_session()
    assert [s["slug"] for s in students] == ["jan_kowalski", "anna_kowalska"]
    assert [s["slug"] for s in przedszkolaki] == ["ola_kowalska"] and got_cookies == cookies
    assert probes == [("eduvulcan.pl", "miasto"), ("eduvulcan.pl", "inne")]
    assert len(sessions) == 2 and all(s.closed for s in sessions)


@pytest.mark.parametrize("probe_ok, wiad_ok", [(False, True), (True, False)])
def test_try_reuse_cached_session_expired_city(v, tmp_path, monkeypatch, probe_ok, wiad_ok):
    _write_session(tmp_path, monkeypatch, v, {"saved_at": _fresh(), "students": [_STUDENT],
                                              "cookies": [{"name": "c", "value": "1"}]})
    monkeypatch.setattr(edu_auth, "_probe_dziennik_session", lambda *a: probe_ok)
    patch_edu(monkeypatch, v, "_build_wiadomosci_session", lambda *a: _WiadSession() if wiad_ok else None)
    assert edu_auth._try_reuse_cached_session() is None


def _probe_with(v, monkeypatch, handler, cookies=None):
    real = httpx.Client
    monkeypatch.setattr(v.httpx, "Client",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return edu_auth._probe_dziennik_session("eduvulcan.pl", "miasto", {"c": "1"} if cookies is None else cookies)


@pytest.mark.parametrize("response, expected", [
    (httpx.Response(200, json={"uczniowie": []}), True),
    (httpx.Response(200, json={"cos": 1}), False),
    (httpx.Response(200, text="<input id='UserName'>"), False),     # strona logowania z kodem 200
    (httpx.Response(200, text="<html>przerwa</html>"), False),      # nie JSON
    (httpx.Response(409), False),                                   # wygasła sesja (log z 11.2026)
    (httpx.Response(302, headers={"location": "https://evil.example/"}), False),
])
def test_probe_dziennik_session(v, monkeypatch, response, expected):
    seen = []

    def handler(request):
        seen.append(request)
        return response
    assert _probe_with(v, monkeypatch, handler) is expected
    assert seen[0].url == "https://uczen.eduvulcan.pl/miasto/api/Context"
    assert all(r.url.host.endswith("eduvulcan.pl") for r in seen)


def test_probe_dziennik_session_without_cookies_makes_no_request(v, monkeypatch):
    assert _probe_with(v, monkeypatch, lambda r: pytest.fail("zapytanie bez ciasteczek"), cookies={}) is False


def test_probe_dziennik_session_network_error_is_false(v, monkeypatch):
    def handler(request):
        raise httpx.ConnectError("brak sieci")
    assert _probe_with(v, monkeypatch, handler) is False


# --- migracje bazy ze starszych wersji (schematy z historii repo) ---

# grades do v1: klucz główny gubił drugą ocenę w tej samej kolumnie (poprawę).
_OLD_GRADES = """CREATE TABLE grades (
    id_kolumny TEXT, student_slug TEXT, przedmiot TEXT, ocena TEXT,
    data TEXT, opis TEXT, period_id TEXT,
    PRIMARY KEY(id_kolumny, student_slug, period_id))"""
# przedszkole_jadlospis do v2: szczegoly_json przekraczało limit atrybutów HA.
_OLD_JADLOSPIS = """CREATE TABLE przedszkole_jadlospis (
    id TEXT PRIMARY KEY, student_slug TEXT, data TEXT, nazwa_posilku TEXT,
    sklad_json TEXT, alergeny_json TEXT, szczegoly_json TEXT)"""
# przedszkole_obecnosc do v3: bez godzin wejścia/wyjścia.
_OLD_OBECNOSC = """CREATE TABLE przedszkole_obecnosc (
    student_slug TEXT, data TEXT, obecnosc INTEGER,
    PRIMARY KEY(student_slug, data))"""


# Stałe zapytania (bez f-stringów w SQL, jak w kodzie dodatku).
_SET_VERSION = {0: "PRAGMA user_version = 0", 2: "PRAGMA user_version = 2"}
_TABLE_INFO = {"przedszkole_jadlospis": "PRAGMA table_info('przedszkole_jadlospis')",
               "przedszkole_obecnosc": "PRAGMA table_info('przedszkole_obecnosc')"}


def _old_db(tmp_path, *schemas, version=0):
    conn = sqlite3.connect(str(tmp_path / "stara.db"))
    for schema in schemas:
        conn.execute(schema)
    conn.execute(_SET_VERSION[version])
    conn.commit()
    return conn


def _columns(conn, table):
    return [row[1] for row in conn.execute(_TABLE_INFO[table])]


def test_db_migrate_from_v0_keeps_data_and_allows_corrected_grade(v, tmp_path):
    conn = _old_db(tmp_path, _OLD_GRADES, _OLD_JADLOSPIS, _OLD_OBECNOSC)
    conn.execute("INSERT INTO grades VALUES ('k1', 'jan_kowalski', 'Matematyka', '2', '2026-09-10', 'Kartkówka', 'p1')")
    conn.execute("INSERT INTO przedszkole_jadlospis VALUES ('m1', 'ola', '2026-09-10', 'Obiad', '[\"zupa\"]', '[\"seler\"]', '{\"kcal\": 1}')")
    conn.execute("INSERT INTO przedszkole_obecnosc VALUES ('ola', '2026-09-10', 1)")
    conn.commit()

    v.db_init(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == v._DB_SCHEMA_VERSION
    # v1: dane zostały, a poprawa w tej samej kolumnie mieści się obok oceny.
    assert conn.execute("SELECT ocena, opis FROM grades").fetchall() == [("2", "Kartkówka")]
    conn.execute("INSERT INTO grades VALUES ('k1', 'jan_kowalski', 'Matematyka', '4', '2026-09-17', 'Poprawa', 'p1')")
    assert conn.execute("SELECT COUNT(*) FROM grades").fetchone()[0] == 2
    assert "idx_grades_student_period" in [r[1] for r in conn.execute("PRAGMA index_list('grades')")]
    # v2: bez szczegoly_json, skład i alergeny zostały.
    assert "szczegoly_json" not in _columns(conn, "przedszkole_jadlospis")
    assert conn.execute("SELECT sklad_json, alergeny_json FROM przedszkole_jadlospis").fetchall() == [
        ('["zupa"]', '["seler"]')]
    # v3: nowe kolumny godzin, stary wiersz z NULL.
    assert {"godzina_wejscia", "godzina_wyjscia"} <= set(_columns(conn, "przedszkole_obecnosc"))
    assert conn.execute("SELECT obecnosc, godzina_wejscia FROM przedszkole_obecnosc").fetchall() == [(1, None)]
    assert not {"grades_old", "przedszkole_jadlospis_old"} & {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()


def test_db_migrate_from_v2_only_adds_attendance_hours(v, tmp_path):
    conn = _old_db(tmp_path, _OLD_OBECNOSC, version=2)
    conn.execute("INSERT INTO przedszkole_obecnosc VALUES ('ola', '2026-09-10', 0)")
    conn.commit()
    v.db_init(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == v._DB_SCHEMA_VERSION
    assert conn.execute("SELECT * FROM przedszkole_obecnosc").fetchall() == [("ola", "2026-09-10", 0, None, None)]
    conn.close()


def test_db_init_on_new_and_current_database_is_idempotent(v, tmp_path):
    conn = sqlite3.connect(str(tmp_path / "nowa.db"))
    v.db_init(conn)
    v.db_init(conn)   # drugi start na aktualnej bazie: bez zmian i bez błędów
    assert conn.execute("PRAGMA user_version").fetchone()[0] == v._DB_SCHEMA_VERSION
    assert "szczegoly_json" not in _columns(conn, "przedszkole_jadlospis")
    assert "godzina_wejscia" in _columns(conn, "przedszkole_obecnosc")
    conn.close()


def test_db_migrate_failure_keeps_old_version_for_retry(v, tmp_path, caplog):
    # Przerwana migracja nie podbija user_version: następny start spróbuje znowu.
    conn = _old_db(tmp_path, _OLD_GRADES, "CREATE TABLE grades_old (x TEXT)")
    conn.execute("INSERT INTO grades VALUES ('k1', 'jan_kowalski', 'Matematyka', '2', '2026-09-10', '', 'p1')")
    conn.commit()
    with caplog.at_level("ERROR", logger=v.logger.name):
        v._db_migrate(conn)
    assert "Migracja bazy (grades) nie powiodła się" in caplog.text
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    assert conn.execute("SELECT ocena FROM grades").fetchall() == [("2",)]
    conn.close()


# _current_period: wybór okresu klasyfikacyjnego (OkresyKlasyfikacyjne)
_NOW = datetime(2026, 11, 26, 12, 0)
_OKRESY = [
    {"id": 1, "dataOd": "2026-09-01T00:00:00", "dataDo": "2027-01-25T23:59:59"},
    {"id": 2, "dataOd": "2027-01-26T00:00:00", "dataDo": "2027-06-26T23:59:59"},
]


def test_current_period_picks_ongoing(v):
    assert edu_auth._current_period(_OKRESY, _NOW) == 1


def test_current_period_falls_back_to_last(v):
    assert edu_auth._current_period(_OKRESY, datetime(2027, 8, 1)) == 2


@pytest.mark.parametrize("bad", [
    {"id": 9, "dataOd": None, "dataDo": "2027-01-25T23:59:59"},
    {"id": 9, "dataOd": "2026-09-01T00:00:00", "dataDo": None},
    {"id": 9, "dataOd": 20260901, "dataDo": "2027-01-25T23:59:59"},
    "nie-slownik",
    None,
])
def test_current_period_skips_malformed_entry(v, bad):
    # Zły wpis nie może przerwać logowania (wyjątek poza try w run_diary_auth).
    assert edu_auth._current_period([bad, *_OKRESY], _NOW) == 1


# _default_tz: Docker bez TZ działa w UTC (przerwy nocne, "dziś" o północy)
def test_default_tz_sets_warsaw_when_missing(v, monkeypatch):
    env = {}
    calls = []
    monkeypatch.setattr(v.time, "tzset", lambda: calls.append(1))
    assert v._default_tz(env) is True
    assert env["TZ"] == "Europe/Warsaw" and calls == [1]


@pytest.mark.parametrize("value", ["", "   "])
def test_default_tz_treats_blank_as_missing(v, monkeypatch, value):
    env = {"TZ": value}
    monkeypatch.setattr(v.time, "tzset", lambda: None)
    assert v._default_tz(env) is True
    assert env["TZ"] == "Europe/Warsaw"


def test_default_tz_keeps_user_value(v, monkeypatch):
    env = {"TZ": "Europe/London"}
    monkeypatch.setattr(v.time, "tzset", lambda: pytest.fail("tzset mimo ustawionego TZ"))
    assert v._default_tz(env) is False
    assert env["TZ"] == "Europe/London"


# Zły JSON z API nie może zniknąć bez śladu w logu (wcześniej except Exception bez logu).
def test_frequency_bad_subjects_json_logs_warning(v, published, caplog):
    def handler(request):
        if request.url.path.endswith("/api/Przedmioty"):
            return httpx.Response(200, content=b"<html>przerwa techniczna</html>")
        if request.url.path.endswith("/api/FrekwencjaStatystyki"):
            return httpx.Response(200, json={"statystyki": []})
        return httpx.Response(200, json=[])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await edu_school._fetch_frequency(client, _NoCalendar(), "https://uczen.eduvulcan.pl/warszawa", STUDENT)

    with caplog.at_level(logging.WARNING, logger="Vultron"):
        asyncio.run(run())
    assert any("przedmiotów" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


# Nauczyciel poprawił nieobecność na obecność: lekcji nie ma już w /api/Frekwencja,
# a stary wpis w bazie wisiał w encji przez 14 dni (też po restarcie). Z main 8.1.12.
def _freq_run(frekwencja_res):
    def handler(request):
        if request.url.path.endswith("/api/Frekwencja"):
            return frekwencja_res
        if request.url.path.endswith("/api/FrekwencjaStatystyki"):
            return httpx.Response(200, json={"statystyki": []})
        return httpx.Response(200, json=[])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await edu_school._fetch_frequency(client, _NoCalendar(), "https://uczen.eduvulcan.pl/warszawa", STUDENT)
    asyncio.run(run())


def _freq_seed(db):
    def d(n):
        return (datetime.now() + timedelta(n)).strftime("%Y-%m-%d")
    db.executemany("INSERT INTO frequency VALUES (?,?,?,?,?)", [
        (f"jan_{d(-1)}T00:00:00_{d(-1)}T08:00:00", "jan", d(-1), "08:00", 2),    # omyłkowa nieobecność
        (f"jan_{d(-30)}T00:00:00_{d(-30)}T08:00:00", "jan", d(-30), "08:00", 2),  # poza oknem 14 dni
    ])
    db.commit()
    return d


def test_frequency_entry_removed_from_api_is_removed(v, db, published):
    d = _freq_seed(db)
    _freq_run(httpx.Response(200, json=[]))
    state, attrs = published["sensor.vultron_freq_jan"]
    assert (state, attrs["wpisy"]) == (0, [])
    # Starsze wpisy (poza oknem zapytania) zostają.
    assert db.execute("SELECT data FROM frequency").fetchall() == [(d(-30),)]


@pytest.mark.parametrize("res", [
    httpx.Response(500),
    httpx.Response(200, content=b"<html>przerwa techniczna</html>"),
    httpx.Response(200, json=None),
    httpx.Response(200, json={"cos": "innego"}),
    httpx.Response(200, json=["zly", 1]),
], ids=["http500", "zly-json", "null", "obiekt-bez-oddzialow", "lista-bez-obiektow"])
def test_frequency_bad_response_keeps_entries(v, db, published, res):
    d = _freq_seed(db)
    _freq_run(res)
    assert db.execute("SELECT data FROM frequency ORDER BY data").fetchall() == [(d(-30),), (d(-1),)]


def test_przedszkole_message_bad_body_json_logs_warning(v, db, monkeypatch, caplog):
    def handler(request):
        if request.url.path.endswith("/api/WiadomoscSzczegoly"):
            return httpx.Response(200, content=b"<html>przerwa techniczna</html>")
        return httpx.Response(200, json=[{"apiGlobalKey": "m-1", "data": "2026-11-20T10:00:00",
                                          "korespondenci": "Anna Nowak", "temat": "Wycieczka"}])
    patch_edu(monkeypatch, v, "_build_wiadomosci_session",
                        lambda *a: httpx.Client(transport=httpx.MockTransport(handler)))
    patch_edu(monkeypatch, v, "publish_sensor_sync", lambda *a, **kw: None)
    s = {"slug": "jan", "uczen": "Jan Kowalski", "city": "warszawa", "domain": "eduvulcan.pl",
         "globalKeySkrzynka": "box-1"}

    with caplog.at_level(logging.WARNING, logger="Vultron"):
        edu_messages._fetch_przedszkole_wiadomosci(s)
    assert any("treści wiadomości" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)
    # Wiadomość i tak zapisana (z zastępczą treścią), lista się nie urywa.
    assert db.execute("SELECT key, tresc FROM przedszkole_wiadomosci").fetchall() == [("m-1", "Brak")]


# Statystyki frekwencji: od 25.11.2026 eduVULCAN zwraca okresy jako obiekty
# {"numerOkresu", "wartosc"} (wcześniej puste); most API mobilnego daje liczby po kolei.
# Karta wyświetlała obiekt jako "[object Object]" w kolumnach S1/S2.
def _stats_rows(v, published, okresy):
    stats = {"podsumowanie": 97.0, "statystyki": [
        {"kategoriaFrekwencji": 1, "razem": 282, "okresy": okresy,
         "miesiace": [{"miesiac": 9, "wartosc": 101}, {"miesiac": 10, "wartosc": 110}, {"miesiac": 11, "wartosc": 71}]}]}

    def handler(request):
        if request.url.path.endswith("/api/FrekwencjaStatystyki"):
            return httpx.Response(200, json=stats)
        if request.url.path.endswith("/api/Przedmioty"):
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await edu_school._fetch_frequency(client, _NoCalendar(), "https://uczen.eduvulcan.pl/warszawa", STUDENT)
    asyncio.run(run())
    return next(a for e, (s, a) in published.items() if e.startswith("sensor.vultron_stats_"))["rows"]


def test_frequency_stats_periods_as_objects(v, published):
    rows = _stats_rows(v, published, [{"numerOkresu": 1, "wartosc": 282}, {"numerOkresu": 2, "wartosc": 0}])
    assert (rows[0]["s1"], rows[0]["s2"], rows[0]["r"]) == (282, 0, 282)
    assert rows[0]["m"] == {"9": 101, "10": 110, "11": 71}


def test_frequency_stats_periods_objects_out_of_order(v, published):
    rows = _stats_rows(v, published, [{"numerOkresu": 2, "wartosc": 4}, {"numerOkresu": 1, "wartosc": 9}])
    assert (rows[0]["s1"], rows[0]["s2"]) == (9, 4)


@pytest.mark.parametrize("okresy, expected", [
    ([282, 0], (282, 0)),        # most API mobilnego: liczby po kolei
    ([5], (5, 0)),
    ([], (0, 0)),                # do 24.11.2026: puste
    (None, (0, 0)),
    ([{"numerOkresu": 1}], (0, 0)),   # obiekt bez wartości
])
def test_frequency_stats_periods_other_shapes(v, published, okresy, expected):
    rows = _stats_rows(v, published, okresy)
    assert (rows[0]["s1"], rows[0]["s2"]) == expected


def test_wait_for_ha_api_stops_on_sigterm(v, monkeypatch):
    # HA niedostępne (odmowa połączenia): SIGTERM w trakcie czekania kończy czekanie
    # od razu, a nie dopiero gdy HA wstanie (wcześniej proces wisiał do SIGKILL).
    monkeypatch.setattr(v, "HA_URL", "http://127.0.0.1:9/api")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    async def scenario():
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.2, stop.set)
        return await asyncio.wait_for(v.wait_for_ha_api(stop), timeout=3)

    assert asyncio.run(scenario()) is False


CARDS = ["vultron-card.js", "vultron-uwagi-card.js", "vultron-grades-card.js"]


@pytest.mark.parametrize("value,expected", [
    (None, None),
    ("", None),
    ("   ", None),
    ("vultron-card, vultron-uwagi-card", {"vultron-card.js", "vultron-uwagi-card.js"}),
    ("uwagi-card.js grades-card", {"vultron-uwagi-card.js", "vultron-grades-card.js"}),
    ("VULTRON-CARD,", {"vultron-card.js"}),
    ("vultron-card, literowka", {"vultron-card.js"}),
    ("literowka", None),                      # nic znanego -> wszystkie, nic nie usuwamy
    (["vultron-card"], None),                 # zły typ (Docker bez walidacji schematu)
])
def test_lovelace_cards(v, value, expected):
    assert v._lovelace_cards(value, CARDS) == expected


def _res(rid, url):
    return {"id": rid, "url": url, "type": "module"}


def test_resource_plan_all_cards_as_before(v):
    raw = [_res("a", "/local/vultron/vultron-card.js?v=8.1.5"),
           _res("b", "/local/vultron/vultron-uwagi-card.js?v=8.1.6")]
    assert v._resource_plan(raw, CARDS, None, "8.1.6") == [
        ("update", "vultron-card.js", {"resource_id": "a", "url": "/local/vultron/vultron-card.js?v=8.1.6"}),
        ("create", "vultron-grades-card.js", {"res_type": "module", "url": "/local/vultron/vultron-grades-card.js?v=8.1.6"}),
    ]


def test_resource_plan_selected_cards_removes_others(v):
    raw = [_res("a", "/local/vultron/vultron-card.js?v=8.1.6"),
           _res("g", "/local/vultron/vultron-grades-card.js?v=8.1.6"),
           _res("x", "/local/community/button-card/button-card.js")]   # cudzy - bez zmian
    plan = v._resource_plan(raw, CARDS, {"vultron-card.js", "vultron-uwagi-card.js"}, "8.1.6")
    assert plan == [
        ("delete", "vultron-grades-card.js", {"resource_id": "g"}),
        ("create", "vultron-uwagi-card.js", {"res_type": "module", "url": "/local/vultron/vultron-uwagi-card.js?v=8.1.6"}),
    ]


def test_gpe_body_cleanup_covers_ambiguous_post_and_retries_failed_delete(v, monkeypatch):
    class Timer:
        name = "testowe wygasanie"

        def __init__(self, delay, callback):
            self.callback = callback
            timers.append(self)
        def start(self):
            pass
        def cancel(self):
            pass

    def lost_reply(*args, **kwargs):
        raise httpx.ReadTimeout("Brak odpowiedzi po zapisie")

    timers = []
    statuses = iter([503, 404])
    monkeypatch.setattr(v, "_kanal_stop", v.threading.Event())
    monkeypatch.setattr(v.threading, "Timer", Timer)
    monkeypatch.setattr(v.threading, "current_thread", lambda: timers[-1])
    monkeypatch.setattr(v.httpx, "post", lost_reply)
    monkeypatch.setattr(v.httpx, "delete", lambda *a, **k: httpx.Response(next(statuses)))
    cache = SimpleNamespace(body=lambda *a: "Treść testowa")
    channel = v.GdanskMessageChannel(cache)
    with pytest.raises(httpx.ReadTimeout):
        channel.handle("otworz:0123456789abcdef:12345678")
    assert len(timers) == 1
    timers[0].callback()
    assert len(timers) == 2
    timers[1].callback()
    assert channel._expiry is None


def test_gpe_message_backfill_resumes_newest_first_per_pupil_and_prunes_old_bodies(v, db, monkeypatch):
    from datetime import date

    monkeypatch.syspath_prepend(str(SRC.parent))

    calls = []

    def get_body(client, module, key):
        calls.append(key)
        return "Treść wiadomości"

    today = date(2026, 12, 14)
    defaults = v.GdanskBodyCache({})
    assert defaults.limit == 10 and defaults.age == 30
    assert v.GdanskBodyCache({"gdansk_message_fetch_limit": 40}).limit == 20
    cache = v.GdanskBodyCache({"gdansk_message_fetch_limit": 2, "gdansk_message_max_age_days": 3})
    rows = [{"apiGlobalKey": key, "data": stamp} for key, stamp in [
        ("middle", "2026-12-13T10:00:00"), ("expired", "2026-12-10T09:00:00"),
        ("edge", "2026-12-11T09:00:00"), ("newest", "2026-12-14T10:00:01"),
        ("future", "2026-12-15T10:00:00"), ("invalid", "2026-12-40T00:00:00"),
    ]]
    errors = []

    def sync(slug):
        return cache.backfill(None, None, slug, rows, today, errors, get_body)

    first = sync("pierwszy")
    second = sync("drugi")
    assert calls == ["newest", "middle", "newest", "middle"]
    assert set(first) == set(second) == {"newest", "middle"}
    assert first["newest"] != second["newest"]
    assert cache.body(first["newest"], today) == "Treść wiadomości"
    assert set(sync("pierwszy")) == {"newest", "middle", "edge"}
    assert calls[-1] == "edge"
    assert len(calls) == 5
    assert not errors

    later = date(2026, 12, 17)
    assert cache.body(first["middle"], later) is None
    cache.prune(later)
    assert db.execute("SELECT COUNT(*) FROM gdansk_message_cache").fetchone()[0] == 2


def test_gpe_message_backfill_counts_failed_downloads_towards_limit(v, db, monkeypatch):
    from datetime import date

    monkeypatch.syspath_prepend(str(SRC.parent))
    import gdansk

    def missing(client, module, key):
        calls.append(key)
        raise gdansk.GdanskError("Niepoprawna treść")

    calls = []
    errors = []
    cache = v.GdanskBodyCache({"gdansk_message_fetch_limit": 1})
    rows = [{"apiGlobalKey": "starsza", "data": "2026-12-13T12:00:00"},
            {"apiGlobalKey": "nowsza", "data": "2026-12-14T12:00:00"}]
    assert cache.backfill(None, None, "test", rows, date(2026, 12, 14), errors, missing) == {}
    assert calls == ["nowsza"]
    assert len(errors) == 1


def test_gpe_background_body_requests_are_spaced_across_pupils_and_stop_on_rate_limit(v, db, monkeypatch):
    from datetime import date

    monkeypatch.syspath_prepend(str(SRC.parent))
    import gdansk

    elapsed = 100
    waits = []
    requests = []

    def sleep(seconds):
        nonlocal elapsed
        waits.append(seconds)
        elapsed += seconds

    def body(client, module, key):
        nonlocal elapsed
        requests.append((key, elapsed))
        elapsed += 2
        if key == "limit":
            raise httpx.HTTPStatusError("Limit", request=None, response=httpx.Response(429))
        return "Treść testowa"

    jitter = iter([0, 9, 4])
    monkeypatch.setattr(v, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
    monkeypatch.setattr(v, "secrets", SimpleNamespace(randbelow=lambda bound: next(jitter)))
    monkeypatch.setattr(gdansk, "message_body", body)
    fetch = v.GdanskBodyFetch(deadline=200, stopped=lambda: False)
    cache = v.GdanskBodyCache({})
    errors = []
    today = date(2026, 12, 14)

    def sync(slug, *keys):
        rows = [{"apiGlobalKey": key, "data": "2026-12-14T12:00:00"} for key in keys]
        return cache.backfill(None, None, slug, rows, today, errors, fetch)

    assert set(sync("pierwszy", "pierwsza", "druga")) == {"pierwsza", "druga"}
    assert not sync("drugi", "limit")
    assert not sync("trzeci", "pominięta")
    assert waits == [1, 10]
    assert requests == [("pierwsza", 100), ("druga", 103), ("limit", 115)]
    assert len(errors) == 1


def _plan_lesson(adnotacja=0, zmiany=()):
    # Kształt jak w /api/PlanZajec (#123, dane zanonimizowane).
    return {"data": "2026-12-15T00:00:00+01:00", "godzinaOd": "2026-12-15T09:50:00+01:00",
            "godzinaDo": "2026-12-15T10:35:00+01:00", "prowadzacy": "Kowalski Jan",
            "przedmiot": "Język polski", "sala": "116", "adnotacja": adnotacja, "zmiany": list(zmiany)}


def _zmiana(typ=1, skutek="brak"):
    return {"zmiana": 2, "typProwadzacego": typ, "dzien": None, "nrLekcji": None, "godzinaOd": None,
            "godzinaDo": None, "grupa": None, "zajecia": None, "sala": None, "prowadzacy": None,
            "informacjeNieobecnosc": skutek}


def test_lesson_status_nieobecny_wspomagajacy():
    # eduVULCAN: "Nieobecny nauczyciel wspomagający pierwszy, skutek: brak".
    assert edu_school._lesson_status(_plan_lesson(zmiany=[_zmiana()])) == "WSP"
    assert edu_school._lesson_status(_plan_lesson()) == ""


def test_lesson_status_pierwszenstwo():
    # Adnotacja i skutek "zwolnieni"/"okienko" wygrywają z nieobecnym wspomagającym.
    assert edu_school._lesson_status(_plan_lesson(adnotacja=1, zmiany=[_zmiana()])) == "ZAST"
    assert edu_school._lesson_status(_plan_lesson(adnotacja=3)) == "ODWOL"
    assert edu_school._lesson_status(_plan_lesson(zmiany=[_zmiana(skutek="Uczniowie zwolnieni do domu")])) == "ODWOL"
    assert edu_school._lesson_status(_plan_lesson(zmiany=[_zmiana(skutek="okienko")])) == "ODWOL"
    # Inny typ prowadzącego niż potwierdzony (1) - bez zgadywania.
    assert edu_school._lesson_status(_plan_lesson(zmiany=[_zmiana(typ=0)])) == ""
    assert edu_school._lesson_status(_plan_lesson(zmiany=["śmieci", None])) == ""


def test_lesson_status_z_api_mobilnego():
    # Ten sam status co z WWW: lesson_web (API mobilne) -> _lesson_status (#123).
    import hebe_web as hw
    raw = {"DateAt": "2026-12-15", "TimeSlot": {"Start": "09:50", "End": "10:35"},
           "Subject": {"Name": "Język polski"}, "TeacherPrimary": {"Name": "Jan", "Surname": "Kowalski"},
           "Substitution": {"ClassAbsence": False, "Subject": None, "TeacherPrimary": None,
                            "TeacherSecondaryAbsenceReasonId": 298,
                            "TeacherSecondaryAbsenceEffectName": "Brak"}}
    assert edu_school._lesson_status(hw.lesson_web(raw)) == "WSP"
    raw["Substitution"].update(TeacherAbsenceReasonId=12, TeacherAbsenceEffectName="okienko")
    assert edu_school._lesson_status(hw.lesson_web(raw)) == "ODWOL"



# _log_level_name: poziom logów z options.json (Docker bez walidacji schematu)
@pytest.mark.parametrize("config, expected", [
    ({}, "info"),
    ({"debug": True}, "debug"),
    ({"log_level": "TRACE"}, "trace"),
    ({"log_level": ""}, ""),                       # jak dotąd: "" -> gałąź INFO
    ({"log_level": None}, "info"),                 # wcześniej AttributeError przy starcie
    ({"log_level": None, "debug": True}, "debug"),
    ({"log_level": 5}, "info"),
])
def test_log_level_name(v, config, expected):
    assert edu_attr(v, "_log_level_name")(config) == expected


# ── feat-sec ──────────────────────────────────────────────────────────────

def _periods_client(response):
    return httpx.Client(transport=httpx.MockTransport(lambda r: response))


@pytest.mark.parametrize("response, ok", [
    (httpx.Response(200, json=[{"id": 1}]), True),
    (httpx.Response(500), False),
    (httpx.Response(200, text="<html>Przerwa techniczna</html>"), False),   # wcześniej wyjątek: logowanie wszystkich dzieci padało
    (httpx.Response(200, json=[]), False),
    (httpx.Response(200, json={"id": 1}), False),
])
def test_fetch_periods(v, response, ok):
    with _periods_client(response) as http:
        got = edu_attr(v, "_fetch_periods")(http, "eduvulcan.pl", "miasto", "k", "1", "Jan Kowalski")
    assert (got == [{"id": 1}]) if ok else (got is None)


def test_store_session_complete_writes_file(v, tmp_path, monkeypatch):
    pkl = tmp_path / "vul.json"
    patch_edu(monkeypatch, v, "VUL_PKL", str(pkl))
    edu_attr(v, "_store_session")([{"name": "c", "value": "1"}], [_STUDENT], [], complete=True)
    data = json.loads(pkl.read_text())
    assert data["students"] == [_STUDENT] and data["cookies"] == [{"name": "c", "value": "1"}]
    assert datetime.fromisoformat(data["saved_at"]).tzinfo is not None


def test_store_session_incomplete_drops_old_file(v, tmp_path, monkeypatch):
    # Dziecko pominięte przez błąd okresów nie może zniknąć z danych na 6 h.
    pkl = tmp_path / "vul.json"
    pkl.write_text('{"stara": 1}')
    patch_edu(monkeypatch, v, "VUL_PKL", str(pkl))
    edu_attr(v, "_store_session")([{"name": "c", "value": "1"}], [_STUDENT], [], complete=False)
    assert not pkl.exists()
    edu_attr(v, "_store_session")([{"name": "c", "value": "1"}], [_STUDENT], [], complete=False)   # brak pliku: bez błędu
    assert not pkl.exists()


@pytest.mark.parametrize("raw", [
    "[]",
    json.dumps({"saved_at": "FRESH", "students": [dict(_STUDENT, city="")], "cookies": [{"name": "c", "value": "1"}]}),
    json.dumps({"saved_at": "FRESH", "students": [{"slug": "x", "city": "m"}], "cookies": [{"name": "c", "value": "1"}]}),
    json.dumps({"saved_at": "FRESH", "students": [_STUDENT], "cookies": [{"name": "c"}]}),
    json.dumps({"saved_at": "FRESH", "students": [_STUDENT], "cookies": ["c"]}),
    json.dumps({"saved_at": "FRESH", "students": "x", "cookies": [{"name": "c", "value": "1"}]}),
])
def test_try_reuse_cached_session_rejects_malformed_entries(v, tmp_path, monkeypatch, raw):
    # Wcześniej: AttributeError/KeyError poza try -> koniec procesu i pętla restartów.
    _write_session(tmp_path, monkeypatch, v, None, raw.replace("FRESH", _fresh()))
    patch_edu(monkeypatch, v, "_probe_dziennik_session", lambda *a: pytest.fail("probe mimo złego cache"))
    assert edu_attr(v, "_try_reuse_cached_session")() is None


@pytest.mark.parametrize("hours_ago, due", [(1, False), (30, True)])
def test_retention_due_naive_marker(v, tmp_path, monkeypatch, hours_ago, due):
    marker = tmp_path / "marker"
    marker.write_text((datetime.now(timezone.utc) - timedelta(hours=hours_ago)).replace(tzinfo=None).isoformat())
    patch_edu(monkeypatch, v, "RETENTION_MARKER_PATH", str(marker))
    assert edu_attr(v, "_retention_due")() is due       # wcześniej TypeError -> koniec procesu


@pytest.mark.parametrize("body, expected", [
    ('{"AccessToken":"SEKRET","Login":"zostaje"}', '{"AccessToken":"***","Login":"zostaje"}'),
    ('{"token" : "SEKRET"}', '{"token" : "***"}'),
    ('{"Password":"SEKRET","totp_secret":"SEKRET"}', '{"Password":"***","totp_secret":"***"}'),
    ('{"CertificatePem":"SEKRET","PrivateKey":"SEKRET"}', '{"CertificatePem":"***","PrivateKey":"***"}'),
    ('Bearer eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl koniec', 'Bearer ***JWT*** koniec'),
    ('<input name="__RequestVerificationToken" type="hidden" value="SEKRET" />',
     '<input name="__RequestVerificationToken" type="hidden" value="***" />'),
    ('<input value="SEKRET" type="hidden" name="__RequestVerificationToken" />',
     '<input value="***" type="hidden" name="__RequestVerificationToken" />'),
    ('<input name="Szukaj" value="zostaje" />', '<input name="Szukaj" value="zostaje" />'),
    ('{"globalKeySkrzynka":"zostaje","tokenizer":"zostaje"}', '{"globalKeySkrzynka":"zostaje","tokenizer":"zostaje"}'),
])
def test_body_for_log_hides_secrets(v, body, expected):
    assert edu_attr(v, "_body_for_log")(body) == expected


@pytest.mark.parametrize("raw, ok", [
    ('{"id": 2, "type": "result", "success": true}', True),
    ('{"id": 2, "type": "result", "success": false, "error": {"code": "unauthorized"}}', False),
    ('[]', False), ('nie json', False), (None, False), ('', False),
])
def test_ws_result_ok(v, raw, ok):
    assert edu_attr(v, "_ws_result_ok")(raw) is ok


def test_publish_sensor_sync_logs_http_error(v, monkeypatch, caplog):
    patch_edu(monkeypatch, v, "_sent_hashes", {})
    patch_edu(monkeypatch, v, "_save_to_cache", lambda *a: None)
    monkeypatch.setattr(v.httpx, "post", lambda *a, **k: httpx.Response(401, text="401: Unauthorized"))
    with caplog.at_level("ERROR", logger=v.logger.name):
        edu_attr(v, "publish_sensor_sync")("sensor.test", 1, "Test")
    assert "HTTP 401 @ sensor.test" in caplog.text
    assert "sensor.test" not in v._sent_hashes


def test_publish_sensor_writes_cache_off_event_loop(v, monkeypatch):
    threads = []
    patch_edu(monkeypatch, v, "_sent_hashes", {})
    patch_edu(monkeypatch, v, "_save_to_cache", lambda e, s, a: threads.append(v.threading.current_thread().name))

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as ha:
            assert await v.publish_sensor(ha, "sensor.test", 1, "Test")
            assert await v.publish_sensor(ha, "sensor.test2", 1, "Test", cache_after_success=True)
    asyncio.run(go())
    assert len(threads) == 2 and all(t.startswith("ha-cache") for t in threads)


def test_samotny_surogat_z_api_nie_przerywa_zapisu_do_bazy(v, db):
    # .NET (UTF-16) potrafi uciąć emoji w połowie; json.loads przepuszcza "\ud83d",
    # a sqlite3 przy kodowaniu do UTF-8 rzucał UnicodeEncodeError dla całej partii.
    tresc = json.loads('{"t": "Wycieczka \\ud83d do muzeum"}')["t"]
    db.execute("CREATE TABLE t (a TEXT)")
    db.executemany("INSERT INTO t VALUES (?)", [(tresc,), ("Poprawny 😀",)])
    zapisane = [r[0] for r in db.execute("SELECT a FROM t ORDER BY rowid")]
    assert zapisane == ["Wycieczka \ufffd do muzeum", "Poprawny 😀"]
    kept, pominiete = edu_attr(v, "_fit_attr_list")([{"tresc": zapisane[0]}])
    assert (len(kept), pominiete) == (1, 0)
