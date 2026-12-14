const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { setImmediate: tick } = require('node:timers/promises');

// Minimalny DOM wystarczy: logika nowości jest w statycznej metodzie.
class Element {
  constructor() { this.nodes = new Map(); this.style = {}; this.dataset = {}; }
  set innerHTML(v) { this.html = String(v); }
  get innerHTML() { return this.html || ''; }
  set textContent(v) { this.text = String(v); }
  querySelector(sel) {
    if (!this.nodes.has(sel)) this.nodes.set(sel, new Element());
    return this.nodes.get(sel);
  }
  querySelectorAll() { return []; }
  addEventListener() {}
}

function load() {
  let Card;
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../vultron/vultron-daily-card.js'), 'utf8'), {
    HTMLElement: Element,
    customElements: { define: (_, klass) => { Card = klass; } },
    setTimeout: () => 0,
    clearTimeout() {},
  });
  return Card;
}

const Card = load();
const T0 = 1763500000; // sekundy, jak "lu" w historii HA
const uwaga = (id) => ({ id, data: '2026-11-19', tresc: 'x', autor: 'Jan Kowalski', kategoria: 'Zachowanie', typ: 'negatywna' });

test('pierwszy stan z danymi to punkt odniesienia, nie nowość', () => {
  const out = Card.nowosci('uwagi', [{ s: '1', a: { uwagi: [uwaga('1')] }, lu: T0 }]);
  assert.equal(out.length, 0);
});

test('nowy element dostaje czas stanu, w którym się pojawił', () => {
  const out = Card.nowosci('uwagi', [
    { s: '1', a: { uwagi: [uwaga('1')] }, lu: T0 },
    { s: '2', a: { uwagi: [uwaga('2'), uwaga('1')] }, lu: T0 + 60 },
  ]);
  assert.equal(out.length, 1);
  assert.equal(out[0].ts, (T0 + 60) * 1000);
  assert.equal(out[0].tekst, 'Uwaga');
});

test('restart HA (unavailable, potem ta sama lista) nie daje nowości', () => {
  const out = Card.nowosci('uwagi', [
    { s: 'unavailable', a: {}, lu: T0 - 10 },
    { s: '1', a: { uwagi: [uwaga('1')] }, lu: T0 },
    { s: 'unavailable', lu: T0 + 10 },
    { s: '1', a: { uwagi: [uwaga('1')] }, lu: T0 + 20 },
  ]);
  assert.equal(out.length, 0);
});

test('element, który zniknął z przyciętej listy i wrócił, nie jest nowy', () => {
  const out = Card.nowosci('uwagi', [
    { s: '2', a: { uwagi: [uwaga('1'), uwaga('2')] }, lu: T0 },
    { s: '2', a: { uwagi: [uwaga('1')] }, lu: T0 + 10 },
    { s: '2', a: { uwagi: [uwaga('1'), uwaga('2')] }, lu: T0 + 20 },
  ]);
  assert.equal(out.length, 0);
});

test('zmiana statusu przeczytania wiadomości nie jest nowością', () => {
  const m = (przeczytana) => ({ id: 'a1', data: '2026-11-19 08:00', nadawca: 'Jan Kowalski', temat: 'Wycieczka', tresc: '', przeczytana });
  const out = Card.nowosci('wiadomosci', [
    { s: '1', a: { wiadomosci: [m(false)] }, lu: T0 },
    { s: '0', a: { wiadomosci: [m(true)] }, lu: T0 + 10 },
  ]);
  assert.equal(out.length, 0);
});

test('oceny: nowa cząstkowa i proponowana, terminarz z terminem', () => {
  const przedmiot = (oceny, proponowana) => ({ lista_przedmiotow: [{ przedmiot: 'Fizyka', oceny, proponowana }] });
  const o1 = { w: '4', d: '18.11', i: 'Kartkówka: ruch' };
  const o2 = { w: '5', d: '19.11', i: 'Sprawdzian: siły' };
  const oc = Card.nowosci('oceny', [
    { s: '0', a: przedmiot([o1], null), lu: T0 },
    { s: '1', a: przedmiot([o1, o2], '5'), lu: T0 + 10 },
  ]);
  assert.deepEqual([...oc.map((z) => z.tekst)], ['Ocena 5 — Fizyka', 'Ocena proponowana 5 — Fizyka']);

  const t = { data: '2026-11-26', przedmiot: 'Matematyka', typ: 'Sprawdzian', opis: 'x', autor: 'Jan Kowalski' };
  const term = Card.nowosci('terminarz', [
    { s: '0', a: { lista: [] }, lu: T0 },
    { s: '1', a: { lista: [t] }, lu: T0 + 10 },
  ]);
  assert.equal(term[0].tekst, 'Sprawdzian — Matematyka');
  assert.equal(term[0].opis, 'na 2026-11-26');
});

test('karta pyta historię tylko o encje dziecka i renderuje nowości', async () => {
  const card = new Card();
  card.setConfig({ slug: 'jan_kowalski', days: 3 });
  let zapytanie;
  const states = {
    'sensor.vultron_uwagi_jan_kowalski': { last_updated: 'a' },
    'sensor.vultron_oceny_jan_kowalski_p1': { last_updated: 'b' },
    'sensor.vultron_uwagi_anna_kowalska': { last_updated: 'c' },
  };
  const teraz = Math.floor(Date.now() / 1000);
  const hass = {
    states,
    callWS: async (msg) => {
      zapytanie = msg;
      return { 'sensor.vultron_uwagi_jan_kowalski': [
        { s: '1', a: { uwagi: [uwaga('1')] }, lu: teraz - 120 },
        { s: '2', a: { uwagi: [uwaga('2'), uwaga('1')] }, lu: teraz - 60 },
      ] };
    },
  };
  card.hass = hass;
  await tick();
  assert.deepEqual([...zapytanie.entity_ids], ['sensor.vultron_uwagi_jan_kowalski', 'sensor.vultron_oceny_jan_kowalski_p1']);
  assert.equal(zapytanie.no_attributes, false);
  assert.equal(zapytanie.significant_changes_only, false);
  assert.ok(card._body.innerHTML.includes('Uwaga'));
  assert.ok(card._body.innerHTML.includes('Zachowanie'));
  // Oceny bez historii (np. wykluczone z recordera): karta mówi to wprost.
  assert.ok(card._body.innerHTML.includes('Bez historii HA (recorder): oceny'));
});

test('GPE: wiadomości bez id liczone osobno', () => {
  const m = (temat) => ({ data: '2026-11-19 08:00', nadawca: 'Jan Kowalski', temat, tresc: '', przeczytana: false });
  const out = Card.nowosci('wiadomosci', [
    { s: '0', a: { wiadomosci: [] }, lu: T0 },
    { s: '2', a: { wiadomosci: [m('A'), m('B')] }, lu: T0 + 10 },
  ]);
  assert.equal(out.length, 2);
});

test('GPE: wiadomość przechodząca do innej części skrzynki nie jest nowa', () => {
  const m = (temat) => ({ data: '2026-11-19 08:00', nadawca: 'Jan Kowalski', temat });
  const glowna = [
    { s: '1', a: { wiadomosci: [m('A')] }, lu: T0 },
    { s: '1', a: { wiadomosci: [m('C')] }, lu: T0 + 20 },
  ];
  const czesc2 = [
    { s: '1', a: { wiadomosci: [m('B')] }, lu: T0 },
    { s: '1', a: { wiadomosci: [m('A'), m('B')] }, lu: T0 + 20 },
  ];
  const out = Card.nowosci('wiadomosci', glowna, czesc2);
  assert.equal(out.length, 1);
  assert.equal(out[0].opis, 'C');
});

test('GPE: nowe osiągnięcie na górze listy (id = numer) to jedna nowość', () => {
  const out = Card.nowosci('osiagniecia', [
    { s: '1', a: { osiagniecia: [{ id: 1, tresc: 'Konkurs A' }] }, lu: T0 },
    { s: '2', a: { osiagniecia: [{ id: 1, tresc: 'Konkurs B' }, { id: 2, tresc: 'Konkurs A' }] }, lu: T0 + 10 },
  ]);
  assert.equal(out.length, 1);
  assert.equal(out[0].opis, 'Konkurs B');
});

test('szczegóły z najnowszego stanu, czas z pierwszego pojawienia się', () => {
  const t = (opis) => ({ data: '2026-11-26', przedmiot: 'Matematyka', typ: 'Zadanie domowe', opis, autor: 'Jan Kowalski' });
  const out = Card.nowosci('terminarz', [
    { s: '0', a: { lista: [] }, lu: T0 },
    { s: '1', a: { lista: [t('str. 10')] }, lu: T0 + 10 },
    { s: '1', a: { lista: [t('str. 10-12')] }, lu: T0 + 20 },
  ]);
  assert.equal(out.length, 1);
  assert.equal(out[0].ts, (T0 + 10) * 1000);
  assert.equal(out[0].dane.opis, 'str. 10-12');
});

test('okno szczegółów: zadanie domowe jak w karcie terminarza', () => {
  const card = new Card();
  card.setConfig({ slug: 'jan_kowalski' });
  card.hass = { states: {} };
  const [z] = Card.nowosci('terminarz', [
    { s: '0', a: { lista: [] }, lu: T0 },
    { s: '1', a: { lista: [{ data: '2026-11-26', przedmiot: 'Matematyka', typ: 'Zadanie domowe', opis: 'str. 10', autor: 'Jan Kowalski' }] }, lu: T0 + 10 },
  ]);
  card._pokaz(z);
  assert.equal(card.querySelector('#vd-m-tytul').text, 'Zadanie domowe — Matematyka');
  assert.equal(card.querySelector('#vd-m-pod').text, 'Termin: 2026-11-26 | Nauczyciel: Jan Kowalski');
  assert.equal(card.querySelector('#vd-m-tresc').text, 'str. 10');
  assert.equal(card.querySelector('#vd-m').style.display, 'flex');
});

test('okno szczegółów: treść przeczytanej wiadomości na żądanie (otworz:id:nonce)', async () => {
  const card = new Card();
  card.setConfig({ slug: 'jan_kowalski' });
  const wyslane = [];
  const states = { 'input_text.vultron_zadanie': { state: '' } };
  const hass = { states, callService: async (dom, usl, dane) => { wyslane.push([dom, usl, dane]); } };
  card.hass = hass;
  card._pokaz({ typ: 'wiadomosci', tekst: 'x', dane: { id: 'abc123', temat: 'Wycieczka', nadawca: 'Jan Kowalski', data: '2026-11-19 08:00', tresc: '' } });
  assert.equal(card.querySelector('#vd-m-tytul').text, 'Wycieczka');
  assert.equal(card.querySelector('#vd-m-tresc').text, 'Wczytywanie treści…');
  assert.equal(wyslane.length, 1);
  assert.equal(wyslane[0][0], 'input_text');
  const [, id, nonce] = wyslane[0][2].value.split(':');
  assert.equal(id, 'abc123');
  // Odpowiedź z innym nonce jest ignorowana, z właściwym trafia do okna.
  states['sensor.vultron_wiadomosc_otwarta'] = { attributes: { nonce: 'inny', blad: true } };
  card.hass = hass;
  assert.equal(card.querySelector('#vd-m-tresc').text, 'Wczytywanie treści…');
  states['sensor.vultron_wiadomosc_otwarta'] = { attributes: { nonce, blad: true } };
  card.hass = hass;
  assert.equal(card.querySelector('#vd-m-tresc').text, 'Nie ma tej wiadomości w bazie Vultrona.');
});

test('karta liczy części skrzynki GPE razem z główną encją', async () => {
  const card = new Card();
  card.setConfig({ slug: 'jan_kowalski' });
  let zapytanie;
  card.hass = {
    states: {
      'sensor.vultron_wiadomosci_jan_kowalski': { last_updated: 'a', attributes: { page_entities: ['sensor.vultron_wiadomosci_jan_kowalski_page_2'] } },
      'sensor.vultron_wiadomosci_jan_kowalski_page_2': { last_updated: 'b', attributes: {} },
    },
    callWS: async (msg) => { zapytanie = msg; return {}; },
  };
  await tick();
  assert.deepEqual([...zapytanie.entity_ids], ['sensor.vultron_wiadomosci_jan_kowalski', 'sensor.vultron_wiadomosci_jan_kowalski_page_2']);
});

test('frekwencja: spóźnienie i zmiana kategorii to nowości, obecność nie', () => {
  const w = (t, k) => ({ d: '2026-11-30', t, k });
  const out = Card.nowosci('frekwencja', [
    { s: '0', a: { wpisy: [w('08:00', 1)] }, lu: T0 },
    { s: '0', a: { wpisy: [w('08:00', 1), w('08:55', 4), w('09:50', 1)] }, lu: T0 + 10 },
    { s: '0', a: { wpisy: [w('08:00', 1), w('08:55', 5), w('09:50', 1)] }, lu: T0 + 20 },
  ]);
  assert.deepEqual([...out.map((z) => z.tekst)], ['Spóźnienie — 08:55', 'Spóźnienie uspraw. — 08:55']);
  assert.equal(out[0].opis, '2026-11-30');
});

test('frekwencja GPE: przedmiot w opisie', () => {
  const out = Card.nowosci('frekwencja', [
    { s: '0', a: { wpisy: [] }, lu: T0 },
    { s: '1', a: { wpisy: [{ d: '2026-11-30', t: '08:00', k: 2, p: 'Fizyka' }] }, lu: T0 + 10 },
  ]);
  assert.equal(out[0].tekst, 'Nieobecność — 08:00');
  assert.equal(out[0].opis, '2026-11-30, Fizyka');
});

test('frekwencja: każda kategoria poza obecnością, nieznany kod też', () => {
  const w = (t, k) => ({ d: '2026-11-30', t, k });
  const out = Card.nowosci('frekwencja', [
    { s: '0', a: { wpisy: [] }, lu: T0 },
    { s: '1', a: { wpisy: [w('08:00', 1), w('08:55', 0), w('09:50', 2), w('10:45', 3), w('11:40', 6), w('12:35', 7), w('13:30', 9)] }, lu: T0 + 10 },
  ]);
  assert.deepEqual([...out.map((z) => z.tekst)], [
    'Nieobecność — 09:50', 'Nieobecność uspraw. — 10:45', 'Nieobecność szkolna — 11:40',
    'Zwolnienie — 12:35', 'Frekwencja (kod 9) — 13:30',
  ]);
});

test('GPE: karta pyta tylko o aktualne części ocen danego dziecka', () => {
  const card = new Card();
  card.setConfig({ slug: 'test' });
  const root = 'sensor.vultron_oceny_test_p1';
  const page = root + '_page_1';
  const retired = root + '_page_2';
  const states = {
    [root]: { attributes: { page_entities: [page, retired] } },
    [page]: { attributes: { parent_entity: root } },
    [retired]: { attributes: { parent_entity: root } },
    'sensor.vultron_oceny_inny_p1': { attributes: {} },
  };
  assert.deepEqual(Array.from(card._encje({ states }), ([id]) => id), [root, page, retired]);
  states[root].attributes.page_entities.pop();
  assert.deepEqual(Array.from(card._encje({ states }), ([id]) => id), [root, page]);
});

test('GPE: pierwsza nowa ocena w nowej części zachowuje czas, przeniesiona nie jest nowością', () => {
  const parent = 'sensor.vultron_oceny_test_p1';
  const oceny = (...wpisy) => [{ przedmiot: 'Fizyka', oceny: wpisy.map(w => ({ w })) }];
  const root = [
    { s: '1', a: { student_slug: 'test', period_number: 1, lista_przedmiotow: oceny('4') }, lu: T0 },
    { s: '2', a: { student_slug: 'test', period_number: 1, lista_przedmiotow: [] }, lu: T0 + 11 },
  ];
  const page = [
    { s: '1', a: { parent_entity: parent, lista_przedmiotow: oceny('4', '5') }, lu: T0 + 10 },
  ];
  const out = Card.nowosci('oceny', root, page);
  assert.equal(out.length, 1);
  assert.equal(out[0].dane.w, '5');
  assert.equal(out[0].ts, (T0 + 10) * 1000);
  assert.equal(Card.nowosci('oceny', root.slice(1), page).length, 0);
});

test('GPE: po powrocie do jednej encji historia części zapobiega powtórnym powiadomieniom', async () => {
  const card = new Card();
  card.setConfig({ slug: 'test', days: 3 });
  const root = 'sensor.vultron_oceny_test_p1';
  const page = root + '_page_1';
  const teraz = Math.floor(Date.now() / 1000);
  const a = { student_slug: 'test', period_number: 1 };
  const oceny = (...wpisy) => [{ przedmiot: 'Fizyka', oceny: wpisy.map(w => ({ w })) }];
  const historia = {
    [root]: [
      { s: '1', a: { ...a, page_entities: [page], lista_przedmiotow: [] }, lu: teraz - 120 },
      { s: '2', a: { ...a, lista_przedmiotow: oceny('4', '5') }, lu: teraz - 60 },
    ],
    [page]: [{ s: '1', a: { parent_entity: root, lista_przedmiotow: oceny('4') }, lu: teraz - 121 }],
  };
  const zapytania = [];
  card.hass = {
    states: { [root]: { attributes: a, last_updated: 'now' } },
    callWS: async ({ entity_ids }) => {
      zapytania.push([...entity_ids]);
      return Object.fromEntries(entity_ids.map(id => [id, historia[id]]));
    },
  };
  await tick();
  assert.deepEqual(zapytania, [[root], [page]]);
  assert.deepEqual(Array.from(card._zdarzenia, z => z.dane.w), ['5']);
});
