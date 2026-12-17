"""Logowanie i sesja eduVULCAN (faza 4 refaktoru, przeniesione z vultron.py bez zmian):
Selenium, 2FA, wybór ucznia, cache sesji (vul.pkl), sondowanie API mobilnego,
pomocniki sesji HTTP.

Bez `import vultron`: CONFIG, MOBILE_API, TOTP_KEY, IS_ADDON (liczone przy starcie,
czyta je też GPE) oraz _get_driver i _hard_kill_service (funkcje strefy GPE)
daje init(), wołane przez vultron._edu_bind().
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import struct
import tempfile
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from edu_util import _url_for_log, bind_deps, slugify

logger = logging.getLogger("Vultron")

# Ustawiane przez init(); do tego czasu logowanie nie działa.
_DEPS = ("CONFIG", "MOBILE_API", "TOTP_KEY", "IS_ADDON", "_get_driver", "_hard_kill_service")
CONFIG = MOBILE_API = TOTP_KEY = IS_ADDON = _get_driver = _hard_kill_service = None


def init(**deps) -> None:
    """Zależności z vultron.py, tylko nazwy z _DEPS."""
    bind_deps(globals(), _DEPS, deps)


def _session_cookies(cookies, domain: str) -> httpx.Cookies:
    """Ciasteczka sesji przypisane wyłącznie do *.{domain}. Przyjmuje słownik
    albo listę z Selenium.

    Zwykły słownik przekazany do httpx nie ma domeny i poszedłby do każdego
    hosta, także po przekierowaniu na obcą domenę. Ścieżka to zawsze "/":
    węższa odcięłaby ciasteczka od żądania .../{miasto} bez końcowego "/",
    które przełącza kontekst ucznia na serwerze.
    """
    jar = httpx.Cookies()
    pairs = cookies.items() if isinstance(cookies, dict) else ((c["name"], c["value"]) for c in (cookies or []))
    for name, value in pairs:
        jar.set(name, value, domain=f".{domain}", path="/")
    return jar


def _get_same_site(client: httpx.Client, url: str, domain: str, max_redirects: int = 5) -> httpx.Response:
    """GET, który przechodzi przekierowania tylko w obrębie https://*.{domain}.
    Przekierowanie gdzie indziej nie jest wykonywane: zwracamy 3xx, co
    wywołujący traktuje jak nieważną sesję."""
    response = client.get(url)
    for _ in range(max_redirects):
        if not response.is_redirect:
            break
        target = response.url.join(response.headers.get("location", ""))
        if target.scheme != "https" or not (target.host == domain or target.host.endswith("." + domain)):
            logger.warning("[SESJA] Pominięto przekierowanie poza https://*.%s: %s://%s", domain, target.scheme, target.host)
            break
        response = client.get(target)
    return response


# ────────────────────────────────────────────────
# WIADOMOŚCI (httpx – sync, uruchamiana w wątku)
# SQLite chronione przez db_lock_thread (threading.Lock). Bez Selenium:
# ciasteczka SSO z run_diary_auth działają na wszystkich subdomenach tej samej
# domeny głównej (także białoetykietowej), w tym na subdomenie wiadomości.
# ────────────────────────────────────────────────

def _build_wiadomosci_session(domain: str, city: str, wiadomosci_cookies: dict) -> httpx.Client | None:
    """Buduje sesję dla wiadomosci.{domain} z ciasteczek SSO. GET /App sprawia,
    że serwer ustawia własne ciasteczka sesji i token (httpx zapisuje je w jar).
    "domain" to domena główna z logowania (zwykle "eduvulcan.pl", u części
    samorządów własna). Zwróconego klienta trzeba zamknąć (session.close()).
    """
    session = httpx.Client(
        cookies=_session_cookies(wiadomosci_cookies, domain),
        headers={
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"https://wiadomosci.{domain}/{city}/App",
        },
        timeout=15,
    )
    try:
        r = _get_same_site(session, f"https://wiadomosci.{domain}/{city}/App", domain)
        if r.status_code != 200:
            logger.warning("[MESS] init sesji dla miasta %s@%s: HTTP %d", city, domain, r.status_code)
            session.close()
            return None
        if "logowanie" in str(r.url).lower() or "UserName" in r.text:
            logger.warning("[MESS] init sesji dla miasta %s@%s: przekierowano do logowania", city, domain)
            session.close()
            return None
        logger.info("[MESS] sesja dla miasta %s@%s gotowa", city, domain)
        return session
    except Exception as e:
        logger.warning("[MESS] błąd init sesji dla miasta %s@%s: %s", city, domain, e)
        session.close()
        return None


def _probe_dziennik_session(domain: str, city: str, city_cookies: dict) -> bool:
    """Tanio (bez Selenium) sprawdza, czy ciasteczka SSO dają dostęp do
    uczen.{domain}/{city}. Zwraca bool, nie rzuca; decyduje tylko, czy
    uruchamiać Selenium (CAPTCHA rozpoznaje wyłącznie run_diary_auth).
    """
    if not city_cookies:
        return False
    try:
        with httpx.Client(cookies=_session_cookies(city_cookies, domain), timeout=8) as probe:
            r = _get_same_site(probe, f"https://uczen.{domain}/{city}/api/Context", domain)
    except Exception as e:
        logger.debug("[SESJA] probe dziennika (%s@%s) nieudany: %s", city, domain, e)
        return False

    if r.status_code != 200:
        logger.debug("[SESJA] probe dziennika (%s@%s): HTTP %d", city, domain, r.status_code)
        return False
    if "logowanie" in str(r.url).lower() or "UserName" in r.text:
        logger.debug("[SESJA] probe dziennika (%s@%s): przekierowano do logowania", city, domain)
        return False
    try:
        data = r.json()
    except Exception:
        logger.debug("[SESJA] probe dziennika (%s@%s): odpowiedź nie jest poprawnym JSON", city, domain)
        return False
    return isinstance(data, dict) and "uczniowie" in data


VUL_PKL      = "/data/vul.pkl"


def _write_private_json(path: str, data: dict) -> None:
    """Zapis atomowy z prawami 0600 (jak hebe.Device.save): plik ma ciasteczka
    sesji. Przerwany zapis nie zostawia uciętego pliku."""
    fd, tmp = tempfile.mkstemp(prefix=".vul-", dir=os.path.dirname(path) or ".")  # mkstemp: 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _totp(key: bytes, t: float | None = None) -> str:
    """Kod TOTP wg RFC 6238 (SHA1, 6 cyfr, okno 30 s), jak w aplikacjach uwierzytelniających."""
    counter = int((time.time() if t is None else t) // 30)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    return f"{(struct.unpack('>I', mac[off:off + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


HEBE_DEVICE_PATH = "/data/hebe_device.json"


# Zapisaną sesję (VUL_PKL) starszą niż tyle godzin pomijamy i logujemy się od nowa.
# Młodsza sesja i tak jest sprawdzana zapytaniem httpx (_try_reuse_cached_session).
SESSION_CACHE_MAX_AGE_HOURS = 6


def _log_available_memory(context: str = "") -> None:
    """Loguje stan pamięci z /proc/meminfo (diagnostyka zawieszeń Chromium na
    słabszym sprzęcie). "MemAvailable" uwzględnia cache, który jądro może
    oddać, więc lepiej niż "MemFree" pokazuje realnie wolną pamięć."""
    try:
        meminfo: dict[str, int] = {}
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                parts = line.split(":")
                if len(parts) != 2:
                    continue
                key = parts[0].strip()
                if key in ("MemTotal", "MemFree", "MemAvailable"):
                    # wartości w kB, z sufiksem " kB"
                    value_kb = int(parts[1].strip().split()[0])
                    meminfo[key] = value_kb // 1024  # -> MB

        if "MemAvailable" in meminfo:
            logger.info(
                "[PAMIĘĆ]%s Dostępne: %d MB | Wolne: %d MB | Razem: %d MB",
                f" [{context}]" if context else "",
                meminfo.get("MemAvailable", -1),
                meminfo.get("MemFree", -1),
                meminfo.get("MemTotal", -1),
            )
        else:
            logger.debug("[PAMIĘĆ] /proc/meminfo nie zawiera oczekiwanych pól.")
    except Exception as e:
        logger.debug("[PAMIĘĆ] Nie udało się odczytać /proc/meminfo: %s", e)


# ────────────────────────────────────────────────
# AUTORYZACJA DZIENNIKA (Selenium – sync)
# ────────────────────────────────────────────────

_RE_DIARY_DOMAIN = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+")
_RE_DIARY_CITY   = re.compile(r"[A-Za-z0-9_-]+")
# Domeny znane ze zgłoszeń; inna domena nie jest blokowana (samorządy z własną
# domeną), tylko trafia do logu jako ostrzeżenie.
KNOWN_DIARY_DOMAINS = frozenset({"eduvulcan.pl", "edu.lublin.eu"})


def _diary_location(url: str) -> tuple[str, str] | None:
    """(domena, miasto) z adresu dziennika https://uczen.{domena}/{miasto}/...

    Host parsowany ściśle (tylko https, bez portu i danych logowania), bo domena
    trafia do adresów, na które wysyłamy ciasteczka sesji.
    """
    try:
        p = urlsplit(url or "")
        port = p.port
    except ValueError:
        return None
    host = p.hostname or ""
    if p.scheme != "https" or port not in (None, 443) or p.username or p.password \
            or not host.startswith("uczen."):
        return None
    domain = host[len("uczen."):]
    segments = p.path.split("/")
    city = segments[1] if len(segments) > 1 else ""
    if not _RE_DIARY_DOMAIN.fullmatch(domain) or not _RE_DIARY_CITY.fullmatch(city):
        return None
    return domain, city


# ReturnUrl zakodowany, z wiodącym "/", jak w linkach samej strony eduVULCAN
# (bez tego ASP.NET go ignoruje).
LOGIN_URL = "https://eduvulcan.pl/logowanie?ReturnUrl=%2Fdostep-do-dziennika%2F"
# Zapas, gdy po zalogowaniu nie ma kafelków (np. ReturnUrl zignorowany).
DIARY_ACCESS_URL = "https://eduvulcan.pl/dostep-do-dziennika/"
# Dodatkowy czas (s) na opuszczenie formularza po wysłaniu hasła: pasywne
# „Zabezpieczenie przed robotami" bywa na słabym sprzęcie wolne.
LOGIN_REJECTED_WAIT = 30


def _mobile_api_probe(driver) -> None:
    """Eksperyment (opcja mobile_api): po zalogowaniu w przeglądarce rejestruje
    Vultron jako urządzenie w API mobilnym i sprawdza, czy widzi konta.

    Dane pobiera potem _mobile_cycle (co cykl, bez przeglądarki). Każdy
    błąd jest logowany i połykany, żeby nie zepsuć zwykłego logowania. Do logu
    trafia tylko struktura: bez tokenów, kluczy, imion i adresów e-mail.
    """
    try:
        import hebe  # leniwie: cryptography ładujemy tylko przy włączonej opcji
    except ImportError as e:
        logger.warning("[MOBILE] Brak modułu API mobilnego (%s) - pomijam eksperyment.", e)
        return

    try:
        driver.get(hebe.AP_URL)
        ap_field = WebDriverWait(driver, 10).until(EC.presence_of_element_located((By.ID, "ap")))
        raw = ap_field.get_attribute("value") or ""  # get_attribute dekoduje encje HTML
        logger.info("[MOBILE] /api/ap: %s", hebe.ap_summary(raw))
        by_tenant = hebe.parse_ap(raw)

        try:
            device = hebe.Device.load(HEBE_DEVICE_PATH)
        except ValueError as e:
            logger.warning("[MOBILE] %s - tworzę nowe urządzenie.", e)
            device = None
        if device is None:
            device = hebe.Device.new()
            logger.info("[MOBILE] Nowy klucz urządzenia.")

        with httpx.Client(timeout=20) as http:
            client = hebe.HebeClient(device, http)
            for tenant, tokens in by_tenant.items():
                registered_now = False
                if tenant not in device.registrations:
                    client.register(tenant, tokens)
                    device.save(HEBE_DEVICE_PATH)
                    registered_now = True
                    logger.info("[MOBILE] %s: urządzenie zarejestrowane.", tenant)
                try:
                    accounts = client.accounts(device.registrations[tenant])
                except hebe.HebeError as e:
                    # Serwer zapomniał nasz certyfikat (np. zmiana hasła): jedna
                    # ponowna rejestracja tym samym kluczem, świeżymi tokenami.
                    if e.code not in hebe.CERT_GONE_CODES or registered_now:
                        raise
                    logger.info("[MOBILE] %s: certyfikat nieznany (%s) - rejestruję ponownie.", tenant, e.code)
                    client.register(tenant, tokens)
                    device.save(HEBE_DEVICE_PATH)
                    accounts = client.accounts(device.registrations[tenant])
                units = [a.get("Unit") for a in accounts]
                hosts = sorted({urlsplit(str(u.get("RestURL") or "")).hostname or "?"
                                if isinstance(u, dict) else "?" for u in units})
                logger.info("[MOBILE] %s: kont w API mobilnym: %d (hosty danych: %s)",
                            tenant, len(accounts), ", ".join(hosts))
                if accounts:
                    logger.debug("[MOBILE] Pola konta: %s", sorted(accounts[0]))
    except Exception as e:
        # Komunikaty hebe.* nie zawierają sekretów; z innych bierzemy tylko typ.
        detail = str(e) if isinstance(e, (hebe.ApError, hebe.HebeError)) else type(e).__name__
        logger.warning("[MOBILE] Eksperyment API mobilnego nieudany (logowanie działa dalej): %s", detail)


class LoginRejected(Exception):
    """Po wysłaniu danych przeglądarka nadal stoi na formularzu logowania (złe
    dane albo weryfikacja). Nie szukamy CAPTCHA po treści strony: napis
    „Zabezpieczenie przed robotami" jest na niej zawsze."""


def _on_login_form(driver) -> bool:
    """True, gdy przeglądarka jest na eduvulcan.pl/logowanie z widocznym polem loginu lub hasła."""
    try:
        p = urlsplit(driver.current_url)
        if p.hostname != "eduvulcan.pl" or not p.path.lower().startswith("/logowanie"):
            return False
        for field_id in ("Password", "UserName"):
            for el in driver.find_elements(By.ID, field_id):
                if el.is_displayed():
                    return True
    except Exception:
        return False
    return False


def _is_2fa_url(url: str) -> bool:
    """True dla ekranu kodu 2FA: https://eduvulcan.pl/logowanieDwuskladnikowe."""
    try:
        p = urlsplit(url or "")
    except ValueError:
        return False
    return p.hostname == "eduvulcan.pl" and p.path.lower().startswith("/logowaniedwuskladnikowe")


# Ekran 2FA ma antybota proof-of-work (data-difficulty, data-rounds): na słabym
# CPU liczy się dziesiątki sekund, więc czekamy dłużej niż zwykłe 25 s.
TOTP_WAIT = 90


def _2fa_result(driver) -> str | None:
    """Stan po przeładowaniu strony po wysłaniu kodu 2FA: "left" (opuszczono
    ekran 2FA), "captcha" (komunikat o nieskończonym antybocie), "rejected"
    (serwer znów pokazał ekran 2FA, czyli nie przyjął kodu) albo None (ładuje)."""
    if not _is_2fa_url(driver.current_url):
        return "left"
    if driver.execute_script("return document.readyState") != "complete":
        return None
    for el in driver.find_elements(By.CSS_SELECTOR, ".message-error"):
        if "robot" in (el.text or "").lower():
            return "captcha"
    return "rejected"


def _submit_totp(driver, wait) -> None:
    """Wpisuje kod TOTP na ekranie 2FA. Jedna próba na logowanie: odrzucony kod
    to LoginRejected (ten sam limit co złe hasło), bez ponawiania w kółko."""
    if TOTP_KEY is None:
        # Bez klucza nie zalogujemy się nigdy: zatrzymanie jak przy złym haśle.
        logger.error("[AUTH] Konto eduVULCAN wymaga kodu 2FA - ustaw totp_secret "
                     "(klucz główny z ustawień logowania dwuskładnikowego).")
        raise LoginRejected("Konto wymaga 2FA, brak totp_secret")
    def fresh_code() -> str:
        # Kod tuż przed końcem okna 30 s mógłby wygasnąć w drodze - czekamy na następne.
        left = 30 - time.time() % 30
        if left < 3:
            time.sleep(left + 0.5)
        return _totp(TOTP_KEY)

    field = wait.until(EC.element_to_be_clickable((By.ID, "Token")))
    field.clear()
    code = fresh_code()
    field.send_keys(code)
    # btLogOn ma klasę captcha-input: czekamy, aż sprawdzanie antybotowe go odblokuje.
    button = wait.until(EC.element_to_be_clickable((By.ID, "btLogOn")))
    # Antybot mógł trwać dłużej niż okno 30 s - wtedy wpisujemy aktualny kod.
    fresh = fresh_code()
    if fresh != code:
        field.clear()
        field.send_keys(fresh)
    button.click()
    logger.info("[AUTH] Wysłano kod 2FA (TOTP).")
    # Odrzucenie tylko po odpowiedzi strony; sam brak odpowiedzi to nie zły kod.
    # Najpierw przeładowanie (stary przycisk znika), żeby nie czytać starej strony.
    try:
        result = wait.until(lambda d: EC.staleness_of(button)(d) and _2fa_result(d))
    except TimeoutException:
        raise RuntimeError("Brak odpowiedzi eduVULCAN po wysłaniu kodu 2FA") from None
    if result == "captcha":
        raise RuntimeError("eduVULCAN: antybot na ekranie 2FA nie zakończył sprawdzania")
    if result == "rejected":
        logger.error("[AUTH] eduVULCAN odrzucił kod 2FA - sprawdź totp_secret i zegar systemowy.")
        raise LoginRejected("Kod 2FA odrzucony przez eduVULCAN")


def _current_period(okresy: list, now: datetime | None = None):
    """Id okresu klasyfikacyjnego trwającego teraz, inaczej ostatniego z listy.
    Wołane poza try w run_diary_auth, więc nie wolno rzucać wyjątku."""
    now = now or datetime.now()
    # Ostatni wpis może nie mieć "id" albo nie być słownikiem.
    _last = okresy[-1]
    curr_p = _last.get("id") if isinstance(_last, dict) else None
    for o in okresy:
        try:
            if (datetime.strptime(o["dataOd"][:19], "%Y-%m-%dT%H:%M:%S")
                    <= now
                    <= datetime.strptime(o["dataDo"][:19], "%Y-%m-%dT%H:%M:%S")):
                return o["id"]
        except (ValueError, KeyError, TypeError):
            # TypeError: null w dacie, data nie-tekstem albo wpis nie-słownikiem.
            continue
    return curr_p


# Zrzut ekranu przy błędzie logowania (widać na nim e-mail konta). Nigdy w
# /config/www (to /local/, dostępne bez logowania do HA): dodatek - /config/vultron
# (Samba, File editor), Docker - /data/zrzuty (./data na hoście). Prawa 0600.
PUBLIC_SCREENSHOT_DIR = "/config/www/vultron"


def _screenshot_dir() -> str:
    return "/config/vultron" if IS_ADDON else "/data/zrzuty"


def _remove_screenshots(directory: str) -> None:
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for old in names:
        if old.startswith("vultron_auth_error") and old.endswith(".png"):
            try:
                os.remove(os.path.join(directory, old))
            except OSError as e:
                logger.debug("[AUTH] Nie usunięto starego zrzutu %s: %s", old, e)


def _save_error_screenshot(driver) -> str:
    """Ścieżka zrzutu do logu. Błąd zrzutu nie może podmienić wyjątku wołającego
    (np. LoginRejected), więc nie rzuca."""
    try:
        err_dir = _screenshot_dir()
        os.makedirs(err_dir, mode=0o700, exist_ok=True)
        _remove_screenshots(err_dir)
        err_path = os.path.join(err_dir, f"vultron_auth_error_{secrets.token_urlsafe(16)}.png")
        if not driver.save_screenshot(err_path):
            return "(nie udało się zapisać zrzutu)"
        os.chmod(err_path, 0o600)
        return err_path
    except Exception as e:
        logger.debug("[AUTH] Zrzut ekranu nieudany: %s", e)
        return "(nie udało się zapisać zrzutu)"


def _fetch_periods(session: httpx.Client, domain: str, city: str, key, id_dz: str,
                   uczen) -> list | None:
    """Okresy klasyfikacyjne ucznia; None przy kodzie != 200 albo złym formacie
    (też HTML zamiast JSON, np. przerwa techniczna). Błąd sieci idzie wyżej."""
    res = session.get(
        f"https://uczen.{domain}/{city}/api/OkresyKlasyfikacyjne",
        params={"key": key, "idDziennik": id_dz}
    )
    if res.status_code != 200:
        logger.warning("Brak okresów dla: %s", uczen)
        return None
    try:
        okresy = res.json()
    except ValueError:
        okresy = None
    if not isinstance(okresy, list) or not okresy:
        logger.warning("Nieoczekiwany format okresów dla: %s", uczen)
        return None
    return okresy


def _store_session(cookies: list, students: list, przedszkolaki: list, complete: bool) -> None:
    """Zapis sesji do VUL_PKL. Niepełna lista dzieci (błąd okresów) nie jest
    zapisywana, a stary plik znika: inaczej dziecko wypadałoby z danych na czas
    ważności sesji (SESSION_CACHE_MAX_AGE_HOURS) bez żadnego błędu."""
    if not complete:
        logger.warning("[AUTH] Nie wszystkie dzieci zostały wczytane - sesji nie zapisuję, "
                       "w następnym cyklu pełne logowanie.")
        try:
            os.remove(VUL_PKL)
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning("[AUTH] Nie udało się usunąć starej sesji: %s", e)
        return
    # "saved_at" (UTC) pozwala _try_reuse_cached_session ocenić wiek
    # cache; mtime pliku psuje np. przywracanie kopii zapasowej.
    _write_private_json(VUL_PKL, {
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "cookies": cookies,
        "students": students,
        "przedszkolaki": przedszkolaki,
    })


def run_diary_auth() -> tuple[list | None, list | None, list | None]:
    driver = None
    session = httpx.Client(timeout=15)

    try:
        # Chromium działa headless (_get_driver), więc serwer X nie jest potrzebny.
        _log_available_memory("przed Selenium")
        _remove_screenshots(PUBLIC_SCREENSHOT_DIR)   # zrzuty starszych wersji z publicznego /local/
        driver = _get_driver()
        try:
            wait = WebDriverWait(driver, 25)

            logger.info("[AUTH] Logowanie…")

            # Do 3 prób wczytania strony logowania. Dwa rodzaje niepowodzenia:
            #   - TimeoutException: chromedriver odpowiedział, strona po prostu
            #     się nie załadowała (zacięcie sieci lub Vulcana) - ponawiamy
            #     na tej samej przeglądarce.
            #   - inny wyjątek (np. ReadTimeoutError lokalnego połączenia z
            #     chromedriverem): proces przeglądarki się zawiesił (RPi z małą
            #     ilością RAM). Ponawianie na martwej instancji marnowałoby
            #     ~120 s na próbę, więc rezygnujemy od razu, a finally sprząta
            #     (_hard_kill_service).
            for attempt in range(3):
                try:
                    driver.get(LOGIN_URL)

                    # --- Baner cookies (iframe) ---
                    try:
                        # Baner pojawia się dopiero po chwili: iframe jest w DOM od
                        # razu, ale ukryty, dopóki JS strony go nie odkryje.
                        # Sprawdzenie is_displayed() zaraz po driver.get() pomijało go
                        # więc bezpowrotnie. Najpierw czekamy (do
                        # IFRAME_VISIBILITY_TIMEOUT s), aż którykolwiek iframe będzie
                        # widoczny, potem przechodzimy przez wszystkie.
                        IFRAME_VISIBILITY_TIMEOUT = 6

                        def _any_iframe_visible(d):
                            # is_displayed() może rzucić StaleElementReferenceException,
                            # którego WebDriverWait.until() nie łapie - bez try/except
                            # jeden niestabilny iframe przerwałby czekanie.
                            for fr in d.find_elements(By.TAG_NAME, "iframe"):
                                try:
                                    if fr.is_displayed():
                                        return True
                                except Exception as e:
                                    # Wołane co ~0,5 s przez WebDriverWait - tylko TRACE.
                                    logger.trace("[AUTH] iframe niedostępny (pomijam): %s", e)
                                    continue
                            return False

                        try:
                            WebDriverWait(driver, IFRAME_VISIBILITY_TIMEOUT).until(_any_iframe_visible)
                        except TimeoutException:
                            logger.info(
                                "[AUTH] Brak widocznego okna ciasteczek w ciągu %ds - idziemy dalej.",
                                IFRAME_VISIBILITY_TIMEOUT,
                            )

                        # Ramki zliczamy po czekaniu
                        all_iframes = driver.find_elements(By.TAG_NAME, "iframe")
                        logger.info("[AUTH] Znaleziono %d ramek (iframe) na stronie logowania.", len(all_iframes))

                        for i, fr in enumerate(all_iframes):
                            try:
                                fr_id = fr.get_attribute("id") or ""
                                fr_title = fr.get_attribute("title") or ""

                                try:
                                    displayed = fr.is_displayed()
                                except Exception:
                                    displayed = False

                                logger.info(
                                    "[AUTH] iframe[%d]: id=%r, title=%r, displayed=%s",
                                    i, fr_id, fr_title, displayed
                                )

                                # tylko widoczne
                                if not displayed:
                                    continue

                                logger.info("[AUTH] Przełączam się do widocznej ramki iframe[%d] (id=%r)...", i, fr_id)
                                driver.switch_to.frame(fr)

                                # Przycisk akceptacji (może go nie być w każdej ramce)
                                try:
                                    btn = WebDriverWait(driver, 3).until(
                                        EC.element_to_be_clickable((By.ID, "save-default-button"))
                                    )
                                    logger.info("[AUTH] Znaleziono przycisk akceptacji w iframe[%d]. Klikam...", i)
                                    driver.execute_script("arguments[0].click();", btn)
                                    logger.info("[AUTH] Sukces: Kliknięto przycisk akceptacji ciasteczek (JS) w iframe[%d].", i)
                                except TimeoutException:
                                    logger.debug("[AUTH] Brak przycisku 'save-default-button' w iframe[%d] – pomijam.", i)
                                except Exception as e:
                                    logger.warning("[AUTH] Błąd przy klikaniu przycisku w iframe[%d]: %s", i, e)

                            except Exception as e:
                                logger.warning("[AUTH] Błąd przy obsłudze iframe[%d]: %s", i, e)
                            finally:
                                # Zawsze wracamy do głównej zawartości
                                try:
                                    driver.switch_to.default_content()
                                except Exception as e:
                                    logger.debug("[AUTH] Nie udało się wrócić z iframe: %s", e)

                        time.sleep(1.0)  # krótka pauza po obsłudze wszystkich ramek

                    except Exception as e:
                        logger.warning("[AUTH] Błąd przy akceptacji ciasteczek: %s", e)
                        try:
                            driver.switch_to.default_content()
                        except Exception as e2:
                            logger.debug("[AUTH] Nie udało się wrócić z iframe: %s", e2)
                    # -------------------------------------

                    # Strona się załadowała - koniec prób
                    break

                except TimeoutException as e:
                    if attempt < 2:
                        logger.warning("[AUTH] Timeout strony lub ramki. Ponawiam próbę (%d/3)...", attempt + 2)
                        time.sleep(3)
                    else:
                        logger.error("[AUTH] Nie udało się wczytać strony logowania po 3 próbach (timeout ładowania).")
                        raise e
                except Exception as e:
                    logger.error(
                        "[AUTH] Błąd komunikacji z przeglądarką podczas wczytywania strony logowania: %s", e
                    )
                    raise

            # Wpisanie loginu (tylko jeśli formularz jest widoczny)
            credentials_sent = False
            if "UserName" in driver.page_source:
                wait.until(EC.presence_of_element_located((By.ID, "UserName"))).send_keys(
                    CONFIG.get("username", "") + Keys.ENTER
                )
                time.sleep(1.5)  # Pozostawione celowo na animację przejścia z loginu do hasła

                # Pole "Password" jest w DOM od razu, ale ukryte do przejścia z kroku
                # loginu; presence_of_element_located dawało
                # ElementNotInteractableException. Czekamy, aż będzie klikalne.
                try:
                    password_field = wait.until(EC.element_to_be_clickable((By.ID, "Password")))
                except TimeoutException:
                    err_path = _save_error_screenshot(driver)
                    logger.error("[AUTH] Po wpisaniu loginu nie pojawiło się pole hasła. Zrzut ekranu: %s", err_path)
                    raise
                password_field.send_keys(CONFIG.get("password", "") + Keys.ENTER)
                credentials_sent = True

            # Oczekiwanie na kafelki Dziennika. Vulcan serwuje różnym użytkownikom
            # dwa różne szablony strony wyboru profilu (przez CDN), więc jeden
            # selektor nie wystarczy:
            #   - "nowa" (WordPress): <a class="panel-access__profile">
            #   - "stara" (ASP.NET):  <a class="connected-account access-row">
            #   - "historyczna":      <a title="Przejdź do Dziennika">
            # Warianty sprawdzamy po kolei z krótkim timeoutem, żeby użytkownik
            # starej wersji nie czekał całych 25 s na selektor, którego nie ma.
            _PROFILE_LINK_SELECTORS = (
                ("nowa (WordPress/panel-access)", By.XPATH, "//a[contains(concat(' ', normalize-space(@class), ' '), ' panel-access__profile ')]"),
                ("stara (ASP.NET/connected-account)", By.XPATH, "//a[contains(concat(' ', normalize-space(@class), ' '), ' connected-account ') and contains(concat(' ', normalize-space(@class), ' '), ' access-row ')]"),
                ("historyczna (title='Przejdź do Dziennika')", By.XPATH, "//a[@title='Przejdź do Dziennika']"),
            )

            def _find_diary_links() -> tuple[list[str], str, Exception | None]:
                last: Exception | None = None
                for version_label, by, selector in _PROFILE_LINK_SELECTORS:
                    try:
                        link_elements = WebDriverWait(driver, 10).until(
                            EC.presence_of_all_elements_located((by, selector))
                        )
                        return [el.get_attribute("href") for el in link_elements], version_label, None
                    except Exception as e:
                        last = e
                        logger.debug("[AUTH] Wariant strony '%s' nie pasuje: %s", version_label, e)
                return [], "NIEZNANA", last

            diary_links, detected_version, last_exc = _find_diary_links()

            # Nadal formularz po wysłaniu hasła: czekamy jeszcze chwilę, potem
            # uznajemy logowanie za odrzucone.
            if not diary_links and credentials_sent and _on_login_form(driver):
                try:
                    WebDriverWait(driver, LOGIN_REJECTED_WAIT).until(lambda d: not _on_login_form(d))
                except TimeoutException:
                    err_path = _save_error_screenshot(driver)
                    logger.error("[AUTH] Logowanie odrzucone - po wysłaniu hasła nadal widać formularz "
                                 "logowania (złe dane albo weryfikacja). Zrzut ekranu: %s", err_path)
                    raise LoginRejected("Logowanie odrzucone przez eduVULCAN") from None
                diary_links, detected_version, last_exc = _find_diary_links()

            if not diary_links:
                logger.info("[AUTH] Brak kafelków po logowaniu - próbuję bezpośrednio %s", DIARY_ACCESS_URL)
                driver.get(DIARY_ACCESS_URL)
                diary_links, detected_version, last_exc = _find_diary_links()

            logger.info("[AUTH] Wykryta wersja strony wyboru profilu: %s", detected_version)

            if not diary_links:
                err_path = _save_error_screenshot(driver)
                logger.error(
                    "[AUTH] Nie znaleziono kafelka 'Dziennik' - żaden ze znanych wariantów "
                    "strony (nowa/stara/historyczna) nie pasował. Zrzut ekranu zapisano w: %s",
                    err_path,
                )
                raise last_exc if last_exc is not None else RuntimeError("Nie znaleziono kafelka dziennika")

            logger.info("[AUTH] Znaleziono %d kafelek/kafelków dziennika (wersja strony: %s).",
                       len(diary_links), detected_version)

            students: list[dict] = []
            przedszkolaki: list[dict] = []
            seen_slugs: set = set()
            periods_failed = False   # dziecko pominięte przez błąd okresów (przejściowy)

            for link in diary_links:
                # href pochodzi ze strony Vulcana, więc przed nawigacją wymagamy
                # https (Selenium wykonałby "javascript:" jako kod).
                if urlsplit(link or "").scheme != "https":
                    logger.warning("[AUTH] Pomijam link o niedozwolonym schemacie: %r", link)
                    continue

                driver.get(link)

                # Czekamy na host "uczen.*"; domena po nim to "eduvulcan.pl" albo własna
                # domena samorządu (patrz _diary_location).
                # Konto z 2FA trafia najpierw na ekran kodu (logowanieDwuskladnikowe).
                try:
                    wait.until(lambda d: "uczen." in d.current_url or _is_2fa_url(d.current_url))
                except Exception:
                    logger.debug("[AUTH] Długie ładowanie strony dziennika, aktualny URL: %s", _url_for_log(driver.current_url))
                if _is_2fa_url(driver.current_url):
                    _submit_totp(driver, WebDriverWait(driver, TOTP_WAIT))

                # Dziennik, który "nie rozpoczął jeszcze nauki lub jest już absolwentem"
                # (np. stary dostęp po przejściu do kolejnej szkoły), Vulcan kieruje na
                # ".../End/NieaktywnyUczen". Pomijamy tylko ten znany przypadek; resztę
                # przetwarzamy dalej, żeby nie gubić danych po cichu.
                if "/End/NieaktywnyUczen" in driver.current_url:
                    logger.info(
                        "[AUTH] Pominięto nieaktywny dostęp do dziennika (uczeń nie rozpoczął "
                        "nauki lub jest absolwentem) - URL: %s",
                        _url_for_log(driver.current_url),
                    )
                    continue

                # Niektóre samorządy mają własną domenę (np. "uczen.edu.lublin.eu/lublin/...")
                # zamiast "uczen.eduvulcan.pl/{miasto}/...", więc domenę (po "uczen.")
                # i miasto (pierwszy segment ścieżki) wyciągamy osobno.
                location = _diary_location(driver.current_url)
                if not location:
                    logger.error("[AUTH] Brak nazwy domeny/miasta w URL: %s", _url_for_log(driver.current_url))
                    continue
                domain, city = location
                if domain not in KNOWN_DIARY_DOMAINS:
                    logger.warning("[AUTH] Nieznana domena dziennika: %s - jeśli to Twój samorząd, zgłoś ją autorowi.", domain)

                driver.get(f"https://uczen.{domain}/{city}/api/Context")

                # Czekamy tylko na dokument (JSON)
                wait.until(EC.presence_of_element_located((By.TAG_NAME, "body")))
                context_raw = driver.execute_script("return document.body.innerText")
                try:
                    context = json.loads(context_raw)
                except json.JSONDecodeError as e:
                    # Przerwa techniczna lub 5xx to błąd przejściowy, nie blokada:
                    # ponawiamy w następnym cyklu z backoffem.
                    logger.error("[AUTH] /api/Context nie zwróciło JSON (przerwa techniczna lub błąd serwera) "
                                 "- ponowię w następnym cyklu.")
                    logger.debug("[AUTH] Surowa odpowiedź: %s", context_raw[:500])
                    raise RuntimeError("Niepoprawna odpowiedź /api/Context") from e
                uczniowie = context.get("uczniowie") if isinstance(context, dict) else None
                if not isinstance(uczniowie, list):
                    # Jak nie-JSON: błąd przejściowy, ponowienie w następnym cyklu.
                    logger.error("[AUTH] /api/Context bez listy uczniów - ponowię w następnym cyklu.")
                    raise RuntimeError("Niepoprawna odpowiedź /api/Context")

                city_snapshot = {c["name"]: c["value"] for c in driver.get_cookies()}

                driver.get(f"https://wiadomosci.{domain}/{city}/App")

                wait.until(EC.presence_of_element_located((By.TAG_NAME, "body")))
                wiadomosci_snapshot = {c["name"]: c["value"] for c in driver.get_cookies()}

                session.cookies.update(_session_cookies(city_snapshot, domain))

                for u in uczniowie:
                    if not isinstance(u, dict):
                        logger.warning("[AUTH] Pominięto wpis ucznia w nieoczekiwanym formacie (%s).",
                                       type(u).__name__)
                        continue
                    key = u.get("key")
                    student_slug = slugify(u.get("uczen", ""))
                    if student_slug in seen_slugs:
                        logger.warning(
                            "[AUTH] Pomijam ucznia '%s' (slug=%s) - identyczny slug już "
                            "zarejestrowany w tym cyklu. Jeśli to DWOJE RÓŻNYCH dzieci o takim "
                            "samym imieniu i nazwisku, drugie z nich zostanie całkowicie "
                            "pominięte (plan/oceny/frekwencja) - skontaktuj się z autorem dodatku.",
                            u.get("uczen", ""), student_slug,
                        )
                        continue
                    seen_slugs.add(student_slug)

                    id_dz = str(u.get("idDziennik"))

                    # Przedszkolaki (isPrzedszkolak w /api/Context) nie mają ocen ani
                    # okresów klasyfikacyjnych, więc pomijamy OkresyKlasyfikacyjne.
                    # Mają osobne listy, fetchery, tabele, sensory i karty.
                    if u.get("isPrzedszkolak"):
                        przedszkolaki.append({
                            "slug":              slugify(u.get("uczen", "")),
                            "uczen":             u.get("uczen") or "",
                            "city":              city,
                            "domain":            domain,
                            "key":               key,
                            "idDziennik":        id_dz,
                            "jednostka":         u.get("jednostka", ""),
                            "globalKeySkrzynka": u.get("globalKeySkrzynka", ""),
                            "city_cookies":      city_snapshot,
                            "wiadomosci_cookies": wiadomosci_snapshot,
                        })
                        logger.info("[AUTH] Przedszkolak: %s (%s @ %s)", u.get("uczen"), city, domain)
                        continue

                    # Zła odpowiedź jednego ucznia pomija tylko jego, nie całe logowanie.
                    okresy = _fetch_periods(session, domain, city, key, id_dz, u.get("uczen"))
                    if okresy is None:
                        periods_failed = True
                        continue
                    curr_p = _current_period(okresy)

                    students.append({
                        "slug":              slugify(u.get("uczen", "")),
                        "uczen":             u.get("uczen") or "",
                        "city":              city,
                        "domain":            domain,
                        "key":               key,
                        "idDziennik":        id_dz,
                        "periodId":          curr_p,
                        "klasa":             u.get("oddzial", ""),
                        "jednostka":         u.get("jednostka", ""),
                        "globalKeySkrzynka": u.get("globalKeySkrzynka", ""),
                        "city_cookies":      city_snapshot,
                        "wiadomosci_cookies": wiadomosci_snapshot,
                    })
                    logger.info("[AUTH] Uczeń: %s (%s @ %s)", u.get("uczen"), city, domain)

            cookies = driver.get_cookies()
            # Po pobraniu cookies (sonda przechodzi na eduvulcan.pl) i po kodzie
            # 2FA: /api/ap przed 2FA odsyła na ekran kodu.
            if MOBILE_API:
                _mobile_api_probe(driver)
            _store_session(cookies, students, przedszkolaki, complete=not periods_failed)

            logger.info("[AUTH] Szkoła uczniów: %d", len(students))
            logger.info("[AUTH] Przedszkolaków: %d", len(przedszkolaki))
            return students, przedszkolaki, cookies
        finally:
            # Przeglądarkę zamykamy od razu po pracy: zombie chrome/chromedriver
            # zjadają RAM i dają coraz częstsze timeouty ("Read timed out").
            try:
                driver.quit()
            except Exception as e:
                logger.debug("[AUTH] Zignorowano błąd przy zamykaniu przeglądarki: %s", e)
            _hard_kill_service(driver.service)
            driver = None  # zapobiega ponownej próbie quit() w zewnętrznym finally

    except LoginRejected:
        raise
    except Exception as e:
        logger.error("[AUTH] Błąd: %s", e, exc_info=True)
        return None, None, None
    finally:
        session.close()
        # Awaryjnie: driver jest zwykle już zamknięty (None); to na wypadek wyjątku
        # przed wewnętrznym try/finally.
        if driver is not None:
            try:
                driver.quit()
            except Exception as e:
                logger.debug("[AUTH] Zignorowano błąd przy zamykaniu przeglądarki: %s", e)
            _hard_kill_service(driver.service)


def _try_reuse_cached_session(quiet: bool = False) -> tuple[list, list, list] | None:
    """Odtwarza sesję z VUL_PKL bez Selenium. Jeśli cache nie jest starszy niż
    SESSION_CACHE_MAX_AGE_HOURS, sprawdza przez httpx dla każdego miasta
    (uczniowie i przedszkolaki razem), czy ciasteczka działają dla dziennika
    i dla wiadomości.

    Zwraca (students, przedszkolaki, cookies), gdy wszystkie miasta przejdą
    oba testy; inaczej None i main_loop robi pełne logowanie. quiet: komunikaty
    o stanie sesji tylko w debug (tryb API mobilnego loguje swoje).
    """
    level = logging.DEBUG if quiet else logging.INFO
    if not os.path.exists(VUL_PKL):
        return None

    try:
        with open(VUL_PKL, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception as e:
        logger.debug("[SESJA] Nie udało się odczytać cache sesji (%s): %s", VUL_PKL, e)
        return None
    if not isinstance(cache, dict):
        logger.debug("[SESJA] Cache sesji nie jest obiektem JSON - ignoruję.")
        return None

    saved_at_raw = cache.get("saved_at")
    if not saved_at_raw:
        logger.debug("[SESJA] Cache bez znacznika czasu (starszy format pliku) - ignoruję.")
        return None
    try:
        saved_at = datetime.fromisoformat(saved_at_raw)
        if saved_at.tzinfo is None:   # ręcznie edytowany/stary plik - inaczej TypeError przy odejmowaniu
            saved_at = saved_at.replace(tzinfo=timezone.utc)
    except ValueError:
        logger.debug("[SESJA] Niepoprawny znacznik czasu w cache: %r", saved_at_raw)
        return None

    age = datetime.now(timezone.utc) - saved_at
    if age > timedelta(hours=SESSION_CACHE_MAX_AGE_HOURS):
        logger.log(
            level, "[SESJA] Zapisana sesja ma %.1f h (limit %d h) - wymuszam pełne logowanie Selenium.",
            age.total_seconds() / 3600, SESSION_CACHE_MAX_AGE_HOURS,
        )
        return None

    students = cache.get("students") or []
    przedszkolaki = cache.get("przedszkolaki") or []
    cookies  = cache.get("cookies") or []
    # Sama pusta lista uczniów jest OK (rodzina może mieć tylko przedszkolaka);
    # cache jest bezużyteczny dopiero, gdy brak obu kategorii dzieci.
    if (not students and not przedszkolaki) or not cookies:
        return None
    # Uszkodzony plik nie może wywrócić synchronizacji (s["city"], c["name"]):
    # wtedy pełne logowanie.
    if not (isinstance(students, list) and isinstance(przedszkolaki, list) and isinstance(cookies, list)
            and all(isinstance(c, dict) and "name" in c and "value" in c for c in cookies)
            and all(isinstance(st, dict) and isinstance(st.get("slug"), str)
                    and isinstance(st.get("uczen"), str) and isinstance(st.get("city"), str)
                    and st["city"] for st in (*students, *przedszkolaki))):
        logger.debug("[SESJA] Cache sesji w złym formacie - ignoruję.")
        return None

    # Jedna weryfikacja na parę (domena, miasto) - dzieci z tego samego miasta
    # współdzielą ciasteczka SSO. Przedszkolaki są w tej samej pętli co uczniowie,
    # inaczej miasto tylko z przedszkolakiem nigdy nie byłoby sprawdzone.
    pairs_seen: set[tuple[str, str]] = set()
    for st in (*students, *przedszkolaki):
        city = st.get("city")
        domain = st.get("domain") or "eduvulcan.pl"
        pair = (domain, city)
        if not city or pair in pairs_seen:
            continue
        pairs_seen.add(pair)

        if not _probe_dziennik_session(domain, city, st.get("city_cookies") or {}):
            logger.log(
                level, "[SESJA] Sesja dziennika dla miasta %s@%s wygasła - wymuszam logowanie Selenium.",
                city, domain,
            )
            return None

        wiad_session = _build_wiadomosci_session(domain, city, st.get("wiadomosci_cookies") or {})
        if wiad_session is None:
            logger.log(
                level, "[SESJA] Sesja wiadomości dla miasta %s@%s wygasła - wymuszam logowanie Selenium.",
                city, domain,
            )
            return None
        wiad_session.close()

    logger.log(
        level, "[SESJA] Zapisana sesja (%d miast, wiek %.1f h) wciąż ważna - pomijam Selenium w tym cyklu.",
        len(pairs_seen), age.total_seconds() / 3600,
    )
    return students, przedszkolaki, cookies
