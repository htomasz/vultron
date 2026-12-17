"""Pętla cykli eduVULCAN (faza 4 refaktoru, przeniesione z vultron.py bez zmian w treści):
cykl logowanie → synchronizacja → wiadomości → przerwa, backoff, retencja bazy.

vultron.main_loop robi resztę: rozgałęzienie GPE, sygnały, start (funkcje
strefy GPE), kanał wiadomości, potem `await edu_loop.run(stop_event)`
i zamknięcie (_cache_conn). Bez `import vultron`: zależności z init(),
wołanego przez vultron._edu_bind().
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx

from edu_auth import LoginRejected, _try_reuse_cached_session, run_diary_auth
from edu_messages import run_messages_sync
from edu_mobile import _mobile_cycle
from edu_preschool import sync_przedszkole_data
from edu_school import sync_diary_data
from edu_util import _normalize_date_prefix, bind_deps

logger = logging.getLogger("Vultron")

# Ustawiane przez init(); do tego czasu pętla nie działa.
_DEPS = ("publish_sensor", "db_connect", "db_lock", "db_lock_thread", "_cache_conn_lock",
         "HA_HEADERS", "IS_ADDON", "_test_mode", "MOBILE_API", "MOBILE_INTERVAL", "MOBILE_INTERVAL_MIN",
         "LOGIN_REJECTED_STOP_AFTER", "_in_source", "_run_size_monitor", "check_and_restore",
         "restore_entities_from_cache")
publish_sensor = db_connect = db_lock = db_lock_thread = _cache_conn_lock = None
HA_HEADERS = IS_ADDON = _test_mode = MOBILE_API = MOBILE_INTERVAL = MOBILE_INTERVAL_MIN = None
LOGIN_REJECTED_STOP_AFTER = _in_source = _run_size_monitor = check_and_restore = None
restore_entities_from_cache = None


def init(**deps) -> None:
    """Zależności z vultron.py, tylko nazwy z _DEPS."""
    bind_deps(globals(), _DEPS, deps)


# ────────────────────────────────────────────────
# RETENCJA DANYCH (przycinanie starych wpisów z bazy)
# ────────────────────────────────────────────────
# Wpisy starsze niż 1,5 roku (547,5 dnia, zaokrąglone w górę) są usuwane, żeby
# baza nie rosła bez końca.
RETENTION_DAYS = 548

# ha_cache służy tylko do przywracania sensorów po restarcie HA (patrz
# restore_entities_from_cache), więc ma krótszy próg: encja nieaktualizowana
# tyle dni to zwykle usunięte dziecko albo zmieniony slug.
HA_CACHE_RETENTION_DAYS = 60

# Backoff po kolejnych nieudanych pełnych logowaniach (ogranicza ryzyko CAPTCHA):
# +10 min za każde kolejne niepowodzenie (pierwsze nie wydłuża przerwy), maks. +60 min.
AUTH_BACKOFF_STEP_SECONDS = 600
AUTH_BACKOFF_MAX_SECONDS = 3600

# Retencja uruchamia się najwyżej raz na tyle godzin (sprawdza plik-znacznik).
RETENTION_CHECK_INTERVAL_HOURS = 20
RETENTION_MARKER_PATH = "/data/.vultron_retention_last_run"


# Lokalny status wiadomości, której nie ma już w bazie (retencja), jest zbędny.
_STATUS_ORPHANS_SQL = (
    "DELETE FROM wiadomosci_status WHERE zrodlo='messages' "
    "AND key NOT IN (SELECT key FROM messages)",
    "DELETE FROM wiadomosci_status WHERE zrodlo='przedszkole_wiadomosci' "
    "AND key NOT IN (SELECT key FROM przedszkole_wiadomosci)",
)


# Tabele przycinane po kolumnie "data". Celowo pominięte: "achievements" (brak
# daty) i "grades" (historia ocen z lat ma wartość dla rodzica).
# Zapytania retencji jako stałe (powód jak przy _DELETE_MISSING_SQL).
_PRUNE_SQL: dict[str, tuple[str, str]] = {
    "schedule": ("SELECT rowid, data FROM schedule", "DELETE FROM schedule WHERE rowid=?"),
    "remarks": ("SELECT rowid, data FROM remarks", "DELETE FROM remarks WHERE rowid=?"),
    "timetable": ("SELECT rowid, data FROM timetable", "DELETE FROM timetable WHERE rowid=?"),
    "frequency": ("SELECT rowid, data FROM frequency", "DELETE FROM frequency WHERE rowid=?"),
    "free_days": ("SELECT rowid, data FROM free_days", "DELETE FROM free_days WHERE rowid=?"),
    "meetings": ("SELECT rowid, data FROM meetings", "DELETE FROM meetings WHERE rowid=?"),
    "frequency_stats": ("SELECT rowid, data FROM frequency_stats", "DELETE FROM frequency_stats WHERE rowid=?"),
    "lucky_number": ("SELECT rowid, data FROM lucky_number", "DELETE FROM lucky_number WHERE rowid=?"),
    "messages": ("SELECT rowid, data FROM messages", "DELETE FROM messages WHERE rowid=?"),
    "przedszkole_obecnosc": ("SELECT rowid, data FROM przedszkole_obecnosc", "DELETE FROM przedszkole_obecnosc WHERE rowid=?"),
    "przedszkole_plan": ("SELECT rowid, data FROM przedszkole_plan", "DELETE FROM przedszkole_plan WHERE rowid=?"),
    "przedszkole_jadlospis": ("SELECT rowid, data FROM przedszkole_jadlospis", "DELETE FROM przedszkole_jadlospis WHERE rowid=?"),
    "przedszkole_zebrania": ("SELECT rowid, data FROM przedszkole_zebrania", "DELETE FROM przedszkole_zebrania WHERE rowid=?"),
    "przedszkole_oplaty": ("SELECT rowid, data FROM przedszkole_oplaty", "DELETE FROM przedszkole_oplaty WHERE rowid=?"),
    "przedszkole_wiadomosci": ("SELECT rowid, data FROM przedszkole_wiadomosci", "DELETE FROM przedszkole_wiadomosci WHERE rowid=?"),
}


def _prune_stale_ha_cache(cur: sqlite3.Cursor) -> int:
    """Usuwa z ha_cache wpisy encji nieaktualizowanych od HA_CACHE_RETENTION_DAYS.

    "last_update" leży w attributes_json i jest zapisywane przez nasz kod
    (publish_sensor/publish_sensor_sync) zawsze w formacie "%Y-%m-%d %H:%M:%S",
    więc wystarcza porównanie tekstowe.

    Wiersz jest kasowany tylko, gdy JSON się parsuje i zawiera "last_update";
    przy jakiejkolwiek niepewności zostaje.

    Zwraca liczbę usuniętych wierszy.
    """
    cutoff = (datetime.now() - timedelta(days=HA_CACHE_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    cur.execute("SELECT entity_id, attributes_json FROM ha_cache")

    to_delete: list[tuple[str]] = []
    for entity_id, attrs_json in cur.fetchall():
        try:
            attrs = json.loads(attrs_json)
        except Exception as e:
            # uszkodzony JSON - nie zgadujemy, wiersz zostaje
            logger.debug("[RETENCJA] ha_cache: pomijam %s (uszkodzony JSON: %s)", entity_id, e)
            continue
        last_update = attrs.get("last_update")
        if not last_update or not isinstance(last_update, str):
            continue
        if last_update < cutoff:
            to_delete.append((entity_id,))

    if to_delete:
        cur.executemany("DELETE FROM ha_cache WHERE entity_id=?", to_delete)
    return len(to_delete)


def _prune_old_data() -> None:
    """Usuwa wpisy starsze niż RETENTION_DAYS (~1,5 roku) oraz stare wpisy
    ha_cache (_prune_stale_ha_cache), po czym robi VACUUM.

    Zabezpieczenia:
    1. Wiersz jest kasowany tylko, gdy jego data jest jednoznaczna, poprawna
       kalendarzowo (_normalize_date_prefix) i starsza niż próg.
    2. "achievements" (brak daty) i "grades" (długa historia) są pomijane.
    3. Wywoływana pod db_lock (w _run_retention_if_due), a w środku pod
       db_lock_thread i _cache_conn_lock - VACUUM nie koliduje z innymi zapisami.
    """
    cutoff = (datetime.now() - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")

    with db_lock_thread, _cache_conn_lock:
        conn = db_connect()
        try:
            cur = conn.cursor()
            total_deleted = 0

            for table, (select_sql, delete_sql) in _PRUNE_SQL.items():
                cur.execute(select_sql)
                rowids_to_delete = [
                    (rowid,) for rowid, raw_data in cur.fetchall()
                    if (norm := _normalize_date_prefix(raw_data)) is not None and norm < cutoff
                ]
                if rowids_to_delete:
                    cur.executemany(delete_sql, rowids_to_delete)
                    total_deleted += len(rowids_to_delete)
                    logger.info(
                        "[RETENCJA] %s: usunięto %d wpis(ów) starszych niż %s.",
                        table, len(rowids_to_delete), cutoff,
                    )

            for orphans_sql in _STATUS_ORPHANS_SQL:
                cur.execute(orphans_sql)

            # ha_cache ma osobną logikę (brak kolumny "data") - patrz _prune_stale_ha_cache
            ha_cache_deleted = _prune_stale_ha_cache(cur)
            if ha_cache_deleted:
                total_deleted += ha_cache_deleted
                logger.info(
                    "[RETENCJA] ha_cache: usunięto %d nieaktualną(-ych) encję/encji "
                    "(brak aktualizacji od %d dni).",
                    ha_cache_deleted, HA_CACHE_RETENTION_DAYS,
                )

            conn.commit()

            if total_deleted > 0:
                logger.info(
                    "[RETENCJA] Łącznie usunięto %d wpis(ów). Odzyskiwanie miejsca na dysku (VACUUM)...",
                    total_deleted,
                )
                conn.execute("VACUUM")
                logger.info("[RETENCJA] VACUUM zakończony.")
            else:
                logger.debug("[RETENCJA] Brak wpisów starszych niż %s - nic do usunięcia.", cutoff)
        except Exception as e:
            logger.error("[RETENCJA] Błąd czyszczenia bazy: %s", e, exc_info=True)
        finally:
            conn.close()


def _retention_due() -> bool:
    """Tania kontrola pliku-znacznika - True, gdy minęło już
    RETENTION_CHECK_INTERVAL_HOURS od ostatniego (próby) czyszczenia bazy."""
    try:
        with open(RETENTION_MARKER_PATH, encoding="utf-8") as f:
            last_run = datetime.fromisoformat(f.read().strip())
    except Exception:
        return True  # brak znacznika = jeszcze nigdy nie uruchomiono na tym wolumenie
    if last_run.tzinfo is None:   # ręcznie edytowany plik: bez tego TypeError zatrzymałby pętlę
        last_run = last_run.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - last_run) > timedelta(hours=RETENTION_CHECK_INTERVAL_HOURS)


def _mark_retention_run() -> None:
    try:
        with open(RETENTION_MARKER_PATH, "w", encoding="utf-8") as f:
            f.write(datetime.now(timezone.utc).isoformat())
    except Exception as e:
        logger.warning("[RETENCJA] Nie udało się zapisać znacznika czasu ostatniego czyszczenia: %s", e)


async def _run_retention_if_due() -> None:
    """Odpala _prune_old_data najwyżej raz na RETENTION_CHECK_INTERVAL_HOURS,
    pod db_lock (wstrzymuje na chwilę pozostałe zapisy do bazy)."""
    if not _retention_due():
        return
    async with db_lock:
        await asyncio.to_thread(_prune_old_data)
    _mark_retention_run()


async def _publish_status(ha: httpx.AsyncClient, state: str, error: str, last_success: str | None) -> None:
    """sensor.vultron_status: ok / error / authentication_error - odpowiednik
    sensor.vultron_gdansk_status. Komunikaty są stałe (bez treści serwera)."""
    await publish_sensor(ha, "sensor.vultron_status", state, "Vultron – synchronizacja",
                         {"error": error, "last_success": last_success, "icon": "mdi:sync"})


def _cycle_wait(mobile: bool) -> int:
    """Sekundy do następnego cyklu w dzień roboczy: strony WWW 40-60 min,
    API mobilne mobile_interval ±2 min."""
    if mobile:
        return max(MOBILE_INTERVAL_MIN * 60, MOBILE_INTERVAL * 60 - 120 + secrets.randbelow(241))
    return 2400 + secrets.randbelow(1201)


async def run(stop_event: asyncio.Event) -> None:
    """Cykle eduVULCAN do sygnału stopu (dawna treść main_loop od przywrócenia encji)."""
    mess_timeouts = 0   # licznik kolejnych timeoutów synchronizacji wiadomości
    auth_fail_streak = 0   # licznik kolejnych NIEUDANYCH logowań z rzędu (backoff)
    login_rejected_streak = 0   # odrzucone logowania z rzędu (LOGIN_REJECTED_STOP_AFTER)
    last_success: str | None = None

    async with httpx.AsyncClient(headers=HA_HEADERS, timeout=15) as ha:

        await restore_entities_from_cache(ha)

        mobile_state = "web"
        while not stop_event.is_set():
            now = datetime.now()
            wd = now.weekday()  # 0=Pon, 1=Wt, 2=Śr, 3=Czw, 4=Pt, 5=Sob, 6=Nie

            wake_at = None

            if not _test_mode:
                if wd < 5 and 1 <= now.hour <= 5:
                    wake_at = now.replace(hour=6, minute=0, second=0, microsecond=0)
                    logger.info("Przerwa nocna (Pon-Pt) – wznowienie o 06:00")

                elif wd == 5 and now.hour not in (8, 16, 23):
                    next_h = next((h for h in (8, 16, 23) if h > now.hour), None)
                    if next_h:
                        wake_at = now.replace(hour=next_h, minute=0, second=0, microsecond=0)
                    else:
                        wake_at = (now + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
                    logger.info("Harmonogram weekendowy (Sobota) – czekam do %s", wake_at.strftime("%H:%M"))

                elif wd == 6 and now.hour not in (8, 12, 20):
                    next_h = next((h for h in (8, 12, 20) if h > now.hour), None)
                    if next_h:
                        wake_at = now.replace(hour=next_h, minute=0, second=0, microsecond=0)
                    else:
                        wake_at = (now + timedelta(days=1)).replace(hour=6, minute=0, second=0, microsecond=0)
                    logger.info("Harmonogram weekendowy (Niedziela) – czekam do %s", wake_at.strftime("%H:%M"))
            else:
                logger.info("[TEST MODE] Filtr czasowy (noce/weekendy) pominięty.")

            if wake_at:
                secs = int(max(60, (wake_at - now).total_seconds()))
                logger.info("Czekam %d minut przed uruchomieniem pobierania.", secs // 60)
                for elapsed in range(0, secs, 10):
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=10)
                        break
                    except asyncio.TimeoutError:
                        pass
                    if (elapsed + 10) % 60 == 0:
                        await check_and_restore(ha)
                continue

            logger.info("=== CYKL START ===")
            # Osłona cyklu: nieoczekiwany wyjątek (np. uszkodzony plik) nie kończy
            # procesu, tylko ten cykl. os._exit przy zawieszeniach zostaje.
            try:

                await check_and_restore(ha)

                # API mobilne (opcja mobile_api): dane bez przeglądarki. "web" albo
                # "relogin" = zwykły cykl stron WWW (relogin: z logowaniem przeglądarką,
                # które rejestruje urządzenie).
                mobile_state = "web"
                if MOBILE_API:
                    try:
                        # Limit całego cyklu; po nim (TimeoutError) cykl idzie przez strony WWW.
                        mobile_state = await asyncio.wait_for(_mobile_cycle(ha), timeout=900)
                    except Exception as e:
                        logger.error("[MOBILE] Cykl API mobilnego nieudany (%s) - ten cykl przez strony WWW.", e,
                                     exc_info=True)
                        mobile_state = "web"

                if mobile_state == "ok":
                    login_ok = True
                    auth_fail_streak = 0
                    last_success = datetime.now().isoformat(timespec="seconds")
                    await _publish_status(ha, "ok", "", last_success)
                else:
                    # Najpierw tanio (httpx) sprawdzamy, czy zapisana sesja (VUL_PKL) działa -
                    # wtedy pomijamy Chromium. Funkcja zwraca krotkę albo None.
                    # Urządzenie API mobilnego unieważnione: zapisanej sesji nie używamy, bo
                    # nową rejestrację robi tylko logowanie przez przeglądarkę.
                    cached_session = (None if mobile_state == "relogin"
                                      else await asyncio.to_thread(_try_reuse_cached_session))
                    students, przedszkolaki, cookies = cached_session if cached_session else (None, None, None)

                    # Sukces = cookies oraz uczniowie LUB przedszkolaki (rodzina może mieć
                    # tylko przedszkolaka).
                    login_ok = bool(cookies) and bool(students or przedszkolaki)
                    rejected_now = False

                    if login_ok:
                        logger.info("--> Logowanie poprzez COOKIES - OK")
                        logger.info("=== Reużyto zapisanej sesji – logowanie Selenium pominięte w tym cyklu ===")
                    else:
                        logger.info("--> Logowanie poprzez COOKIES - NO - USE CHROMIUM")
                        try:
                            students, przedszkolaki, cookies = await asyncio.wait_for(
                                asyncio.to_thread(run_diary_auth), timeout=600
                            )
                        except LoginRejected:
                            # Jedyny powód trwałego zatrzymania: nie wysyłamy w kółko złego hasła.
                            students, przedszkolaki, cookies = None, None, None
                            rejected_now = True
                            login_rejected_streak += 1
                            if login_rejected_streak >= LOGIN_REJECTED_STOP_AFTER:
                                logger.critical(
                                    "!!! Logowanie odrzucone %d razy z rzędu - zatrzymuję dodatek, żeby nie "
                                    "zablokować konta. Sprawdź login, hasło i totp_secret (jeśli używasz 2FA) w konfiguracji i zaloguj się "
                                    "ręcznie na eduvulcan.pl, potem uruchom dodatek ponownie. !!!",
                                    login_rejected_streak,
                                )
                                await _publish_status(ha, "authentication_error",
                                                      "Logowanie odrzucone przez eduVULCAN - sprawdź login, hasło i totp_secret",
                                                      last_success)
                                if not IS_ADDON:
                                    # Docker: wyjście z procesu = restart przez
                                    # "restart: unless-stopped" i licznik od zera, czyli
                                    # kolejne złe hasła. Czekamy bezczynnie na SIGTERM
                                    # (docker compose restart/stop po poprawie danych).
                                    logger.critical(
                                        "!!! Docker: kontener zostaje uruchomiony, ale bez logowania. Popraw "
                                        "data/options.json i zrób: docker compose restart !!!"
                                    )
                                    await stop_event.wait()
                                # Zatrzymanie przez stop_event (bez sys.exit() w coroutine).
                                stop_event.set()
                                break
                            logger.warning("[AUTH] Logowanie odrzucone (%d/%d) - jeszcze jedna próba w następnym cyklu.",
                                           login_rejected_streak, LOGIN_REJECTED_STOP_AFTER)
                        except asyncio.TimeoutError:
                            # Wątku Selenium nie da się przerwać, a Python przy zamykaniu
                            # czeka na jego join - zostaje twarde zakończenie procesu
                            # (Supervisor HA zrestartuje dodatek).
                            logger.critical(
                                "!!! Logowanie (Selenium) nie zakończyło się w ciągu 10 minut - "
                                "prawdopodobne zawieszenie chromedrivera. Wymuszam twarde "
                                "zakończenie procesu, aby Supervisor zrestartował dodatek. !!!"
                            )
                            os._exit(1)
                        except Exception as e:
                            logger.error("Nieoczekiwany błąd podczas logowania: %s", e)
                            students, przedszkolaki, cookies = None, None, None

                        login_ok = bool(cookies) and bool(students or przedszkolaki)

                    # Backoff liczy nieudane pełne logowania; każdy sukces zeruje liczniki.
                    if login_ok:
                        auth_fail_streak = 0
                        login_rejected_streak = 0
                    else:
                        auth_fail_streak += 1
                        await _publish_status(
                            ha, "error",
                            "Logowanie odrzucone - ponowna próba w następnym cyklu" if rejected_now
                            else "Logowanie nieudane - ponowna próba w następnym cyklu",
                            last_success,
                        )

                    if login_ok:
                        # Sygnał zatrzymania sprawdzamy między etapami, żeby SIGTERM nie
                        # czekał do końca cyklu.
                        if stop_event.is_set():
                            logger.info("Otrzymano sygnał zatrzymania – przerywam cykl.")
                            break

                        await _in_source("WWW", sync_diary_data(students, cookies))

                        if przedszkolaki:
                            await _in_source("WWW", sync_przedszkole_data(przedszkolaki, cookies))

                        if stop_event.is_set():
                            logger.info("Otrzymano sygnał zatrzymania – pomijam wiadomości.")
                            break

                        try:
                            await asyncio.wait_for(
                                _in_source("WWW", asyncio.to_thread(run_messages_sync, students)), timeout=600
                            )
                            mess_timeouts = 0
                        except asyncio.TimeoutError:
                            # Wątek po timeoucie działa dalej i zajmuje slot puli to_thread;
                            # po 3 takich z rzędu wymuszamy restart, zanim pula się wyczerpie.
                            mess_timeouts += 1
                            logger.error(
                                "[MESS] Synchronizacja wiadomości przekroczyła 10 minut – "
                                "pomijam (%d z rzędu).", mess_timeouts
                            )
                            if mess_timeouts >= 3:
                                logger.critical(
                                    "!!! Trzeci z rzędu timeout synchronizacji wiadomości – "
                                    "wymuszam restart dodatku, aby nie wyczerpać puli wątków. !!!"
                                )
                                os._exit(1)

                        last_success = datetime.now().isoformat(timespec="seconds")
                        await _publish_status(ha, "ok", "", last_success)

                if stop_event.is_set():
                    break

                await _run_size_monitor(ha)
                await _run_retention_if_due()
            except Exception as e:
                logger.error("Nieoczekiwany błąd cyklu - ponowna próba w następnym cyklu: %s", e, exc_info=True)
                login_ok = False
                mobile_state = "web"
                try:
                    await _publish_status(ha, "error", "Błąd cyklu - ponowna próba w następnym cyklu", last_success)
                except Exception as status_err:
                    logger.debug("Nie udało się opublikować statusu: %s", status_err)

            now_after = datetime.now()
            wd_after = now_after.weekday()
            cykl = "Cykl OK" if login_ok else "Cykl bez danych (logowanie nieudane)"

            if not _test_mode:
                if wd_after == 5:
                    next_h = next((h for h in (8, 16, 23) if h > now_after.hour), None)
                    if next_h:
                        wake_at = now_after.replace(hour=next_h, minute=0, second=0, microsecond=0)
                    else:
                        wake_at = (now_after + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
                    wait_time = int(max(60, (wake_at - now_after).total_seconds()))
                    logger.info("%s (Sobota) → następne pobieranie o %s (za ~%d min)", cykl, wake_at.strftime("%H:%M"), wait_time // 60)

                elif wd_after == 6:
                    next_h = next((h for h in (8, 12, 20) if h > now_after.hour), None)
                    if next_h:
                        wake_at = now_after.replace(hour=next_h, minute=0, second=0, microsecond=0)
                    else:
                        wake_at = (now_after + timedelta(days=1)).replace(hour=6, minute=0, second=0, microsecond=0)
                    wait_time = int(max(60, (wake_at - now_after).total_seconds()))
                    logger.info("%s (Niedziela) → następne pobieranie o %s (za ~%d min)", cykl, wake_at.strftime("%H:%M"), wait_time // 60)

                else:
                    wait_time = _cycle_wait(mobile_state == "ok")
                    next_run = now_after + timedelta(seconds=wait_time)
                    logger.info("%s → następny za ~%d min (o %s)", cykl, wait_time // 60, next_run.strftime("%H:%M"))
            else:
                wait_time = _cycle_wait(mobile_state == "ok")
                next_run = now_after + timedelta(seconds=wait_time)
                logger.info("[TEST MODE] %s → następny za ~%d min (o %s)", cykl, wait_time // 60, next_run.strftime("%H:%M"))

            # Backoff: patrz AUTH_BACKOFF_*.
            if auth_fail_streak > 1:
                extra_backoff = min(
                    (auth_fail_streak - 1) * AUTH_BACKOFF_STEP_SECONDS,
                    AUTH_BACKOFF_MAX_SECONDS,
                )
                wait_time += extra_backoff
                logger.warning(
                    "[AUTH] %d nieudanych logowań z rzędu - wydłużam przerwę o %d min "
                    "(następna próba za ~%d min).",
                    auth_fail_streak, extra_backoff // 60, wait_time // 60,
                )

            for elapsed in range(0, wait_time, 10):
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=10)
                    break
                except asyncio.TimeoutError:
                    pass

                if (elapsed + 10) % 60 == 0:
                    await check_and_restore(ha)
