const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// Funkcja "Wykryj nowe oceny" z przepływu Node-RED, uruchomiona bez Node-RED.
const flow = JSON.parse(fs.readFileSync(path.join(__dirname, '../automation/node-red/oceny.json'), 'utf8'));
const func = flow.find((node) => node.type === 'function').func;

function run(oldState, newState, store = new Map()) {
  const context = { get: (key) => store.get(key), set: (key, value) => store.set(key, value) };
  const msg = { data: { old_state: oldState, new_state: newState } };
  const out = vm.runInNewContext(`(function (msg, context) {\n${func}\n})`, {})(msg, context);
  // JSON: tablice z vm mają inny prototyp niż w teście.
  return out ? JSON.parse(JSON.stringify(out[0].map((m) => m.payload))) : [];
}

const grade = (w, i) => ({ w, d: '01.10', i });
const full = (oceny, extra = {}) => ({
  entity_id: 'sensor.vultron_oceny_jan_kowalski_p1',
  attributes: { friendly_name: 'Oceny: Jan Kowalski (P1)', period_number: 1,
    lista_przedmiotow: [{ przedmiot: 'Matematyka', oceny }], ...extra },
});
const split = (nowe) => full([], {
  lista_przedmiotow: [], page_entities: ['sensor.vultron_oceny_jan_kowalski_p1_page_1'], nowe_oceny: nowe,
});

test('lista w jednej encji: nowa ocena jak dotąd', () => {
  const out = run(full([grade('5', 'Kartkówka')]), full([grade('5', 'Kartkówka'), grade('3', 'Test')]));
  assert.deepEqual(out.map((p) => p.title), ['Nowa ocena (Matematyka)']);
  assert.match(out[0].message, /\*\*3\*\*/);
});

test('lista w częściach: powiadomienie z nowe_oceny', () => {
  const out = run(split([]), split([{ przedmiot: 'Fizyka', ...grade('4', 'Sprawdzian'), wykryto: '2026-12-14T10:00:00' }]));
  assert.equal(out.length, 1);
  assert.equal(out[0].title, 'Nowa ocena (Fizyka)');
  assert.match(out[0].message, /\*\*4\*\*.*Fizyka/);
});

test('lista w częściach: bez poprzedniego stanu (restart) nic nie wysyła', () => {
  assert.deepEqual(run(null, split([{ przedmiot: 'Fizyka', ...grade('4', 'Sprawdzian') }])), []);
});

test('powrót z części do jednej encji nie zgłasza wszystkich ocen jako nowych', () => {
  const store = new Map();
  run(full([grade('5', 'Kartkówka')]), split([]), store);
  assert.deepEqual(run(split([]), full([grade('5', 'Kartkówka'), grade('3', 'Test')]), store), []);
  // Następna zmiana porównuje już z pełną listą.
  const out = run(full([grade('5', 'Kartkówka'), grade('3', 'Test')]),
    full([grade('5', 'Kartkówka'), grade('3', 'Test'), grade('1', 'Odpowiedź')]), store);
  assert.deepEqual(out.map((p) => p.message.match(/\*\*(.+?)\*\*/)[1]), ['1']);
});

test('GPE używa delty przy zmniejszeniu listy i w kolejnej aktualizacji inline', () => {
  const first = grade('5', 'Kartkówka');
  const added = grade('3', 'Test');
  const next = grade('1', 'Odpowiedź');
  const inline = full([first, added], { nowe_oceny: [{ przedmiot: 'Matematyka', ...added }] });
  const out = run(split([]), inline);
  assert.equal(out.length, 1);
  assert.match(out[0].message, /\*\*3\*\*/);
  assert.deepEqual(run(inline, inline), []);
  const after = run(inline, full([first, added, next], { nowe_oceny: [{ przedmiot: 'Matematyka', ...next }] }));
  assert.equal(after.length, 1);
  assert.match(after[0].message, /\*\*1\*\*/);
});

test('kolejne partie identycznych ocen mają oddzielne powiadomienia', () => {
  const mark = { przedmiot: 'Matematyka', ...grade('5', 'Kartkówka') };
  const old = { ...split([]), last_updated: '2026-12-14T10:00:00.000000+00:00' };
  const first = { ...split([{ ...mark, wykryto: '2026-12-14T10:01:00.000000' }]),
    last_updated: '2026-12-14T10:01:00.000001+00:00' };
  const second = { ...split([{ ...mark, wykryto: '2026-12-14T10:01:00.000001' }]),
    last_updated: '2026-12-14T10:01:00.000002+00:00' };
  const a = run(old, first);
  const b = run(first, second);
  assert.equal(a.length, 1);
  assert.equal(b.length, 1);
  assert.notEqual(a[0].notification_id, b[0].notification_id);
});
