"""Fetchery przedszkola eduVULCAN (faza 4 refaktoru, przeniesione z vultron.py bez zmian).

Bez `import vultron`: publish_sensor, db_connect i db_lock daje init(),
wołane przez vultron._edu_bind() w części eduVULCAN main_loop (poza ścieżką GPE).
HA_HEADERS czyta też GPE, więc zostaje w vultron.py.
"""
import asyncio
import json
import logging
from datetime import datetime, timedelta

import httpx

from edu_api import _dicts, vulcan_client
from edu_auth import _session_cookies
from edu_db import _delete_missing, db_session
from edu_messages import _fetch_przedszkole_wiadomosci
from edu_util import _min_api_date, _safe_float, _safe_int, _txt, _zebrania_attrs

logger = logging.getLogger("Vultron")

# Ustawiane przez init(); do tego czasu fetchery nie działają.
_DEPS = ("publish_sensor", "db_connect", "db_lock", "HA_HEADERS")
publish_sensor = db_connect = db_lock = HA_HEADERS = None


def init(**deps) -> None:
    """Zależności z vultron.py, tylko nazwy z _DEPS."""
    unknown = set(deps) - set(_DEPS)
    if unknown:
        raise TypeError(f"nieznane zależności: {sorted(unknown)}")
    globals().update(deps)


# ────────────────────────────────────────────────
# PRZEDSZKOLE – plan zajęć
# Jak _fetch_schedule (ten sam endpoint api/PlanZajec i pola), ale z własną
# tabelą i sensorem. Bez dni wolnych i kalendarza HA, bo przedszkole ich nie używa.
# ────────────────────────────────────────────────

async def _fetch_przedszkole_plan(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                                  base: str, s: dict) -> None:
    slug, key, name = s["slug"], s["key"], s["uczen"]
    logger.info("--> [%s] Pobieram plan zajęć (przedszkole)...", name)
    now = datetime.now()

    # Zakres jak w _fetch_schedule; weekendy API zwraca puste.
    _range_od = now - timedelta(days=now.weekday() + 7)
    _range_do = now + timedelta(days=21)

    res = await client.get(f"{base}/api/PlanZajec", params={
        "key": key,
        "dataOd": _range_od.strftime("%Y-%m-%dT00:00:00.000Z"),
        "dataDo": _range_do.strftime("%Y-%m-%dT23:59:59.999Z"),
        "zakresDanych": "2",
    })
    if res.status_code != 200:
        logger.warning("[%s] błąd planu zajęć (przedszkole): %d", name, res.status_code)
        return

    try:
        zajecia_raw = res.json()
    except Exception as e:
        logger.warning("[%s] błąd parsowania JSON planu zajęć (przedszkole): %s", name, e)
        return

    if not isinstance(zajecia_raw, list):
        logger.warning("[%s] Nieoczekiwany format planu zajęć (przedszkole)", name)
        return

    async with db_session(db_lock, db_connect) as conn:
        cur = conn.cursor()
        zajecia_to_insert: list[tuple] = []
        for z in _dicts(zajecia_raw, "plan zajęć (przedszkole)", name):
            data_raw = _txt(z.get("data", ""))
            godz_od  = z.get("godzinaOd", "T00:00")
            godz_do  = z.get("godzinaDo", "T00:00")
            # Jak w _fetch_schedule: wartość bez "T" albo null pomijamy.
            if (not isinstance(godz_od, str) or not isinstance(godz_do, str)
                    or "T" not in godz_od or "T" not in godz_do):
                logger.warning(
                    "[%s] pominięto zajęcia (przedszkole) - nieoczekiwany format godzin "
                    "(od=%r, do=%r)", name, godz_od, godz_do,
                )
                continue
            przedmiot, prowadzacy = _txt(z.get("przedmiot")), _txt(z.get("prowadzacy"))
            zajecia_to_insert.append((
                # W kluczu przedmiot i prowadzący (jak w _fetch_schedule).
                f"{slug}_{data_raw}_{godz_od}_{przedmiot}_{prowadzacy}",
                slug,
                data_raw.split("T")[0],
                f"{godz_od.split('T')[1][:5]}-{godz_do.split('T')[1][:5]}",
                przedmiot or "Zajęcia",
                prowadzacy,
            ))

        if zajecia_to_insert:
            # Pełna resynchronizacja w oknie dat (jak w _fetch_schedule), żeby
            # odwołane i przesunięte zajęcia nie zostawały w karcie.
            cur.execute(
                "DELETE FROM przedszkole_plan WHERE student_slug=? AND data BETWEEN ? AND ?",
                (slug, _range_od.strftime("%Y-%m-%d"), _range_do.strftime("%Y-%m-%d")),
            )
            cur.executemany(
                "INSERT OR REPLACE INTO przedszkole_plan VALUES (?,?,?,?,?,?)",
                zajecia_to_insert,
            )
            conn.commit()

        monday = now - timedelta(days=now.weekday())
        weeks = {
            "prev": (monday - timedelta(7), monday - timedelta(1)),
            "curr": (monday,                monday + timedelta(6)),
            "next": (monday + timedelta(7), monday + timedelta(13)),
        }
        tasks = []
        for suf, (sd, ed) in weeks.items():
            cur.execute(
                "SELECT data, godzina, zajecia, prowadzacy FROM przedszkole_plan "
                "WHERE student_slug=? AND data BETWEEN ? AND ? ORDER BY data, godzina",
                (slug, sd.strftime("%Y-%m-%d"), ed.strftime("%Y-%m-%d")),
            )
            proc = [{"d": r[0], "g": r[1], "z": r[2], "n": r[3]} for r in cur.fetchall()]

            today = now.strftime("%Y-%m-%d")
            state = len([entry for entry in proc if entry["d"] == today]) if suf == "curr" else len(proc)
            tasks.append(publish_sensor(ha, f"sensor.vultron_przedszkole_plan_{slug}_{suf}", state,
                                        f"Plan przedszkola {suf}: {name}", {"zajecia": proc}))
    await asyncio.gather(*tasks)


# ────────────────────────────────────────────────
# PRZEDSZKOLE – jadłospis (endpoint api/Jadlospis)
#
# Odpowiedź zawiera posiłki wszystkich diet placówki danego dnia (np. "dzieci
# przedszkole" i "dzieci szkoła"), więc bierzemy tylko wpisy, w których "dieta"
# zawiera "przedszkol" (bez względu na wielkość liter, bo placówki nazywają
# diety różnie). Zakres to dziś i jutro, żeby encja nie rosła.
# ────────────────────────────────────────────────

async def _fetch_przedszkole_jadlospis(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                                       base: str, s: dict) -> None:
    slug, key, name = s["slug"], s["key"], s["uczen"]
    logger.info("--> [%s] Pobieram jadłospis (przedszkole)...", name)
    now = datetime.now()

    _range_od = now
    _range_do = now + timedelta(days=1)

    res = await client.get(f"{base}/api/Jadlospis", params={
        "key": key,
        "dataOd": _range_od.strftime("%Y-%m-%dT00:00:00.000Z"),
        "dataDo": _range_do.strftime("%Y-%m-%dT23:59:59.999Z"),
    })
    if res.status_code != 200:
        logger.warning("[%s] błąd jadłospisu: %d", name, res.status_code)
        return

    try:
        dni_raw = res.json()
    except Exception as e:
        logger.warning("[%s] błąd parsowania JSON jadłospisu: %s", name, e)
        return

    if not isinstance(dni_raw, list):
        logger.warning("[%s] Nieoczekiwany format jadłospisu (nie lista)", name)
        return

    async with db_session(db_lock, db_connect) as conn:
        cur = conn.cursor()
        posilki_to_insert: list[tuple] = []
        diety_pominiete: set[str] = set()
        for dzien in _dicts(dni_raw, "jadłospis", name):
            dieta = _txt(dzien.get("dieta")).strip().lower()
            if "przedszkol" not in dieta:
                diety_pominiete.add(dieta or "(brak nazwy)")
                continue  # dieta innej grupy (np. "dzieci szkoła") - pomijamy

            data_raw = _txt(dzien.get("data"))
            if not data_raw:
                continue
            data_dzien = data_raw.split("T")[0]
            dzien_id = dzien.get("id")

            for p_idx, posilek in enumerate(_dicts(dzien.get("posilki"), "jadłospis: posiłki", name)):
                posilki_to_insert.append((
                    f"{slug}_{dzien_id}_{p_idx}",
                    slug,
                    data_dzien,
                    _txt(posilek.get("nazwa")) or "Posiłek",
                    json.dumps(posilek.get("sklad") or [], ensure_ascii=False),
                    json.dumps(posilek.get("alergeny") or [], ensure_ascii=False),
                ))

        if diety_pominiete and not posilki_to_insert:
            # Karta zostanie pusta - podajemy nazwy diet, żeby było widać dlaczego.
            logger.info(
                "[%s] jadłospis: żadna dieta nie zawiera \"przedszkol\" (są: %s)",
                name, ", ".join(sorted(diety_pominiete)),
            )

        if posilki_to_insert:
            # Pełna resynchronizacja w oknie dat, żeby zmieniony jadłospis nie zostawał.
            cur.execute(
                "DELETE FROM przedszkole_jadlospis WHERE student_slug=? AND data BETWEEN ? AND ?",
                (slug, _range_od.strftime("%Y-%m-%d"), _range_do.strftime("%Y-%m-%d")),
            )
            cur.executemany(
                "INSERT OR REPLACE INTO przedszkole_jadlospis VALUES (?,?,?,?,?,?)",
                posilki_to_insert,
            )
            conn.commit()

        # Wartości odżywcze ("szczegoly") nie są zapisywane (limit atrybutów HA,
        # patrz migracja v2); skład i alergeny zostają.
        cur.execute(
            "SELECT data, nazwa_posilku, sklad_json, alergeny_json "
            "FROM przedszkole_jadlospis WHERE student_slug=? AND data BETWEEN ? AND ? "
            "ORDER BY data, id",
            (slug, _range_od.strftime("%Y-%m-%d"), _range_do.strftime("%Y-%m-%d")),
        )
        dni_wynik: dict[str, list] = {}
        for r in cur.fetchall():
            dni_wynik.setdefault(r[0], []).append({
                "nazwa":     r[1],
                "sklad":     json.loads(r[2]),
                "alergeny":  json.loads(r[3]),
            })

    today_str = now.strftime("%Y-%m-%d")
    liczba_posilkow_dzis = len(dni_wynik.get(today_str, []))

    await publish_sensor(ha, f"sensor.vultron_przedszkole_jadlospis_{slug}", liczba_posilkow_dzis,
                         f"Jadłospis (przedszkole): {name}",
                         {"dni": dni_wynik, "icon": "mdi:food-apple"})


# ────────────────────────────────────────────────
# PRZEDSZKOLE – zebrania
# Ten sam endpoint (api/Zebrania) co dla szkoły, ale z osobnymi polami "temat"
# i "agenda" zamiast "opis", więc ma własną tabelę i sensor. Pole
# "obecniNaZebraniu" (obecność rodzica) jest pomijane.
# ────────────────────────────────────────────────

async def _fetch_przedszkole_zebrania(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                                      base: str, s: dict) -> None:
    slug, key, name = s["slug"], s["key"], s["uczen"]
    logger.info("--> [%s] Pobieram zebrania z rodzicami (przedszkole)...", name)

    try:
        res = await client.get(f"{base}/api/Zebrania", params={"key": key})
        if res.status_code != 200:
            logger.warning("[%s] błąd zebrań (przedszkole): %d", name, res.status_code)
            return

        try:
            _zebrania = res.json()
        except Exception as e:
            logger.warning("[%s] błąd parsowania JSON zebrań (przedszkole): %s", name, e)
            return

        if not isinstance(_zebrania, list):
            logger.warning("[%s] Nieoczekiwany format zebrań (przedszkole, nie lista)", name)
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
                temat  = _txt(item.get("temat"))
                agenda = _txt(item.get("agenda"))
                online_raw = item.get("zebranieOnline")
                online = (
                    str(online_raw)
                    if online_raw and not isinstance(online_raw, str)
                    else (online_raw or "")
                )

                meetings_to_insert.append(
                    (item_id, slug, data_str, godz_str, sala, temat, agenda, online)
                )

            if meetings_to_insert:
                cur.executemany(
                    "INSERT OR REPLACE INTO przedszkole_zebrania VALUES (?,?,?,?,?,?,?,?)",
                    meetings_to_insert,
                )
                # Odwołane zebranie znika (w zakresie dat odpowiedzi).
                _delete_missing(cur, "przedszkole_zebrania", "id", slug, {r[0] for r in meetings_to_insert},
                                _min_api_date(_zebrania, "dataCzas"))

            conn.commit()

            cur.execute(
                "SELECT data, godzina, sala, temat, agenda, online, id "
                "FROM przedszkole_zebrania WHERE student_slug=? ORDER BY data DESC, godzina DESC",
                (slug,),
            )
            lista = [
                {
                    "data": r[0], "godzina": r[1], "sala": r[2],
                    "temat": r[3], "agenda": r[4], "online": r[5], "id": r[6],
                }
                for r in cur.fetchall()
            ]

        now_date = datetime.now().strftime("%Y-%m-%d")
        nadchodzace = sum(1 for r in lista if r["data"] >= now_date)

        await publish_sensor(
            ha,
            f"sensor.vultron_przedszkole_zebrania_{slug}",
            nadchodzace,
            f"Zebrania (przedszkole): {name}",
            _zebrania_attrs(lista),
        )

    except httpx.RequestError as e:
        logger.warning("[%s] błąd sieci przy pobieraniu zebrań (przedszkole): %s", name, e)
    except Exception as e:
        logger.warning("[%s] błąd zebrań (przedszkole): %s", name, e)


# ────────────────────────────────────────────────
# PRZEDSZKOLE – opłaty
#
# BEZPIECZEŃSTWO (świadoma decyzja): "numer_konta" i "tytul_platnosci" (zawiera
# imię i nazwisko dziecka) trafiają tylko do lokalnej bazy SQLite, nie do
# atrybutów sensora. Atrybuty idą do recordera HA, asystentów głosowych i
# zewnętrznych usług (Grafana/InfluxDB), co jest zbyt ryzykowne dla numeru konta.
# Kwota do zapłaty i status są mniej wrażliwe i trafiają do sensora.
# ────────────────────────────────────────────────

async def _fetch_przedszkole_oplaty(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                                    base: str, s: dict) -> None:
    slug, key, name = s["slug"], s["key"], s["uczen"]
    logger.info("--> [%s] Pobieram opłaty (przedszkole)...", name)

    try:
        res = await client.get(f"{base}/api/Oplaty", params={"key": key})
        if res.status_code != 200:
            logger.warning("[%s] błąd opłat (przedszkole): %d", name, res.status_code)
            return

        try:
            _oplaty_raw = res.json()
        except Exception as e:
            logger.warning("[%s] błąd parsowania JSON opłat (przedszkole): %s", name, e)
            return

        if not isinstance(_oplaty_raw, dict):
            logger.warning("[%s] Nieoczekiwany format opłat (przedszkole, nie słownik)", name)
            return

        konta = _oplaty_raw.get("kontaBankowe")

        async with db_session(db_lock, db_connect) as conn:
            cur = conn.cursor()
            konta_to_insert: list[tuple] = []
            for k in _dicts(konta, "opłaty: konta", name):
                p_key = k.get("platnoscGlobalKey")
                if not p_key or not isinstance(p_key, (str, int)):
                    continue

                info = k.get("informacje")
                info = info if isinstance(info, dict) else {}
                szczegoly = _dicts(info.get("szczegoly"), "opłaty: szczegóły", name)
                # "szczegoly" to lista {"nazwa", "wartosc"} bez gwarantowanej
                # kolejności, więc dopasowujemy po nazwie.
                def _znajdz(nazwa_szukana: str) -> float:
                    for sz in szczegoly:
                        if sz.get("nazwa") == nazwa_szukana:
                            try:
                                return float(sz.get("wartosc") or 0)
                            except (TypeError, ValueError):
                                return 0.0
                    return 0.0

                data_sync_raw = _txt(info.get("dataSynchronizacji"))
                data_sync = data_sync_raw.split("T")[0] if "T" in data_sync_raw else data_sync_raw

                konta_to_insert.append((
                    p_key, slug,
                    _txt(k.get("numerKonta")),
                    _txt(k.get("tytulPlatnosci")),
                    _safe_float(k.get("kwotaDoZaplaty")),
                    1 if k.get("aktywne") else 0,
                    _safe_int(k.get("statusPlatnosci")),
                    _znajdz("Kwota kosztów upomnień"),
                    _znajdz("Kwota odsetek"),
                    _znajdz("Kwota umorzenia"),
                    data_sync,
                ))

            if konta_to_insert:
                cur.executemany(
                    "INSERT OR REPLACE INTO przedszkole_oplaty VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    konta_to_insert,
                )
                conn.commit()

            # Tylko pola bezpieczne dla atrybutów sensora (bez numer_konta i
            # tytul_platnosci, patrz uwaga wyżej).
            cur.execute(
                "SELECT kwota_do_zaplaty, aktywne, status_platnosci, "
                "kwota_upomnien, kwota_odsetek, kwota_umorzenia, data "
                "FROM przedszkole_oplaty WHERE student_slug=?",
                (slug,),
            )
            konta_bezpieczne = [
                {
                    "kwota_do_zaplaty": r[0], "aktywne": bool(r[1]),
                    "status_platnosci": r[2], "kwota_upomnien": r[3],
                    "kwota_odsetek": r[4], "kwota_umorzenia": r[5],
                    "data_synchronizacji": r[6],
                }
                for r in cur.fetchall()
            ]

        suma_do_zaplaty = sum(k["kwota_do_zaplaty"] for k in konta_bezpieczne if k["aktywne"])

        await publish_sensor(
            ha,
            f"sensor.vultron_przedszkole_oplaty_{slug}",
            round(suma_do_zaplaty, 2),
            f"Opłaty (przedszkole): {name}",
            {"konta": konta_bezpieczne, "icon": "mdi:cash"},
        )

    except httpx.RequestError as e:
        logger.warning("[%s] błąd sieci przy pobieraniu opłat (przedszkole): %s", name, e)
    except Exception as e:
        logger.warning("[%s] błąd opłat (przedszkole): %s", name, e)


# ────────────────────────────────────────────────
# PRZEDSZKOLE – informacje o placówce
# Dane statyczne (adres, dyrektor, kontakt): tabela bez kolumny "data" i poza
# _PRUNE_SQL (jak "achievements"), bo retencja czasowa nie ma tu sensu.
# ────────────────────────────────────────────────

async def _fetch_przedszkole_informacje(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                                        base: str, s: dict) -> None:
    slug, key, name = s["slug"], s["key"], s["uczen"]
    logger.info("--> [%s] Pobieram informacje o placówce (przedszkole)...", name)

    try:
        res = await client.get(f"{base}/api/Informacje", params={"key": key})
        if res.status_code != 200:
            logger.warning("[%s] błąd informacji o placówce: %d", name, res.status_code)
            return

        try:
            info = res.json()
        except Exception as e:
            logger.warning("[%s] błąd parsowania JSON informacji o placówce: %s", name, e)
            return

        if not isinstance(info, dict):
            logger.warning("[%s] Nieoczekiwany format informacji o placówce (nie słownik)", name)
            return

        row = (
            slug,
            info.get("nazwa") or "",
            info.get("dyrektor") or "",
            info.get("miejscowosc") or "",
            info.get("ulica") or "",
            info.get("nrDomu") or "",
            info.get("nrMieszkania") or "",
            info.get("kodPocztowy") or "",
            info.get("telSluzbowy") or "",
            info.get("telKomorkowy") or "",
            info.get("telDomowy") or "",
            info.get("mail") or "",
            info.get("stronaWwwUrl") or "",
        )

        async with db_session(db_lock, db_connect) as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT OR REPLACE INTO przedszkole_informacje VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                row,
            )
            conn.commit()

        adres = f"{row[4]} {row[5]}".strip()
        if row[6]:
            adres += f"/{row[6]}"
        if row[3]:
            adres = f"{adres}, {row[7]} {row[3]}".strip(", ")

        await publish_sensor(
            ha,
            f"sensor.vultron_przedszkole_informacje_{slug}",
            row[1] or "Brak nazwy",
            f"Informacje o placówce (przedszkole): {name}",
            {
                "dyrektor": row[2], "adres": adres, "miejscowosc": row[3],
                "tel_sluzbowy": row[8], "tel_komorkowy": row[9], "tel_domowy": row[10],
                "mail": row[11], "strona_www": row[12], "icon": "mdi:school",
            },
        )

    except httpx.RequestError as e:
        logger.warning("[%s] błąd sieci przy pobieraniu informacji o placówce: %s", name, e)
    except Exception as e:
        logger.warning("[%s] błąd informacji o placówce: %s", name, e)


# ────────────────────────────────────────────────
# PRZEDSZKOLE – nauczyciele
# Lista aktualna: DELETE+INSERT w każdym cyklu, żeby nauczyciel, który już nie
# uczy, zniknął. Bez deduplikacji po globalKeySkrzynka: jeden wiersz na każde
# przypisanie przedmiot+nauczyciel (ta sama osoba może być wychowawcą i uczyć
# religii), to jest zamierzone.
# ────────────────────────────────────────────────

async def _fetch_przedszkole_nauczyciele(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                                         base: str, s: dict) -> None:
    slug, key, name = s["slug"], s["key"], s["uczen"]
    logger.info("--> [%s] Pobieram nauczycieli (przedszkole)...", name)

    try:
        res = await client.get(f"{base}/api/Nauczyciele", params={"key": key})
        if res.status_code != 200:
            logger.warning("[%s] błąd nauczycieli (przedszkole): %d", name, res.status_code)
            return

        try:
            data = res.json()
        except Exception as e:
            logger.warning("[%s] błąd parsowania JSON nauczycieli (przedszkole): %s", name, e)
            return

        if not isinstance(data, dict):
            logger.warning("[%s] Nieoczekiwany format nauczycieli (przedszkole, nie słownik)", name)
            return

        nauczyciele_raw = data.get("nauczyciele") or []
        if not isinstance(nauczyciele_raw, list):
            # Zły typ to nie "brak nauczycieli": bez tego DELETE niżej skasowałby listę.
            logger.warning("[%s] Nieoczekiwany format listy nauczycieli (przedszkole) - pomijam", name)
            return

        async with db_session(db_lock, db_connect) as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM przedszkole_nauczyciele WHERE student_slug=?", (slug,))

            rows = []
            for n in _dicts(nauczyciele_raw, "nauczyciele", name):
                rows.append((
                    slug,
                    _txt(n.get("imie")),
                    _txt(n.get("nazwisko")),
                    _txt(n.get("przedmiot")),
                    1 if n.get("wychowawca") else 0,
                    _txt(n.get("globalKeySkrzynka")),
                ))

            if rows:
                cur.executemany(
                    "INSERT INTO przedszkole_nauczyciele VALUES (?,?,?,?,?,?)",
                    rows,
                )
            conn.commit()

            cur.execute(
                "SELECT imie, nazwisko, przedmiot, wychowawca, global_key_skrzynka "
                "FROM przedszkole_nauczyciele WHERE student_slug=? "
                "ORDER BY wychowawca DESC, nazwisko, imie",
                (slug,),
            )
            lista = [
                {
                    "imie": r[0], "nazwisko": r[1],
                    "przedmiot": r[2] or "—", "wychowawca": bool(r[3]),
                }
                for r in cur.fetchall()
            ]

        liczba_wychowawcow = sum(1 for n in lista if n["wychowawca"])

        await publish_sensor(
            ha,
            f"sensor.vultron_przedszkole_nauczyciele_{slug}",
            liczba_wychowawcow,
            f"Nauczyciele (przedszkole): {name}",
            {"nauczyciele": lista, "icon": "mdi:account-tie"},
        )

    except httpx.RequestError as e:
        logger.warning("[%s] błąd sieci przy pobieraniu nauczycieli (przedszkole): %s", name, e)
    except Exception as e:
        logger.warning("[%s] błąd nauczycieli (przedszkole): %s", name, e)


# ────────────────────────────────────────────────
# PRZEDSZKOLE – ewidencja obecności
# Niezależna od _fetch_frequency (inny endpoint i model danych, własna tabela
# i sensor).
#
# "EwidencjaObecnosciTablica" daje jawną flagę "dzień -> obecnosc: true/false"
# (widok "Tablica" z aplikacji mobilnej), a "EwidencjaObecnosci" tylko godziny
# wejścia/wyjścia, bez flagi dla dni nieobecnych. Tablica nie przyjmuje zakresu
# dat (tylko "key") i zwraca krótki, stały okres wstecz (bieżący miesiąc).
# ────────────────────────────────────────────────

async def _fetch_przedszkole_obecnosc(client: httpx.AsyncClient, ha: httpx.AsyncClient,
                                      base: str, s: dict) -> None:
    slug, key, name = s["slug"], s["key"], s["uczen"]
    logger.info("--> [%s] Pobieram ewidencję obecności (przedszkole)...", name)
    now = datetime.now()

    # Dwa endpointy naraz: Tablica (flaga obecności) i EwidencjaObecnosci (godziny)
    # dla bieżącego miesiąca kalendarzowego, jak w podglądzie miesięcznym aplikacji Vulcan.
    miesiac_od = now.replace(day=1)
    if now.month == 12:
        miesiac_do = now.replace(year=now.year + 1, month=1, day=1) - timedelta(days=1)
    else:
        miesiac_do = now.replace(month=now.month + 1, day=1) - timedelta(days=1)

    res_tablica, res_godziny = await asyncio.gather(
        client.get(f"{base}/api/EwidencjaObecnosciTablica", params={"key": key}),
        client.get(f"{base}/api/EwidencjaObecnosci", params={
            "key": key,
            "dataOd": miesiac_od.strftime("%Y-%m-%dT00:00:00.000Z"),
            "dataDo": miesiac_do.strftime("%Y-%m-%dT23:59:59.999Z"),
        }),
        return_exceptions=True,
    )

    if isinstance(res_tablica, Exception) or res_tablica.status_code != 200:
        logger.warning("[%s] błąd ewidencji obecności (Tablica): %s", name,
                       res_tablica if isinstance(res_tablica, Exception) else res_tablica.status_code)
        return

    try:
        wpisy_raw = res_tablica.json()
    except Exception as e:
        logger.warning("[%s] błąd parsowania JSON ewidencji obecności: %s", name, e)
        return

    if not isinstance(wpisy_raw, list):
        logger.warning("[%s] Nieoczekiwany format ewidencji obecności (nie lista)", name)
        return

    # Godziny są dodatkiem: gdy ten endpoint zawiedzie, działamy bez nich,
    # a zapisane godziny zostają (godziny_ok=False → upsert tylko flagi obecności).
    godziny_by_data: dict[str, tuple[str, str]] = {}
    godziny_ok = False
    if not isinstance(res_godziny, Exception) and res_godziny.status_code == 200:
        try:
            godziny_raw = res_godziny.json()
            if isinstance(godziny_raw, list):
                for g in _dicts(godziny_raw, "ewidencja obecności: godziny", name):
                    data_raw = _txt(g.get("data"))
                    if not data_raw:
                        continue
                    godz_od = _txt(g.get("godzinaOd"))
                    godz_do = _txt(g.get("godzinaDo"))
                    wej = godz_od.split("T")[1][:5] if "T" in godz_od else ""
                    wyj = godz_do.split("T")[1][:5] if "T" in godz_do else ""
                    godziny_by_data[data_raw.split("T")[0]] = (wej, wyj)
                godziny_ok = True
            elif godziny_raw is None:
                godziny_ok = True   # null = legalnie brak godzin
            else:
                logger.warning("[%s] ewidencja obecności: godziny jako %s, nie lista - zostawiam zapisane",
                               name, type(godziny_raw).__name__)
        except (ValueError, AttributeError, TypeError) as e:
            logger.warning("[%s] błąd parsowania godzin ewidencji obecności: %s", name, e)
    else:
        logger.debug(
            "[%s] błąd ewidencji obecności (godziny): %s", name,
            res_godziny if isinstance(res_godziny, Exception) else res_godziny.status_code,
        )

    async with db_session(db_lock, db_connect) as conn:
        cur = conn.cursor()
        wpisy_to_insert: list[tuple] = []
        for w in _dicts(wpisy_raw, "ewidencja obecności", name):
            data_raw = _txt(w.get("data"))
            if not data_raw:
                continue
            data_dzien = data_raw.split("T")[0]
            # "obecnosc" to jawny bool z API; zapisujemy jako 1/0.
            obecny = 1 if w.get("obecnosc") else 0
            wej, wyj = godziny_by_data.get(data_dzien, ("", ""))
            wpisy_to_insert.append((slug, data_dzien, obecny, wej, wyj))

        if wpisy_to_insert:
            cur.executemany(
                "INSERT OR REPLACE INTO przedszkole_obecnosc VALUES (?,?,?,?,?)" if godziny_ok else
                "INSERT INTO przedszkole_obecnosc VALUES (?,?,?,?,?) "
                "ON CONFLICT(student_slug, data) DO UPDATE SET obecnosc=excluded.obecnosc",
                wpisy_to_insert,
            )
            conn.commit()

        # Odczyt z bazy, nie z odpowiedzi API, żeby pokazać dłuższą historię.
        cur.execute(
            "SELECT data, obecnosc FROM przedszkole_obecnosc "
            "WHERE student_slug=? ORDER BY data DESC LIMIT 31",
            (slug,),
        )
        historia = [{"data": r[0], "obecnosc": bool(r[1])} for r in cur.fetchall()]

        # Bieżący miesiąc z godzinami, do zakładki "Godziny" w karcie
        # (dni nieobecności nie mają godzin).
        cur.execute(
            "SELECT data, obecnosc, godzina_wejscia, godzina_wyjscia "
            "FROM przedszkole_obecnosc WHERE student_slug=? AND data BETWEEN ? AND ? "
            "ORDER BY data",
            (slug, miesiac_od.strftime("%Y-%m-%d"), miesiac_do.strftime("%Y-%m-%d")),
        )
        miesiac_wpisy = [
            {
                "data": r[0], "obecnosc": bool(r[1]),
                "godzina_wejscia": r[2] or "", "godzina_wyjscia": r[3] or "",
            }
            for r in cur.fetchall()
        ]

    dzisiaj = now.strftime("%Y-%m-%d")
    dzisiejszy_wpis = next((h for h in historia if h["data"] == dzisiaj), None)

    # Stan: "obecny"/"nieobecny" na dziś, jeśli API ma wpis. Bez wpisu (rano przed
    # przyjściem, weekend) jest "brak_danych"; nie zgadujemy "nieobecny".
    if dzisiejszy_wpis is None:
        stan = "brak_danych"
    else:
        stan = "obecny" if dzisiejszy_wpis["obecnosc"] else "nieobecny"

    await publish_sensor(ha, f"sensor.vultron_przedszkole_obecnosc_{slug}", stan,
                         f"Obecność (przedszkole): {name}",
                         {"historia": historia, "miesiac": miesiac_wpisy, "icon": "mdi:home-account"})


# ────────────────────────────────────────────────
# PRZEDSZKOLE – synchronizacja danych
# Osobna od sync_diary_data (przedszkolaki mają własne fetchery, tabele, sensory
# i karty). Pętla jak w sync_diary_data, bez wykrywania kolizji imion.
# ────────────────────────────────────────────────

async def sync_przedszkole_data(przedszkolaki: list, cookies: list) -> None:
    fallback_cookies = {c["name"]: c["value"] for c in cookies}

    async with httpx.AsyncClient(headers=HA_HEADERS, timeout=15) as ha:
        for s in przedszkolaki:
            logger.info("=== Synchronizacja (przedszkole): %s ===", s["uczen"])
            base = f"https://uczen.{s.get('domain') or 'eduvulcan.pl'}/{s['city']}"
            student_cookies = _session_cookies(s.get("city_cookies") or fallback_cookies,
                                               s.get("domain") or "eduvulcan.pl")
            async with vulcan_client(student_cookies) as client:

                # Wymuszenie kontekstu miasta - jak w sync_diary_data.
                try:
                    await client.get(base)
                    await client.get(f"{base}/api/Context")
                except httpx.HTTPError as e:
                    logger.warning("Błąd przy odświeżaniu kontekstu (przedszkole): %s", e)

                results = await asyncio.gather(
                    _fetch_przedszkole_plan(client, ha, base, s),
                    _fetch_przedszkole_jadlospis(client, ha, base, s),
                    _fetch_przedszkole_obecnosc(client, ha, base, s),
                    _fetch_przedszkole_zebrania(client, ha, base, s),
                    _fetch_przedszkole_oplaty(client, ha, base, s),
                    _fetch_przedszkole_informacje(client, ha, base, s),
                    _fetch_przedszkole_nauczyciele(client, ha, base, s),
                    return_exceptions=True,
                )
            # Kolejność nazw = kolejność fetcherów w gather powyżej.
            section_names = ("plan", "jadlospis", "obecnosc", "zebrania",
                             "oplaty", "informacje", "nauczyciele")
            for section, r in zip(section_names, results):
                if isinstance(r, Exception):
                    logger.error("Sekcja %s błąd dla %s (przedszkole): %s", section, s["uczen"], r, exc_info=r)

            # Funkcja synchroniczna (httpx.Client) - poza gather, w osobnym wątku.
            try:
                await asyncio.to_thread(_fetch_przedszkole_wiadomosci, s)
            except Exception as e:
                logger.error("Błąd wiadomości dla %s (przedszkole): %s", s["uczen"], e, exc_info=True)

            logger.info("=== Zakończono (przedszkole): %s ===", s["uczen"])
