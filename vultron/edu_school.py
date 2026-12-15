"""Fetchery szkoły eduVULCAN (faza 4 refaktoru, przeniesione z vultron.py bez zmian).

Bez `import vultron`: zależności i stałe z konfiguracji (HA_URL, HA_HEADERS,
CALENDAR_ENTITY; czytane przy starcie albo przez GPE, więc zostają w vultron.py)
daje init(), wołane przez vultron._edu_bind().
"""
import asyncio
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import httpx

from edu_api import _dicts, _json, vulcan_client
from edu_auth import _session_cookies
from edu_db import _delete_missing, db_session
from edu_util import (
    _date_or_empty, _fit_attr_list, _fold_pl, _min_api_date, _parse_cal_dt, _remark_row, _safe_int,
    _subject_summary, _txt, _zebrania_attrs, bind_deps, clean_html, clean_text, slugify,
)

logger = logging.getLogger("Vultron")

# Status zajęć własnych (z kalendarza HA); statusy z Vulcana to ZAST/PRZEN/ODWOL/NIEOB.
STATUS_WLASNE = "WLASNE"
# Nieobecny nauczyciel wspomagający, lekcja się odbywa (#123).
STATUS_WSP = "WSP"


MAPA_STATUSOW: dict[int, str] = {0: "", 1: "ZAST", 2: "PRZEN", 3: "ODWOL", 4: "NIEOB"}


def _lesson_status(lesson: dict, name: str = "") -> str:
    """Status lekcji z /api/PlanZajec. Kolejność: adnotacja (ZAST/PRZEN/ODWOL/NIEOB),
    skutek nieobecności "zwolnieni"/"okienko" (ODWOL), nieobecny wspomagający (WSP).
    Wspomagający: zmiana 2 + typProwadzacego 1 ("Nieobecny nauczyciel wspomagający
    pierwszy" w eduVULCAN). Inne typy bez próbki - nie zgadujemy."""
    st = MAPA_STATUSOW.get(_safe_int(lesson.get("adnotacja")), "")
    if st:
        return st
    zmiany = _dicts(lesson.get("zmiany"), "zmiany planu", name)
    inf = " ".join(_txt(c.get("informacjeNieobecnosc")).lower() for c in zmiany)
    if "zwolnieni" in inf or "okienko" in inf:
        return "ODWOL"
    if any(_safe_int(c.get("zmiana")) == 2 and _safe_int(c.get("typProwadzacego")) == 1 for c in zmiany):
        return STATUS_WSP
    return ""
MAPA_FREKWENCJI: dict[int, str] = {
    1: "Obecność", 2: "Nieobecność", 3: "Usprawiedliwiona",
    4: "Spóźnienie", 5: "Spóźnienie uspraw.", 6: "Szkolne", 7: "Zwolnienie",
}
MAPA_TYP_TERMINARZA: dict[int, str] = {
    1: "Sprawdzian", 2: "Kartkówka", 3: "Klasówka", 4: "Zadanie domowe",
}

# Ustawiane przez init(); do tego czasu fetchery nie działają.
_DEPS = ("publish_sensor", "db_connect", "db_lock", "HA_URL", "HA_HEADERS", "CALENDAR_ENTITY")
publish_sensor = db_connect = db_lock = None
HA_URL = HA_HEADERS = CALENDAR_ENTITY = None


def init(**deps) -> None:
    """Zależności z vultron.py, tylko nazwy z _DEPS."""
    bind_deps(globals(), _DEPS, deps)


async def _fetch_grades(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                        base: str, s: dict) -> None:
    slug, key, id_dz, name = s["slug"], s["key"], s["idDziennik"], s["uczen"]
    logger.info("--> [%s] Pobieram oceny...", name)

    res_per = await client.get(f"{base}/api/OkresyKlasyfikacyjne",
                               params={"key": key, "idDziennik": id_dz})
    if res_per.status_code != 200:
        logger.warning("[%s] błąd okresów: %d", name, res_per.status_code)
        return

    for period in _dicts(_json(res_per, "okresy", name), "okresy", name):
        try:
            p_id  = str(period["id"])
            p_num = int(period["numerOkresu"])
        except (KeyError, TypeError, ValueError) as e:
            logger.warning("[%s] pominięto niepoprawny okres klasyfikacyjny: %s", name, e)
            continue

        res_g = await client.get(f"{base}/api/Oceny",
                                 params={"key": key, "idOkresKlasyfikacyjny": p_id})
        if res_g.status_code != 200:
            continue

        subjects: dict[str, dict] = {}       # przedmiot → _subject_summary()
        subj_periodic: dict[str, dict] = {}  # przedmiot → oceny okresowe
        new_g = 0

        async with db_session(db_lock, db_connect) as conn:
            cur = conn.cursor()

            # Porównujemy pełne wpisy (kolumna, ocena, data): kolumna z poprawą
            # ma dwie oceny, więc samo porównanie kolumn zawyżałoby licznik nowych.
            cur.execute(
                "SELECT id_kolumny, ocena, data FROM grades WHERE student_slug=? AND period_id=?",
                (slug, p_id),
            )
            existing_entries = {(r[0], r[1], r[2]) for r in cur.fetchall()}

            rows_to_insert: list[tuple] = []
            oceny_json = _json(res_g, "oceny", name)
            przedmioty = oceny_json.get("ocenyPrzedmioty") if isinstance(oceny_json, dict) else None
            # Zła odpowiedź: pomijamy okres, zapisane oceny i sensor zostają.
            if not isinstance(oceny_json, dict) or not isinstance(przedmioty, (list, type(None))):
                logger.warning("[%s] oceny P%s: nieoczekiwany format odpowiedzi - pomijam", name, p_num)
                continue
            ustawienia = oceny_json.get("ustawienia")
            # Brak klucza = traktujemy jak włączone (średnia z API wiążąca).
            srednie_wlaczone = (ustawienia if isinstance(ustawienia, dict) else {}).get("isSredniaAndPunkty") is not False
            for p_item in _dicts(przedmioty, "oceny: przedmioty", name):
                subj = p_item.get("przedmiotNazwa")
                subj = "Inne" if subj is None else _txt(subj)
                # Kolumny i oceny tylko jako słowniki (też dla _subject_summary).
                kolumny = [dict(k, oceny=_dicts(k.get("oceny"), "oceny cząstkowe", name))
                           for k in _dicts(p_item.get("kolumnyOcenyCzastkowe"), "kolumny ocen", name)]
                # oceny okresowe i proponowane przedmiotu
                subj_periodic[subj] = {
                    "proponowana": _txt(p_item.get("proponowanaOcenaOkresowa")).strip() or None,
                    "okresowa":    _txt(p_item.get("ocenaOkresowa")).strip() or None,
                }
                # przedmiot bez ocen cząstkowych (np. Zachowanie) też trafia na listę
                subjects[subj] = _subject_summary(dict(p_item, kolumnyOcenyCzastkowe=kolumny), srednie_wlaczone)
                for kol in kolumny:
                    id_k = str(kol.get("idKolumny", "0"))
                    desc = f"{kol.get('kategoriaKolumny') or ''}: {kol.get('nazwaKolumny') or ''}".strip(": ")
                    for o in kol["oceny"]:
                        v, dt = str(o.get("wpis", "")), str(o.get("dataOceny", ""))
                        if (id_k, v, dt) not in existing_entries:
                            new_g += 1
                        rows_to_insert.append((id_k, slug, subj, v, dt, desc, p_id))

            # Pełna podmiana ocen okresu (usuwa też wycofane). Tylko gdy API
            # zwróciło oceny; pusta lub uszkodzona odpowiedź nie kasuje historii.
            if rows_to_insert:
                cur.execute(
                    "DELETE FROM grades WHERE student_slug=? AND period_id=?",
                    (slug, p_id),
                )
                cur.executemany(
                    "INSERT INTO grades VALUES (?,?,?,?,?,?,?)",
                    rows_to_insert,
                )
            conn.commit()

        def _map_grade_to_num(raw):
            """Ocena słowna lub cyfrowa -> liczba; "cyfra/cyfra" daje mniejszą.
            None, gdy nie da się zmapować."""
            if not raw:
                return None
            s = raw.strip().lower()
            # słowne → cyfra
            _WORD_MAP = {
                "celujący": 6, "celująca": 6, "wzorowe": 6,
                "bardzo dobry": 5, "bardzo dobra": 5, "bardzo dobre": 5,
                "dobry": 4, "dobra": 4, "dobre": 4,
                "dostateczny": 3, "dostateczna": 3, "poprawne": 3,
                "mierny": 2, "mierna": 2, "nieodpowiednie": 2,
                "niedostateczny": 1, "niedostateczna": 1, "naganne": 1,
            }
            if s in _WORD_MAP:
                return float(_WORD_MAP[s])
            # format cyfra/cyfra → bierz mniejszą
            m_slash = re.fullmatch(r"(\d+)\s*/\s*(\d+)", s)
            if m_slash:
                return float(min(int(m_slash.group(1)), int(m_slash.group(2))))
            # cyfra 1-6, opcjonalnie z częścią dziesiętną lub +/- (jak w _grade_value)
            m_dec = re.fullmatch(r"([1-6])(?:[.,](\d+))?([+-])?", s)
            if m_dec:
                v = float(m_dec.group(1))
                if m_dec.group(2):
                    v += float("0." + m_dec.group(2))
                elif m_dec.group(3) == "+":
                    v += 0.5
                elif m_dec.group(3) == "-":
                    v -= 0.25
                # "6+" i "1-" wychodziłyby poza skalę 1-6 - przycinamy.
                return min(6.0, max(1.0, v))
            return None

        lista =[]
        prop_vals: list[float] = []   # do średniej proponowanych ocen okresowych
        okr_vals:  list[float] = []   # do średniej końcowych ocen okresowych

        for subj_name, summary in subjects.items():
            periodic = subj_periodic.get(subj_name, {})

            # oceny końcowe (tylko gdy serwer je zwrócił)
            proponowana_raw = periodic.get("proponowana")
            okresowa_raw    = periodic.get("okresowa")
            proponowana_num = _map_grade_to_num(proponowana_raw)
            okresowa_num    = _map_grade_to_num(okresowa_raw)

            # Do średnich nie liczymy Zachowania
            if subj_name.strip().lower() != "zachowanie":
                if proponowana_num is not None:
                    prop_vals.append(proponowana_num)
                if okresowa_num is not None:
                    okr_vals.append(okresowa_num)

            lista.append({
                "przedmiot":        subj_name,
                "oceny":            summary["oceny"],
                "srednia":          summary["srednia"],
                "srednia_zrodlo":   summary["srednia_zrodlo"],
                "srednia_proc":     summary["srednia_proc"],
                "proponowana":      proponowana_raw,
                "proponowana_num":  proponowana_num,
                "okresowa":         okresowa_raw,
                "okresowa_num":     okresowa_num,
            })

        srednia_proponowanych = round(sum(prop_vals)/len(prop_vals), 3) if prop_vals else None
        srednia_okresowych    = round(sum(okr_vals) /len(okr_vals),  3) if okr_vals  else None

        await publish_sensor(ha, f"sensor.vultron_oceny_{slug}_p{p_num}", new_g,
                             f"Oceny: {name} (P{p_num})",
                             {"lista_przedmiotow": lista, "period_number": int(p_num),
                              "student_slug": slug,
                              "active_period": p_id == str(s["periodId"]),
                              "srednia_proponowanych": srednia_proponowanych,
                              "srednia_okresowych":    srednia_okresowych})


async def _fetch_schedule(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                          base: str, s: dict, ambiguous_first_names: set[str] | None = None) -> None:
    slug, key, name = s["slug"], s["key"], s["uczen"]
    logger.info("--> [%s] Pobieram plan lekcji...", name)
    now = datetime.now()

    # Zakres obsługiwany przez kartę: poprzedni, obecny i następny tydzień
    # (ten sam dla własnych zajęć z kalendarza HA).
    _range_od = now - timedelta(days=now.weekday() + 7)
    _range_do = now + timedelta(days=21)

    res_plan, res_free, res_cal = await asyncio.gather(
        client.get(f"{base}/api/PlanZajec", params={
            "key": key,
            "dataOd": _range_od.strftime("%Y-%m-%dT00:00:00.000Z"),
            "dataDo": _range_do.strftime("%Y-%m-%dT23:59:59.999Z"),
            "zakresDanych": "2",
        }),
        client.get(f"{base}/api/DniWolne", params={
            "key": key,
            "dataOd": _range_od.strftime("%Y-%m-%dT00:00:00.000Z"),
            "dataDo": _range_do.strftime("%Y-%m-%dT23:59:59.999Z"),
        }),
        # Kalendarz HA jest opcjonalny; jego błędy (np. 404) nie mogą przerywać
        # pobierania planu z Vulcana. API kalendarza wymaga czasu RFC3339, więc
        # konwertujemy lokalny czas na UTC z 'Z'.
        ha.get(f"{HA_URL}/calendars/{CALENDAR_ENTITY}", params={
            "start": _range_od.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "end":   _range_do.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.999Z"),
        }, timeout=10),
        return_exceptions=True
    )

    if isinstance(res_plan, Exception):
        logger.warning("[%s] błąd planu (wyjątek): %s", name, res_plan)
        return
    if res_plan.status_code != 200:
        logger.warning("[%s] błąd planu: %d", name, res_plan.status_code)
        return

    _lessons = _json(res_plan, "plan", name)
    if not isinstance(_lessons, list):
        logger.warning("[%s] Nieoczekiwany format planu zajęć", name)
        return
    _lessons = _dicts(_lessons, "plan", name)

    student_jednostki = set()
    for lesson in _lessons:
        jid = lesson.get("idJednostkaSkladowa")
        if isinstance(jid, (int, str)):
            student_jednostki.add(jid)

    _free_days = []
    free_fetch_ok = False
    if not isinstance(res_free, Exception) and res_free.status_code == 200:
        _free_days_raw = _json(res_free, "dni wolne", name)
        if isinstance(_free_days_raw, list):
            _free_days = _dicts(_free_days_raw, "dni wolne", name)
            free_fetch_ok = True
    elif isinstance(res_free, Exception):
        logger.warning("[%s] błąd dni wolnych (wyjątek): %s", name, res_free)
    else:
        logger.warning("[%s] błąd dni wolnych: %d", name, res_free.status_code)

    # ────────────────────────────────────────────────
    # WŁASNE ZAJĘCIA (kalendarz HA), opcjonalne. Tytuł wydarzenia: "{Imię}: Nazwa zajęć".
    # Bierzemy tylko wydarzenia z imieniem tego ucznia i dwukropkiem (reszta może
    # należeć do rodzeństwa albo być domowa). MAX_WLASNE_ZAJEC chroni przed rozrostem
    # encji (np. przy omyłkowym wydarzeniu cyklicznym co minutę).
    # ────────────────────────────────────────────────
    MAX_WLASNE_ZAJEC = 200
    cal_entries: list[tuple] = []
    _cal_raw_count = 0
    cal_fetch_ok = False  # True tylko po udanym pobraniu kalendarza (patrz DELETE niżej)

    if isinstance(res_cal, Exception):
        logger.warning("--> [%s] kalendarz %s niedostępny (wyjątek): %s", name, CALENDAR_ENTITY, res_cal)
    elif res_cal.status_code == 404:
        logger.warning("--> [%s] encja kalendarza %s nie istnieje w Home Assistant - pomijam własne zajęcia.",
                       name, CALENDAR_ENTITY)
    elif res_cal.status_code != 200:
        logger.warning("--> [%s] błąd kalendarza %s: HTTP %d | %s", name, CALENDAR_ENTITY,
                       res_cal.status_code, res_cal.text[:200])
    else:
        try:
            cal_events = res_cal.json()
        except Exception as e:
            cal_events = []
            logger.warning("--> [%s] błąd parsowania JSON kalendarza: %s", name, e)

        if isinstance(cal_events, list):
            cal_fetch_ok = True
            _cal_raw_count = len(cal_events)
            # Surowe wydarzenia do logu debug, żeby było widać, co zwraca API HA.
            for _raw_ev in cal_events:
                try:
                    logger.debug("--> [%s] RAW wydarzenie z kalendarza: %s",
                               name, json.dumps(_raw_ev, ensure_ascii=False)[:500])
                except Exception:
                    logger.debug("--> [%s] RAW wydarzenie z kalendarza (nie-JSON): %r", name, _raw_ev)

            first_name = (name or "").strip().split(" ")[0] if name else ""
            if not first_name:
                logger.warning("[%s] brak imienia ucznia - nie można dopasować własnych zajęć.", name)
            else:
                # Gdy imię powtarza się u innego ucznia (np. rodzeństwo), wymagamy pełnego
                # "Imię Nazwisko:", żeby wydarzenie nie trafiło do dwojga dzieci. W
                # pozostałych przypadkach wystarczy "Jan:" albo "Jan Kowalski:".
                is_ambiguous = bool(ambiguous_first_names) and _fold_pl(first_name) in ambiguous_first_names
                full_name = name.strip()
                accepted_variants = {full_name} if is_ambiguous else {first_name, full_name}
                # Dopasowanie na wersji bez polskich znaków i wielkości liter
                # ("kowalski" = "Kowalski"). _fold_pl zachowuje indeksy, więc temat
                # wycinamy z oryginalnego tytułu.
                folded_variants = sorted({_fold_pl(v) for v in accepted_variants if v}, key=len, reverse=True)
                alt = "|".join(re.escape(v) for v in folded_variants)
                prefix_pattern = re.compile(rf"^\s*(?:{alt})\s*:\s*")
                for ev in cal_events:
                    if len(cal_entries) >= MAX_WLASNE_ZAJEC:
                        logger.warning("[%s] osiągnięto limit %d własnych zajęć - kolejne pomijam.",
                                       name, MAX_WLASNE_ZAJEC)
                        break
                    try:
                        summary_raw = ev.get("summary") or ""
                        summary = summary_raw.replace("\uFF1A", ":")  # pełnoszerokie ":" -> zwykłe
                        pm = prefix_pattern.match(_fold_pl(summary))
                        if not pm:
                            logger.debug(
                                "[%s] Wydarzenie nie pasuje do wzorca. Tytuł (repr): %r | Oczekiwane prefiksy: %r",
                                name, summary_raw, [f"{v}:" for v in accepted_variants],
                            )
                            continue  # wydarzenie nie dotyczy tego ucznia

                        start_dt = _parse_cal_dt(ev.get("start"))
                        end_dt   = _parse_cal_dt(ev.get("end"))
                        if not start_dt or not end_dt:
                            logger.warning(
                                "[%s] Wydarzenie '%s' dopasowane, ale pominięte - brak/zły format daty "
                                "(start=%r, end=%r). Prawdopodobnie wydarzenie całodniowe.",
                                name, summary, ev.get("start"), ev.get("end"),
                            )
                            continue  # wydarzenie całodniowe lub niepoprawne dane - pomijamy

                        subject = clean_text(summary[pm.end():].strip(), 100) or "Zajęcia"
                        sala    = clean_text(ev.get("location") or "", 50)
                        notatka = clean_text(ev.get("description") or "", 300)
                        # Wydarzenia cykliczne mają wspólny "uid" serii; do klucza dokładamy
                        # "recurrence_id" (lub start), inaczej INSERT OR REPLACE zostawiłby
                        # tylko jedno wystąpienie.
                        occurrence_key = ev.get("recurrence_id") or ev.get("start")
                        uid_raw = f"{ev.get('uid') or summary}|{occurrence_key}"
                        uid     = hashlib.sha256(uid_raw.encode()).hexdigest()[:16]

                        cal_entries.append((
                            f"cal_{slug}_{uid}", slug,
                            start_dt.strftime("%Y-%m-%d"),
                            f"{start_dt.strftime('%H:%M')}-{end_dt.strftime('%H:%M')}",
                            subject, sala, notatka, STATUS_WLASNE,
                        ))
                    except Exception as e:
                        logger.warning("[%s] błąd parsowania wydarzenia kalendarza: %s", name, e)
        elif cal_events:
            logger.warning("[%s] nieoczekiwany format odpowiedzi kalendarza", name)

    # Podsumowanie na poziomie INFO, żeby dało się diagnozować bez trybu debug.
    logger.info("--> [%s] Kalendarz %s: pobrano %d wydarzeń, dopasowano %d.",
               name, CALENDAR_ENTITY, _cal_raw_count, len(cal_entries))

    async with db_session(db_lock, db_connect) as conn:
        cur = conn.cursor()
        lessons_to_insert: list[tuple] = []
        for lesson in _lessons:
            st = _lesson_status(lesson, name)
            data_raw   = _txt(lesson.get("data"))
            godz_od    = lesson.get("godzinaOd", "T00:00")
            godz_do    = lesson.get("godzinaDo", "T00:00")
            # Domyślna wartość chroni tylko przed brakiem klucza; wartość bez "T"
            # dałaby IndexError w split("T")[1], a null (None) TypeError, który
            # przerwałby cały plan - więc pomijamy tylko taką lekcję.
            if (not isinstance(godz_od, str) or not isinstance(godz_do, str)
                    or "T" not in godz_od or "T" not in godz_do):
                logger.warning(
                    "[%s] pominięto lekcję - nieoczekiwany format godzin (od=%r, do=%r)",
                    name, godz_od, godz_do,
                )
                continue
            lessons_to_insert.append(
                (
                    # W kluczu są też przedmiot i prowadzący: przy zamianach API zwraca
                    # dwie lekcje z tą samą godziną startu, a jedna by nadpisała drugą.
                    f"{slug}_{data_raw}_{godz_od}_{_txt(lesson.get('przedmiot'))}_{_txt(lesson.get('prowadzacy'))}",
                    slug,
                    data_raw.split("T")[0],
                    f"{godz_od.split('T')[1][:5]}-{godz_do.split('T')[1][:5]}",
                    _txt(lesson.get("przedmiot")) or "Zajęcia",
                    _txt(lesson.get("sala")), _txt(lesson.get("prowadzacy")), st,
                )
            )
        if lessons_to_insert:
            # Pełna resynchronizacja lekcji z Vulcana w oknie dat: odwołana lekcja
            # znika, a przesunięta nie robi duplikatu. Własne zajęcia (WLASNE)
            # zostają, mają osobną resynchronizację niżej. Przy pustej odpowiedzi
            # API stary plan zostaje.
            cur.execute(
                "DELETE FROM schedule WHERE student_slug=? AND status IS NOT ? "
                "AND data BETWEEN ? AND ?",
                (slug, STATUS_WLASNE,
                 _range_od.strftime("%Y-%m-%d"), _range_do.strftime("%Y-%m-%d")),
            )
            cur.executemany(
                "INSERT OR REPLACE INTO schedule VALUES (?,?,?,?,?,?,?,?)",
                lessons_to_insert,
            )

        # Resynchronizacja własnych zajęć w oknie dat, tylko po udanym pobraniu
        # kalendarza (cal_fetch_ok): przejściowy błąd nie może skasować wpisów.
        if cal_fetch_ok:
            cur.execute(
                "DELETE FROM schedule WHERE student_slug=? AND status=? AND data BETWEEN ? AND ?",
                (slug, STATUS_WLASNE, _range_od.strftime("%Y-%m-%d"), _range_do.strftime("%Y-%m-%d")),
            )
            if cal_entries:
                cur.executemany(
                    "INSERT OR REPLACE INTO schedule VALUES (?,?,?,?,?,?,?,?)",
                    cal_entries,
                )

        free_to_insert: list[tuple] = []
        for fd in _free_days:
            wszystkie = fd.get("wszystkieSkladowe", False)
            jednostki = _dicts(fd.get("jednostkiSkladowe"), "dni wolne: jednostki", name)  # null = brak
            valid = wszystkie
            if not valid:
                for j in jednostki:
                    if isinstance(j.get("id"), (int, str)) and j.get("id") in student_jednostki:
                        valid = True
                        break
            if valid:
                # `or ""` zamiast domyślnej wartości: klucz z null dałby TypeError.
                dt_od = _txt(fd.get("dataOd"))[:10]
                dt_do = _txt(fd.get("dataDo"))[:10]
                if dt_od and dt_do:
                    try:
                        curr_d = datetime.strptime(dt_od, "%Y-%m-%d")
                        end_d = datetime.strptime(dt_do, "%Y-%m-%d")
                        nazwa = _txt(fd.get("nazwa"))
                        while curr_d <= end_d:
                            free_to_insert.append(
                                (slug, curr_d.strftime("%Y-%m-%d"), nazwa)
                            )
                            curr_d += timedelta(days=1)
                    except ValueError:
                        pass
        if free_to_insert:
            cur.executemany(
                "INSERT OR REPLACE INTO free_days VALUES (?,?,?)",
                free_to_insert,
            )
        # Odwołany dzień wolny znika; pusta lista jest normalna, więc wystarczy
        # udane pobranie.
        if free_fetch_ok:
            _delete_missing(cur, "free_days", "data", slug, {r[1] for r in free_to_insert},
                            _range_od.strftime("%Y-%m-%d"), _range_do.strftime("%Y-%m-%d"))

        conn.commit()

        monday = now - timedelta(days=now.weekday())
        weeks  = {
            "prev": (monday - timedelta(7), monday - timedelta(1)),
            "curr": (monday,                monday + timedelta(6)),
            "next": (monday + timedelta(7), monday + timedelta(13)),
        }
        tasks =[]
        for suf, (sd, ed) in weeks.items():
            cur.execute(
                "SELECT data,godzina,przedmiot,sala,prowadzacy,status FROM schedule "
                "WHERE student_slug=? AND data BETWEEN ? AND ? ORDER BY data,godzina",
                (slug, sd.strftime("%Y-%m-%d"), ed.strftime("%Y-%m-%d")),
            )
            proc  = [{"d": r[0],"g": r[1],"p": r[2],"s": r[3],"n": r[4],"st": r[5]} for r in cur.fetchall()]

            cur.execute(
                "SELECT data,nazwa FROM free_days WHERE student_slug=? AND data BETWEEN ? AND ? ORDER BY data",
                (slug, sd.strftime("%Y-%m-%d"), ed.strftime("%Y-%m-%d")),
            )
            proc_fd = [{"d": r[0], "n": r[1]} for r in cur.fetchall()]

            today = now.strftime("%Y-%m-%d")
            state = len([entry for entry in proc if entry["d"] == today]) if suf == "curr" else len(proc)
            tasks.append(publish_sensor(ha, f"sensor.vultron_plan_{slug}_{suf}", state,
                                        f"Plan {suf}: {name}", {"lekcje": proc, "dni_wolne": proc_fd}))
    await asyncio.gather(*tasks)

# Szczegóły terminarza tylko dla nowych lub zmienionych wpisów (faza 5). Pamięć
# procesu, bez zmiany schematu bazy; restart = wszystko od nowa. Zmiana samego
# opisu w Vulcanie (bez zmiany wpisu na liście) jest widoczna najpóźniej po tym czasie.
TIMETABLE_DETAILS_MAX_AGE = 6 * 3600
_clock = time.monotonic
_timetable_details: dict[tuple[str, str], tuple[str, float, dict]] = {}   # (slug, id) → (podpis, czas, szczegóły)


async def _fetch_timetable(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                           base: str, s: dict) -> None:
    slug, key, name = s["slug"], s["key"], s["uczen"]
    logger.info("--> [%s] Pobieram terminarz...", name)
    now = datetime.now()
    last_day_prev_month = now.replace(day=1) - timedelta(days=1)

    res = await client.get(f"{base}/api/SprawdzianyZadaniaDomowe", params={
        "key": key,
        "dataOd": last_day_prev_month.strftime("%Y-%m-%dT00:00:00.000Z"),
        "dataDo": (now + timedelta(days=61)).strftime("%Y-%m-%dT23:59:59.999Z"),
    })
    if res.status_code != 200:
        logger.warning("[%s] błąd terminarza: %d", name, res.status_code)
        return

    items = _dicts(_json(res, "terminarz", name), "terminarz", name)

    # _detail robi zapytanie HTTP, więc działa poza db_lock; zwraca (szczegóły
    # pobrane?, wiersz), a zapis idzie jednym executemany pod krótkim lockiem.
    async def _detail(item: dict) -> tuple[bool, tuple] | None:
        item_id = item.get("id")
        if not item_id or isinstance(item_id, (list, dict, bool)):
            return None
        typ = item.get("typ")
        ep = "ZadanieDomoweSzczegoly" if typ == 4 else "SprawdzianSzczegoly"

        dj = {}
        szczegoly = False
        ck = (slug, str(item_id))
        podpis = hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False, default=str)
                                .encode("utf-8")).hexdigest()
        cached = _timetable_details.get(ck)
        if cached and cached[0] == podpis and _clock() - cached[1] < TIMETABLE_DETAILS_MAX_AGE:
            dj, szczegoly = cached[2], True
        else:
            try:
                dr = await client.get(f"{base}/api/{ep}", params={"key": key, "id": item_id})
                if dr.status_code == 200:
                    d = _json(dr, "szczegóły terminarza", name)
                    if isinstance(d, dict):
                        dj = d
                        szczegoly = True
                        _timetable_details[ck] = (podpis, _clock(), d)
            except httpx.RequestError as exc:
                logger.warning("[%s] błąd szczegółów terminarza %s: %s", name, item_id, exc)

        data_str = _txt(dj.get("data") or item.get("data"))
        termin_str = _txt(dj.get("terminOdpowiedzi") or item.get("terminOdpowiedzi"))
        data = termin_str if termin_str else data_str

        raw_opis = _txt(
            dj.get("opis") or
            dj.get("temat") or
            dj.get("tresc") or
            item.get("opis") or
            item.get("temat") or
            ""
        )

        czysty_opis = clean_html(raw_opis)

        if czysty_opis == "Brak opisu" and "<iframe" in raw_opis.lower():
            czysty_opis = "[Wstawiono załącznik - sprawdź treść w oficjalnej aplikacji]"

        przedmiot = _txt(dj.get("przedmiotNazwa") or item.get("przedmiotNazwa"))
        autor = _txt(dj.get("nauczycielImieNazwisko") or item.get("nauczycielImieNazwisko"))

        return szczegoly, (str(item_id), slug, data,
                           przedmiot,
                           MAPA_TYP_TERMINARZA.get(typ, "Inne") if isinstance(typ, int) else "Inne",
                           czysty_opis,
                           autor)

    detail_results = await asyncio.gather(
        *[_detail(i) for i in items], return_exceptions=True
    )
    # Wpisy, których nie ma już na liście, wypadają z pamięci szczegółów.
    obecne = {(slug, str(i.get("id"))) for i in items}
    for ck in [k for k in _timetable_details if k[0] == slug and k not in obecne]:
        del _timetable_details[ck]
    rows_to_insert: list[tuple] = []
    # Bez szczegółów (błąd sieci, odpowiedź inna niż 200) mamy tylko dane z listy,
    # często bez opisu. Taki wiersz zapisujemy tylko dla nowego wpisu - istniejący
    # zostaje, inaczej opis zmieniałby się na "Brak opisu" i z powrotem, a
    # automatyzacje zgłaszałyby to jako nowe wpisy.
    rows_from_list: list[tuple] = []
    for r in detail_results:
        if isinstance(r, Exception):
            logger.warning("[%s] błąd pozycji terminarza: %s", name, r)
            continue
        if r is not None:
            (rows_to_insert if r[0] else rows_from_list).append(r[1])

    async with db_session(db_lock, db_connect) as conn:
        cur = conn.cursor()
        if rows_to_insert:
            cur.executemany(
                "INSERT OR REPLACE INTO timetable VALUES (?,?,?,?,?,?,?)",
                rows_to_insert,
            )
        if rows_from_list:
            cur.executemany(
                "INSERT OR IGNORE INTO timetable VALUES (?,?,?,?,?,?,?)",
                rows_from_list,
            )
        # Odwołany sprawdzian/zadanie znika. Id bierzemy z listy z API (nie ze
        # szczegółów), żeby błąd szczegółów nie kasował wpisu. Pusta lista = bez kasowania.
        if isinstance(items, list) and items:
            _delete_missing(cur, "timetable", "id", slug,
                            {str(i.get("id")) for i in items if isinstance(i, dict) and i.get("id")},
                            last_day_prev_month.strftime("%Y-%m-%d"),
                            (now + timedelta(days=61)).strftime("%Y-%m-%d"))
        conn.commit()

        cur.execute(
            "SELECT data,przedmiot,typ,opis,autor FROM timetable "
            "WHERE student_slug=? AND data>=? ORDER BY data",
            (slug, now.strftime("%Y-%m-%d")),
        )
        rows = cur.fetchall()

    lista, pominiete = _fit_attr_list([{"data": _date_or_empty(r[0]), "przedmiot": r[1],
                                        "typ": r[2], "opis": r[3], "autor": r[4]} for r in rows])
    attrs = {"lista": lista}
    if pominiete:
        attrs["pominiete"] = pominiete
    await publish_sensor(ha, f"sensor.vultron_terminarz_{slug}", len(rows),
                         f"Terminarz: {name}", attrs)

async def _fetch_remarks(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                         base: str, s: dict) -> None:
    slug, key, name = s["slug"], s["key"], s["uczen"]
    logger.info("--> [%s] Pobieram uwagi...", name)

    res = await client.get(f"{base}/api/Uwagi", params={"key": key})
    if res.status_code != 200:
        logger.warning("[%s] błąd uwag: %d", name, res.status_code)
        return

    async with db_session(db_lock, db_connect) as conn:
        cur = conn.cursor()
        remarks_to_insert: list[tuple] = []
        remarks_api = _dicts(_json(res, "uwagi", name), "uwagi", name)
        for item in remarks_api:
            row = _remark_row(item, slug)
            if row is not None:
                remarks_to_insert.append(row)
        if remarks_to_insert:
            cur.executemany(
                "INSERT OR REPLACE INTO remarks VALUES (?,?,?,?,?,?,?,?)",
                remarks_to_insert,
            )
            # Uwaga usunięta w dzienniku znika (w zakresie dat odpowiedzi).
            _delete_missing(cur, "remarks", "remark_id", slug, {r[0] for r in remarks_to_insert},
                            _min_api_date(remarks_api, "data"))
        conn.commit()

        cur.execute(
            "SELECT data,tresc,autor,kategoria,punkty,typ,remark_id FROM remarks "
            "WHERE student_slug=? ORDER BY data DESC", (slug,)
        )
        lista = [{"data": r[0], "tresc": r[1], "autor": r[2], "kategoria": r[3],
                  "punkty": r[4], "typ": r[5], "id": r[6]} for r in cur.fetchall()]

    uwagi, pominiete = _fit_attr_list(lista)
    attrs = {"uwagi": uwagi}
    if pominiete:
        attrs["pominiete"] = pominiete
    await publish_sensor(ha, f"sensor.vultron_uwagi_{slug}", len(lista),
                         f"Uwagi: {name}", attrs)


async def _fetch_frequency(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                           base: str, s: dict) -> None:
    slug, key, name = s["slug"], s["key"], s["uczen"]
    logger.info("--> [%s] Pobieram frekwencję...", name)
    now = datetime.now()

    res_f, res_p, res_fs = await asyncio.gather(
        client.get(f"{base}/api/Frekwencja", params={
            "key": key,
            "dataOd": (now - timedelta(14)).strftime("%Y-%m-%dT00:00:00.000Z"),
            "dataDo": now.strftime("%Y-%m-%dT23:59:59.999Z"),
        }),
        client.get(f"{base}/api/Przedmioty", params={"key": key}),
        client.get(f"{base}/api/FrekwencjaStatystyki", params={"key": key, "idPrzedmiot": -1}),
        # Błąd jednego z trzech zapytań nie przerywa pozostałych.
        return_exceptions=True,
    )

    def _http_ok(res) -> bool:
        return not isinstance(res, Exception) and res.status_code == 200

    def _http_err(res):
        return res if isinstance(res, Exception) else res.status_code

    przedmioty =[]
    if _http_ok(res_p):
        try:
            przedmioty = res_p.json()
        except ValueError as e:
            logger.warning("[%s] błąd parsowania JSON przedmiotów (frekwencja): %s", name, e)
            przedmioty = []
    else:
        logger.warning("[%s] błąd pobierania przedmiotów: %s", name, _http_err(res_p))
    if not isinstance(przedmioty, list):
        przedmioty = []

    # id i nazwa trafiają do SQL i nazwy encji: tylko proste typy.
    per_subject_list =[p for p in _dicts(przedmioty, "przedmioty (frekwencja)", name)
                       if isinstance(p.get("id", -1), (int, str)) and not isinstance(p.get("id"), bool)
                       and p.get("id", -1) != -1 and isinstance(p.get("nazwa"), str)]
    per_subject_results = await asyncio.gather(
        *[client.get(f"{base}/api/FrekwencjaStatystyki", params={"key": key, "idPrzedmiot": p["id"]})
          for p in per_subject_list],
        return_exceptions=True,
    )

    def _is_num(v) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    def _okres(okresy: list, numer: int):
        # WWW od 25.11.2026: [{"numerOkresu": 1, "wartosc": 282}, ...];
        # wcześniej i w moście API mobilnego: liczby po kolei. Brak = 0.
        for o in okresy:
            if isinstance(o, dict) and o.get("numerOkresu") == numer:
                return o.get("wartosc") or 0
        if len(okresy) >= numer and not isinstance(okresy[numer - 1], dict):
            return okresy[numer - 1]
        return 0

    def _parse_rows(fsd: dict) -> list:
        # `or []` i sprawdzanie długości, bo "okresy" może być null albo krótsze niż 2.
        out = []
        for row in _dicts(fsd.get("statystyki"), "statystyki frekwencji", name):
            try:
                okresy = row.get("okresy") or []
                out.append({
                    "k": MAPA_FREKWENCJI.get(row.get("kategoriaFrekwencji"), "Inna"),
                    "m": {str(m.get("miesiac")): m.get("wartosc")
                          for m in (row.get("miesiace") or []) if m.get("miesiac") is not None},
                    "s1": _okres(okresy, 1),
                    "s2": _okres(okresy, 2),
                    "r": row.get("razem", 0),
                })
            except Exception as e:
                logger.warning("[%s] pominięto niepoprawny wiersz statystyk: %s", name, e)
        return out

    freq_wpisy =[]
    freq_ok = False
    stats_global = {}
    stats_per_subject =[]
    index_subjects =[]

    async with db_session(db_lock, db_connect) as conn:
        cur = conn.cursor()
        today = now.strftime("%Y-%m-%d")

        if _http_ok(res_f):
            recs = _json(res_f, "frekwencja", name)
            if isinstance(recs, dict):
                recs = recs.get("oddzialy")
            since = (now - timedelta(14)).strftime("%Y-%m-%d")
            # Poprawna lista: okno odbudowujemy z odpowiedzi, bo wpis poprawiony
            # albo usunięty przez nauczyciela nie może zostać w bazie. Pierwszy
            # dzień okna zostaje (dataOd w UTC - API mogło go nie zwrócić).
            # Zła odpowiedź = brak nowych wpisów; zapisane zostają.
            if isinstance(recs, list) and all(isinstance(x, dict) for x in recs):
                cur.execute("DELETE FROM frequency WHERE student_slug=? AND data>?", (slug, since))
            recs = _dicts(recs, "frekwencja", name)
            freq_to_insert: list[tuple] = []
            for fi in recs:
                fi_data  = _txt(fi.get("data"))
                fi_godz  = _txt(fi.get("godzinaOd"))
                if fi_data and fi_godz:
                    # Godzina bez "T" (np. "08:00") dałaby IndexError w split("T")[1];
                    # pomijamy tylko ten wpis.
                    if "T" not in fi_godz:
                        logger.warning(
                            "[%s] pominięto wpis frekwencji - nieoczekiwany format godziny: %r",
                            name, fi_godz,
                        )
                        continue
                    freq_to_insert.append(
                        (f"{slug}_{fi_data}_{fi_godz}", slug,
                         fi_data.split("T")[0], fi_godz.split("T")[1][:5],
                         _safe_int(fi.get("kategoriaFrekwencji")))
                    )
            if freq_to_insert:
                cur.executemany(
                    "INSERT OR REPLACE INTO frequency VALUES (?,?,?,?,?)",
                    freq_to_insert,
                )
            conn.commit()
            cur.execute("SELECT data,godzina,kategoria FROM frequency "
                        "WHERE student_slug=? AND data>=? ORDER BY data DESC", (slug, since))
            freq_wpisy = [{"d": r[0], "t": r[1], "k": int(r[2])} for r in cur.fetchall()]
            freq_ok = True
        else:
            logger.warning("[%s] błąd frekwencji: %s", name, _http_err(res_f))

        fsd_all = _json(res_fs, "statystyki frekwencji", name) if _http_ok(res_fs) else None
        if fsd_all is not None and not isinstance(fsd_all, dict):
            logger.warning("[%s] statystyki frekwencji: oczekiwano obiektu, jest %s - pomijam",
                           name, type(fsd_all).__name__)
        if isinstance(fsd_all, dict):
            rows_all = _parse_rows(fsd_all)
            pct_all  = fsd_all.get("podsumowanie", 0)
            if not _is_num(pct_all):
                if pct_all is not None:
                    logger.warning("[%s] statystyki frekwencji: podsumowanie %s - pomijam",
                                   name, type(pct_all).__name__)
                    pct_all = 0

            stats_to_insert: list[tuple] = [
                (f"{slug}_-1_{today}", slug, today, -1, "Wszystkie",
                 pct_all, json.dumps(rows_all, ensure_ascii=False))
            ]

            index_subjects = [{"id": -1, "nazwa": "Wszystkie"}]
            for p in per_subject_list:
                try:
                    index_subjects.append({"id": p["id"], "nazwa": p["nazwa"]})
                except (KeyError, TypeError) as e:
                    logger.warning("[%s] pominięto niepoprawny przedmiot w statystykach frekwencji: %s", name, e)
            stats_global = {"pct": pct_all, "rows": rows_all}

            for p, res in zip(per_subject_list, per_subject_results):
                if isinstance(res, Exception):
                    logger.warning("[%s] błąd statystyk dla %s: %s", name, p.get("nazwa"), res)
                    continue
                if res.status_code != 200:
                    logger.warning("[%s] błąd statystyk dla %s: %d", name, p.get("nazwa"), res.status_code)
                    continue
                try:
                    fsd_p = res.json()
                    pct_p = fsd_p.get("podsumowanie")
                    if pct_p is None or not _is_num(pct_p):
                        logger.debug("[%s] brak statystyk dla %s (podsumowanie=%r), pomijam",
                                     name, p.get("nazwa"), type(pct_p).__name__)
                        continue
                    rows_p = _parse_rows(fsd_p)
                    stats_to_insert.append(
                        (f"{slug}_{p['id']}_{today}", slug, today,
                         p["id"], p["nazwa"], pct_p,
                         json.dumps(rows_p, ensure_ascii=False))
                    )
                    stats_per_subject.append({
                        "slug_p": slugify(p["nazwa"]),
                        "pct_p":  pct_p,
                        "rows_p": rows_p,
                        "pid":    p["id"],
                        "pnazwa": p["nazwa"],
                    })
                except Exception as e:
                    logger.warning("[%s] błąd parsowania %s: %s", name, p.get("nazwa"), e)

            if stats_to_insert:
                cur.executemany(
                    "INSERT OR REPLACE INTO frequency_stats VALUES (?,?,?,?,?,?,?)",
                    stats_to_insert,
                )

            conn.commit()
        elif not _http_ok(res_fs):
            logger.warning("[%s] błąd statystyk: %s", name, _http_err(res_fs))

    if freq_ok:
        # Stan: liczba nieobecności nieusprawiedliwionych (kategoria 2) w oknie.
        nieobecnosci = sum(1 for w in freq_wpisy if w.get("k") == 2)
        await publish_sensor(ha, f"sensor.vultron_freq_{slug}", nieobecnosci,
                             f"Frekwencja: {name}",
                             {"wpisy": freq_wpisy,
                              "unit_of_measurement": "nieob."})

    if stats_global:
        await publish_sensor(ha, f"sensor.vultron_stats_{slug}",
                             stats_global["pct"], f"Statystyki: {name}",
                             {
                                 "unit_of_measurement": "%",
                                 "rows": stats_global["rows"],
                                 "przedmioty": index_subjects,
                             })

    if stats_per_subject:
        await asyncio.gather(*[
            publish_sensor(ha, f"sensor.vultron_stats_{slug}_{sp['slug_p']}",
                           sp["pct_p"],
                           f"Statystyki {sp['pnazwa']}: {name}",
                           {
                               "unit_of_measurement": "%",
                               "rows": sp["rows_p"],
                               "przedmiot_id": sp["pid"],
                               "przedmiot_nazwa": sp["pnazwa"],
                           })
            for sp in stats_per_subject
        ], return_exceptions=True)


async def _fetch_achievements(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                              base: str, s: dict) -> None:
    slug, key, name = s["slug"], s["key"], s["uczen"]
    logger.info("--> [%s] Pobieram osiągnięcia...", name)

    res = await client.get(f"{base}/api/Osiagniecia", params={"key": key})
    if res.status_code != 200:
        logger.warning("[%s] błąd osiągnięć: %d", name, res.status_code)
        return
    try:
        ach_raw = res.json()
    except Exception as e:
        logger.warning("[%s] błąd parsowania JSON osiągnięć: %s", name, e)
        return
    if not isinstance(ach_raw, list):
        logger.warning("[%s] Nieoczekiwany format osiągnięć (nie lista)", name)
        return

    async with db_session(db_lock, db_connect) as conn:
        cur = conn.cursor()
        ach_to_insert: list[tuple] = []
        for item in ach_raw:
            if not isinstance(item, dict):
                continue
            item_id = item.get("id")
            if not item_id:
                continue
            # Pusty string zamiast NULL: karta woła item.tresc.split('\n').
            ach_to_insert.append((str(item_id), slug, item.get("tresc") or ""))
        if ach_to_insert:
            cur.executemany("INSERT OR REPLACE INTO achievements VALUES (?,?,?)",
                            ach_to_insert)
        conn.commit()

        cur.execute("SELECT achievement_id,tresc FROM achievements WHERE student_slug=? ORDER BY rowid DESC", (slug,))
        rows = cur.fetchall()

    osiagniecia, pominiete = _fit_attr_list([{"id": r[0], "tresc": r[1]} for r in rows])
    attrs = {"osiagniecia": osiagniecia}
    if pominiete:
        attrs["pominiete"] = pominiete
    await publish_sensor(ha, f"sensor.vultron_osiagniecia_{slug}", len(rows),
                         f"Osiągnięcia: {name}", attrs)


async def _fetch_lucky_number(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                              base: str, s: dict) -> None:
    slug, key, name = s["slug"], s["key"], s["uczen"]
    logger.info("--> [%s] Pobieram szczęśliwy numerek...", name)

    now_str = datetime.now().strftime("%Y-%m-%d")

    api_numer = None
    api_id = None

    try:
        res = await client.get(f"{base}/api/SzczesliwyNumerTablica", params={"key": key})
        if res.status_code == 200:
            data = res.json()
            if data and isinstance(data, dict):
                # `or "Brak"`: klucz z null dawałby str(None), czyli napis "None".
                api_numer = str(data.get("numer") or "Brak")
                api_id = str(data.get("id") or "")
        else:
            logger.warning("[%s] błąd szczęśliwego numerka API: %d", name, res.status_code)
    except Exception as e:
        logger.error("[%s] błąd pobierania/parsowania szczęśliwego numerka: %s", name, e)

    db_numer = "Brak"
    db_id = ""

    async with db_session(db_lock, db_connect) as conn:
        try:
            cur = conn.cursor()

            if api_numer is not None:
                cur.execute(
                    "INSERT OR REPLACE INTO lucky_number VALUES (?,?,?,?)",
                    (slug, now_str, api_numer, api_id)
                )
                conn.commit()

            cur.execute(
                "SELECT numer, numer_id FROM lucky_number WHERE student_slug=? AND data=?",
                (slug, now_str)
            )
            row = cur.fetchone()
            if row:
                db_numer, db_id = row

        except Exception as e:
            logger.error("Błąd bazy danych dla szczęśliwego numerka [%s]: %s", name, e)

    logger.debug("[%s] Publikuję sensor szczęśliwego numerka: %s", name, db_numer)

    state_val = db_numer if db_numer != "Brak" else 0

    await publish_sensor(ha, f"sensor.vultron_szczesliwy_numerek_{slug}", state_val,
                         f"Szczęśliwy Numerek: {name}",
                         {"numer": db_numer, "id_numerku": db_id, "icon": "mdi:clover"})


async def _fetch_meetings(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                          base: str, s: dict) -> None:
    slug, key, name = s["slug"], s["key"], s["uczen"]
    logger.info("--> [%s] Pobieram zebrania z rodzicami...", name)

    try:
        res = await client.get(f"{base}/api/Zebrania", params={"key": key})
        if res.status_code != 200:
            logger.warning("[%s] błąd zebrań: %d", name, res.status_code)
            return

        try:
            _zebrania = res.json()
        except Exception as e:
            logger.warning("[%s] błąd parsowania JSON zebrań: %s", name, e)
            return

        if not isinstance(_zebrania, list):
            logger.warning("[%s] Nieoczekiwany format zebrań (nie lista)", name)
            return

        async with db_session(db_lock, db_connect) as conn:
            cur = conn.cursor()
            meetings_to_insert: list[tuple] = []
            for item in _dicts(_zebrania, "zebrania", name):
                item_id_raw = item.get("id")
                if item_id_raw is None or str(item_id_raw) == "":
                    continue
                item_id = str(item_id_raw)

                dt_raw = _txt(item.get("dataCzas"))
                data_str = dt_raw.split("T")[0] if "T" in dt_raw else dt_raw
                godz_str = dt_raw.split("T")[1][:5] if "T" in dt_raw else ""

                sala   = _txt(item.get("sala"))
                opis   = _txt(item.get("opis"))
                online_raw = item.get("zebranieOnline")
                online = (
                    str(online_raw)
                    if online_raw and not isinstance(online_raw, str)
                    else (online_raw or "")
                )

                meetings_to_insert.append(
                    (item_id, slug, data_str, godz_str, sala, opis, online)
                )

            if meetings_to_insert:
                cur.executemany(
                    "INSERT OR REPLACE INTO meetings VALUES (?,?,?,?,?,?,?)",
                    meetings_to_insert,
                )
                # Odwołane zebranie znika (w zakresie dat odpowiedzi).
                _delete_missing(cur, "meetings", "id", slug, {r[0] for r in meetings_to_insert},
                                _min_api_date(_zebrania, "dataCzas"))

            conn.commit()

            cur.execute(
                "SELECT data, godzina, sala, opis, online, id "
                "FROM meetings WHERE student_slug=? ORDER BY data DESC, godzina DESC",
                (slug,),
            )
            lista = [
                {
                    "data": r[0], "godzina": r[1], "sala": r[2],
                    "opis": r[3], "online": r[4], "id": r[5],
                }
                for r in cur.fetchall()
            ]

        now_date = datetime.now().strftime("%Y-%m-%d")
        nadchodzace = sum(1 for r in lista if r["data"] >= now_date)

        await publish_sensor(
            ha,
            f"sensor.vultron_zebrania_{slug}",
            nadchodzace,
            f"Zebrania: {name}",
            _zebrania_attrs(lista),
        )

    except httpx.RequestError as e:
        logger.warning("[%s] błąd sieci przy pobieraniu zebrań: %s", name, e)
    except Exception as e:
        logger.warning("[%s] błąd zebrań: %s", name, e)

# ────────────────────────────────────────────────
# SYNCHRONIZACJA DZIENNIKA – pełna async
# ────────────────────────────────────────────────

def _ambiguous_first_names(students: list) -> set[str]:
    """Uczniowie o tym samym imieniu: własne zajęcia z kalendarza wymagają wtedy
    pełnego "Imię Nazwisko:", inaczej "Jan: ..." trafiłoby do obojga."""
    _first_name_counts: dict[str, int] = {}
    for _st in students:
        _fn = _fold_pl(((_st.get("uczen") or "").strip().split(" ") or [""])[0])
        if _fn:
            _first_name_counts[_fn] = _first_name_counts.get(_fn, 0) + 1
    ambiguous_first_names = {fn for fn, cnt in _first_name_counts.items() if cnt > 1}
    if ambiguous_first_names:
        logger.warning(
            "Wykryto uczniów o tym samym imieniu (%s) - dla własnych zajęć z kalendarza "
            "wymagany będzie pełny prefiks 'Imię Nazwisko:' zamiast samego imienia.",
            ", ".join(sorted(ambiguous_first_names)),
        )
    return ambiguous_first_names


async def sync_diary_data(students: list, cookies: list) -> None:
    fallback_cookies = {c["name"]: c["value"] for c in cookies}
    ambiguous_first_names = _ambiguous_first_names(students)

    async with httpx.AsyncClient(headers=HA_HEADERS, timeout=15) as ha:
        for s in students:
            logger.info("=== Synchronizacja: %s ===", s["uczen"])
            # Część samorządów hostuje Vulcan pod własną domeną (patrz run_diary_auth).
            # Fallback "eduvulcan.pl" dotyczy tylko starego cache sesji bez pola "domain".
            base = f"https://uczen.{s.get('domain') or 'eduvulcan.pl'}/{s['city']}"
            student_cookies = _session_cookies(s.get("city_cookies") or fallback_cookies,
                                               s.get("domain") or "eduvulcan.pl")
            async with vulcan_client(student_cookies) as client:

                # Wymuszenie kontekstu miasta na serwerze - bez tego sesja bywa
                # zablokowana na poprzednim uczniu (błędy 403).
                try:
                    await client.get(base)
                    await client.get(f"{base}/api/Context")
                except httpx.HTTPError as e:
                    logger.warning("Błąd przy odświeżaniu kontekstu: %s", e)

                results = await asyncio.gather(
                    _fetch_grades(client, ha, base, s),
                    _fetch_schedule(client, ha, base, s, ambiguous_first_names),
                    _fetch_timetable(client, ha, base, s),
                    _fetch_remarks(client, ha, base, s),
                    _fetch_frequency(client, ha, base, s),
                    _fetch_achievements(client, ha, base, s),
                    _fetch_lucky_number(client, ha, base, s),
                    _fetch_meetings(client, ha, base, s),
                    return_exceptions=True,
                )
            # Kolejność nazw = kolejność fetcherów w gather powyżej.
            section_names = ("oceny", "plan", "terminarz", "uwagi", "frekwencja",
                             "osiagniecia", "szczesliwy_numerek", "zebrania")
            for section, r in zip(section_names, results):
                if isinstance(r, Exception):
                    logger.error("Sekcja %s błąd dla %s: %s", section, s["uczen"], r, exc_info=r)
            logger.info("=== Zakończono: %s ===", s["uczen"])
