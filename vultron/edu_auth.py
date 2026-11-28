"""Logowanie i sesja eduVULCAN (faza 4 refaktoru, przeniesione z vultron.py bez zmian).

Na razie pomocniki sesji HTTP (ciasteczka, sesja wiadomości, sprawdzenie sesji
dziennika); Selenium i 2FA dochodzą w kroku z logowaniem. Bez `import vultron`.
"""
import logging

import httpx

logger = logging.getLogger("Vultron")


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
