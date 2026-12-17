"""Contract tests use public Wulkanowy fixtures, never real student data."""
import copy
import json
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "vultron"))
import gdansk

FIXTURES = Path(__file__).parent / "fixtures" / "gdansk"


def fixture(name):
    value = json.loads((FIXTURES / name).read_text())
    return value.get("data", value) if isinstance(value, dict) else value


def test_large_grade_reading_matches_card_fixture_and_shrinks_to_inline():
    raw = (FIXTURES / "grade_pages.json").read_text(encoding="utf-8")
    repeat = json.loads(raw)["repeat"]
    sample = json.loads(raw.replace("<powtórz-ż>", "ż" * repeat))
    root = gdansk.Reading(**sample["root"])
    assert len(json.dumps(root.attrs, ensure_ascii=False)) < gdansk.ATTRIBUTE_LIMIT
    assert gdansk.attribute_size(root.attrs) > gdansk.ATTRIBUTE_LIMIT

    readings = gdansk.partition_grades(root)
    assert len(readings) > 2
    assert [vars(reading) for reading in readings] == sample["readings"]
    assert all(gdansk.attribute_size(reading.attrs) <= gdansk.ATTRIBUTE_LIMIT for reading in readings)
    assert readings[-1].entity == root.entity
    assert readings[-1].state == root.state
    assert readings[-1].attrs["page_entities"] == [reading.entity for reading in readings[:-1]]

    root.attrs["lista_przedmiotow"][0]["oceny"] = root.attrs["lista_przedmiotow"][0]["oceny"][:1]
    root.state = 1
    assert gdansk.partition_grades(root) == [root]
    assert "page_entities" not in root.attrs


def test_new_grades_counts_repeated_grades_like_automations():
    old = [{"przedmiot": "Matematyka", "oceny": [{"w": "5", "d": "01.10", "i": "Kartkówka"}]}]
    new = [{"przedmiot": "Fizyka", "oceny": [{"w": "4", "d": "02.10", "i": "Test"}]},
           {"przedmiot": "Matematyka", "oceny": [{"w": "5", "d": "01.10", "i": "Kartkówka"},
                                                {"w": "5", "d": "01.10", "i": "Kartkówka"}]}]
    assert gdansk.new_grades(old, new) == [
        {"przedmiot": "Fizyka", "w": "4", "d": "02.10", "i": "Test"},
        {"przedmiot": "Matematyka", "w": "5", "d": "01.10", "i": "Kartkówka"},
    ]
    assert gdansk.new_grades(new, new) == []


def test_split_grade_list_reports_new_grades_since_previous_cycle(monkeypatch):
    # Automatyzacje nie widzą starej pełnej listy, gdy oceny są w częściach.
    descriptions = ["ż" * 6500, "ź" * 1500]
    abort = False

    def handler(request):
        endpoint = request.url.path.split("/")[-2].removesuffix(".mvc")
        if endpoint == "Oceny":
            data = {"Oceny": [{"Przedmiot": "Przedmiot testowy", "OcenyCzastkowe": [
                {"Wpis": "5", "NazwaKolumny": opis} for opis in descriptions]}]}
        elif endpoint in ("UczenDziennik", "UczenCache"):
            data = fixture(endpoint + ".json")
        else:
            return httpx.Response(403 if abort else 503)
        return httpx.Response(200, json={"success": True, "data": data})

    monkeypatch.setattr(gdansk, "client_for", lambda _: httpx.Client(transport=httpx.MockTransport(handler)))
    module = gdansk.Module("https://uonetplus-uczen.edu.gdansk.pl/gdansk/test/", {}, [])
    history = {}
    entity = "sensor.vultron_oceny_jan_kowalski_p1"

    def collect():
        _, _, periods = gdansk.snapshot([module], None, {}, today=date(2016, 10, 3), grade_history=history)
        return next(period for period in periods if period.entity == entity)

    baseline = collect()
    assert baseline.readings[-1].attrs["nowe_oceny"] == []
    history[entity] = (baseline.subjects, True)

    descriptions.append("Nowa kartkówka")
    abort = True
    with pytest.raises(gdansk.AuthenticationError):
        collect()
    assert history[entity] == (baseline.subjects, True)

    abort = False
    updated = collect()
    added = updated.readings[-1].attrs["nowe_oceny"]
    assert [(x["przedmiot"], x["w"], x["i"]) for x in added] == [("Przedmiot testowy", "5", "Nowa kartkówka")]
    assert added[0]["wykryto"]
    history[entity] = (updated.subjects, True)
    assert collect().readings[-1].attrs["nowe_oceny"] == []

    descriptions[:] = ["Nowa kartkówka", "Krótka"]
    inline = collect().readings[-1]
    assert "page_entities" not in inline.attrs
    assert [grade["i"] for grade in inline.attrs["nowe_oceny"]] == ["Krótka"]


def test_grade_bursts_publish_all_alerts_in_bounded_batches():
    large = {"w": "5", "i": "ż" * 7000, "d": "14.12"}
    # Identyczne oceny i długi opis w kilku partiach powiadomień.
    repeat = {**large, "i": "ź" * 1024}
    grades = [large, *([repeat] * 40), {"w": "4", "i": "Krótka", "d": "14.12"}]
    subjects = [{"przedmiot": "Matematyka", "oceny": grades}]
    root = gdansk.Reading("sensor.test_oceny", len(grades), "Oceny testowe",
                          {"lista_przedmiotow": subjects, "oceny_opisowe": []})
    readings = gdansk.partition_grades(root, gdansk.new_grades([], subjects))
    pages = [r for r in readings if r.entity != root.entity]
    batches = [r.attrs["nowe_oceny"] for r in readings if r.entity == root.entity]
    assert len(batches) > 2
    assert readings[:len(pages)] == pages
    assert all(gdansk.grade_attribute_size(r.name, r.attrs) <= gdansk.ATTRIBUTE_LIMIT for r in readings)
    assert len({batch[0]["wykryto"] for batch in batches}) == len(batches)
    assert batches[0][0]["i"].endswith("…")
    assert batches[-1][-1]["i"] == "Krótka"
    assert sum(map(len, batches)) == len(grades)
    published_grades = [grade for page in pages for subject in page.attrs["lista_przedmiotow"]
                        for grade in subject["oceny"]]
    assert published_grades == grades


def test_failed_login_does_not_expose_portal_text_and_cleans_up_browser(monkeypatch):
    from selenium.common.exceptions import TimeoutException
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait

    entered, clicked, cleaned = [], [], []
    field = SimpleNamespace(send_keys=entered.append)
    form = SimpleNamespace(
        get_attribute=lambda _: "https://logowanie.edu.gdansk.pl/Login",
        find_element=lambda *_: SimpleNamespace(click=lambda: clicked.append(True)),
    )
    password = SimpleNamespace(send_keys=entered.append, find_element=lambda *_: form)

    def find_element(by, value):
        assert (by, value) == (By.ID, "Password")  # Never read the page's body.
        return password

    driver = SimpleNamespace(
        get=lambda _: None, current_url="https://logowanie.edu.gdansk.pl/Login",
        find_element=find_element, service=object(), quit=lambda: cleaned.append("quit"),
    )
    calls = []

    def until(*_):
        calls.append(True)
        if len(calls) == 1:
            return field
        raise TimeoutException()

    monkeypatch.setattr(WebDriverWait, "until", until)
    config = {"username": "synthetic-account", "password": "synthetic-value"}
    with pytest.raises(gdansk.AuthenticationError) as error:
        gdansk.authenticate(config, lambda: driver, lambda service: cleaned.append(service))
    assert entered == list(config.values())
    assert clicked == [True]
    assert cleaned == ["quit", driver.service]
    assert all(value not in str(error.value) for value in config.values())


@pytest.mark.parametrize("url", [
    "http://uonetplus-uczen.edu.gdansk.pl/gdansk/zsp2/App",
    "https://uonetplus-uczen.edu.gdansk.pl.evil.example/gdansk/App",
    "https://uonetplus-uczen.edu.gdansk.pl@evil.example/gdansk/App",
    "https://user:password@uonetplus-uczen.edu.gdansk.pl/gdansk/App",
    "https://uonetplus-uczen.edu.gdansk.pl:8443/gdansk/App",
    "https://uczen.eduvulcan.pl/gdansk/App",
    "https://uonetplus-uczen.edu.gdansk.pl/other/App",
])
def test_session_headers_never_go_to_unexpected_origin(url):
    with pytest.raises(gdansk.GdanskError):
        gdansk.checked_url(url, gdansk.STUDENT_HOST)


def test_module_headers_parse_both_javascript_object_and_assignment():
    value = gdansk.module_headers("antiForgeryToken: 'a-token', appGuid = 'a-guid'; version:'26.06.0007.66577'")
    assert value["X-V-AppVersion"] == "26.06.0007.66577"
    assert value["X-V-RequestVerificationToken"] == "a-token"
    with pytest.raises(gdansk.AuthenticationError):
        gdansk.module_headers("<form>Sign in again</form>")


@pytest.mark.parametrize("response", [
    httpx.Response(302, headers={"Location": "https://evil.example/"}),
    httpx.Response(401), httpx.Response(403),
])
def test_expired_session_is_not_an_empty_diary(response):
    with pytest.raises(gdansk.AuthenticationError):
        gdansk.response_json(response)


@pytest.mark.parametrize("response", [httpx.Response(200, text="<html>Login</html>"),
                                           httpx.Response(200, json={"success": False, "data": []}),
                                           httpx.Response(500)])
def test_server_failure_is_not_published_as_zero(response):
    with pytest.raises(gdansk.GdanskError):
        gdansk.response_json(response)


def test_read_client_rejects_write_endpoints():
    with pytest.raises(gdansk.GdanskError):
        gdansk.read_api(None, None, "Usprawiedliwienia")


def test_current_school_year_and_explicit_student_selection():
    rows = fixture("UczenDziennik.json")
    old = copy.deepcopy(rows[0])
    old["DziennikRokSzkolny"] = 2015
    rows.append(old)
    student = gdansk.current_diaries(rows, date(2016, 10, 3), "Jan Kowalski")
    assert len(student) == 1
    assert student[0]["slug"] == "jan_kowalski"
    assert gdansk.current_diaries(rows, date(2016, 10, 3), "Inny Uczeń") == []
    next_year = gdansk.current_diaries(rows, date(2017, 9, 1))
    assert next_year and all(x["DziennikRokSzkolny"] == 2017 for x in next_year)


def test_student_switch_replaces_old_context_cookies():
    client = httpx.Client()
    client.cookies.set("idBiezacyUczen", "999", domain=".edu.gdansk.pl", path="/gdansk")
    client.cookies.set("idBiezacyUczen", "777", domain=gdansk.STUDENT_HOST, path="/")
    diary = fixture("UczenDziennik.json")[0]
    gdansk.select_diary(client, None, diary)
    assert client.cookies.get("idBiezacyUczen") == str(diary["IdUczen"])
    client.close()


def test_grade_text_and_full_description_survive_without_invented_average():
    diary = gdansk.current_diaries(fixture("UczenDziennik.json"), date(2016, 10, 3))[0]
    data = fixture("Oceny.json")
    data["Oceny"][0]["OcenyCzastkowe"][0]["Wpis"] = "6p"
    description = "Na sprawdzian:\n" + "Pełny zakres materiału\n" * 200
    data["Oceny"][0]["OcenyCzastkowe"][0]["NazwaKolumny"] = description
    reading = gdansk.grades(data, diary["Okresy"][0], diary, date(2016, 10, 3))
    first = reading.attrs["lista_przedmiotow"][0]
    assert first["oceny"][0]["w"] == "6p"
    assert first["oceny"][0]["i"] == description.strip()
    assert first["srednia"] is None
    assert reading.attrs["active_period"] is True
    assert reading.state == sum(len(s["oceny"]) for s in reading.attrs["lista_przedmiotow"])


def test_timetable_dates_cancellations_substitutions_and_free_days():
    lessons, free = gdansk.timetable(fixture("PlanLekcji.json"))
    assert any(x["p"] == "Matematyka" and x["d"] == "2018-09-24" and x["g"] == "07:10-07:55" for x in lessons)
    assert any(x["st"] == "ODWOL" for x in lessons)
    assert any(x["st"] == "ZAST" and x["p"] == "Geografia" and x["s"] == "23" and x["n"] == "Światowy Michał" for x in lessons)
    assert free[0]["d"] == "2018-09-27"
    assert "przerwa" in free[0]["n"]


def test_gpe_object_cells_preserve_timetable_and_tooltips():
    old = fixture("PlanLekcji.json")
    modern = copy.deepcopy(old)
    modern["Rows"] = [{f"field{i + 1}": {"Description": cell, "Tooltip": ""}
                       for i, cell in enumerate(row)} for row in old["Rows"]]
    assert gdansk.timetable(modern) == gdansk.timetable(old)
    modern["Rows"][0]["field2"]["Tooltip"] = "<p>Pełna informacja</p><p>Drugi akapit</p>"
    lessons, _ = gdansk.timetable(modern)
    lesson = next(x for x in lessons if x["p"] == "Matematyka" and x["d"] == "2018-09-24")
    assert "Pełna informacja\nDrugi akapit" in lesson["opis"]
    assert any(x["st"] == "WLASNE" for x in lessons)


def test_attendance_categories_and_lesson_times_are_preserved():
    rows = gdansk.attendance(fixture("Frekwencja.json"), fixture("UczenCache.json"))
    assert rows[0]["d"] == "2018-10-02"
    assert rows[0]["t"] == "08:00"
    assert rows[0]["k"] == 1


def test_both_attendance_statistics_contracts_render_on_vultron_card():
    pct, rows = gdansk.statistics(fixture("FrekwencjaStatystyki.json"))
    assert pct == 76.19
    assert set(rows[0]) == {"k", "m", "s1", "s2", "r"}
    pct, rows = gdansk.statistics({"Podsumowanie": 90, "Statystyki": [
        {"NazwaTypuFrekwencji": "Obecność", "Wrzesien": 9, "Razem": 9}
    ]})
    assert pct == 90
    assert rows[0]["m"]["9"] == 9
    assert rows[0]["s1"] is None


def test_assignments_preserve_multiline_description():
    homework = fixture("Homework.json")
    result = gdansk.assignments(fixture("Sprawdziany.json"), homework)
    assert any(x["typ"] == "Kartkówka" for x in result)
    task = next(x for x in result if x["id"] == "homework_1445838")
    assert "str 231" in task["opis"] and "str 254" in task["opis"]
    assert "\n" in task["opis"]


@pytest.mark.parametrize("large_grades", [False, True])
def test_full_snapshot_contract_and_partial_failure_preserve_other_sections(monkeypatch, large_grades):
    requests = []
    mapping = {"UczenDziennik": "UczenDziennik.json", "UczenCache": "UczenCache.json",
               "Oceny": "Oceny.json", "PlanZajec": "PlanLekcji.json", "Frekwencja": "Frekwencja.json",
               "FrekwencjaStatystyki": "FrekwencjaStatystyki.json", "Sprawdziany": "Sprawdziany.json",
               "Homework": "Homework.json", "UwagiIOsiagniecia": "UwagiIOsiagniecia.json"}

    def handler(request):
        requests.append(request)
        assert request.method == "POST" and request.url.path.endswith(".mvc/Get")
        endpoint = request.url.path.split("/")[-2].removesuffix(".mvc")
        body = json.loads(request.content)
        if endpoint == "Homework":
            assert body["statusFilter"] == -1
        if endpoint == "Zebrania":
            return httpx.Response(503)
        data = fixture(mapping[endpoint])
        if endpoint == "Oceny" and large_grades:
            data = {"Oceny": [{"Przedmiot": "Przedmiot testowy", "OcenyCzastkowe": [
                {"Wpis": "5", "NazwaKolumny": opis} for opis in ["ż" * 6500, "ź" * 1500]
            ]}]}
        return httpx.Response(200, json={"success": True, "data": data})

    monkeypatch.setattr(gdansk, "client_for", lambda _: httpx.Client(transport=httpx.MockTransport(handler)))
    module = gdansk.Module("https://uonetplus-uczen.edu.gdansk.pl/gdansk/test/", {}, [])
    readings, errors, periods = gdansk.snapshot([module], None, {}, today=date(2016, 10, 3))
    entities = {r.entity: r for r in readings}
    entities.update((r.entity, r) for period in periods for r in period.readings)
    root = entities["sensor.vultron_oceny_jan_kowalski_p1"]
    if large_grades:
        pages = [entities[page] for page in root.attrs["page_entities"]]
        assert root.state == 2
        assert all(gdansk.attribute_size(r.attrs) <= gdansk.ATTRIBUTE_LIMIT for r in [*pages, root])
        assert [o["i"] for page in pages for p in page.attrs["lista_przedmiotow"] for o in p["oceny"]] == [
            "ż" * 6500, "ź" * 1500,
        ]
    else:
        assert "page_entities" not in root.attrs
    assert "sensor.vultron_plan_jan_kowalski_next" in entities
    assert "sensor.vultron_zebrania_jan_kowalski" not in entities
    assert any(e.startswith("Zebrania:") for e in errors)
    assert any(e.startswith("Wiadomości:") for e in errors)
    assert len(requests) >= 20


@pytest.mark.parametrize("mailbox_name", ["Jan Kowalski – R", "Opiekun Testowy Adam, Kowalski Jan (SP1)"])
def test_messages_only_use_get_and_never_mark_as_read(mailbox_name):
    calls = []
    def handler(request):
        calls.append(request)
        assert request.method == "GET"
        if request.url.path.endswith("Skrzynki"):
            return httpx.Response(200, json=[{"globalKey": "fake-key", "nazwa": mailbox_name}])
        assert request.url.path.endswith("OdebraneSkrzynka")
        return httpx.Response(200, json=[{"id": 123, "data": "2026-09-20T12:00:00", "przeczytana": False,
                                         "temat": "Wycieczka", "korespondenci": "Nauczyciel"}])
    module = gdansk.Module("https://uonetplus-wiadomosciplus.edu.gdansk.pl/gdansk/", {}, [])
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        readings = gdansk.message_readings(client, module, [{"name": "Jan Kowalski", "slug": "jan_kowalski"}])
    assert readings[0].state == 1
    assert readings[0].attrs["wiadomosci"][0]["przeczytana"] is False
    assert readings[0].attrs["wiadomosci"][0]["url"].endswith("/gdansk/App/odebrane")
    assert len(calls) == 2


def test_ambiguous_mailbox_is_not_assigned_to_wrong_child():
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=[
        {"globalKey": "1", "nazwa": "Jan Kowalski – R"}, {"globalKey": "2", "nazwa": "Jan Kowalski – U"}]))
    module = gdansk.Module("https://uonetplus-wiadomosciplus.edu.gdansk.pl/gdansk/", {}, [])
    with httpx.Client(transport=transport) as client, pytest.raises(gdansk.GdanskError):
        gdansk.message_readings(client, module, [{"name": "Jan Kowalski", "slug": "jan_kowalski"}])


def test_gpe_message_body_uses_read_only_details_and_keeps_raw_key_off_sensors():
    module = gdansk.Module("https://uonetplus-wiadomosciplus.edu.gdansk.pl/gdansk/", {}, [])
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        if request.url.path.endswith("/Skrzynki"):
            return httpx.Response(200, json=[{"globalKey": "test-inbox", "nazwa": "Uczeń Testowy"}])
        if request.url.path.endswith("/OdebraneSkrzynka"):
            return httpx.Response(200, json=[{"apiGlobalKey": "test-message-key", "przeczytana": False}])
        assert request.url.path.endswith("/WiadomoscSzczegoly")
        assert request.url.params["apiGlobalKey"] == "test-message-key"
        return httpx.Response(200, json={"tresc": "<p>Linia 1<br>Linia 2</p><script>Pomijamy</script>"})

    def cached_bodies(client, module, slug, rows):
        assert slug == "test"
        key = rows[0]["apiGlobalKey"]
        assert gdansk.message_body(client, module, key) == "Linia 1\nLinia 2"
        # Sztuczny body_id bez losowo wyglądającego ciągu (gitleaks: generic-api-key).
        return {key: "1" * 16}

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        readings = gdansk.message_readings(client, module, [{"name": "Uczeń Testowy", "slug": "test"}], cached_bodies)
    message = readings[-1].attrs["wiadomosci"][0]
    assert "test-message-key" not in json.dumps(message)
    assert message["tresc"] == ""
    assert message["przeczytana"] is False
    assert message["body_id"] == "1" * 16
    assert len(requests) == 3


def test_large_mailbox_preserves_order_titles_and_unread_total_across_pages():
    messages = [{"temat": f"Wiadomość {i}: " + "Pełny tytuł łóżź " * 90,
                 "przeczytana": i % 3 == 0} for i in range(71)]
    readings = gdansk.partition_messages(messages, {"name": "Jan Kowalski", "slug": "jan_kowalski"})
    root = readings[-1]
    entities = {r.entity: r for r in readings}
    assert root.state == sum(not m["przeczytana"] for m in messages)
    assert root.attrs["total"] == len(messages)
    assert root.attrs["page_entities"]
    restored = root.attrs["wiadomosci"] + [m for e in root.attrs["page_entities"]
                                          for m in entities[e].attrs["wiadomosci"]]
    assert restored == messages
    assert all(len(json.dumps(r.attrs, ensure_ascii=False).encode("utf-8")) < 14000 for r in readings)


def test_single_oversize_message_fails_explicitly_without_truncation():
    with pytest.raises(gdansk.GdanskError):
        gdansk.partition_messages([{"temat": "ł" * 13000, "przeczytana": False}],
                                  {"name": "Jan Kowalski", "slug": "jan_kowalski"})


def test_client_for_sends_only_module_cookies_and_never_follows_redirects():
    # Ciasteczka spoza hosta modułu (np. portal logowania, obca domena) nie
    # trafiają do klienta API; przekierowanie nie jest wykonywane z nagłówkami sesji.
    module = gdansk.Module(
        "https://uonetplus-uczen.edu.gdansk.pl/gdansk/test/",
        {"X-V-RequestVerificationToken": "a-token"},
        [{"name": "modul", "value": "1", "domain": "uonetplus-uczen.edu.gdansk.pl", "path": "/gdansk"},
         {"name": "wspolne", "value": "2", "domain": ".edu.gdansk.pl"},
         {"name": "bez_domeny", "value": "3"},
         {"name": "logowanie", "value": "4", "domain": "logowanie.edu.gdansk.pl"},
         {"name": "obce", "value": "5", "domain": "evil.example"},
         {"name": "podobne", "value": "6", "domain": "gdansk.pl.evil.example"}],
    )
    with gdansk.client_for(module) as client:
        kept = {c.name: (c.domain, c.path) for c in client.cookies.jar}
        assert set(kept) == {"modul", "wspolne", "bez_domeny"}
        assert kept["modul"] == ("uonetplus-uczen.edu.gdansk.pl", "/gdansk")
        assert kept["bez_domeny"] == ("uonetplus-uczen.edu.gdansk.pl", "/")
        assert client.follow_redirects is False
        assert client.headers["X-V-RequestVerificationToken"] == "a-token"
        assert client.headers["Referer"] == module.base + "App"


def test_meetings_are_published_from_fixture(monkeypatch):
    # Ścieżka poprawna zebrań (błąd 503 sprawdza test pełnego snapshotu).
    mapping = {"UczenDziennik": "UczenDziennik.json", "UczenCache": "UczenCache.json",
               "Oceny": "Oceny.json", "PlanZajec": "PlanLekcji.json", "Frekwencja": "Frekwencja.json",
               "FrekwencjaStatystyki": "FrekwencjaStatystyki.json", "Sprawdziany": "Sprawdziany.json",
               "Homework": "Homework.json", "UwagiIOsiagniecia": "UwagiIOsiagniecia.json",
               "Zebrania": "Zebrania.json"}

    def handler(request):
        endpoint = request.url.path.split("/")[-2].removesuffix(".mvc")
        return httpx.Response(200, json={"success": True, "data": fixture(mapping[endpoint])})

    monkeypatch.setattr(gdansk, "client_for", lambda _: httpx.Client(transport=httpx.MockTransport(handler)))
    module = gdansk.Module("https://uonetplus-uczen.edu.gdansk.pl/gdansk/test/", {}, [])
    readings, errors, _ = gdansk.snapshot([module], None, {}, today=date(2016, 10, 3))
    meetings = {r.entity: r for r in readings}["sensor.vultron_zebrania_jan_kowalski"]
    assert not any(e.startswith("Zebrania:") for e in errors)
    assert meetings.state == 2
    first, second = meetings.attrs["zebrania"]
    assert (first["id"], first["data"], first["godzina"], first["online"]) == (3737, "2020-01-08", "17:00", "")
    assert "Spotkanie z rodzicami" in first["opis"] and "Podsumowanie I semestru" in first["opis"]
    assert (second["data"], second["godzina"]) == ("2019-09-06", "16:30")
    assert "Kowalski Mieczysław" not in second["opis"]  # lista obecnych nie trafia do encji
    assert meetings.attrs["provider"] == "gdansk"


def test_null_w_liscie_psuje_tylko_swoja_sekcje(monkeypatch):
    # {"Frekwencje": [null]} dawał AttributeError, który section() przepuszczał:
    # przepadał cały odczyt GPE, a nie tylko frekwencja.
    mapping = {"UczenDziennik": "UczenDziennik.json", "UczenCache": "UczenCache.json",
               "Oceny": "Oceny.json", "PlanZajec": "PlanLekcji.json",
               "FrekwencjaStatystyki": "FrekwencjaStatystyki.json", "Sprawdziany": "Sprawdziany.json",
               "Homework": "Homework.json", "UwagiIOsiagniecia": "UwagiIOsiagniecia.json",
               "Zebrania": "Zebrania.json"}

    def handler(request):
        endpoint = request.url.path.split("/")[-2].removesuffix(".mvc")
        data = {"Frekwencje": [None]} if endpoint == "Frekwencja" else fixture(mapping[endpoint])
        return httpx.Response(200, json={"success": True, "data": data})

    monkeypatch.setattr(gdansk, "client_for", lambda _: httpx.Client(transport=httpx.MockTransport(handler)))
    module = gdansk.Module("https://uonetplus-uczen.edu.gdansk.pl/gdansk/test/", {}, [])
    readings, errors, _ = gdansk.snapshot([module], None, {}, today=date(2016, 10, 3))
    assert "Frekwencja: AttributeError" in errors
    assert "sensor.vultron_zebrania_jan_kowalski" in {r.entity for r in readings}


def test_odrzucony_html_psuje_tylko_swoja_sekcje(monkeypatch):
    # bs4.ParserRejectedMarkup (stary parser HTML Pythona, fuzzing w CI) nie jest
    # ValueError: section() go przepuszczał i przepadał cały odczyt GPE.
    mapping = {"UczenDziennik": "UczenDziennik.json", "UczenCache": "UczenCache.json",
               "Oceny": "Oceny.json", "PlanZajec": "PlanLekcji.json", "Frekwencja": "Frekwencja.json",
               "FrekwencjaStatystyki": "FrekwencjaStatystyki.json", "Sprawdziany": "Sprawdziany.json",
               "Homework": "Homework.json", "UwagiIOsiagniecia": "UwagiIOsiagniecia.json",
               "Zebrania": "Zebrania.json"}

    def handler(request):
        endpoint = request.url.path.split("/")[-2].removesuffix(".mvc")
        return httpx.Response(200, json={"success": True, "data": fixture(mapping[endpoint])})

    def rejecting_plain(value):
        raise gdansk.ParserRejectedMarkup("odrzucone")

    monkeypatch.setattr(gdansk, "client_for", lambda _: httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(gdansk, "plain", rejecting_plain)
    module = gdansk.Module("https://uonetplus-uczen.edu.gdansk.pl/gdansk/test/", {}, [])
    readings, errors, _ = gdansk.snapshot([module], None, {}, today=date(2016, 10, 3))
    assert "Zebrania: ParserRejectedMarkup" in errors
    assert "sensor.vultron_freq_jan_kowalski" in {r.entity for r in readings}   # frekwencja bez HTML
