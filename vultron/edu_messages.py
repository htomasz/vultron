"""Wiadomości eduVULCAN i kanał kart wiadomości (faza 4 refaktoru, przeniesione
z vultron.py bez zmian).

Bez `import vultron`: publish_sensor_sync, db_connect, db_lock_thread i adresy
HA (czytane też przez GPE, więc zostają w vultron.py) daje init(), wołane przez
vultron._edu_bind().
"""
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time

import httpx
from websocket import create_connection

from edu_auth import _build_wiadomosci_session
from edu_db import db_session_sync
from edu_util import _cut_utf8, _fit_messages, _txt, bind_deps, clean_html

logger = logging.getLogger("Vultron")

# Ustawiane przez init(); do tego czasu funkcje wiadomości nie działają.
_DEPS = ("publish_sensor_sync", "db_connect", "db_lock_thread",
         "HA_URL", "HA_WS_URL", "HA_TOKEN", "HA_HEADERS")
publish_sensor_sync = db_connect = db_lock_thread = None
HA_URL = HA_WS_URL = HA_TOKEN = HA_HEADERS = None


def init(**deps) -> None:
    """Zależności z vultron.py, tylko nazwy z _DEPS."""
    bind_deps(globals(), _DEPS, deps)


# ────────────────────────────────────────────────
# FETCH HELPERS – async sekcje danych
# ────────────────────────────────────────────────

def message_id(key: str) -> str:
    """Identyfikator wiadomości dla HA i karty: skrót klucza, nie surowy klucz eduVULCAN."""
    return hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:16]


# Lista do sensora wiadomości. Status efektywny: lokalny z karty (wiadomosci_status)
# ma pierwszeństwo przed statusem z eduVULCAN. Stałe zamiast sklejania SQL (bandit B608).
_MSG_SENSOR_SQL: dict[str, tuple[str, str, str]] = {
    "messages": (
        "SELECT m.key, m.data, m.nadawca, m.temat, m.tresc, COALESCE(s.przeczytana, m.przeczytana) "
        "FROM messages m LEFT JOIN wiadomosci_status s ON s.zrodlo='messages' AND s.key=m.key "
        "WHERE m.student_slug=? ORDER BY m.data DESC LIMIT 10",
        "SELECT COUNT(*) FROM messages m LEFT JOIN wiadomosci_status s "
        "ON s.zrodlo='messages' AND s.key=m.key "
        "WHERE m.student_slug=? AND COALESCE(s.przeczytana, m.przeczytana)=0",
        "SELECT COUNT(*) FROM messages WHERE student_slug=?",
    ),
    "przedszkole_wiadomosci": (
        "SELECT m.key, m.data, m.nadawca, m.temat, m.tresc, COALESCE(s.przeczytana, m.przeczytana) "
        "FROM przedszkole_wiadomosci m LEFT JOIN wiadomosci_status s "
        "ON s.zrodlo='przedszkole_wiadomosci' AND s.key=m.key "
        "WHERE m.student_slug=? ORDER BY m.data DESC LIMIT 10",
        "SELECT COUNT(*) FROM przedszkole_wiadomosci m LEFT JOIN wiadomosci_status s "
        "ON s.zrodlo='przedszkole_wiadomosci' AND s.key=m.key "
        "WHERE m.student_slug=? AND COALESCE(s.przeczytana, m.przeczytana)=0",
        "SELECT COUNT(*) FROM przedszkole_wiadomosci WHERE student_slug=?",
    ),
}


def _messages_sensor(cur: sqlite3.Cursor, tabela: str, slug: str) -> tuple[int, dict]:
    """(liczba nieprzeczytanych, atrybuty) sensora wiadomości ucznia.

    Treść (może być duża) tylko dla nieprzeczytanych, oczyszczona i do 2000
    znaków; przeczytane karta pobiera na żądanie (kanał input_text)."""
    list_sql, unread_sql, total_sql = _MSG_SENSOR_SQL[tabela]
    rows = cur.execute(list_sql, (slug,)).fetchall()
    unread = cur.execute(unread_sql, (slug,)).fetchone()[0]
    total = cur.execute(total_sql, (slug,)).fetchone()[0]
    msgs = []
    for key, data, nadawca, temat, tresc, przeczytana in rows:
        is_unread = int(przeczytana) == 0
        body = ""
        if is_unread:
            body = clean_html(tresc)
            if len(body) > 2000:
                body = body[:1997] + "..."
        msgs.append({
            "id":          message_id(key),
            "data":        (data or "").replace("T", " ")[:16],
            "nadawca":     nadawca or "",
            "temat":       temat or "",
            "tresc":       body,
            "przeczytana": not is_unread,
        })
    # 10 długich nieprzeczytanych treści przekracza limit HA (16384 B).
    msgs, skrocone = _fit_messages(msgs)
    return unread, {"wiadomosci": msgs, "stats": f"{unread} / {total}",
                    **({"skrocone": skrocone} if skrocone else {})}


# ────────────────────────────────────────────────
# PRZEDSZKOLE – wiadomości
#
# Jedna sesja wiadomosci.* obsługuje wiele skrzynek przez parametr
# "globalKeySkrzynka" endpointu "OdebraneSkrzynka" (jak dla uczniów szkół).
# "api/Odebrane" bez parametru zwraca skrzynkę wybraną przez sesję, a przy koncie
# z uczniem szkoły i przedszkolakiem jest to skrzynka ucznia. Dlatego pytamy
# o skrzynkę przedszkolaka jawnie, a "api/Odebrane" zostaje tylko na wypadek braku
# klucza. Osobna funkcja (jedna sesja = jedna skrzynka dziecka) zamiast pętli
# z run_messages_sync.
#
# Funkcja jest synchroniczna: używa _build_wiadomosci_session (httpx.Client) i
# jest wołana przez asyncio.to_thread z sync_przedszkole_data.
# ────────────────────────────────────────────────
_OWNER_SQL: dict[str, str] = {
    "messages": "SELECT student_slug FROM messages WHERE key=?",
    "przedszkole_wiadomosci": "SELECT student_slug FROM przedszkole_wiadomosci WHERE key=?",
}


def _report_shared_keys(cur: sqlite3.Cursor, tabela: str, rows: list[tuple]) -> None:
    """Diagnoza rodzeństwa: ten sam apiGlobalKey u kilku uczniów nadpisuje się
    w bazie (klucz = key). W logu sama liczba - bez kluczy i nazwisk."""
    owners: dict[str, set] = {}
    for row in rows:
        owners.setdefault(row[0], set()).add(row[1])
    shared = 0
    for key, slugs in owners.items():
        hit = cur.execute(_OWNER_SQL[tabela], (key,)).fetchone()
        if hit:
            slugs.add(hit[0])
        shared += len(slugs) > 1
    if shared:
        logger.warning(
            "[MESS] %d wiadomości ma ten sam klucz u więcej niż jednego ucznia (%s) - "
            "widać je tylko u jednego. Zgłoś autorowi tę linię (bez treści i nazwisk).",
            shared, tabela)


def _fetch_przedszkole_wiadomosci(s: dict) -> None:
    slug, name = s["slug"], s["uczen"]
    domain = s.get("domain") or "eduvulcan.pl"
    city = s["city"]
    logger.info("--> [%s] Pobieram wiadomości (przedszkole)...", name)

    session = _build_wiadomosci_session(domain, city, s.get("wiadomosci_cookies") or {})
    if session is None:
        logger.warning("[%s] brak sesji wiadomości (przedszkole)", name)
        return

    gk = s.get("globalKeySkrzynka") or ""
    if gk:
        inbox_url = f"https://wiadomosci.{domain}/{city}/api/OdebraneSkrzynka"
        inbox_params = {"globalKeySkrzynka": gk, "idLastWiadomosc": 0, "pageSize": 50}
    else:
        logger.debug("[%s] brak globalKeySkrzynka (przedszkole) - używam api/Odebrane", name)
        inbox_url = f"https://wiadomosci.{domain}/{city}/api/Odebrane"
        inbox_params = {"idLastWiadomosc": 0, "pageSize": 50}

    try:
        try:
            res = session.get(inbox_url, params=inbox_params)
        except Exception as e:
            logger.warning("[%s] błąd sieciowy wiadomości (przedszkole): %s", name, e)
            return

        if res.status_code != 200:
            logger.warning("[%s] błąd wiadomości (przedszkole): HTTP %d", name, res.status_code)
            return

        try:
            messages = res.json()
        except Exception as e:
            logger.warning("[%s] błąd JSON wiadomości (przedszkole): %s", name, e)
            return

        if not isinstance(messages, list):
            logger.warning("[%s] Nieoczekiwany format wiadomości (przedszkole, nie lista)", name)
            return

        # Jak w run_messages_sync: sieć nigdy pod db_lock_thread (blokowałby inne
        # wątki i checkpointing WAL). Krótki lock na odczyt, sieć bez locka, krótki
        # lock na zapis.

        # ETAP 1 (krótki lock): klucze już zapisane w bazie
        with db_session_sync(db_lock_thread, db_connect) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT key FROM przedszkole_wiadomosci WHERE student_slug=?",
                (slug,),
            )
            existing_keys = {row[0] for row in cur.fetchall()}

        # ETAP 2 (bez locka): treść nowych wiadomości z sieci
        rows_to_insert: list[tuple] = []
        read_updates: list[tuple] = []

        for m in messages:
            if not isinstance(m, dict):
                continue
            m_k = m.get("apiGlobalKey")
            if not m_k:
                continue
            read_flag = 1 if m.get("przeczytana") else 0

            if m_k in existing_keys:
                read_updates.append((read_flag, m_k))
                continue

            # Treść tylko dla nowych wiadomości; znane dostają samą aktualizację
            # statusu przeczytania.
            try:
                det = session.get(
                    f"https://wiadomosci.{domain}/{city}"
                    f"/api/WiadomoscSzczegoly",
                    params={"apiGlobalKey": m_k},
                )
            except Exception as e:
                logger.warning("[%s] błąd pobierania treści wiadomości (przedszkole): %s", name, e)
                continue

            if det.status_code == 200:
                try:
                    tresc = (det.json() or {}).get("tresc") or "Brak"
                except (ValueError, AttributeError) as e:
                    logger.warning("[%s] błąd parsowania treści wiadomości (przedszkole): %s", name, e)
                    tresc = "Brak"
                rows_to_insert.append((
                    m_k, slug,
                    _txt(m.get("data")),
                    _txt(m.get("korespondenci")),
                    _txt(m.get("temat")),
                    _txt(tresc),
                    read_flag,
                ))

        # ETAP 3 (krótki lock): zapis i odczyt danych do sensora
        with db_session_sync(db_lock_thread, db_connect) as conn:
            cur = conn.cursor()
            try:
                if read_updates:
                    cur.executemany(
                        "UPDATE przedszkole_wiadomosci SET przeczytana=? WHERE key=?",
                        read_updates,
                    )
                if rows_to_insert:
                    _report_shared_keys(cur, "przedszkole_wiadomosci", rows_to_insert)
                    cur.executemany(
                        "INSERT OR REPLACE INTO przedszkole_wiadomosci VALUES (?,?,?,?,?,?,?)",
                        rows_to_insert,
                    )
                conn.commit()
            except Exception as e:
                conn.rollback()
                logger.error("[%s] rollback wiadomości (przedszkole): %s", name, e, exc_info=True)
                return

            unread, attrs = _messages_sensor(cur, "przedszkole_wiadomosci", slug)

        publish_sensor_sync(
            f"sensor.vultron_przedszkole_wiadomosci_{slug}",
            unread,
            f"Wiadomości (przedszkole): {name}",
            attrs,
        )

    finally:
        session.close()


def run_messages_sync(students_list: list, session_factory=None) -> None:
    """Wiadomości uczniów. session_factory: zamiast sesji stron WWW (np. most
    API mobilnego z hebe_web) - reszta, z zapisem do bazy i encjami, bez zmian."""
    def _fetch_inbox(session: httpx.Client, domain: str, city: str, gk: str, uczen: str) -> list | None:
        url = f"https://wiadomosci.{domain}/{city}/api/OdebraneSkrzynka"
        params = {"globalKeySkrzynka": gk, "idLastWiadomosc": 0, "pageSize": 50}
        for attempt in range(2):
            try:
                res = session.get(url, params=params)
            except Exception as e:
                logger.warning("[MESS] błąd sieciowy skrzynki %s: %s", uczen, e)
                return None

            if res.status_code == 200:
                try:
                    return res.json()
                except Exception as e:
                    logger.warning("[MESS] błąd JSON skrzynki %s: %s", uczen, e)
                    return None

            if res.status_code == 409 and attempt == 0:
                logger.warning("[MESS] 409 dla %s – ponawiam po 2s", uczen)
                time.sleep(2)
                continue

            logger.warning("[MESS] skrzynka %s: HTTP %d (próba %d)", uczen, res.status_code, attempt + 1)
            return None

        return None

    try:
        logger.info("[MESS] Pobieram wiadomości...")

        # Jedna sesja na parę (domena, miasto); fallback "eduvulcan.pl" dla starego cache.
        cities: dict[tuple[str, str], list] = {}
        for st in students_list:
            cities.setdefault((st.get("domain") or "eduvulcan.pl", st["city"]), []).append(st)

        # Sieć jest poza sekcją krytyczną bazy (długa transakcja blokuje checkpoint
        # WAL): krótki lock na odczyt → sieć bez locka → krótki lock na zapis.

        # ETAP 1 (krótki lock): które wiadomości już mamy w bazie
        existing_by_slug: dict[str, set] = {}
        with db_session_sync(db_lock_thread, db_connect) as conn:
            cur = conn.cursor()
            for st in students_list:
                cur.execute(
                    "SELECT key FROM messages WHERE student_slug=?",
                    (st["slug"],),
                )
                existing_by_slug[st["slug"]] = {row[0] for row in cur.fetchall()}

        # ETAP 2 (BEZ locka): pobieranie po sieci
        rows_to_insert: list[tuple] = []
        read_updates: list[tuple] = []

        for (domain, city), students in cities.items():
            # Ciasteczka SSO są wspólne dla miasta - bierzemy od pierwszego ucznia.
            city_cookies = students[0].get("wiadomosci_cookies", {})

            session = (session_factory() if session_factory is not None
                       else _build_wiadomosci_session(domain, city, city_cookies))
            if session is None:
                logger.error("[MESS] pominięto miasto %s@%s – brak sesji", city, domain)
                continue

            try:
                for st in students:
                    gk       = st.get("globalKeySkrzynka")
                    assigned = st["slug"]

                    if not gk:
                        logger.warning("[MESS] brak globalKeySkrzynka dla %s", st["uczen"])
                        continue

                    logger.info("[MESS] pobieram skrzynkę: %s", st["uczen"])
                    messages = _fetch_inbox(session, domain, city, gk, st["uczen"])
                    if messages is None:
                        continue
                    if not isinstance(messages, list):
                        logger.warning("[MESS] nieoczekiwany format skrzynki %s - pomijam", st["uczen"])
                        continue

                    # Treści wiadomości już zapisanych nie pobieramy ponownie
                    # (mniej requestów, mniejsze ryzyko CAPTCHA) - tylko status przeczytania.
                    existing_keys = existing_by_slug.get(assigned, set())

                    for m in messages:
                        # Jedna wadliwa wiadomość nie może przerwać pozostałych.
                        try:
                            m_k = m.get("apiGlobalKey")
                            if not m_k:
                                continue
                            read_flag = 1 if m.get("przeczytana") else 0

                            if m_k in existing_keys:
                                read_updates.append((read_flag, m_k))
                                continue

                            det = session.get(
                                f"https://wiadomosci.{domain}/{city}/api/WiadomoscSzczegoly",
                                params={"apiGlobalKey": m_k},
                            )
                            if det.status_code != 200:
                                continue
                            rows_to_insert.append(
                                (m_k, assigned,
                                 _txt(m.get("data")),
                                 _txt(m.get("korespondenci")),
                                 _txt(m.get("temat")),
                                 _txt((det.json() or {}).get("tresc") or "Brak"),
                                 read_flag)
                            )
                        except Exception as e:
                            logger.warning("[MESS] pominięto wiadomość (%s): %s", st["uczen"], e)
            finally:
                session.close()

        # ETAP 3 (krótki lock): zapis do bazy + odczyt danych do sensorów
        sensor_payloads: list[tuple] = []
        with db_session_sync(db_lock_thread, db_connect) as conn:
            cur = conn.cursor()

            try:
                if read_updates:
                    cur.executemany(
                        "UPDATE messages SET przeczytana=? WHERE key=?",
                        read_updates,
                    )
                if rows_to_insert:
                    _report_shared_keys(cur, "messages", rows_to_insert)
                    cur.executemany(
                        "INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?,?)",
                        rows_to_insert,
                    )
                conn.commit()
            except Exception as e:
                conn.rollback()
                logger.error("[MESS] rollback: %s", e, exc_info=True)

            # Dane dla sensorów
            for st in students_list:
                slug = st["slug"]
                unread, attrs = _messages_sensor(cur, "messages", slug)
                sensor_payloads.append((
                    f"sensor.vultron_wiadomosci_{slug}",
                    unread,
                    f"Wiadomości: {st['uczen']}",
                    attrs,
                ))

        # ETAP 4 (BEZ locka): publikacja sensorów do Home Assistanta
        for entity_id, state_val, friendly, attrs in sensor_payloads:
            publish_sensor_sync(entity_id, state_val, friendly, attrs)

        logger.info("[MESS] Gotowe.")

    except Exception as e:
        logger.error("[MESS] Błąd krytyczny: %s", e, exc_info=True)
# ────────────────────────────────────────────────
# WIADOMOŚCI NA ŻĄDANIE KARTY (input_text → Vultron → sensor)
# Karta wpisuje żądanie do input_text.vultron_zadanie, Vultron słucha zmian
# przez websocket HA (połączenie wychodzące, jak przy rejestracji kart) i
# odpowiada sensorem. Działa tak samo w dodatku i w kontenerze Docker.
# Treść tylko z lokalnej bazy: żadnego zapytania do eduVULCAN. Status
# przeczytania zmieniany lokalnie (wiadomosci_status), nigdy w eduVULCAN.
# ────────────────────────────────────────────────

ZADANIE_ENTITY = "input_text.vultron_zadanie"
OTWARTA_ENTITY = "sensor.vultron_wiadomosc_otwarta"
# Treść w atrybucie sensora: zapas pod limit HA (16384 B) na nagłówki i metadane.
OTWARTA_MAX_BYTES = 12000
_RE_OTWORZ = re.compile(r"otworz:([0-9a-f]{16}):([0-9a-f]{8})")
_RE_STATUS = re.compile(r"status:([0-9a-f]{16}):([01]):([0-9a-f]{8})")

_MSG_KEYS_SQL: dict[str, str] = {
    "messages": "SELECT key, student_slug FROM messages",
    "przedszkole_wiadomosci": "SELECT key, student_slug FROM przedszkole_wiadomosci",
}
_MSG_ONE_SQL: dict[str, str] = {
    "messages":
        "SELECT m.data, m.nadawca, m.temat, m.tresc, COALESCE(s.przeczytana, m.przeczytana) "
        "FROM messages m LEFT JOIN wiadomosci_status s ON s.zrodlo='messages' AND s.key=m.key "
        "WHERE m.key=?",
    "przedszkole_wiadomosci":
        "SELECT m.data, m.nadawca, m.temat, m.tresc, COALESCE(s.przeczytana, m.przeczytana) "
        "FROM przedszkole_wiadomosci m LEFT JOIN wiadomosci_status s "
        "ON s.zrodlo='przedszkole_wiadomosci' AND s.key=m.key WHERE m.key=?",
}
_MSG_SENSOR_PREFIX = {"messages": "sensor.vultron_wiadomosci_",
                      "przedszkole_wiadomosci": "sensor.vultron_przedszkole_wiadomosci_"}


def parse_zadanie(value: object) -> tuple[str, str, str, int | None] | None:
    """Żądanie z karty: (akcja, id, nonce, przeczytana) albo None (zły format)."""
    if not isinstance(value, str):
        return None
    if m := _RE_OTWORZ.fullmatch(value):
        return "otworz", m.group(1), m.group(2), None
    if m := _RE_STATUS.fullmatch(value):
        return "status", m.group(1), m.group(3), int(m.group(2))
    return None


def _find_message(cur: sqlite3.Cursor, msg_id: str) -> tuple[str, str, str] | None:
    """(tabela, klucz, uczeń) wiadomości o danym id albo None."""
    for tabela, sql in _MSG_KEYS_SQL.items():
        for key, slug in cur.execute(sql).fetchall():
            if message_id(key) == msg_id:
                return tabela, key, slug
    return None


def _cached_friendly_name(cur: sqlite3.Cursor, entity_id: str, default: str) -> str:
    row = cur.execute("SELECT attributes_json FROM ha_cache WHERE entity_id=?", (entity_id,)).fetchone()
    try:
        name = json.loads(row[0]).get("friendly_name") if row else None
    except (ValueError, AttributeError):
        name = None
    return name if isinstance(name, str) and name else default


def handle_zadanie(value: object) -> None:
    """Obsługa żądania karty: otwarcie treści albo lokalna zmiana statusu."""
    zadanie = parse_zadanie(value)
    if zadanie is None:
        logger.debug("[KANAŁ] pominięto żądanie w złym formacie")
        return
    akcja, msg_id, nonce, flag = zadanie
    to_publish: list[tuple[str, object, str, dict]] = []

    with db_session_sync(db_lock_thread, db_connect) as conn:
        cur = conn.cursor()
        found = _find_message(cur, msg_id)
        if akcja == "otworz":
            row = cur.execute(_MSG_ONE_SQL[found[0]], (found[1],)).fetchone() if found else None
            if row is None:
                to_publish.append((OTWARTA_ENTITY, msg_id, "Wiadomość otwarta w karcie",
                                   {"nonce": nonce, "id": msg_id, "blad": "brak wiadomości"}))
            else:
                data, nadawca, temat, tresc, przeczytana = row
                to_publish.append((OTWARTA_ENTITY, msg_id, "Wiadomość otwarta w karcie", {
                    "nonce": nonce, "id": msg_id,
                    "data": (data or "").replace("T", " ")[:16],
                    "nadawca": nadawca or "", "temat": temat or "",
                    "tresc": _cut_utf8(clean_html(tresc), OTWARTA_MAX_BYTES),
                    "przeczytana": int(przeczytana) != 0,
                }))
        elif found is not None:
            tabela, key, slug = found
            cur.execute("INSERT OR REPLACE INTO wiadomosci_status VALUES (?,?,?)",
                        (tabela, key, flag))
            conn.commit()
            entity_id = _MSG_SENSOR_PREFIX[tabela] + slug
            unread, attrs = _messages_sensor(cur, tabela, slug)
            to_publish.append((entity_id, unread,
                               _cached_friendly_name(cur, entity_id, "Wiadomości"), attrs))
        else:
            logger.debug("[KANAŁ] zmiana statusu: brak wiadomości")

    # Sieć poza db_lock_thread (jak w run_messages_sync).
    for entity_id, state_val, friendly, attrs in to_publish:
        publish_sensor_sync(entity_id, state_val, friendly, attrs)


def _ws_recv(ws) -> dict:
    """Następna wiadomość websocket HA. Zamknięcie przez HA (np. restart) daje
    pusty odczyt zamiast wyjątku: zgłaszamy je czytelnie, nie jako błąd JSON."""
    raw = ws.recv()
    if not raw:
        raise RuntimeError("HA zamknął połączenie")
    return json.loads(raw)


def _ws_call(ws, msg_id: int, payload: dict) -> dict:
    """Wysyła komendę websocket HA i czeka na wynik o tym id."""
    ws.send(json.dumps({"id": msg_id, **payload}))
    while True:
        msg = _ws_recv(ws)
        if msg.get("id") == msg_id and msg.get("type") == "result":
            return msg


def _ensure_zadanie_helper(ws) -> None:
    """Tworzy pomocnik input_text.vultron_zadanie, jeśli go nie ma (wymaga
    tokenu z uprawnieniami admina; bez nich podpowiedź w logu)."""
    try:
        res = httpx.get(f"{HA_URL}/states/{ZADANIE_ENTITY}", headers=HA_HEADERS, timeout=10)
        if res.status_code == 200:
            return
    except httpx.HTTPError as e:
        logger.debug("[KANAŁ] sprawdzenie pomocnika: %s", type(e).__name__)
    result = _ws_call(ws, 1, {"type": "input_text/create", "name": "vultron_zadanie",
                              "max": 100, "mode": "text", "icon": "mdi:message-arrow-right"})
    if result.get("success"):
        logger.info("[KANAŁ] Utworzono pomocnik %s.", ZADANIE_ENTITY)
    else:
        code = (result.get("error") or {}).get("code", "?")
        logger.warning("[KANAŁ] Nie udało się utworzyć %s (%s). Utwórz go ręcznie: Ustawienia → "
                       "Urządzenia i usługi → Pomocnicy → Utwórz pomocnika → Tekst, nazwa "
                       "„vultron_zadanie”. Bez niego karty nie pokażą treści przeczytanych "
                       "wiadomości.", ZADANIE_ENTITY, code)


def _zadanie_from_event(msg: dict) -> str | None:
    """Nowa wartość pomocnika ze zdarzenia subscribe_entities (tylko zmiany:
    wartość zastana przy połączeniu jest stara i nikt już na nią nie czeka)."""
    if msg.get("type") != "event":
        return None
    change = ((msg.get("event") or {}).get("c") or {}).get(ZADANIE_ENTITY) or {}
    state = (change.get("+") or {}).get("s")
    return state if isinstance(state, str) else None


_kanal_stop = threading.Event()


def _kanal_loop(handler=None) -> None:
    """Wątek nasłuchu żądań kart; po zerwaniu połączenia (restart HA) wraca
    z rosnącą przerwą."""
    from websocket import WebSocketTimeoutException
    delay = 5
    while not _kanal_stop.is_set():
        ws = None
        try:
            ws = create_connection(HA_WS_URL, timeout=30)
            ws.recv()
            ws.send(json.dumps({"type": "auth", "access_token": HA_TOKEN}))
            if _ws_recv(ws).get("type") != "auth_ok":
                raise RuntimeError("autoryzacja websocket odrzucona")
            _ensure_zadanie_helper(ws)
            if not _ws_call(ws, 2, {"type": "subscribe_entities",
                                    "entity_ids": [ZADANIE_ENTITY]}).get("success"):
                raise RuntimeError("subskrypcja odrzucona")
            logger.info("[KANAŁ] Nasłuch żądań kart wiadomości włączony.")
            delay = 5
            while not _kanal_stop.is_set():
                try:
                    msg = _ws_recv(ws)
                except WebSocketTimeoutException:
                    ws.ping()   # martwe połączenie wyjdzie jako wyjątek przy kolejnym recv
                    continue
                value = _zadanie_from_event(msg)
                if value is not None:
                    try:
                        (handler or handle_zadanie)(value)
                    except Exception as e:
                        logger.warning("[KANAŁ] błąd obsługi żądania: %s", type(e).__name__)
        except Exception as e:
            # Komunikaty RuntimeError są nasze (bez sekretów); z innych tylko typ.
            detail = str(e) if isinstance(e, RuntimeError) else type(e).__name__
            logger.warning("[KANAŁ] połączenie z HA przerwane (%s) - ponowna próba za %d s.",
                           detail, delay)
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception as close_err:
                    logger.debug("[KANAŁ] błąd zamykania websocket: %s", close_err)
        _kanal_stop.wait(delay)
        delay = min(delay * 2, 300)


def start_message_channel(handler=None) -> None:
    # handler: obsługa żądań innego dostawcy (GPE); domyślnie handle_zadanie.
    threading.Thread(target=_kanal_loop, args=(handler,), name="kanal-wiadomosci", daemon=True).start()
