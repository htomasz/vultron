"""Fuzzing przetwarzania odpowiedzi API mobilnego (hebe.py, hebe_web.py).

Funkcje *_web i daty nie mogą rzucać nic: PupilBridge.respond() łapie tylko
HebeError. /api/ap i JWT: tylko ApError. check_rest_url: podpisane żądanie
może iść wyłącznie po https do *.vulcan.net.pl.
"""
import sys
from pathlib import Path
from urllib.parse import urlsplit

import atheris

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vultron"))

with atheris.instrument_imports():
    import hebe
    import hebe_web
    from _dane import obiekt, rekordy, wartosc


def TestOneInput(data: bytes) -> None:
    fdp = atheris.FuzzedDataProvider(data)
    cel = fdp.ConsumeIntInRange(0, 6)
    if cel == 0:
        hebe.local_date(wartosc(fdp))
        hebe.api_date(wartosc(fdp))
    elif cel == 1:
        hebe_web.lesson_web(obiekt(fdp))
    elif cel == 2:
        hebe_web.grades_web(rekordy(fdp), rekordy(fdp), rekordy(fdp))
    elif cel == 3:
        hebe_web.periods_web(obiekt(fdp))
    elif cel == 4:
        try:
            hebe.parse_ap(fdp.ConsumeUnicode(200))
        except hebe.ApError:
            pass
        hebe.ap_summary(fdp.ConsumeUnicode(200))
    elif cel == 5:
        try:
            hebe.jwt_claims(fdp.ConsumeUnicode(120))
        except hebe.ApError:
            pass
    else:
        url = fdp.ConsumeUnicode(80)
        try:
            wynik = hebe.check_rest_url(url)
        except (hebe.HebeError, ValueError):
            return
        p = urlsplit(wynik)
        if p.scheme != "https" or not (p.hostname or "").endswith(".vulcan.net.pl"):
            raise AssertionError(f"przepuszczony obcy adres: {url!r}")


if __name__ == "__main__":
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()
