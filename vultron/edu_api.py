"""Walidacja odpowiedzi API eduVULCAN (faza 3 refaktoru, claude/refaktor-plan.md).

Zasada: jeden zły wpis z API pomija ten wpis, a nie całą sekcję. Cała odpowiedź
w złym formacie (np. null zamiast listy) pomija sekcję jak błąd HTTP i zostawia
stare dane; nie jest traktowana jak pusta lista (to skasowałoby wpisy z bazy).
Nie importuje vultron.
"""
import logging

logger = logging.getLogger("Vultron")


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
