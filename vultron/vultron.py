# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations
import asyncio
import base64
import binascii
import concurrent.futures
import contextlib
import contextvars
import ctypes
import hashlib
import json
import logging
import logging.handlers
import os
import re
import secrets
import shutil
import signal
import sqlite3
import sys
import threading
import time
import httpx
from datetime import date, datetime
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from websocket import create_connection
import edu_auth
import edu_loop
import edu_messages
import edu_mobile
import edu_preschool
import edu_school
from edu_messages import _kanal_stop, message_id, parse_zadanie, start_message_channel
from edu_util import _url_for_log

# ────────────────────────────────────────────────
# ZMIENNE ŚRODOWISKOWE I ŚCIEŻKI
# ────────────────────────────────────────────────

os.environ["SE_STATS"] = "0"


def _default_tz(environ=os.environ) -> bool:
    """Bez TZ kontener działa w UTC, a kod (też GPE) liczy czas lokalny przez
    datetime.now(). eduVULCAN i GPE są tylko w Polsce, więc domyślnie Warszawa.
    True, gdy ustawiono domyślną strefę (log w _log_timezone_info)."""
    if (environ.get("TZ") or "").strip():
        return False
    environ["TZ"] = "Europe/Warsaw"
    time.tzset()
    return True


# Przed konfiguracją logów: znaczniki czasu w logu też w czasie lokalnym.
_TZ_DEFAULTED = _default_tz()

DB_PATH      = "/data/vultron.db"


OPTIONS_PATH = "/data/options.json"

# Dodatek HA (Supervisor ustawia SUPERVISOR_TOKEN) albo samodzielny kontener
# Docker (HA_TOKEN, HA_URL i HA_WS_URL podaje użytkownik).
IS_ADDON = bool(os.getenv("SUPERVISOR_TOKEN"))

def _read_secret(env_name: str, file_env_name: str, default_file: str) -> str:
    """Sekret z pliku (Docker secret; ścieżkę zmienia `file_env_name`, np.
    HA_TOKEN_FILE), a gdy pliku brak - ze zmiennej `env_name`. Plik jest
    lepszy, bo zmiennych środowiskowych nie widać w `docker inspect`."""
    path = os.getenv(file_env_name, default_file)
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    return os.getenv(env_name, "")

if IS_ADDON:
    HA_TOKEN  = os.getenv("SUPERVISOR_TOKEN", "")
    HA_URL    = "http://supervisor/core/api"
    HA_WS_URL = "ws://supervisor/core/websocket"
else:
    HA_TOKEN  = _read_secret("HA_TOKEN", "HA_TOKEN_FILE", "/run/secrets/ha_token")
    HA_URL    = os.getenv("HA_URL", "")
    HA_WS_URL = os.getenv("HA_WS_URL", "")

HA_HEADERS = {"Authorization": f"Bearer {HA_TOKEN}", "Content-Type": "application/json"}

# ────────────────────────────────────────────────
# WSTĘPNA INICJALIZACJA LOGOWANIA
# ────────────────────────────────────────────────

TRACE_LEVEL = 5
logging.addLevelName(TRACE_LEVEL, "TRACE")

def trace(self, message, *args, **kws):
    if self.isEnabledFor(TRACE_LEVEL):
        self._log(TRACE_LEVEL, message, args, **kws)

logging.Logger.trace = trace
logger = logging.getLogger("Vultron")

# Do wczytania konfiguracji wystarczy INFO; docelowy poziom ustawiamy niżej
logger.setLevel(logging.INFO)

# Źródło danych w trakcie synchronizacji: [INFO/API] (API mobilne) albo [INFO/WWW]
# (strony WWW). Zmienna kontekstu przechodzi do zadań asyncio i asyncio.to_thread.
_LOG_SOURCE: contextvars.ContextVar[str] = contextvars.ContextVar("vultron_log_source", default="")


class _SourceFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        source = _LOG_SOURCE.get()
        if not source:
            return super().format(record)
        level = record.levelname
        record.levelname = f"{level}/{source}"
        try:
            return super().format(record)
        finally:
            record.levelname = level


@contextlib.contextmanager
def _log_source(source: str):
    token = _LOG_SOURCE.set(source)
    try:
        yield
    finally:
        _LOG_SOURCE.reset(token)


async def _in_source(source: str, coro):
    """Korutyna ze znacznikiem źródła tylko dla siebie (np. osiągnięcia w cyklu API)."""
    with _log_source(source):
        return await coro


_fmt = _SourceFormatter("[%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
_ch  = logging.StreamHandler(sys.stdout)
_ch.setFormatter(_fmt)
class _PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Log ma dane dzieci: plik 0600, także po rotacji i ze starszej wersji."""
    def _open(self):
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)
        return open(fd, self.mode, encoding=self.encoding, errors=self.errors)

    def doRollover(self):
        super().doRollover()
        for i in range(1, self.backupCount + 1):
            with contextlib.suppress(FileNotFoundError):
                os.chmod(f"{self.baseFilename}.{i}", 0o600)


_fh  = _PrivateRotatingFileHandler("/data/vultron.log", maxBytes=1_048_576, backupCount=5)
_fh.setFormatter(_fmt)
logger.addHandler(_ch)
logger.addHandler(_fh)
logger.propagate = False

# Wyciszenie logów bibliotek
logging.getLogger("selenium").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# /data (options.json z hasłem, vul.pkl = aktywna sesja, baza, log) tylko dla
# właściciela. W Dockerze ./data na hoście nie jest wtedy dostępne dla innych
# użytkowników, także dla plików utworzonych przed tą zmianą.
try:
    os.chmod("/data", 0o700)
except OSError as _e:
    logger.warning("Nie udało się ograniczyć uprawnień /data: %s", _e)

# ────────────────────────────────────────────────
# WERYFIKACJA ŚRODOWISKA HA
# ────────────────────────────────────────────────

if not os.path.exists(OPTIONS_PATH):
    logger.critical("Brak pliku options.json. Przerwano uruchamianie.")
    sys.exit(1)

if IS_ADDON:
    if not HA_TOKEN:
        logger.critical("SUPERVISOR_TOKEN nie jest ustawiony. Upewnij się, że skrypt działa w środowisku HA.")
        sys.exit(1)
else:
    if not HA_TOKEN:
        logger.critical(
            "Brak tokena Home Assistant: ani SUPERVISOR_TOKEN (tryb dodatku HA), "
            "ani HA_TOKEN (tryb standalone) nie jest ustawiony. Jeśli to ma być "
            "dodatek HA, sprawdź czy Supervisor poprawnie go uruchomił. Jeśli to "
            "samodzielny kontener Docker, ustaw HA_TOKEN albo zamontuj sekret pod "
            "/run/secrets/ha_token (inną ścieżkę można wskazać zmienną HA_TOKEN_FILE)."
        )
        sys.exit(1)
    if not HA_URL or not HA_WS_URL:
        logger.critical(
            "Tryb standalone wymaga zmiennych środowiskowych HA_URL i HA_WS_URL "
            "(adresy REST API i WebSocket Home Assistanta, np. "
            "http://homeassistant:8123/api i ws://homeassistant:8123/api/websocket)."
        )
        sys.exit(1)

with open(OPTIONS_PATH, encoding="utf-8") as _f:
    CONFIG: dict = json.load(_f)

_test_mode = CONFIG.get("test_mode", False)
# Eksperyment: API mobilne eduVULCAN (hebe.py). Tylko jawne true; domyślnie wyłączone.
MOBILE_API = CONFIG.get("mobile_api") is True


def _totp_key(secret: object) -> bytes | None:
    """Klucz TOTP z „klucza głównego” eduVULCAN (base32, spacje i wielkość liter bez znaczenia).
    None, gdy pusty lub niepoprawny. Wartości nie logujemy."""
    if not isinstance(secret, str):
        return None
    s = "".join(secret.split()).upper()
    # Krócej niż 26 znaków (128 bitów, minimum RFC 4226) to prawie na pewno ucięte wklejenie.
    if len(s) < 26:
        return None
    try:
        return base64.b32decode(s + "=" * (-len(s) % 8)) or None
    except (binascii.Error, ValueError):
        return None


# Opcjonalne 2FA eduVULCAN (ekran logowanieDwuskladnikowe po wyborze ucznia).
TOTP_KEY = _totp_key(CONFIG.get("totp_secret"))
if CONFIG.get("totp_secret") and TOTP_KEY is None:
    logger.error("totp_secret ma niepoprawny format (oczekiwany klucz główny base32 z eduvulcan.pl) - pomijam.")
# Odstęp cykli w trybie API mobilnego (minuty). Twarde minimum: nie znamy limitów
# Vulcana, a oficjalna aplikacja nie odpytuje serwera co chwilę.
MOBILE_INTERVAL_MIN = 10


def _mobile_interval(value: object) -> int:
    """mobile_interval z konfiguracji: domyślnie 15, nie mniej niż MOBILE_INTERVAL_MIN
    (w Dockerze options.json nie przechodzi walidacji schematu dodatku)."""
    try:
        return max(MOBILE_INTERVAL_MIN, int(value)) if value not in (None, "") else 15
    except (TypeError, ValueError):
        return 15


MOBILE_INTERVAL = _mobile_interval(CONFIG.get("mobile_interval"))
# Codzienne logowanie przez przeglądarkę po sesję stron WWW (osiągnięcia,
# przedszkole) w trybie API mobilnego. Tylko jawne false wyłącza.
MOBILE_WEB_REFRESH = CONFIG.get("mobile_web_refresh") is not False


# ────────────────────────────────────────────────
# USTAWIENIE DOCELOWEGO POZIOMU LOGOWANIA
# ────────────────────────────────────────────────

def _params_for_log(params):
    """Parametry zapytania do logu trace bez klucza sesji dziennika (`key`)."""
    if params is None:
        return None
    if isinstance(params, dict):
        return {k: "***" if str(k).lower() == "key" else v for k, v in params.items()}
    if isinstance(params, (list, tuple)):
        return [(k, "***" if str(k).lower() == "key" else v) for k, v in params]
    return "***"


# Pola JSON z sekretami: "key" (sesja ucznia w /api/Context), tokeny, hasła,
# certyfikaty i klucze prywatne (API mobilne). "globalKeySkrzynka" zostaje.
_RE_KEY_IN_BODY = re.compile(
    r'("(?:key|[a-z_]*token|[a-z_]*secret|password|certificate[a-z_]*|private_?key)"\s*:\s*")[^"]*',
    re.IGNORECASE)
_RE_JWT = re.compile(r"eyJ[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]*){0,2}")
# Token antyforgery z HTML (np. wiadomosci/App), atrybut value przed albo po name.
_RE_FORM_TOKEN = re.compile(r'(__RequestVerificationToken"[^>]*?value=")[^"]*|'
                            r'(value=")[^"]*("[^>]*?__RequestVerificationToken)', re.IGNORECASE)


def _body_for_log(text: str) -> str:
    """Odpowiedź do logu trace bez sekretów (klucze sesji, tokeny, JWT)."""
    text = _RE_KEY_IN_BODY.sub(r"\1***", text)
    text = _RE_JWT.sub("***JWT***", text)
    return _RE_FORM_TOKEN.sub(lambda m: f"{m[1]}***" if m[1] else f"{m[2]}***{m[3]}", text)


def _log_level_name(config: dict) -> str:
    """Poziom logów z konfiguracji. Nie-tekst (np. null w options.json z Dockera,
    bez walidacji schematu) -> wartość domyślna zamiast awarii przy starcie."""
    default = "debug" if config.get("debug", False) else "info"
    value = config.get("log_level", default)
    return (value if isinstance(value, str) else default).lower()


_log_level_conf = _log_level_name(CONFIG)

if _log_level_conf == "trace":
    logger.setLevel(TRACE_LEVEL)

    logger.warning(
        "UWAGA: tryb TRACE zapisuje pełne odpowiedzi API (oceny, uwagi, treści "
        "wiadomości) do /data/vultron.log - log zawiera DANE OSOBOWE. "
        "Przejrzyj go przed udostępnieniem komukolwiek i wyłącz trace po diagnozie."
    )

    # TRACE loguje każde zapytanie HTTP i początek odpowiedzi
    _orig_async_req = httpx.AsyncClient.request
    _orig_sync_req = httpx.Client.request

    async def _patched_async_request(self, method, url, **kwargs):
        logger.trace("-> [HTTP ASYNC] %s %s", method, _url_for_log(str(url)))
        if "params" in kwargs:
            logger.trace("   Params: %s", _params_for_log(kwargs["params"]))
        if "json" in kwargs:
            logger.trace("   Payload: %s", kwargs["json"])
        res = await _orig_async_req(self, method, url, **kwargs)
        logger.trace("<- [HTTP ASYNC] %s %s | Kod: %s | Odpowiedź: %s", method, _url_for_log(str(url)), res.status_code, _body_for_log(res.text)[:1500])
        return res

    def _patched_sync_request(self, method, url, **kwargs):
        logger.trace("-> [HTTP SYNC]  %s %s", method, _url_for_log(str(url)))
        if "params" in kwargs:
            logger.trace("   Params: %s", _params_for_log(kwargs["params"]))
        if "json" in kwargs:
            logger.trace("   Payload: %s", kwargs["json"])
        res = _orig_sync_req(self, method, url, **kwargs)
        logger.trace("<-[HTTP SYNC]  %s %s | Kod: %s | Odpowiedź: %s", method, _url_for_log(str(url)), res.status_code, _body_for_log(res.text)[:1500])
        return res

    httpx.AsyncClient.request = _patched_async_request
    httpx.Client.request = _patched_sync_request

elif _log_level_conf == "debug":
    logger.setLevel(logging.DEBUG)
else:
    logger.setLevel(logging.INFO)

# ────────────────────────────────────────────────
# STAŁE / CACHE
# ────────────────────────────────────────────────

# Kalendarz HA z własnymi zajęciami, wydarzenia w formacie "{Imię}: Nazwa zajęć"
# (np. "Jan: Dodatkowy angielski"). Pusta lub błędna wartość -> domyślna encja.
_CAL_ENTITY_RAW = CONFIG.get("calendar_entity") or "calendar.local_szkola"
CALENDAR_ENTITY = str(_CAL_ENTITY_RAW).strip() or "calendar.local_szkola"
if not re.fullmatch(r"calendar\.[a-z0-9_]+", CALENDAR_ENTITY):
    logger.warning(
        "Nieprawidłowa nazwa encji kalendarza w konfiguracji (%r) - używam domyślnej calendar.local_szkola.",
        CALENDAR_ENTITY,
    )
    CALENDAR_ENTITY = "calendar.local_szkola"


_sent_hashes: dict[str, str] = {}
_SENT_HASHES_MAX = 500

# threading.Lock (nie asyncio.Lock), bo słownik używają i coroutines
# (publish_sensor), i wątki (publish_sensor_sync).
_sent_hashes_lock = threading.Lock()

# Dwa niezależne locki SQLite (nie wykluczają się wzajemnie; spójność zapewnia
# WAL + timeout=30, a wiadomości i tak startują po fetcherach):
#   db_lock        – asyncio.Lock()   – zapisy z coroutines
#   db_lock_thread – threading.Lock() – zapisy z wątku wiadomości
# Retencja z VACUUM bierze oba (_run_retention_if_due i _prune_old_data).
db_lock        = asyncio.Lock()
db_lock_thread = threading.Lock()

# ────────────────────────────────────────────────
# HELPERS (REGEX I HTML PARSER)
# ────────────────────────────────────────────────

def _payload_hash(state, attrs_no_timestamp: dict) -> str:
    raw = json.dumps({"state": state, "attributes": attrs_no_timestamp},
                     sort_keys=True, ensure_ascii=False)
    return hashlib.md5(raw.encode(), usedforsecurity=False).hexdigest()

# ────────────────────────────────────────────────
# CACHE ENCJI – jedno trwałe połączenie
# _save_to_cache woła każda publikacja sensora (dziesiątki razy na cykl), więc
# trzymamy jedno połączenie SQLite zamiast otwierać nowe (kosztowne na karcie
# SD). Chroni je threading.Lock, bo piszą i coroutines, i wątki.
# ────────────────────────────────────────────────
_cache_conn: sqlite3.Connection | None = None
_cache_conn_lock = threading.Lock()

# Każdy zapis jest od razu zatwierdzany. Odkładanie commitów (batch) sprawdzono i
# wycofano: otwarta transakcja blokowała inne połączenia
# ("database is locked").

def _save_to_cache(entity_id: str, state, attrs: dict) -> None:
    global _cache_conn
    payload = (entity_id, str(state), json.dumps(attrs, ensure_ascii=False))
    with _cache_conn_lock:
        for attempt in range(2):
            try:
                if _cache_conn is None:
                    _cache_conn = db_connect()
                _cache_conn.execute(
                    "INSERT OR REPLACE INTO ha_cache (entity_id, state, attributes_json) VALUES (?, ?, ?)",
                    payload,
                )
                _cache_conn.commit()
                return
            except Exception as e:
                # Połączenie mogło paść - otwieramy nowe i próbujemy raz jeszcze.
                try:
                    if _cache_conn is not None:
                        _cache_conn.close()
                except Exception as close_err:
                    logger.debug("Błąd zamykania połączenia ha_cache: %s", close_err)
                _cache_conn = None
                if attempt == 1:
                    logger.error("Błąd zapisu do ha_cache dla %s: %s", entity_id, e)


# Zapisy ha_cache z coroutines idą do jednego osobnego wątku: SQLite (do 30 s
# czekania na blokadę) nie wstrzymuje pętli asyncio, a porzucone wątki z puli
# asyncio.to_thread (timeout wiadomości) nie zajmą miejsca publikacji.
_CACHE_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="ha-cache")


async def _save_to_cache_async(entity_id: str, state, attrs: dict) -> None:
    await asyncio.get_running_loop().run_in_executor(_CACHE_EXECUTOR, _save_to_cache, entity_id, state, attrs)

# ────────────────────────────────────────────────
# HA SENSOR – async publish
# ────────────────────────────────────────────────

async def publish_sensor(
    client: httpx.AsyncClient,
    entity_id: str,
    state,
    friendly_name: str,
    extra_attrs: dict | None = None,
    *,
    cache_after_success: bool = False,
) -> bool:
    attrs = {
        "friendly_name": friendly_name,
        "last_update":   datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        **(extra_attrs or {}),
    }

    h = _payload_hash(state, {k: v for k, v in attrs.items() if k != "last_update"})

    with _sent_hashes_lock:
        if _sent_hashes.get(entity_id) == h:
            return True
        if len(_sent_hashes) >= _SENT_HASHES_MAX:
            _sent_hashes.clear()

    if not cache_after_success:
        await _save_to_cache_async(entity_id, state, attrs)

    try:
        res = await client.post(
            f"{HA_URL}/states/{entity_id}",
            headers=HA_HEADERS,
            json={"state": state, "attributes": attrs},
            timeout=12,
        )
        if res.status_code not in (200, 201):
            logger.error("HTTP %d @ %s → %s | %s", res.status_code, entity_id, state, res.text[:200])
            return False
        if cache_after_success:
            await _save_to_cache_async(entity_id, state, attrs)
        with _sent_hashes_lock:
            _sent_hashes[entity_id] = h
        logger.debug("Sensor %s → %s", entity_id, state)
        return True
    except httpx.TimeoutException:
        logger.warning("Timeout: %s", entity_id)
    except httpx.ConnectError:
        logger.warning("Brak połączenia HA: %s", entity_id)
    except Exception as exc:
        logger.exception("Błąd wysyłki %s: %s", entity_id, exc)

    return False

# ────────────────────────────────────────────────
# HA SENSOR – sync publish (wątek wiadomości)
# Wątek porzucony po timeoucie (600 s) może pisać do _sent_hashes równolegle
# z kolejnym cyklem; chroni to ten sam threading.Lock co w publish_sensor.
# ────────────────────────────────────────────────

def publish_sensor_sync(entity_id: str, state, friendly_name: str, extra_attrs: dict | None = None) -> None:
    attrs = {
        "friendly_name": friendly_name,
        "last_update":   datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        **(extra_attrs or {}),
    }
    h = _payload_hash(state, {k: v for k, v in attrs.items() if k != "last_update"})

    with _sent_hashes_lock:
        if _sent_hashes.get(entity_id) == h:
            return
        if len(_sent_hashes) >= _SENT_HASHES_MAX:
            _sent_hashes.clear()

    _save_to_cache(entity_id, state, attrs)

    try:
        res = httpx.post(
            f"{HA_URL}/states/{entity_id}",
            headers=HA_HEADERS,
            json={"state": state, "attributes": attrs},
            timeout=12,
        )
        if res.status_code in (200, 201):
            with _sent_hashes_lock:
                _sent_hashes[entity_id] = h
        else:
            logger.error("HTTP %d @ %s → %s | %s", res.status_code, entity_id, state, res.text[:200])
    except Exception as exc:
        logger.warning("Błąd publish_sensor_sync %s: %s", entity_id, exc)


# ────────────────────────────────────────────────
# ODTWARZANIE CACHE PO RESTARCIE HA
# ────────────────────────────────────────────────

async def restore_entities_from_cache(ha: httpx.AsyncClient) -> None:
    conn = None
    try:
        conn = db_connect()
        cur = conn.cursor()
        cur.execute("SELECT entity_id, state, attributes_json FROM ha_cache")
        rows = cur.fetchall()
        cached_mail = set()
        if CONFIG.get("provider") == "gdansk" and CONFIG.get("gdansk_message_bodies") is True:
            cutoff = GdanskBodyCache(CONFIG).cutoff(date.today())
            cached_mail = {body_id for (body_id,) in cur.execute(
                "SELECT body_id FROM gdansk_message_cache WHERE data>=?", (cutoff,))}
        conn.close()
        conn = None

        restored = 0
        for entity_id, state, attrs_json in rows:
            try:
                attrs = json.loads(attrs_json)
                if attrs.get("provider") == "gdansk":
                    if "nowe_oceny" in attrs:
                        attrs["nowe_oceny"] = []
                    for message in attrs.get("wiadomosci") or []:
                        if message.get("body_id") not in cached_mail:
                            message.pop("body_id", None)
                h = _payload_hash(state, {k: v for k, v in attrs.items() if k != "last_update"})

                res = await ha.post(
                    f"{HA_URL}/states/{entity_id}",
                    headers=HA_HEADERS,
                    json={"state": state, "attributes": attrs},
                    timeout=5
                )
                if res.status_code in (200, 201):
                    restored += 1
                    # Hash zapisujemy dopiero po udanym POST; inaczej nieudane
                    # odtworzenie blokowałoby publikację encji do zmiany danych.
                    with _sent_hashes_lock:
                        _sent_hashes[entity_id] = h
                else:
                    logger.debug("Odtworzenie %s: HTTP %d", entity_id, res.status_code)
            except Exception as e:
                logger.debug("Nie udało się odtworzyć %s: %s", entity_id, e)

        if restored > 0:
            logger.info("Sukces: Błyskawicznie przywrócono %d encji z bazy danych.", restored)
    except Exception as e:
        logger.error("Błąd bazy danych przy odtwarzaniu cache: %s", e)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception as e:
                logger.debug("Błąd zamykania bazy przy odtwarzaniu cache: %s", e)

async def check_and_restore(ha: httpx.AsyncClient) -> None:
    try:
        r = await ha.get(f"{HA_URL}/states/sensor.vultron_system_monitor", timeout=4)
        if r.status_code == 404:
            logger.warning("Wykryto restart Home Assistanta! Wstrzykuję stan z bazy...")
            # Encji, której nie ma w ha_cache (retencja) albo której odtworzenie się nie
            # udało, HA już nie zna, a jej hash blokowałby publikację do zmiany danych.
            # Odtworzone encje dostają hash z powrotem w restore_entities_from_cache.
            with _sent_hashes_lock:
                _sent_hashes.clear()
            await restore_entities_from_cache(ha)
    except Exception as e:
        logger.debug("Sprawdzenie restartu HA nieudane: %s", e)


# ────────────────────────────────────────────────
# SELENIUM HELPER
# ────────────────────────────────────────────────

def _log_timezone_info() -> None:
    """Loguje na starcie strefę czasową widzianą przez Pythona (diagnostyka).
    Kod zakłada, że datetime.now() zwraca czas lokalny; bez zmiennej TZ
    przyjmujemy Europe/Warsaw (_default_tz)."""
    if _TZ_DEFAULTED:
        logger.warning("[STREFA CZASOWA] Brak zmiennej TZ - przyjmuję Europe/Warsaw. "
                       "Inną strefę ustaw przez TZ (Docker: environment).")
    try:
        local_now = datetime.now().astimezone()
        logger.info(
            "[STREFA CZASOWA] Python widzi: %s (UTC%s) - aktualny czas lokalny: %s",
            local_now.tzname(), local_now.strftime("%z"),
            local_now.strftime("%Y-%m-%d %H:%M:%S"),
        )
    except Exception as e:
        logger.debug("[STREFA CZASOWA] Nie udało się odczytać strefy czasowej: %s", e)


def _become_child_subreaper() -> None:
    """Ustawia ten proces jako "subreaper" (PR_SET_CHILD_SUBREAPER): jądro
    przekazuje mu osierocone procesy potomne (np. chrome po zabiciu
    chromedrivera w _hard_kill_service), także gdy nie jest PID 1. Dzięki temu
    sprzątanie Chromium nie zależy od tego, że Dockerfile startuje
    `python3 vultron.py` bez systemu init. Błąd jest tylko logowany."""
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        PR_SET_CHILD_SUBREAPER = 36
        result = libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)
        if result != 0:
            err = ctypes.get_errno()
            logger.warning(
                "[INIT] Nie udało się ustawić PR_SET_CHILD_SUBREAPER (errno=%d) - "
                "sprzątanie osieroconych procesów Chromium będzie działać tylko "
                "dopóki dodatek pozostaje PID 1 kontenera.", err,
            )
        else:
            logger.debug("[INIT] PR_SET_CHILD_SUBREAPER ustawiony poprawnie.")
    except Exception as e:
        logger.warning("[INIT] Błąd przy ustawianiu PR_SET_CHILD_SUBREAPER: %s", e)


def _reap_orphaned_children() -> None:
    """Odbiera zakończone procesy potomne (w tym osierocone Chromium, patrz
    _become_child_subreaper). Można wołać w każdej chwili: dodatek nie tworzy
    innych procesów niż te z Selenium, a WNOHANG nie blokuje."""
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break  # brak procesów potomnych
        except Exception as e:
            # Sprzątanie nie może maskować błędów wołającego - tylko logujemy.
            logger.debug("[AUTH] Błąd przy odbieraniu procesów potomnych: %s", e)
            break
        if pid == 0:
            break  # żyjące dzieci są, ale żadne się nie zakończyło
        logger.debug("[AUTH] Odebrano zakończony proces potomny PID %d.", pid)


def _hard_kill_service(service) -> None:
    """Zabija całe drzewo procesów chromedrivera (SIGKILL na grupę procesów).

    driver.quit()/service.stop() zamykają tylko sam chromedriver; jego dzieci
    (chrome, zygote, renderer, GPU) zostają osierocone i zajmują RAM, co po
    kilku nieudanych logowaniach kończyło się OOM na Raspberry Pi z 2 GB.
    Wymaga `popen_kw={"start_new_session": True}` w _get_driver: wtedy cała
    rodzina ma jedną grupę procesów (PGID == PID chromedrivera).
    Bezpieczna w każdej sytuacji; jeśli proces już nie żyje, tylko sprząta
    (_reap_orphaned_children).
    """
    try:
        process = getattr(service, "process", None)
        if process is None:
            return
        if process.poll() is not None:
            return  # już zakończony

        try:
            pgid = os.getpgid(process.pid)
        except ProcessLookupError:
            return  # zdążył umrzeć między poll() a teraz

        # Bezpiecznik: nigdy nie zabijamy własnej grupy procesów. Przy
        # start_new_session ten warunek nie powinien się spełnić.
        if pgid == os.getpgrp():
            logger.critical(
                "[AUTH] Bezpiecznik: PGID chromedrivera (%d) pokrywa się z grupą "
                "procesów dodatku - pomijam killpg, żeby nie zabić samego siebie.",
                pgid,
            )
            return

        try:
            os.killpg(pgid, signal.SIGKILL)
            logger.warning(
                "[AUTH] Proces chromedrivera (PID %d) nie zakończył się po quit() - "
                "wymuszono zabicie całej grupy procesów (PGID %d, chromedriver + "
                "Chromium + jego procesy potomne), żeby nie zostawić osieroconych "
                "procesów zajmujących RAM.",
                process.pid, pgid,
            )
        except ProcessLookupError:
            pass  # grupa zniknęła sama
        except Exception as e:
            logger.error("[AUTH] Błąd przy wymuszonym zabiciu grupy procesów chromedrivera: %s", e)
    finally:
        # Odbieramy zawsze, także procesy osierocone przez killpg.
        _reap_orphaned_children()


def _get_driver() -> webdriver.Chrome:
    opts = Options()
    opts.page_load_strategy = 'eager'  # nie czeka na skrypty i obrazki poboczne

    # Flagi oszczędzające RAM i CPU
    flags = (
        "--headless",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-extensions",
        "--disable-software-rasterizer",
        "--disable-background-networking",
        "--disable-default-apps",
        "--disable-sync",
        "--metrics-recording-only",
        "--mute-audio",
        "--no-first-run",
        "--safebrowsing-disable-auto-update",
        "--blink-settings=imagesEnabled=false",
        "--disable-site-isolation-trials",
        # Nie ustawiamy --js-flags=--max-old-space-size=128: limit sterty V8 na
        # każdy proces renderera (też iframe) jest podejrzewany o timeouty
        # renderera na słabszym sprzęcie.
        "--disable-features=Translate,BackForwardCache,AcceptCHFrame",
        "--disable-background-timer-throttling",
        "--disable-breakpad",
        "--log-level=3",  # mniej logów w konsoli
        # procesy poboczne zbędne w headlessie (kilka-kilkanaście % RAM):
        "--disable-component-update",
        "--disable-domain-reliability",
        "--disable-client-side-phishing-detection",
        "--disable-hang-monitor",
        "--disable-backgrounding-occluded-windows",
    )
    for arg in flags:
        opts.add_argument(arg)

    opts.binary_location = "/usr/bin/chromium-browser"

    # Logi chromedrivera idą do /dev/null (oszczędność I/O na karcie SD)
    service = Service(
        executable_path="/usr/bin/chromedriver",
        log_path=os.devnull,
        # Własna grupa procesów chromedrivera i jego dzieci: pozwala zabić całe
        # drzewo jednym sygnałem (patrz _hard_kill_service).
        popen_kw={"start_new_session": True},
    )

    try:
        driver = webdriver.Chrome(service=service, options=opts)
    except Exception:
        # Gdy sesja przeglądarki nie powstanie (np. zawieszenie, ~120 s timeoutu),
        # Selenium sprząta tylko sam chromedriver - dobijamy więc całą grupę.
        _hard_kill_service(service)
        raise

    try:
        # 75 s: strona logowania Vulcana (zwłaszcza wariant "historyczna") ładuje
        # się u części użytkowników dłużej niż wcześniejsze 45 s.
        driver.set_page_load_timeout(75)
    except Exception:
        # Proces już wystartował, więc trzeba go zamknąć, inaczej zostanie zombie.
        try:
            driver.quit()
        except Exception as e:
            logger.debug("[AUTH] Zignorowano błąd przy zamykaniu przeglądarki: %s", e)
        _hard_kill_service(service)
        raise
    return driver

# ────────────────────────────────────────────────
# SQLITE HELPERS
# ────────────────────────────────────────────────

_DB_DDL =[
    # Brak PRIMARY KEY jest celowy: kolumna może mieć dwie oceny (poprawa 3 -> 5).
    # Oceny okresu są podmieniane w całości (DELETE + INSERT) w każdym cyklu,
    # co usuwa też oceny wycofane w dzienniku.
    """CREATE TABLE IF NOT EXISTS grades (
        id_kolumny TEXT, student_slug TEXT, przedmiot TEXT, ocena TEXT,
        data TEXT, opis TEXT, period_id TEXT)""",
    """CREATE INDEX IF NOT EXISTS idx_grades_student_period
        ON grades(student_slug, period_id)""",
    """CREATE TABLE IF NOT EXISTS schedule (
        id TEXT PRIMARY KEY, student_slug TEXT, data TEXT, godzina TEXT,
        przedmiot TEXT, sala TEXT, prowadzacy TEXT, status TEXT)""",
    """CREATE TABLE IF NOT EXISTS frequency (
        id TEXT PRIMARY KEY, student_slug TEXT, data TEXT,
        godzina TEXT, kategoria INTEGER)""",
    """CREATE TABLE IF NOT EXISTS timetable (
        id TEXT, student_slug TEXT, data TEXT, przedmiot TEXT,
        typ TEXT, opis TEXT, autor TEXT, PRIMARY KEY(id, student_slug))""",
    """CREATE TABLE IF NOT EXISTS remarks (
        remark_id TEXT, student_slug TEXT, data TEXT, tresc TEXT, autor TEXT,
        kategoria TEXT, punkty TEXT, typ TEXT, PRIMARY KEY(remark_id, student_slug))""",
    """CREATE TABLE IF NOT EXISTS achievements (
        achievement_id TEXT, student_slug TEXT, tresc TEXT,
        PRIMARY KEY(achievement_id, student_slug))""",
    """CREATE TABLE IF NOT EXISTS messages (
        key TEXT PRIMARY KEY, student_slug TEXT, data TEXT,
        nadawca TEXT, temat TEXT, tresc TEXT, przeczytana INTEGER)""",
    """CREATE TABLE IF NOT EXISTS gdansk_message_cache (
        body_id TEXT PRIMARY KEY, data TEXT NOT NULL, tresc TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS ha_cache (
        entity_id TEXT PRIMARY KEY, state TEXT, attributes_json TEXT)""",
    """CREATE TABLE IF NOT EXISTS frequency_stats (
        id TEXT PRIMARY KEY,
        student_slug TEXT,
        data TEXT,
        przedmiot_id INTEGER,
        przedmiot_nazwa TEXT,
        podsumowanie REAL,
        statystyki_json TEXT)""",
    """CREATE TABLE IF NOT EXISTS lucky_number (
        student_slug TEXT, data TEXT, numer TEXT, numer_id TEXT,
        PRIMARY KEY(student_slug, data))""",
    """CREATE TABLE IF NOT EXISTS free_days (
        student_slug TEXT, data TEXT, nazwa TEXT,
        PRIMARY KEY(student_slug, data))""",
    """CREATE TABLE IF NOT EXISTS meetings (
        id TEXT, student_slug TEXT, data TEXT, godzina TEXT,
        sala TEXT, opis TEXT, online TEXT,
        PRIMARY KEY(id, student_slug))""",
    """CREATE TABLE IF NOT EXISTS przedszkole_obecnosc (
        student_slug TEXT, data TEXT, obecnosc INTEGER,
        godzina_wejscia TEXT, godzina_wyjscia TEXT,
        PRIMARY KEY(student_slug, data))""",
    """CREATE TABLE IF NOT EXISTS przedszkole_plan (
        id TEXT PRIMARY KEY, student_slug TEXT, data TEXT, godzina TEXT,
        zajecia TEXT, prowadzacy TEXT)""",
    """CREATE TABLE IF NOT EXISTS przedszkole_jadlospis (
        id TEXT PRIMARY KEY, student_slug TEXT, data TEXT, nazwa_posilku TEXT,
        sklad_json TEXT, alergeny_json TEXT)""",
    """CREATE TABLE IF NOT EXISTS przedszkole_zebrania (
        id TEXT, student_slug TEXT, data TEXT, godzina TEXT, sala TEXT,
        temat TEXT, agenda TEXT, online TEXT,
        PRIMARY KEY(id, student_slug))""",
    """CREATE TABLE IF NOT EXISTS przedszkole_oplaty (
        platnosc_global_key TEXT, student_slug TEXT, numer_konta TEXT,
        tytul_platnosci TEXT, kwota_do_zaplaty REAL, aktywne INTEGER,
        status_platnosci INTEGER, kwota_upomnien REAL, kwota_odsetek REAL,
        kwota_umorzenia REAL, data TEXT,
        PRIMARY KEY(platnosc_global_key, student_slug))""",
    """CREATE TABLE IF NOT EXISTS przedszkole_informacje (
        student_slug TEXT PRIMARY KEY, nazwa TEXT, dyrektor TEXT,
        miejscowosc TEXT, ulica TEXT, nr_domu TEXT, nr_mieszkania TEXT,
        kod_pocztowy TEXT, tel_sluzbowy TEXT, tel_komorkowy TEXT,
        tel_domowy TEXT, mail TEXT, strona_www TEXT)""",
    """CREATE TABLE IF NOT EXISTS przedszkole_nauczyciele (
        student_slug TEXT, imie TEXT, nazwisko TEXT, przedmiot TEXT,
        wychowawca INTEGER, global_key_skrzynka TEXT)""",
    """CREATE TABLE IF NOT EXISTS przedszkole_wiadomosci (
        key TEXT PRIMARY KEY, student_slug TEXT, data TEXT,
        nadawca TEXT, temat TEXT, tresc TEXT, przeczytana INTEGER)""",
    # Status przeczytania ustawiony w karcie (tylko lokalnie, nigdy w eduVULCAN).
    # Osobna tabela zamiast kolumny w messages: starsza wersja Vultrona po
    # cofnięciu aktualizacji nadal zapisuje wiadomości (INSERT bez nazw kolumn).
    """CREATE TABLE IF NOT EXISTS wiadomosci_status (
        zrodlo TEXT, key TEXT, przeczytana INTEGER,
        PRIMARY KEY(zrodlo, key))""",
]

def _sqlite_text(value: str) -> str:
    """Samotny surogat UTF-16 (np. emoji ucięte po stronie .NET) -> U+FFFD.
    Bez tego sqlite3 rzuca UnicodeEncodeError i przepada cała partia zapisu."""
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


sqlite3.register_adapter(str, _sqlite_text)


def db_connect() -> sqlite3.Connection:
    # Baza ma dane dzieci: 0600. SQLite nadaje -wal/-shm prawa pliku bazy.
    os.close(os.open(DB_PATH, os.O_RDWR | os.O_CREAT, 0o600))
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            os.chmod(DB_PATH + suffix, 0o600)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn

def db_init(conn: sqlite3.Connection) -> None:
    for stmt in _DB_DDL:
        conn.execute(stmt)
    conn.commit()
    _db_migrate(conn)


# Wersja schematu bazy. Przy zmianie tabel podnieś ją i dopisz krok w
# _db_migrate(); CREATE TABLE IF NOT EXISTS nie zmienia istniejących tabel.
_DB_SCHEMA_VERSION = 3

def _db_migrate(conn: sqlite3.Connection) -> None:
    try:
        current = conn.execute("PRAGMA user_version").fetchone()[0]
    except Exception as e:
        logger.error("Nie udało się odczytać wersji schematu bazy: %s", e)
        return

    if current >= _DB_SCHEMA_VERSION:
        return

    # ── v1: grades bez PRIMARY KEY (klucz gubił drugą ocenę w kolumnie, czyli poprawę) ──
    if current < 1:
        try:
            cols = conn.execute("PRAGMA index_list('grades')").fetchall()
            has_pk = any(row[3] == "pk" for row in cols) if cols else False
            if has_pk:
                logger.info("Migracja bazy: przebudowa tabeli grades (usunięcie ograniczającego klucza głównego)...")
                conn.execute("ALTER TABLE grades RENAME TO grades_old")
                conn.execute("""CREATE TABLE grades (
                    id_kolumny TEXT, student_slug TEXT, przedmiot TEXT, ocena TEXT,
                    data TEXT, opis TEXT, period_id TEXT)""")
                conn.execute("""INSERT INTO grades
                    SELECT id_kolumny, student_slug, przedmiot, ocena, data, opis, period_id
                    FROM grades_old""")
                conn.execute("DROP TABLE grades_old")
                conn.execute("""CREATE INDEX IF NOT EXISTS idx_grades_student_period
                    ON grades(student_slug, period_id)""")
                logger.info("Migracja bazy: tabela grades przebudowana.")
        except Exception as e:
            conn.rollback()
            logger.error("Migracja bazy (grades) nie powiodła się: %s", e)
            return

    # ── v2: usunięcie kolumny szczegoly_json z przedszkole_jadlospis ──
    # Wartości odżywcze (~20 pól na posiłek) przekraczały limit HA na atrybuty
    # encji (16384 B): HA po cichu odrzucał atrybuty i karta była pusta. Skład
    # i alergeny zostają (ważne dla dzieci z alergiami).
    if current < 2:
        try:
            cols = conn.execute("PRAGMA table_info('przedszkole_jadlospis')").fetchall()
            has_szczegoly = any(row[1] == "szczegoly_json" for row in cols) if cols else False
            if has_szczegoly:
                logger.info("Migracja bazy: usuwam kolumnę szczegoly_json z przedszkole_jadlospis...")
                conn.execute("ALTER TABLE przedszkole_jadlospis RENAME TO przedszkole_jadlospis_old")
                conn.execute("""CREATE TABLE przedszkole_jadlospis (
                    id TEXT PRIMARY KEY, student_slug TEXT, data TEXT, nazwa_posilku TEXT,
                    sklad_json TEXT, alergeny_json TEXT)""")
                conn.execute("""INSERT INTO przedszkole_jadlospis
                    SELECT id, student_slug, data, nazwa_posilku, sklad_json, alergeny_json
                    FROM przedszkole_jadlospis_old""")
                conn.execute("DROP TABLE przedszkole_jadlospis_old")
                logger.info("Migracja bazy: tabela przedszkole_jadlospis przebudowana.")
        except Exception as e:
            conn.rollback()
            logger.error("Migracja bazy (przedszkole_jadlospis) nie powiodła się: %s", e)
            return

    # ── v3: godziny wejścia/wyjścia w przedszkole_obecnosc (endpoint EwidencjaObecnosci) ──
    # ADD COLUMN: dla istniejących wierszy nowe kolumny są NULL, dane zostają.
    if current < 3:
        try:
            cols = conn.execute("PRAGMA table_info('przedszkole_obecnosc')").fetchall()
            col_names = {row[1] for row in cols} if cols else set()
            if "godzina_wejscia" not in col_names:
                logger.info("Migracja bazy: dodaję kolumny godzin do przedszkole_obecnosc...")
                conn.execute("ALTER TABLE przedszkole_obecnosc ADD COLUMN godzina_wejscia TEXT")
                conn.execute("ALTER TABLE przedszkole_obecnosc ADD COLUMN godzina_wyjscia TEXT")
                logger.info("Migracja bazy: kolumny godzin dodane.")
        except Exception as e:
            conn.rollback()
            logger.error("Migracja bazy (przedszkole_obecnosc) nie powiodła się: %s", e)
            return

    try:
        conn.execute(f"PRAGMA user_version = {_DB_SCHEMA_VERSION}")
        conn.commit()
        logger.info("Schemat bazy w wersji %d.", _DB_SCHEMA_VERSION)
    except Exception as e:
        logger.error("Nie udało się zapisać wersji schematu bazy: %s", e)


# ────────────────────────────────────────────────
# LOVELACE SETUP
# ────────────────────────────────────────────────
def get_addon_version() -> str:
    """Odczytuje wersję z pliku config.yaml."""
    for p in ("config.yaml", "/app/config.yaml"):
        try:
            with open(p, encoding="utf-8") as f:
                m = re.search(r'version:\s*["\']?([^"\']+)["\']?', f.read())
                if m:
                    return m.group(1)
        except OSError:
            pass
    return "Nieznana"

def copy_resources() -> None:
    target = "/config/www/vultron"
    os.makedirs(target, exist_ok=True)
    src = "/app"
    n = 0
    if os.path.exists(src):
        for f in os.listdir(src):
            # Tylko karty dodatku (prefiks jak w run_setup_ui), nie każdy .js z /app.
            if f.startswith("vultron-") and f.lower().endswith(".js"):
                shutil.copy(os.path.join(src, f), os.path.join(target, f))
                n += 1
    logger.info("Skopiowano %d plików JS do /local/vultron/", n)

async def wait_for_ha_api(stop: asyncio.Event | None = None) -> bool:
    """Czeka na HA API. False = sygnał stopu (SIGTERM) przyszedł przed gotowością HA."""
    async with httpx.AsyncClient() as c:
        while stop is None or not stop.is_set():
            try:
                r = await c.get(f"{HA_URL}/config", headers=HA_HEADERS, timeout=5)
                if r.status_code == 200:
                    logger.info("HA API gotowe.")
                    return True
            except Exception as e:
                logger.debug("HA API jeszcze niedostępne: %s", e)
            logger.info("Czekam na HA API…")
            if stop is None:
                await asyncio.sleep(5)
                continue
            # Przerwa przerywana sygnałem stopu (wcześniej sleep(5) w pętli bez końca).
            try:
                await asyncio.wait_for(stop.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
    return False

def _lovelace_cards(value: object, available: list[str]) -> set[str] | None:
    """Karty z opcji lovelace_cards (nazwy po przecinku/spacji, z prefiksem
    "vultron-" i ".js" albo bez). None = wszystkie (opcja pusta albo bez ani
    jednej znanej karty - wtedy nie usuwamy niczego przez literówkę)."""
    if not isinstance(value, str) or not value.strip():
        return None
    known = {c[:-3].removeprefix("vultron-").lower(): c for c in available}
    chosen: set[str] = set()
    for name in re.split(r"[,\s]+", value.strip()):
        key = name.lower().removesuffix(".js").removeprefix("vultron-")
        if not key:
            continue
        if key in known:
            chosen.add(known[key])
        else:
            logger.warning("lovelace_cards: nie ma karty %r - pomijam.", name)
    if not chosen:
        logger.warning("lovelace_cards: brak znanych kart - rejestruję wszystkie.")
        return None
    return chosen


def _resource_plan(raw: list[dict], cards: list[str], selected: set[str] | None,
                   version: str, card_versions: dict[str, str] | None = None) -> list[tuple[str, str, dict]]:
    """Zmiany zasobów Lovelace: (akcja, karta, pola wiadomości WS).

    selected None -> wszystkie karty, jak dawniej. Z listą: rejestrujemy tylko
    wybrane, a zasoby pozostałych kart Vultrona (/local/vultron/vultron-*.js)
    usuwamy, żeby frontend ich nie pobierał. Cudzych zasobów nie ruszamy."""
    existing = {re.sub(r"\?v=.*", "", r.get("url", "")): (r.get("id"), r.get("url")) for r in raw}
    plan: list[tuple[str, str, dict]] = []
    for card in sorted(cards):
        base = f"/local/vultron/{card}"
        versioned = f"{base}?v={(card_versions or {}).get(card, version)}"
        if selected is not None and card not in selected:
            if base in existing:
                plan.append(("delete", card, {"resource_id": existing[base][0]}))
            continue
        if base in existing:
            rid, cur_url = existing[base]
            if cur_url != versioned:
                plan.append(("update", card, {"resource_id": rid, "url": versioned}))
        else:
            plan.append(("create", card, {"res_type": "module", "url": versioned}))
    return plan


def _ws_result_ok(raw) -> bool:
    """True, gdy odpowiedź websocket HA to wynik z success: true."""
    try:
        msg = json.loads(raw)
    except (TypeError, ValueError):
        return False
    return isinstance(msg, dict) and msg.get("success") is True


def run_setup_ui(*, gdansk: bool = False) -> None:
    log = logging.getLogger("UI-SETUP")
    version = get_addon_version()
    ws = None
    for attempt in range(10):
        try:
            ws = create_connection(HA_WS_URL, timeout=10)
            ws.recv()
            ws.send(json.dumps({"type": "auth", "access_token": HA_TOKEN}))
            if json.loads(ws.recv()).get("type") == "auth_ok":
                log.info("WebSocket OK (próba %d)", attempt + 1)
                time.sleep(1)
                break
            log.error("Błąd autoryzacji WS.")
            ws.close()
            return
        except Exception as e:
            # Zamykamy gniazdo przed kolejną próbą, żeby go nie porzucać otwartego.
            if ws is not None:
                try:
                    ws.close()
                except Exception as close_err:
                    log.debug("Błąd zamykania WebSocket: %s", close_err)
                ws = None
            if attempt < 9:
                log.info("Czekam na WS… (%d/10)", attempt + 1)
                time.sleep(5)
            else:
                log.error("WS niedostępny: %s", e)
                return
    if ws is None:
        return
    try:
        ws.send(json.dumps({"id": 1, "type": "lovelace/resources"}))
        raw = json.loads(ws.recv()).get("result",[])
        src_dir = "/app" if os.path.exists("/app") else "."
        cards   =[f for f in os.listdir(src_dir) if f.startswith("vultron-") and f.endswith(".js")]
        selected = _lovelace_cards(CONFIG.get("lovelace_cards"), cards)
        card_versions = {}
        if gdansk:
            name = "vultron-messages-card.js"
            if name in cards:
                with open(os.path.join(src_dir, name), "rb") as resource:
                    digest = hashlib.file_digest(resource, "sha256").hexdigest()[:12]
                card_versions[name] = f"{version}-{digest}"
        for msg_id, (action, card, payload) in enumerate(
                _resource_plan(raw, cards, selected, version, card_versions), start=2):
            if action == "update":
                log.info("Aktualizacja: %s → v%s", card, version)
                ws.send(json.dumps({"id": msg_id, "type": "lovelace/resources/update", **payload}))
            elif action == "create":
                log.info("Rejestracja: %s v%s", card, version)
                ws.send(json.dumps({"id": msg_id, "type": "lovelace/resources/create", **payload}))
            else:
                log.info("Usunięcie (spoza lovelace_cards): %s", card)
                ws.send(json.dumps({"id": msg_id, "type": "lovelace/resources/delete", **payload}))
            if not _ws_result_ok(ws.recv()):
                log.warning("HA nie potwierdził zmiany zasobu %s (%s).", card, action)
        log.info("Lovelace skonfigurowany.")
    except Exception as e:
        log.error("Błąd rejestracji: %s", e)
    finally:
        ws.close()


# Tyle odrzuconych logowań z rzędu (zeruje je tylko udane logowanie, nie błąd
# przejściowy jak 502) zatrzymuje dodatek. Jedno odrzucenie może być
# przypadkiem (wolny sprzęt, weryfikacja), dwa jeszcze nie grożą blokadą konta.
LOGIN_REJECTED_STOP_AFTER = 2


GPE_OTWARTA_ENTITY = "sensor.vultron_gdansk_wiadomosc_otwarta"


class GdanskBodyFetch:
    def __init__(self, deadline, stopped):
        self.deadline = deadline
        self.stopped = stopped
        self.next_request = 0
        self.rate_limited = False

    def __call__(self, client, module, key):
        from gdansk import message_body

        now = time.monotonic()
        if self.rate_limited or self.stopped() or max(now, self.next_request) >= self.deadline:
            return None
        if now < self.next_request:
            time.sleep(self.next_request - now)
        if self.stopped() or time.monotonic() >= self.deadline:
            return None
        try:
            return message_body(client, module, key)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                self.rate_limited = True
            raise
        finally:
            self.next_request = time.monotonic() + 1 + secrets.randbelow(10)


class GdanskBodyCache:
    def __init__(self, config):
        limit = config.get("gdansk_message_fetch_limit")
        age = config.get("gdansk_message_max_age_days")
        self.limit = min(limit, 20) if type(limit) is int and limit > 0 else 10
        self.age = age if type(age) is int and age > 0 else 30

    def cutoff(self, today):
        return date.fromordinal(max(1, today.toordinal() - self.age)).isoformat()

    def prune(self, today):
        with contextlib.closing(db_connect()) as conn, conn:
            conn.execute("DELETE FROM gdansk_message_cache WHERE data < ?", (self.cutoff(today),))

    def body(self, body_id, today):
        with contextlib.closing(db_connect()) as conn:
            row = conn.execute(
                "SELECT tresc FROM gdansk_message_cache WHERE body_id=? AND data>=?",
                (body_id, self.cutoff(today)),
            ).fetchone()
        return row[0] if row is not None else None

    def backfill(self, client, module, slug, rows, today, errors, fetch):
        from gdansk import AuthenticationError, GdanskError, clock_time, iso_day

        cutoff = self.cutoff(today)
        candidates = {}
        for row in rows:
            key = row.get("apiGlobalKey")
            if not isinstance(key, str) or not key or key in candidates:
                continue
            stamp = row.get("data")
            try:
                day = date.fromisoformat(iso_day(stamp)).isoformat()
            except ValueError:
                continue
            if cutoff <= day <= today.isoformat():
                body_id = message_id(f"{slug}\0{key}")
                candidates[key] = (body_id, day, clock_time(stamp), str(stamp))

        with contextlib.closing(db_connect()) as conn:
            known = {body_id for (body_id,) in conn.execute(
                "SELECT body_id FROM gdansk_message_cache WHERE data>=?", (cutoff,))}

        pending = sorted(((key, entry) for key, entry in candidates.items() if entry[0] not in known),
                         key=lambda item: item[1][1:], reverse=True)
        fetched = []
        for key, (body_id, day, _, _) in pending[:self.limit]:
            try:
                text = fetch(client, module, key)
            except (AuthenticationError, httpx.HTTPError):
                errors.append("Wiadomości: przerwano pobieranie treści GPE")
                break
            except GdanskError:
                errors.append("Wiadomości: nie pobrano treści wiadomości GPE")
                continue
            if text is None:
                break
            fetched.append((body_id, day, text))

        if fetched:
            with contextlib.closing(db_connect()) as conn, conn:
                conn.executemany("INSERT OR REPLACE INTO gdansk_message_cache VALUES (?, ?, ?)", fetched)
            known.update(body_id for body_id, _, _ in fetched)

        return {key: entry[0] for key, entry in candidates.items() if entry[0] in known}


class GdanskMessageChannel:
    def __init__(self, cache):
        self.cache = cache
        self._lock = threading.Lock()
        self._expiry = None

    def _delete_response(self):
        try:
            response = httpx.delete(f"{HA_URL}/states/{GPE_OTWARTA_ENTITY}", headers=HA_HEADERS, timeout=5)
            if response.status_code in (200, 404):
                return True
            logger.warning("[GPE] Nie udało się usunąć podglądu wiadomości (HTTP %d).", response.status_code)
        except httpx.HTTPError as exc:
            logger.warning("[GPE] Nie udało się usunąć podglądu wiadomości (%s).", type(exc).__name__)
        return False

    def _schedule_expiry(self, delay):
        if self._expiry is not None:
            self._expiry.cancel()
        self._expiry = threading.Timer(delay, self._expire)
        self._expiry.daemon = True
        self._expiry.start()

    def clear(self):
        with self._lock:
            if self._expiry is not None:
                self._expiry.cancel()
                self._expiry = None
            if not self._delete_response() and not _kanal_stop.is_set():
                self._schedule_expiry(10)

    def _expire(self):
        with self._lock:
            if self._expiry is threading.current_thread():
                self._expiry = None
                if not self._delete_response() and not _kanal_stop.is_set():
                    self._schedule_expiry(10)

    def handle(self, value):
        request = parse_zadanie(value)
        if request is None or request[0] != "otworz":
            return
        _, body_id, nonce, _ = request
        attrs = {"nonce": nonce, "id": body_id}
        text = self.cache.body(body_id, date.today())
        if text is None:
            attrs["blad"] = True
        else:
            attrs["tresc"] = text
        with self._lock:
            if _kanal_stop.is_set():
                return
            # Odpowiedź jest krótkotrwała i nie trafia do bazy ani do cache Vultrona.
            try:
                response = httpx.post(f"{HA_URL}/states/{GPE_OTWARTA_ENTITY}", headers=HA_HEADERS,
                                      json={"state": body_id, "attributes": attrs}, timeout=5)
                response.raise_for_status()
            finally:
                # HA mógł zapisać treść także wtedy, gdy odpowiedź nie dotarła.
                self._schedule_expiry(10)


# ────────────────────────────────────────────────
# MONITOR ROZMIARU ENCJI
# ────────────────────────────────────────────────

_MONITOR_TEMPLATE = (
    "[{% for s in states.sensor"
    " if s.entity_id.startswith('sensor.vultron_')"
    " and s.entity_id != 'sensor.vultron_system_monitor' %}"
    "{\"id\":\"{{ s.entity_id }}\",\"size\":{{ s.attributes|tojson|length }}}"
    "{{ \",\" if not loop.last }}{% endfor %}]"
)


async def _run_size_monitor(ha: httpx.AsyncClient) -> None:
    try:
        res = await ha.post(f"{HA_URL}/template",
                            json={"template": _MONITOR_TEMPLATE}, timeout=15)
        if res.status_code != 200:
            logger.warning("Monitor template błąd: %d", res.status_code)
            return
        ents = res.json()
        tot  = sum(e["size"] for e in ents)
        await asyncio.gather(
            publish_sensor(ha, "sensor.vultron_system_monitor", tot, "Vultron System Monitor",
                           {"unit_of_measurement": "B",
                            "szczegoly": " | ".join(f"{e['id']}: {e['size']}B" for e in ents)}),
            publish_sensor(ha, "binary_sensor.vultron_rozmiar_alert",
                           "on" if any(e["size"] > 15_500 for e in ents) else "off",
                           "Vultron Rozmiar Alert", {"device_class": "problem"}),
        )
    except Exception as e:
        logger.error("Monitor rozmiaru: %s", e)


# ────────────────────────────────────────────────
# GŁÓWNA PĘTLA
# ────────────────────────────────────────────────

async def publish_gdansk_grades(ha, pending, grade_history, errors, stop) -> set[str]:
    published = set()
    for entity, period in list(pending.items()):
        while period.next_reading < len(period.readings):
            if stop.is_set():
                return published
            reading = period.readings[period.next_reading]
            if not await publish_sensor(ha, reading.entity, reading.state, reading.name, reading.attrs,
                                        cache_after_success=True):
                errors.append(entity + ": nie opublikowano ocen w HA")
                break
            published.add(reading.entity)
            period.next_reading += 1
        else:
            grade_history[entity] = (period.subjects, "page_entities" in period.readings[-1].attrs)
            del pending[entity]
    return published


async def gdansk_main_loop() -> None:
    """GPE uses a different login and MVC API; keep eduVULCAN unchanged."""
    from gdansk import ATTRIBUTE_LIMIT, AuthenticationError, GdanskError, attribute_size, authenticate, snapshot

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    _become_child_subreaper()
    _log_timezone_info()
    copy_resources()
    if not await wait_for_ha_api(stop):
        logger.info("Vultron zatrzymany przed gotowością HA API.")
        return
    run_setup_ui(gdansk=True)
    conn = db_connect()
    db_init(conn)
    conn.close()
    body_cache = GdanskBodyCache(CONFIG)
    await asyncio.to_thread(body_cache.prune, date.today())
    message_channel = GdanskMessageChannel(body_cache)
    await asyncio.to_thread(message_channel.clear)
    bodies_enabled = CONFIG.get("gdansk_message_bodies") is True
    if bodies_enabled:
        # Kanał kart jest w edu_messages; GPE podaje mu tylko połączenie z HA.
        edu_messages.init(publish_sensor_sync=publish_sensor_sync, db_connect=db_connect,
                          db_lock_thread=db_lock_thread, HA_URL=HA_URL, HA_WS_URL=HA_WS_URL,
                          HA_TOKEN=HA_TOKEN, HA_HEADERS=HA_HEADERS)
        start_message_channel(message_channel.handle)
    failures = 0
    auth_errors = 0   # Docker: odrzucone logowania z rzędu (LOGIN_REJECTED_STOP_AFTER)
    grade_history = {}   # pełna lista po ostatniej udanej publikacji okresu
    pending_grades = {}  # nieopublikowane strony i partie powiadomień
    logger.info("Uruchamianie Vultron: GPE Gdańsk (odczyt UONET+)")
    async with httpx.AsyncClient(headers=HA_HEADERS, timeout=15) as ha:
        await restore_entities_from_cache(ha)
        while not stop.is_set():
            now = datetime.now()
            if not _test_mode and 1 <= now.hour < 6:
                delay = max(60, int((now.replace(hour=6, minute=0, second=0) - now).total_seconds()))
            else:
                try:
                    publish_errors = []
                    published = await publish_gdansk_grades(ha, pending_grades, grade_history, publish_errors, stop)
                    if stop.is_set():
                        break

                    def collect():
                        today = date.today()
                        # Szczegóły wiadomości korzystają z tego samego limitu czasu cyklu.
                        fetch_body = GdanskBodyFetch(time.monotonic() + 540, stop.is_set)
                        body_errors = []
                        body_cache.prune(today)
                        modules, messages = authenticate(CONFIG, _get_driver, _hard_kill_service)

                        def cached_bodies(client, module, slug, rows):
                            return body_cache.backfill(client, module, slug, rows, today, body_errors, fetch_body)

                        readings, errors, grades = snapshot(modules, messages, CONFIG, today=today,
                                                           cached_bodies=cached_bodies if bodies_enabled else None,
                                                           grade_history=grade_history)
                        return readings, errors + body_errors, grades
                    readings, errors, grades = await asyncio.wait_for(
                        _in_source("WWW", asyncio.to_thread(collect)), timeout=600)
                    errors.extend(publish_errors)
                    new_periods = {period.entity: period for period in grades if period.entity not in pending_grades}
                    published.update(await publish_gdansk_grades(ha, new_periods, grade_history, errors, stop))
                    pending_grades.update(new_periods)
                    for reading in readings:
                        if stop.is_set():
                            break
                        # Never silently truncate a description or send attributes
                        # which HA will discard. Report the affected entity instead.
                        if attribute_size(reading.attrs) > ATTRIBUTE_LIMIT:
                            errors.append(reading.entity + ": atrybuty przekraczają limit HA")
                            continue
                        await publish_sensor(ha, reading.entity, reading.state, reading.name, reading.attrs)
                        published.add(reading.entity)
                    await publish_sensor(ha, "sensor.vultron_gdansk_status", "partial" if errors else "ok",
                                         "Vultron Gdańsk – synchronizacja",
                                         {"errors": errors, "entities": len(published),
                                          "last_success": datetime.now().isoformat(timespec="seconds")})
                    for error in errors:
                        logger.warning("[GPE] %s", error)
                    logger.info("[GPE] Odczyt zakończony: %d encji, %d problemów", len(published), len(errors))
                    failures = 0
                    auth_errors = 0
                except AuthenticationError as exc:
                    logger.error("[GPE] %s", exc)
                    await publish_sensor(ha, "sensor.vultron_gdansk_status", "authentication_error",
                                         "Vultron Gdańsk – synchronizacja", {"error": str(exc)})
                    # Do not repeatedly submit an invalid password.
                    if IS_ADDON:
                        break
                    # Docker: wyjście z procesu = restart przez "restart: unless-stopped"
                    # i kolejne logowanie co ~minutę. Jak w eduVULCAN: druga próba
                    # w następnym cyklu, potem czekamy bezczynnie na SIGTERM.
                    auth_errors += 1
                    if auth_errors >= LOGIN_REJECTED_STOP_AFTER:
                        logger.critical(
                            "!!! [GPE] Docker: logowanie nieudane %d razy z rzędu - kontener zostaje "
                            "uruchomiony, ale bez logowania. Popraw data/options.json i zrób: "
                            "docker compose restart !!!", auth_errors,
                        )
                        await stop.wait()
                        break
                    failures += 1
                    logger.warning("[GPE] Logowanie nieudane (%d/%d) - jeszcze jedna próba w następnym cyklu.",
                                   auth_errors, LOGIN_REJECTED_STOP_AFTER)
                except asyncio.TimeoutError:
                    logger.error("[GPE] Przekroczono limit 10 minut; przerywam proces przeglądarki")
                    os._exit(1)
                except Exception as exc:
                    failures += 1
                    safe_error = str(exc) if isinstance(exc, GdanskError) else type(exc).__name__
                    logger.error("[GPE] Odczyt nieudany: %s", safe_error)
                    await publish_sensor(ha, "sensor.vultron_gdansk_status", "error",
                                         "Vultron Gdańsk – synchronizacja", {"error": safe_error})
                await _run_size_monitor(ha)
                delay = 2400 + secrets.randbelow(1201) + min(failures * 600, 3600)
                logger.info("[GPE] Następny odczyt za około %d minut", delay // 60)
            for elapsed in range(0, delay, 10):
                try:
                    await asyncio.wait_for(stop.wait(), timeout=10)
                    break
                except asyncio.TimeoutError:
                    pass
                if (elapsed + 10) % 60 == 0:
                    await check_and_restore(ha)
    _kanal_stop.set()
    await asyncio.to_thread(message_channel.clear)
    logger.info("Vultron Gdańsk zatrzymany")


def _edu_bind() -> None:
    """Zależności modułów edu_* (bez `import vultron` w nich). Tylko eduVULCAN:
    wołane w main_loop za rozgałęzieniem GPE, w testach z fikstury `v`."""
    edu_preschool.init(publish_sensor=publish_sensor, db_connect=db_connect, db_lock=db_lock,
                       HA_HEADERS=HA_HEADERS)
    edu_school.init(publish_sensor=publish_sensor, db_connect=db_connect, db_lock=db_lock,
                    HA_URL=HA_URL, HA_HEADERS=HA_HEADERS, CALENDAR_ENTITY=CALENDAR_ENTITY)
    edu_auth.init(CONFIG=CONFIG, MOBILE_API=MOBILE_API, TOTP_KEY=TOTP_KEY, IS_ADDON=IS_ADDON, _get_driver=_get_driver,
                  _hard_kill_service=_hard_kill_service)
    edu_loop.init(publish_sensor=publish_sensor, db_connect=db_connect, db_lock=db_lock,
                  db_lock_thread=db_lock_thread, _cache_conn_lock=_cache_conn_lock, HA_HEADERS=HA_HEADERS,
                  IS_ADDON=IS_ADDON, _test_mode=_test_mode, MOBILE_API=MOBILE_API,
                  MOBILE_INTERVAL=MOBILE_INTERVAL, MOBILE_INTERVAL_MIN=MOBILE_INTERVAL_MIN,
                  LOGIN_REJECTED_STOP_AFTER=LOGIN_REJECTED_STOP_AFTER, _in_source=_in_source,
                  _run_size_monitor=_run_size_monitor, check_and_restore=check_and_restore,
                  restore_entities_from_cache=restore_entities_from_cache)
    edu_mobile.init(MOBILE_WEB_REFRESH=MOBILE_WEB_REFRESH, HA_HEADERS=HA_HEADERS, db_connect=db_connect,
                    db_lock=db_lock, _in_source=_in_source, _log_source=_log_source)
    edu_messages.init(publish_sensor_sync=publish_sensor_sync, db_connect=db_connect,
                      db_lock_thread=db_lock_thread, HA_URL=HA_URL, HA_WS_URL=HA_WS_URL,
                      HA_TOKEN=HA_TOKEN, HA_HEADERS=HA_HEADERS)


async def main_loop() -> None:
    if CONFIG.get("provider", "eduvulcan") == "gdansk":
        await gdansk_main_loop()
        return
    _edu_bind()
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    # Rejestracja jako "subreaper" procesów potomnych - MUSI nastąpić przed
    # pierwszym uruchomieniem Selenium (patrz _become_child_subreaper), żeby
    # osierocone procesy Chromium po _hard_kill_service zawsze trafiały do
    # nas do odebrania, niezależnie od tego, czy dodatek jest akurat PID 1.
    _become_child_subreaper()
    _log_timezone_info()

    # Wypisywanie wersji z config.yaml
    addon_ver = get_addon_version()
    logger.info("=====================================")
    logger.info(" Uruchamianie Vultron v%s", addon_ver)
    logger.info("=====================================")

    copy_resources()
    if not await wait_for_ha_api(stop_event):
        logger.info("Vultron zatrzymany przed gotowością HA API.")
        return
    await asyncio.to_thread(run_setup_ui)   # synchroniczny websocket - poza pętlą zdarzeń

    db_conn = db_connect()
    db_init(db_conn)
    db_conn.close()
    start_message_channel()

    await edu_loop.run(stop_event)

    _kanal_stop.set()
    # Zamknięcie połączenia cache (checkpoint WAL); zapisy są commitowane na bieżąco.
    with _cache_conn_lock:
        if _cache_conn is not None:
            try:
                _cache_conn.close()
            except Exception as e:
                logger.debug("Błąd zamykania połączenia cache: %s", e)

    logger.info("Vultron zatrzymany (graceful shutdown).")

if __name__ == "__main__":
    try:
        asyncio.run(main_loop())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Zamykanie…")
        sys.exit(0)
