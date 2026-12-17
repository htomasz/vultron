"""Generator danych w kształcie odpowiedzi JSON z API (dla harnessów atheris).

Klucze ze słownika pól GPE i API mobilnego, żeby fuzzer szybciej trafiał w
gałęzie parserów. Same dane syntetyczne, bez prawdziwych odpowiedzi.
"""

KLUCZE = [
    "Oceny", "OcenyCzastkowe", "DataOceny", "Wpis", "NazwaKolumny", "Przedmiot", "Srednia",
    "IsSrednia", "Headers", "Rows", "Text", "Distinction", "Description", "Tooltip", "field1",
    "field2", "Additionals", "Header", "Descriptions", "Frekwencje", "Data", "IdPoraLekcji",
    "IdKategoria", "poryLekcji", "Id", "Poczatek", "Statystyki", "NazwaTypuFrekwencji", "okresy",
    "miesiace", "miesiac", "wartosc", "kategoriaFrekwencji", "SprawdzianyGroupedByDayList",
    "Sprawdziany", "Homework", "Opis", "TimeLimit", "Date", "Rodzaj", "Substitution", "TimeSlot",
    "Start", "End", "DateAt", "ChangeDateAt", "ClassAbsence", "Subject", "Name", "Room", "Code",
    "TeacherPrimary", "Surname", "DisplayName", "Column", "ModifiedAt", "CreatedAt", "Weight",
    "ContentRaw", "Content", "Entry_1", "Entry_2", "Average", "Periods", "Current", "Level",
    "Number", "Category", "Points", "ValidAt", "Creator", "Success", "IsConsentAccepted", "Tokens",
]
TEKSTY = [
    "2026-09-07", "2026-13-45", "31.02.2026", "7.9.2026", "2026-09-07T08:00:00",
    "0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59Z", "08:00", "<b>1.9.2026</b>",
    "<div><span>Matematyka</span><span>12</span><span>Jan Kowalski</span></div>",
    "1\n08:00\n08:45", "\ud83d", "", " ",
]


def wartosc(fdp, glebokosc: int = 0):
    """Jedna wartość JSON; zagnieżdżenie ograniczone do 5 poziomów."""
    typ = fdp.ConsumeIntInRange(0, 7 if glebokosc < 5 else 5)
    if typ == 0:
        return None
    if typ == 1:
        return fdp.ConsumeBool()
    if typ == 2:
        return fdp.ConsumeIntInRange(-5, 100)
    if typ == 3:
        return fdp.ConsumeFloat()
    if typ == 4:
        return fdp.ConsumeUnicode(fdp.ConsumeIntInRange(0, 64))
    if typ == 5:
        return fdp.PickValueInList(TEKSTY)
    if typ == 6:
        return [wartosc(fdp, glebokosc + 1) for _ in range(fdp.ConsumeIntInRange(0, 4))]
    obiekt = {}
    for _ in range(fdp.ConsumeIntInRange(0, 6)):
        klucz = fdp.PickValueInList(KLUCZE) if fdp.ConsumeBool() else fdp.ConsumeUnicode(4)
        obiekt[klucz] = wartosc(fdp, glebokosc + 1)
    return obiekt


def obiekt(fdp) -> dict:
    v = wartosc(fdp, 4)  # 4: od razu słownik albo prosta wartość
    return v if isinstance(v, dict) else {}


def rekordy(fdp) -> list[dict]:
    """Lista rekordów jak z hebe.get_all (zawsze słowniki)."""
    return [obiekt(fdp) for _ in range(fdp.ConsumeIntInRange(0, 4))]
