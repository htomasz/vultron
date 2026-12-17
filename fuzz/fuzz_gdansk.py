"""Fuzzing parserów odpowiedzi GPE (gdansk.py).

Dozwolone są tylko wyjątki, które łapie section() w gdansk.snapshot:
każdy inny oznacza, że jedna dziwna odpowiedź wywraca cały odczyt GPE.
"""
import sys
from datetime import date
from pathlib import Path

import atheris

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vultron"))

with atheris.instrument_imports():
    import gdansk
    from _dane import obiekt, wartosc

SEKCJA = (gdansk.GdanskError, ValueError, TypeError, KeyError, AttributeError,
          gdansk.ParserRejectedMarkup)
DZIS = date(2026, 12, 17)
OKRES = {"Id": 1, "NumerOkresu": 1, "DataOd": "2026-09-01", "DataDo": "2027-01-31"}
DZIENNIK = {"slug": "jan_kowalski", "name": "Jan Kowalski"}


def TestOneInput(data: bytes) -> None:
    fdp = atheris.FuzzedDataProvider(data)
    cel = fdp.ConsumeIntInRange(0, 7)
    if cel == 7:
        url = fdp.ConsumeUnicode(80)
        try:
            wynik = gdansk.checked_url(url, gdansk.STUDENT_HOST)
        except (gdansk.GdanskError, ValueError):
            return
        # Przepuszczony adres musi prowadzić tylko do hosta ucznia GPE.
        if not wynik.startswith("https://" + gdansk.STUDENT_HOST):
            raise AssertionError(f"przepuszczony obcy adres: {url!r}")
        return
    # Dane przed try: błąd generatora nie może schować się w SEKCJA.
    a, b = wartosc(fdp), (obiekt(fdp) if cel == 2 else wartosc(fdp))
    try:
        if cel == 0:
            gdansk.grades(a, OKRES, DZIENNIK, DZIS)
        elif cel == 1:
            gdansk.timetable(a)
        elif cel == 2:
            gdansk.attendance(a, b)
        elif cel == 3:
            gdansk.statistics(a)
        elif cel == 4:
            gdansk.assignments(a, b)
        elif cel == 5:
            gdansk.plain(a)
        else:
            gdansk.iso_day(a)
            gdansk.clock_time(b)
    except SEKCJA:
        pass


if __name__ == "__main__":
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()
