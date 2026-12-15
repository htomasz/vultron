# Jak pomóc przy Vultronie 🦅

Cześć! Skoro tu jesteś, to albo coś się zepsuło, albo masz pomysł, albo eduVULCAN znowu coś zmienił
i nie mógł się powstrzymać. W każdym przypadku: dzięki, że wpadłeś.

## Kto tu siedzi

| Kto | Czym się zajmuje |
|---|---|
| [@htomasz](https://github.com/htomasz) | Autor i opiekun. Dodatek, karty, wydania, łatanie po każdej „drobnej zmianie” w eduVULCAN. |
| [@KamillJot](https://github.com/KamillJot) | Dostawca GPE Gdańsk (`gdansk.py`) i karty wiadomości z nim zgodne. |
| [@xtronets](https://github.com/xtronets) | Waga oceny cząstkowej w sensorze ocen (#106), opcja `lovelace_cards`, czyli tylko wybrane karty w dashboardzie (#107). |
| [@keysim86](https://github.com/keysim86) | `mwc-button` → `ha-button`, zanim HA wyrzucił stare przyciski z frontendu (#108). |
| [@imbaczek](https://github.com/imbaczek) | GPE Gdańsk: duże listy ocen dzielone na części (#119), treść wiadomości w karcie (#120), niezawodne powiadomienia o nowych ocenach (#122). |
| Dependabot 🤖 | Co tydzień podbija wersje zależności. Nie pije kawy, nie narzeka. |

Twoje nazwisko może być następne.

## Zgłaszasz błąd?

Otwórz [issue](https://github.com/htomasz/vultron/issues) i dołącz:

- wersję Vultrona i gdzie działa (HAOS / osobny Docker, sprzęt),
- dziennik: **eduVULCAN** czy **GPE Gdańsk**,
- logi z zakładki **Logi** dodatku (Docker: `docker compose logs`),
- co miało się stać, a co się stało.

Im więcej konkretów, tym szybciej naprawa. „Nie działa” to też opis, ale słaby.

## 🔒 Najpierw bezpieczeństwo, potem reszta

Vultron dotyka danych Twoich dzieci i Twojego konta. Zanim cokolwiek wkleisz publicznie:

- **Nigdy** nie wklejaj loginu, hasła, cookies, tokenów, nagłówków `Authorization`.
- **Nigdy** nie dołączaj plików `vultron.db`, `vul.pkl`, `hebe_device.json` ani zawartości `/data`.
- Zamaż imiona, nazwiska, oceny, uwagi i treść wiadomości w logach i na zrzutach ekranu.
- Znalazłeś lukę bezpieczeństwa? **Nie** zakładaj issue. Zgłoś ją prywatnie, opis jest w [SECURITY.md](SECURITY.md).

## Chcesz coś poprawić w kodzie?

1. Zrób forka i gałąź, np. `fix/plan-lekcji` albo `feat/nowa-karta`.
2. Zmieniaj tylko to, czego dotyczy poprawka. Mniejszy PR to szybszy review.
   Nowa funkcja przychodzi z testami, a poprawka błędu z testem, który go odtwarza (bez poprawki nie przechodzi).
3. Uruchom testy (te same co w CI). Testy Pythona potrzebują testowego `/data/options.json` (tak jak w CI). Bez niego testy z
   `test_vultron_core.py` są **pomijane**, a nie oznaczane jako błąd. Nie nadpisuj prawdziwej konfiguracji.

   ```bash
   pip install --require-hashes -r vultron/requirements.txt -r .github/requirements/tests.txt
   test -e /data/options.json || { sudo mkdir -p /data && sudo chown "$USER" /data && \
     printf '%s' '{"username":"test@example.com","password":"x","log_level":"info"}' > /data/options.json; }
   python -m pytest -q tests
   node --test tests/*.cjs
   ```

4. Otwórz Pull Request do `main` i opisz, **co** zmieniasz i **dlaczego**.
5. CI musi być zielone. Skanów jest sporo (CodeQL, Semgrep, Bandit, Trivy, Gitleaks, zizmor…),
   więc jeśli coś zaświeci na czerwono, to raczej nie złośliwość, tylko troska.

Wersje i wydania robi opiekun, więc w PR nie zmieniaj numeru wersji.

### Wydanie (opiekun)

1. Podbij wersję w trzech miejscach: `vultron/config.yaml`, `io.hass.version` w `vultron/Dockerfile`,
   `**Wersja:**` w `README.md`. `release.yml` przerwie wydanie, jeśli się różnią.
   W `vultron/CHANGELOG.md` dodaj sekcję z nagłówkiem `## **X.Y.Z - Nazwa** — RRRR-MM-DD`.
   Jej treść trafia do opisu GitHub Release; bez niej opis wygeneruje GitHub.
2. **Najpierw obraz, potem `main`.** Dodatek HA pobiera gotowy obraz `ghcr.io/htomasz/vultron:X.Y.Z`
   (`image:` w `config.yaml`), a sklep HA widzi nową wersję, gdy tylko `config.yaml` trafi na `main`.
   Bez obrazu w GHCR aktualizacja kończy się błędem „unknown error” (tak padło 7.1.9). Dlatego:
   `git push origin HEAD:release/X.Y.Z` uruchamia **Build image**: obraz dla amd64 i aarch64,
   podpis, skan Trivy i test startu.
3. Poczekaj, aż **Build image** na `release/X.Y.Z` skończy się na zielono. Dopiero wtedy `git push`
   na `main` **tego samego commita** (fast-forward): Build image na `main` znajdzie gotowy obraz
   (`src-<hash>`) i tylko powtórzy test startu. Potem tag `X.Y.Z` na `main` i `git push origin X.Y.Z`.
   Tag wypchnięty od razu nie psuje wydania, ale obraz z wydania może wtedy ominąć test startu.
   **Release** czeka na CI z pushu na `main`
   dla commita z taga (bez Build image) i przerywa wydanie, jeśli coś jest czerwone, anulowane albo
   tag nie wskazuje ostatniego commita pushu. Potem publikuje zip z podpisem i ustawia
   obraz `:latest` (gotowy z kroku 2 albo zbudowany na miejscu).
4. Starych tagów obrazu w GHCR nie kasuj: przywrócenie kopii zapasowej HA pobiera obraz swojej wersji.

## Gdzie co leży

| Plik / katalog | Co to jest |
|---|---|
| `vultron/vultron.py` | Start dodatku, konfiguracja, baza, publikacja encji w HA, wybór dostawcy. Kod, który wykonuje też GPE, jest zamrożony (`tests/test_gpe_frozen.py`); zmiana tylko świadomie, z `python tests/test_gpe_frozen.py --update`. |
| `vultron/edu_*.py` | eduVULCAN: `edu_loop` (pętla), `edu_auth` (logowanie, 2FA, sesja), `edu_school`, `edu_preschool`, `edu_messages`, `edu_mobile`, wspólne `edu_util`, `edu_db`, `edu_api`. Nie importują `vultron`; zależności dostają przez `init()` z `vultron._edu_bind()`. |
| `vultron/gdansk.py` | Dostawca GPE Gdańsk, osobna ścieżka logowania. |
| `vultron/hebe.py` | Klient API mobilnego eduVULCAN (opcja `mobile_api`): klucz urządzenia, podpis, rejestracja, konta. |
| `vultron/hebe_web.py` | Most: dane z API mobilnego w formacie odpowiedzi stron WWW dla istniejących fetcherów. |
| `vultron/vultron-*.js` | Karty Lovelace. |
| `vultron/Dockerfile` | Obraz na przypiętym Alpine (wersja + digest). Podbija go Dependabot. |
| `vultron/requirements.in` / `requirements.txt` | Zależności Pythona: `.in` to lista główna, `.txt` pełna lista z hashami (generowana z `.in`). |
| `tests/` | Testy Pythona i kart. Lokalnie wszystko jak w CI: `scripts/ci-local.sh`. |

## Zasady, których się trzymamy

- **Dane z API to niezaufany input.** W kartach wszystko, co przychodzi z dziennika, trafia na stronę
  przez `textContent` albo przez `_esc()` przed wstawieniem do HTML. Pilnują tego testy w `tests/*.cjs`.
- **Żadnych sekretów w kodzie.** Gitleaks i tak je znajdzie, a potem będzie niezręcznie.
- **Akcje w workflowach przypinamy do SHA**, nie do tagu (`uses: owner/action@<sha> # vX.Y.Z`).
- **Komentarze piszemy po polsku**, a kod jest prosty: lepiej 50 czytelnych linii niż 200 sprytnych.

## Na koniec

Każda pomoc się liczy: poprawiona literówka, lepszy opis w README, zgłoszony błąd z porządnymi logami.
Bądźmy dla siebie mili, szczegóły są w [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

Dzięki! 🙌
