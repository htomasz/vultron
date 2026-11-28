"""run_diary_auth na atrapie przeglądarki (bez Chromium, bez sieci).

Atrapa przechodzi ścieżkę: strona logowania z banerem ciasteczek, kafelek
dziennika (sesja już zalogowana, bez formularza), /api/Context i wiadomości.
Okresy klasyfikacyjne idą przez atrapę klienta httpx.
"""
import json
import os
import stat
from types import SimpleNamespace

import httpx
import pytest

import edu_auth

TILE = "https://uczen.eduvulcan.pl/miasto/App"
PUPILS = [{"key": "k1", "uczen": "Jan Kowalski", "idDziennik": 1, "globalKeySkrzynka": "g1"},
          {"key": "k2", "uczen": "Anna Kowalska", "idDziennik": 2, "globalKeySkrzynka": "g2"}]
OKRESY = [{"id": 7, "dataOd": "2026-09-01T00:00:00", "dataDo": "2027-08-31T23:59:59"}]


class _El:
    def __init__(self, href=None):
        self.href = href

    def get_attribute(self, name):
        return {"href": self.href, "id": "respect-privacy-frame", "title": "x"}.get(name)

    def is_displayed(self):
        return True

    def is_enabled(self):
        return True


class _Driver:
    def __init__(self, context):
        self.current_url = ""
        self.page_source = "<html>zalogowany</html>"   # bez pola UserName: sesja SSO
        self.context = context
        self.service = None
        self.switch_to = SimpleNamespace(frame=lambda f: None, default_content=lambda: None)

    def get(self, url):
        self.current_url = url

    def find_elements(self, by, selector):
        if selector == "iframe":
            return [_El()]
        if "panel-access__profile" in selector:
            return [_El(TILE)]
        return []

    def find_element(self, by, selector):
        return _El()

    def execute_script(self, script, *args):
        if "innerText" in script:
            return self.context
        return None

    def get_cookies(self):
        return [{"name": "sesja", "value": "x"}]

    def quit(self):
        pass


class _Res:
    def __init__(self, data=None, status=200, raw=None):
        self.status_code, self.data, self.raw = status, data, raw

    def json(self):
        if self.raw is not None:
            return json.loads(self.raw)
        return self.data


@pytest.fixture
def public(tmp_path_factory):
    """Publiczny katalog /local/ ze zrzutem błędu ze starszej wersji."""
    d = tmp_path_factory.mktemp("www")
    (d / "vultron_auth_error_stary.png").write_bytes(b"png")
    (d / "vultron-card.js").write_text("karta", encoding="utf-8")
    return d


@pytest.fixture
def login(monkeypatch, tmp_path, public):
    def run(context, okresy_by_key):
        class _Session:
            def __init__(self, **kwargs):
                self.cookies = httpx.Cookies()

            def get(self, url, params=None):
                return okresy_by_key[params["key"]]

            def close(self):
                pass

        driver = _Driver(context)
        monkeypatch.setattr(edu_auth, "httpx", SimpleNamespace(Client=_Session, Cookies=httpx.Cookies))
        monkeypatch.setattr(edu_auth, "_get_driver", lambda: driver)
        monkeypatch.setattr(edu_auth, "_hard_kill_service", lambda service: None)
        monkeypatch.setattr(edu_auth, "CONFIG", {"username": "test@example.com", "password": "x"})
        monkeypatch.setattr(edu_auth, "MOBILE_API", False)
        monkeypatch.setattr(edu_auth, "VUL_PKL", str(tmp_path / "vul.pkl"))
        monkeypatch.setattr(edu_auth.time, "sleep", lambda s: None)
        monkeypatch.setattr(edu_auth, "PUBLIC_SCREENSHOT_DIR", str(public))
        return edu_auth.run_diary_auth()
    return run


def test_login_ok_and_session_file_private(login):
    students, kids, cookies = login(json.dumps({"uczniowie": PUPILS}),
                                    {"k1": _Res(OKRESY), "k2": _Res(OKRESY)})
    assert [s["uczen"] for s in students] == ["Jan Kowalski", "Anna Kowalska"]
    assert kids == [] and cookies
    path = edu_auth.VUL_PKL
    # Ciasteczka sesji: plik tylko dla właściciela, bez pozostawionych plików tymczasowych.
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    with open(path, encoding="utf-8") as f:
        assert json.load(f)["students"][0]["key"] == "k1"
    assert sorted(os.listdir(os.path.dirname(path))) == ["vul.pkl"]


@pytest.mark.parametrize("bad", [_Res(raw="<html>przerwa techniczna</html>"), _Res({"blad": 1}),
                                 _Res([]), _Res(None)])
def test_bad_periods_of_one_pupil_do_not_break_login(login, bad):
    # Wcześniej: res.json() bez try -> wyjątek -> run_diary_auth zwracał None dla
    # wszystkich dzieci (cykl "logowanie nieudane", backoff, Chromium co cykl).
    students, _, cookies = login(json.dumps({"uczniowie": PUPILS}), {"k1": bad, "k2": _Res(OKRESY)})
    assert [s["uczen"] for s in students] == ["Anna Kowalska"]
    assert cookies


@pytest.mark.parametrize("context, expected", [
    ("[]", None), ("null", None), (json.dumps({"uczniowie": "x"}), None),
    (json.dumps({"uczniowie": ["x", None, *PUPILS[1:]]}), ["Anna Kowalska"]),
])
def test_bad_context_shape_does_not_crash(login, context, expected):
    # Kontekst nie-obiektem albo bez listy uczniów: logowanie nieudane jak przy
    # nie-JSON (ponowienie w następnym cyklu), bez AttributeError. Zły wpis
    # ucznia: pomijany, reszta zostaje.
    students, _, _ = login(context, {"k2": _Res(OKRESY)})
    assert (None if students is None else [s["uczen"] for s in students]) == expected


def test_login_removes_old_public_screenshots(login, public):
    login(json.dumps({"uczniowie": PUPILS}), {"k1": _Res(OKRESY), "k2": _Res(OKRESY)})
    assert sorted(os.listdir(public)) == ["vultron-card.js"]   # karty zostają


class _ShotDriver:
    def save_screenshot(self, path):
        with open(path, "wb") as f:   # jak Selenium: plik z domyślnymi prawami
            f.write(b"png")
        os.chmod(path, 0o644)
        return True


@pytest.mark.parametrize("is_addon, expected", [(True, "/config/vultron"), (False, "/data/zrzuty")])
def test_screenshot_dir_is_never_public(monkeypatch, is_addon, expected):
    monkeypatch.setattr(edu_auth, "IS_ADDON", is_addon)
    assert edu_auth._screenshot_dir() == expected
    assert "/www" not in expected


def test_error_screenshot_private_and_single(monkeypatch, tmp_path):
    d = tmp_path / "zrzuty"
    monkeypatch.setattr(edu_auth, "_screenshot_dir", lambda: str(d))
    first = edu_auth._save_error_screenshot(_ShotDriver())
    second = edu_auth._save_error_screenshot(_ShotDriver())
    assert os.listdir(d) == [os.path.basename(second)] and first != second   # stary usunięty
    assert stat.S_IMODE(os.stat(second).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    assert "/local/" not in second


def test_error_screenshot_failure_never_raises(monkeypatch):
    monkeypatch.setattr(edu_auth, "_screenshot_dir", lambda: "/proc/nie/da/sie")
    assert edu_auth._save_error_screenshot(_ShotDriver()) == "(nie udało się zapisać zrzutu)"
