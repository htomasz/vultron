"""Walidacja odpowiedzi API eduVULCAN (faza 3 refaktoru, claude/refaktor-plan.md).

Zasada: jeden zły wpis z API pomija ten wpis, a nie całą sekcję. Cała odpowiedź
w złym formacie (np. null zamiast listy) pomija sekcję jak błąd HTTP i zostawia
stare dane; nie jest traktowana jak pusta lista (to skasowałoby wpisy z bazy).
Tu też klient HTTP stron WWW dziennika (vulcan_client). Nie importuje vultron.
"""
import logging

import httpx

logger = logging.getLogger("Vultron")

# Najwyżej tyle równoczesnych połączeń do Vulcana na klienta (jeden uczeń).
# Bez limitu jeden cykl to ~40 zapytań naraz (8 sekcji, frekwencja per przedmiot,
# szczegóły terminarza). Kolejka czeka na wolne połączenie bez limitu czasu
# (pool=None); każde zapytanie nadal ma swój timeout.
MAX_PARALLEL = 5


def vulcan_client(cookies) -> httpx.AsyncClient:
    """Klient stron WWW dziennika jednego ucznia, z limitem równoczesnych połączeń."""
    return httpx.AsyncClient(cookies=cookies, timeout=httpx.Timeout(20, pool=None),
                             limits=httpx.Limits(max_connections=MAX_PARALLEL))


def _dicts(items, what: str, name: str) -> list[dict]:
    """Same obiekty z listy wpisów; resztę pomija z jednym ostrzeżeniem.
    Nie-lista (null, liczba, tekst) daje pustą listę."""
    if not isinstance(items, list):
        if items is not None:
            logger.warning("[%s] %s: oczekiwano listy, jest %s - pomijam", name, what, type(items).__name__)
        return []
    good = [x for x in items if isinstance(x, dict)]
    if len(good) != len(items):
        logger.warning("[%s] %s: pominięto %d wpis(ów) o nieoczekiwanym typie", name, what, len(items) - len(good))
    return good


def _json(res, what: str, name: str):
    """Treść odpowiedzi jako JSON; zły JSON daje None z ostrzeżeniem
    (wywołujący pomija sekcję i zostawia stare dane)."""
    try:
        return res.json()
    except ValueError as e:
        logger.warning("[%s] %s: błąd parsowania JSON (%s) - pomijam", name, what, e)
        return None
