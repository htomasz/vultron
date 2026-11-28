"""Cykl API mobilnego eduVULCAN (faza 4 refaktoru, przeniesione z vultron.py bez zmian):
logowanie urządzenia, most do fetcherów WWW (hebe_web), sesja WWW raz na dobę,
cień przedszkola, raport dopasowania szkół, stan wiadomości.

Bez `import vultron`: MOBILE_WEB_REFRESH (z konfiguracji), HA_HEADERS, baza
oraz _in_source/_log_source (strefa GPE) daje init(), wołane przez
vultron._edu_bind(). Stan cyklu (_mobile_*_at itd.) mieszka tutaj.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta

import httpx

from edu_auth import HEBE_DEVICE_PATH, VUL_PKL, LoginRejected, _session_cookies, _try_reuse_cached_session, run_diary_auth
from edu_db import db_session
from edu_messages import run_messages_sync
from edu_preschool import sync_przedszkole_data
from edu_school import (
    MAPA_TYP_TERMINARZA, _ambiguous_first_names, _fetch_achievements, _fetch_frequency, _fetch_grades,
    _fetch_lucky_number, _fetch_meetings, _fetch_remarks, _fetch_schedule, _fetch_timetable,
)
from edu_util import _pupil_name, slugify

logger = logging.getLogger("Vultron")

# Ustawiane przez init(); do tego czasu cykl mobilny nie działa.
_DEPS = ("MOBILE_WEB_REFRESH", "HA_HEADERS", "db_connect", "db_lock", "_in_source", "_log_source")
MOBILE_WEB_REFRESH = HA_HEADERS = db_connect = db_lock = _in_source = _log_source = None


def init(**deps) -> None:
    """Zależności z vultron.py, tylko nazwy z _DEPS."""
    unknown = set(deps) - set(_DEPS)
    if unknown:
        raise TypeError(f"nieznane zależności: {sorted(unknown)}")
    globals().update(deps)


# ────────────────────────────────────────────────
# API MOBILNE – cykl bez przeglądarki (opcja mobile_api)
# Dane z API mobilnego przechodzą przez te same fetchery co strony WWW
# (hebe_web.AsyncBridgeClient), więc baza, wykrywanie nowości i encje są
# identyczne. Osiągnięć API mobilne nie ma: idą przez zapisaną sesję WWW, jeśli
# jest; przedszkole tak samo.
# ────────────────────────────────────────────────

_TYP_TERMINARZA_KOD = {v: k for k, v in MAPA_TYP_TERMINARZA.items()}
# Wymuszone logowanie przeglądarką (rejestracja urządzenia) najwyżej raz na tyle
# sekund: gdy rejestracja się nie udaje, nie uruchamiamy Chromium co cykl.
MOBILE_RELOGIN_EVERY = 6 * 3600
_mobile_relogin_at: float | None = None


# Sesja stron WWW (osiągnięcia, przedszkole) w trybie API mobilnego:
# gdy wygaśnie, logowanie przez przeglądarkę najwyżej raz na dobę.
MOBILE_WEB_REFRESH_EVERY = 24 * 3600
_mobile_web_refresh_at: float | None = None
# Plik sesji (mtime, rozmiar), którego ciasteczka już nie działają: nie sprawdzamy
# ich co cykl, dopóki nowe logowanie nie zapisze pliku od nowa.
_mobile_web_expired: tuple | None = None
# Czy poprzedni cykl miał sesję WWW (log tylko przy zmianie, nie co cykl).
_mobile_web_had_session: bool | None = None


def _mobile_web_refresh_due() -> bool:
    global _mobile_web_refresh_at
    now = time.monotonic()
    if _mobile_web_refresh_at is not None and now - _mobile_web_refresh_at < MOBILE_WEB_REFRESH_EVERY:
        return False
    _mobile_web_refresh_at = now
    return True


def _session_file_marker() -> tuple | None:
    """(mtime, rozmiar) pliku zapisanej sesji; None, gdy go nie ma."""
    try:
        st = os.stat(VUL_PKL)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _mobile_web_hours_left() -> float:
    """Godziny do najbliższego planowego logowania przez przeglądarkę."""
    if _mobile_web_refresh_at is None:
        return 0.0
    left = MOBILE_WEB_REFRESH_EVERY - (time.monotonic() - _mobile_web_refresh_at)
    return max(0.0, left / 3600)


def _log_mobile_web_state(has_session: bool) -> None:
    """Stan sesji WWW w trybie API mobilnego - w logu tylko przy zmianie."""
    global _mobile_web_had_session
    if has_session == _mobile_web_had_session:
        return
    _mobile_web_had_session = has_session
    if has_session:
        logger.info("[MOBILE] Sesja stron WWW ważna: osiągnięcia i przedszkole aktualizowane.")
    elif not MOBILE_WEB_REFRESH:
        logger.info("[MOBILE] Codzienne logowanie przez przeglądarkę wyłączone (mobile_web_refresh: false): "
                    "osiągnięcia i przedszkole nie są aktualizowane.")
    else:
        logger.info("[MOBILE] Sesja stron WWW wygasła: osiągnięcia i przedszkole czekają na planowe "
                    "logowanie przez przeglądarkę (za ok. %.0f h).", _mobile_web_hours_left())


async def _mobile_web_session() -> tuple | None:
    """Zapisana sesja stron WWW, a gdy jej nie ma - raz na dobę logowanie przez
    przeglądarkę (chyba że mobile_web_refresh: false). None: sekcje spoza API
    mobilnego czekają."""
    global _mobile_web_expired
    marker = _session_file_marker()
    if marker is None or marker != _mobile_web_expired:
        cached = await asyncio.to_thread(_try_reuse_cached_session, quiet=True)
        if cached:
            return cached
        _mobile_web_expired = marker
    if not MOBILE_WEB_REFRESH or not _mobile_web_refresh_due():
        return None
    logger.info("[MOBILE] Planowe odświeżenie sesji stron WWW (raz na dobę): osiągnięcia, "
                "przedszkole - logowanie przez przeglądarkę.")
    try:
        students, przedszkolaki, cookies = await asyncio.wait_for(
            asyncio.to_thread(run_diary_auth), timeout=600)
    except LoginRejected:
        # Dane z API mobilnego dalej płyną (klucz urządzenia), więc nie zatrzymujemy
        # dodatku - tylko ostrzeżenie; kolejna próba za dobę.
        logger.warning("[MOBILE] Logowanie przez przeglądarkę odrzucone - osiągnięcia i przedszkole "
                       "bez zmian. Sprawdź hasło i totp_secret w konfiguracji.")
        return None
    except asyncio.TimeoutError:
        # Jak w zwykłym logowaniu: zawieszonego wątku Selenium nie da się przerwać.
        logger.critical("!!! Logowanie (Selenium) nie zakończyło się w ciągu 10 minut - wymuszam twarde "
                        "zakończenie procesu, aby Supervisor zrestartował dodatek. !!!")
        os._exit(1)
    except Exception as e:
        logger.error("[MOBILE] Odświeżenie sesji stron WWW nieudane: %s", e)
        return None
    if not cookies or not (students or przedszkolaki):
        return None
    return students, przedszkolaki, cookies


def _mobile_relogin() -> str:
    """"relogin", jeśli wolno teraz wymusić logowanie przeglądarką, inaczej "web"."""
    global _mobile_relogin_at
    now = time.monotonic()
    if _mobile_relogin_at is not None and now - _mobile_relogin_at < MOBILE_RELOGIN_EVERY:
        return "web"
    _mobile_relogin_at = now
    return "relogin"


def _mobile_prepare(http: httpx.Client, kindergarten_slugs: frozenset = frozenset(),
                    kindergarten_out: list | None = None) -> tuple[str, list]:
    """Konta z API mobilnego. Zwraca (stan, uczniowie):
    "ok" + [(klient, pupil, account, tenant)], "relogin" (brak lub unieważnione
    urządzenie: potrzebne logowanie przeglądarką, które je zarejestruje) albo
    "web" (API niedostępne: zwykły cykl stron WWW).

    Konta dzieci znanych ze stron WWW jako przedszkolaki (kindergarten_slugs) nie
    są uczniami szkoły: trafiają do kindergarten_out (tryb cienia), nie do wyniku."""
    import hebe
    try:
        device = hebe.Device.load(HEBE_DEVICE_PATH)
    except ValueError as e:
        logger.warning("[MOBILE] %s - nowa rejestracja przy logowaniu przez przeglądarkę.", e)
        return _mobile_relogin(), []
    if device is None or not device.registrations:
        logger.info("[MOBILE] Brak zarejestrowanego urządzenia - rejestracja przy logowaniu przez przeglądarkę.")
        return _mobile_relogin(), []
    client = hebe.HebeClient(device, http)
    pupils = []
    seen_slugs: set = set()
    for tenant, rest_url in device.registrations.items():
        try:
            accounts = client.accounts(rest_url)
        except hebe.HebeError as e:
            if e.code in hebe.CERT_GONE_CODES:
                logger.warning("[MOBILE] %s: urządzenie unieważnione (kod %s) - ponowna rejestracja przy "
                               "logowaniu przez przeglądarkę.", tenant, e.code)
                return _mobile_relogin(), []
            logger.warning("[MOBILE] %s: API mobilne niedostępne (%s) - ten cykl przez strony WWW.", tenant, e)
            return "web", []
        for account in accounts:
            try:
                pupil = hebe.pupil_from_account(account)
            except hebe.HebeError as e:
                logger.warning("[MOBILE] %s: pominięto konto: %s", tenant, e)
                continue
            if slugify(_pupil_name(account)) in kindergarten_slugs:
                if kindergarten_out is not None:
                    kindergarten_out.append((client, pupil, account, tenant))
                continue
            # Nieaktywny dostęp (np. absolwent): bez dziennika i bieżącego okresu,
            # jak "NieaktywnyUczen" na stronach WWW.
            if not pupil.has_journal or pupil.period_id is None:
                continue
            # Jak na stronach WWW: drugie aktywne konto o tym samym imieniu i nazwisku
            # (np. to samo dziecko w drugiej szkole) dałoby te same encje i wiersze
            # bazy, a dane obu szkół nadpisywałyby się co cykl - pomijamy je.
            slug = slugify(_pupil_name(account))
            if slug in seen_slugs:
                logger.warning("[MOBILE] %s: pomijam drugie aktywne konto ucznia o tym samym imieniu i nazwisku "
                               "(slug=%s, np. druga szkoła) - dwóch szkół jednego dziecka Vultron jeszcze nie "
                               "obsługuje.", tenant, slug)
                continue
            seen_slugs.add(slug)
            pupils.append((pupil, account, tenant))
    if not pupils:
        logger.warning("[MOBILE] Brak aktywnych uczniów w API mobilnym - ten cykl przez strony WWW.")
        return "web", []
    return "ok", [(client, p, a, t) for p, a, t in pupils]


async def _mobile_known_timetable_ids(slug: str) -> dict:
    """(dzień, przedmiot, kod typu) -> id wpisów terminarza już w bazie, żeby wpis
    zapisany ze stron WWW zachował id (bez fałszywego "nowego" wpisu)."""
    async with db_session(db_lock, db_connect) as conn:
        rows = conn.execute("SELECT id, data, przedmiot, typ FROM timetable WHERE student_slug=? "
                            "ORDER BY id", (slug,)).fetchall()
    known: dict[tuple, list] = {}
    for item_id, data, przedmiot, typ in rows:
        known.setdefault((str(data)[:10], przedmiot, _TYP_TERMINARZA_KOD.get(typ)), []).append(item_id)
    return known


async def _mobile_reset_frequency_window(slug: str) -> None:
    """Wpisy frekwencji z ostatnich 14 dni (okno encji) odbudowujemy z API
    mobilnego: id wpisu WWW powstaje z surowych napisów strony, więc stare i nowe
    id tej samej lekcji mogłyby się różnić i dać duplikaty."""
    since = (datetime.now() - timedelta(14)).strftime("%Y-%m-%d")
    async with db_session(db_lock, db_connect) as conn:
        conn.execute("DELETE FROM frequency WHERE student_slug=? AND data>=?", (slug, since))
        conn.commit()


async def _cached_state(entity_id: str) -> str | None:
    """Ostatni opublikowany stan encji (ha_cache)."""
    async with db_session(db_lock, db_connect) as conn:
        row = conn.execute("SELECT state FROM ha_cache WHERE entity_id=?", (entity_id,)).fetchone()
    return row[0] if row else None


def _cached_kindergarten_slugs() -> frozenset:
    """Przedszkolaki z ostatniego logowania przez przeglądarkę (plik sesji, także
    wygasłej): API mobilne nie mówi wprost, że konto jest przedszkolne."""
    try:
        with open(VUL_PKL, encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        return frozenset()
    rows = cache.get("przedszkolaki") if isinstance(cache, dict) else None
    return frozenset(r["slug"] for r in rows or [] if isinstance(r, dict) and isinstance(r.get("slug"), str))


# Przedszkole w API mobilnym, krok 1 (tryb cienia): raz na dobę log z tym, co API
# zwraca dla przedszkolaka. Dane przedszkola dalej idą ze stron WWW.
KINDERGARTEN_SHADOW_EVERY = 24 * 3600
_kindergarten_shadow_at: float | None = None


def _kindergarten_shadow(kids: list, expected: int) -> None:
    global _kindergarten_shadow_at
    now = time.monotonic()
    if _kindergarten_shadow_at is not None and now - _kindergarten_shadow_at < KINDERGARTEN_SHADOW_EVERY:
        return
    _kindergarten_shadow_at = now
    import hebe_web
    if len(kids) != expected:
        logger.info("[MOBILE][PRZEDSZKOLE-CIEŃ] Przedszkolaków ze stron WWW: %d, w kontach API mobilnego: %d.",
                    expected, len(kids))
    today = datetime.now().date()
    for n, (client, pupil, account, _tenant) in enumerate(kids, 1):
        prefix = f"[MOBILE][PRZEDSZKOLE-CIEŃ] przedszkolak {n}"
        logger.info("%s: %s", prefix, hebe_web.account_shape(account, pupil))
        for line in hebe_web.kindergarten_shadow(client, pupil, today):
            logger.info("%s: %s", prefix, line)


# Dwie szkoły jednego dziecka, krok 1: czy konto ze stron WWW i z API mobilnego da
# się dopasować po szkole (raz na uruchomienie, w logu tylko tak/nie, bez wartości).
_school_match_reported = False


def _school_match_report(pupils: list, web_by_slug: dict) -> None:
    global _school_match_reported
    if _school_match_reported:
        return
    _school_match_reported = True

    def same(a: object, b: object) -> str:
        a, b = str(a or "").strip(), str(b or "").strip()
        if not a or not b:
            return "brak"
        return "tak" if a == b else ("podobne" if slugify(a) == slugify(b) else "nie")

    for n, (_client, _pupil, account, _tenant) in enumerate(pupils, 1):
        web = web_by_slug.get(slugify(_pupil_name(account)))
        if not web:
            continue
        unit = account.get("Unit") if isinstance(account.get("Unit"), dict) else {}
        cu = account.get("ConstituentUnit") if isinstance(account.get("ConstituentUnit"), dict) else {}
        journal = account.get("Journal") if isinstance(account.get("Journal"), dict) else {}
        logger.info(
            "[MOBILE][SZKOŁA] uczeń %d: idDziennik = Journal.Id: %s | jednostka = ConstituentUnit.Name: %s, "
            "ConstituentUnit.Short: %s, Unit.Name: %s, Unit.Short: %s | oddział = ClassDisplay: %s",
            n, same(web.get("idDziennik"), journal.get("Id")), same(web.get("jednostka"), cu.get("Name")),
            same(web.get("jednostka"), cu.get("Short")), same(web.get("jednostka"), unit.get("Name")),
            same(web.get("jednostka"), unit.get("Short")), same(web.get("klasa"), account.get("ClassDisplay")))


# Darmowa wersja eduVULCAN nie ma wiadomości w aplikacji mobilnej. Ostrzeżenie
# dopiero po kilku nieudanych cyklach z rzędu (pojedynczy błąd sieci to nie
# brak wiadomości) i najwyżej raz na dobę.
MOBILE_MESSAGES_WARN_AFTER = 3
MOBILE_MESSAGES_WARN_EVERY = 24 * 3600
_mobile_messages_failed_cycles = 0
_mobile_messages_warned_at: float | None = None
_account_shape_logged: set = set()


def _note_mobile_messages(failed: list[str]) -> None:
    """failed: uczniowie, których skrzynki API mobilne nie dało w tym cyklu."""
    global _mobile_messages_failed_cycles, _mobile_messages_warned_at
    if not failed:
        _mobile_messages_failed_cycles = 0
        return
    _mobile_messages_failed_cycles += 1
    if _mobile_messages_failed_cycles < MOBILE_MESSAGES_WARN_AFTER:
        return
    now = time.monotonic()
    if _mobile_messages_warned_at is not None and now - _mobile_messages_warned_at < MOBILE_MESSAGES_WARN_EVERY:
        return
    _mobile_messages_warned_at = now
    logger.warning("[MOBILE] Wiadomości niedostępne w API mobilnym (%d cykle z rzędu): %s. Darmowa wersja "
                   "eduVULCAN nie ma wiadomości w aplikacji mobilnej. Jeśli masz darmową wersję, wyłącz API "
                   "mobilne (mobile_api): wtedy wiadomości idą przez strony WWW.",
                   _mobile_messages_failed_cycles, ", ".join(failed))


async def _mobile_cycle(ha: httpx.AsyncClient) -> str:
    """Jeden cykl danych z API mobilnego. Zwraca "ok", "relogin" albo "web"
    (znaczenie jak w _mobile_prepare)."""
    try:
        import hebe_web
    except ImportError as e:
        logger.warning("[MOBILE] Brak modułu API mobilnego (%s) - cykl przez strony WWW.", e)
        return "web"

    with httpx.Client(timeout=20) as http:
        kindergarten_slugs = await asyncio.to_thread(_cached_kindergarten_slugs)
        kids: list = []
        state, pupils = await asyncio.to_thread(_mobile_prepare, http, kindergarten_slugs, kids)
        if kids or (kindergarten_slugs and state == "ok"):
            try:
                await asyncio.to_thread(_kindergarten_shadow, kids, len(kindergarten_slugs))
            except Exception as e:   # tryb cienia nie może zatrzymać cyklu
                logger.warning("[MOBILE][PRZEDSZKOLE-CIEŃ] Błąd: %s", e)
        if state != "ok":
            return state

        # Sesja stron WWW tylko dla tego, czego API mobilne nie ma (osiągnięcia,
        # przedszkole). Bez niej te sekcje czekają do najbliższego logowania.
        cached = await _mobile_web_session()
        web_students, przedszkolaki, cookies = cached if cached else ([], [], [])
        web_by_slug = {st["slug"]: st for st in (web_students or [])}
        _log_mobile_web_state(bool(cached))

        today = datetime.now().date()
        students = []
        bridges = []
        for client, pupil, account, tenant in pupils:
            name = _pupil_name(account)
            slug = slugify(name)
            if slug not in _account_shape_logged:
                # Uprawnienia konta (np. czy są wiadomości), bez danych osobowych.
                _account_shape_logged.add(slug)
                logger.debug("[MOBILE] Konto %s: %s", name, hebe_web.account_shape(account, pupil))
            web = web_by_slug.get(slug, {})
            students.append({
                # key/idDziennik ze strony WWW przydają się tylko osiągnięciom (zapisana sesja).
                "uczen": name, "slug": slug, "key": web.get("key", ""), "idDziennik": web.get("idDziennik", 0),
                "periodId": pupil.period_id,
                "domain": web.get("domain") or "eduvulcan.pl", "city": web.get("city") or tenant,
                "city_cookies": web.get("city_cookies"), "wiadomosci_cookies": {},
                "globalKeySkrzynka": pupil.box_key,
            })
            bridges.append(hebe_web.PupilBridge(client, pupil, account, today,
                                                await _mobile_known_timetable_ids(slug)))

        # Znacznik [INFO/API] w logu; sekcje ze stron WWW (osiągnięcia, przedszkole) jako [INFO/WWW].
        with _log_source("API"):
            if web_by_slug:
                await asyncio.to_thread(_school_match_report, pupils, web_by_slug)
            ambiguous = _ambiguous_first_names(students)
            fallback_cookies = {c["name"]: c["value"] for c in (cookies or [])}
            async with httpx.AsyncClient(headers=HA_HEADERS, timeout=15) as ha_client:
                for s, bridge in zip(students, bridges):
                    logger.info("=== Synchronizacja (API mobilne): %s ===", s["uczen"])
                    await _mobile_reset_frequency_window(s["slug"])
                    stats_entity = f"sensor.vultron_stats_{s['slug']}"
                    stats_before = await _cached_state(stats_entity)
                    base = f"https://uczen.{s['domain']}/{s['city']}"
                    web_ok = s["slug"] in web_by_slug
                    web_client = None
                    if web_ok:
                        web_client = httpx.AsyncClient(
                            cookies=_session_cookies(s.get("city_cookies") or fallback_cookies, s["domain"]),
                            timeout=20)
                    try:
                        if web_client is not None:
                            # Kontekst miasta na serwerze stron WWW (jak w sync_diary_data).
                            try:
                                await web_client.get(base)
                                await web_client.get(f"{base}/api/Context")
                            except httpx.HTTPError as e:
                                logger.warning("Błąd przy odświeżaniu kontekstu: %s", e)
                        client = hebe_web.AsyncBridgeClient(bridge, web=web_client)
                        fetchers = {
                            "oceny": _fetch_grades(client, ha_client, base, s),
                            "plan": _fetch_schedule(client, ha_client, base, s, ambiguous),
                            "terminarz": _fetch_timetable(client, ha_client, base, s),
                            "uwagi": _fetch_remarks(client, ha_client, base, s),
                            "frekwencja": _fetch_frequency(client, ha_client, base, s),
                            "szczesliwy_numerek": _fetch_lucky_number(client, ha_client, base, s),
                            "zebrania": _fetch_meetings(client, ha_client, base, s),
                        }
                        if web_client is not None:
                            fetchers["osiagniecia"] = _in_source("WWW", _fetch_achievements(client, ha_client, base, s))
                        results = await asyncio.gather(*fetchers.values(), return_exceptions=True)
                    finally:
                        if web_client is not None:
                            await web_client.aclose()
                    for section, r in zip(fetchers, results):
                        if isinstance(r, Exception):
                            logger.error("Sekcja %s błąd dla %s: %s", section, s["uczen"], r, exc_info=r)
                    # Frekwencję % liczy Vultron z lekcji (wzór jak w dzienniku): zmiana
                    # względem poprzedniej wartości jest od razu widoczna w logu.
                    stats_after = await _cached_state(stats_entity)
                    if stats_before != stats_after:
                        logger.info("[MOBILE] Frekwencja %%: było %s, jest %s.", stats_before, stats_after)
                    logger.info("=== Zakończono: %s ===", s["uczen"])

            if przedszkolaki:
                await _in_source("WWW", sync_przedszkole_data(przedszkolaki, cookies))

            by_box = {s["globalKeySkrzynka"]: b for s, b in zip(students, bridges) if s["globalKeySkrzynka"]}
            messages_session = hebe_web.MessagesBridgeSession(by_box)
            try:
                await asyncio.wait_for(asyncio.to_thread(
                    run_messages_sync, students, lambda: messages_session), timeout=600)
            except asyncio.TimeoutError:
                logger.error("[MESS] Synchronizacja wiadomości (API mobilne) przekroczyła 10 minut - pomijam.")
            else:
                _note_mobile_messages([s["uczen"] for s in students if not s["globalKeySkrzynka"]
                                       or s["globalKeySkrzynka"] in messages_session.inbox_failed])
    return "ok"
