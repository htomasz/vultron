const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// getGradeColor bez DOM: wystarczy klasa karty.
let Card;
vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../vultron/vultron-grades-card.js'), 'utf8'), {
  HTMLElement: class {},
  customElements: { define: (_, klass) => { Card = klass; }, get: () => undefined },
  document: {},
  window: {},
  console,
});
const color = (val) => Card.prototype.getGradeColor.call({}, val);

const BLUE = '#2196F3';
const GREEN = '#4CAF50';
const ORANGE = '#FF9800';
const RED = '#F44336';
const GREY = '#9E9E9E';
const DEFAULT = 'var(--primary-text-color)';

test('ocena procentowa jest niebieska', () => {
  for (const v of ['47%', '47 (%)', '47(%)', '47 ( % )', '100.5%', '12,5 %']) {
    assert.equal(color(v), BLUE, v);
  }
});

test('adnotacja procentowa nie zmienia koloru oceny', () => {
  assert.equal(color('3 (56%)'), ORANGE);
  assert.equal(color('3  ( 56,5 % )'), ORANGE);
  assert.equal(color('5+ (100%)'), GREEN);
  assert.equal(color('1 (12%)'), RED);
});

test('oceny bez procentów', () => {
  assert.equal(color('6'), GREEN);
  assert.equal(color('2-'), RED);
  assert.equal(color('NB'), GREY);
  assert.equal(color('np'), GREY);
  assert.equal(color(''), DEFAULT);
  assert.equal(color(null), DEFAULT);
});

test('długi tekst nie powoduje kwadratowego czasu wyrażeń regularnych', () => {
  const pad = ' '.repeat(50000);
  const start = Date.now();
  color(`1${pad}x`);
  color(`3${pad}(`);
  color('('.repeat(50000));
  // Przed poprawką ok. 8 s; po niej kilka ms. Duży zapas na wolny runner.
  assert.ok(Date.now() - start < 1000, 'getGradeColor za wolne dla długiego wejścia');
});

test('karta odtwarza oceny GPE z części i reaguje na zmiany bez zmiany encji głównej', () => {
  const raw = fs.readFileSync(path.join(__dirname, 'fixtures/gdansk/grade_pages.json'), 'utf8');
  const { root, readings } = JSON.parse(raw.replaceAll('<powtórz-ż>', 'ż'.repeat(JSON.parse(raw).repeat)));
  const states = Object.fromEntries(readings.map(({ entity, state, attrs }) => [entity, { state, attributes: attrs }]));
  const [first, last] = states[root.entity].attributes.page_entities;
  const card = new Card();
  card.setConfig({ entity: root.entity });
  card.content = {};
  card.renderHeader = () => {};
  const rendered = [];
  for (const mode of ['ByDate', 'BySubject', 'Final']) {
    card['render' + mode] = state => rendered.push(state);
  }

  const lastState = states[last];
  delete states[last];
  card.hass = { states };
  assert.ok(rendered[0].attributes.lista_przedmiotow[0].oceny.length < root.state);

  states[last] = lastState;
  card.hass = { states };
  const expected = { ...root.attrs, page_entities: [first, last] };
  assert.deepEqual(JSON.parse(JSON.stringify(rendered.at(-1).attributes)), expected);
  for (const mode of ['subject', 'final']) {
    card._sortMode = mode;
    card.hass = { states };
    assert.deepEqual(JSON.parse(JSON.stringify(rendered.at(-1).attributes)), expected);
  }

  states[root.entity] = { state: root.state, attributes: { ...expected,
    lista_przedmiotow: [], oceny_opisowe: [], page_entities: [first] } };
  card.hass = { states };
  assert.deepEqual(JSON.parse(JSON.stringify(rendered.at(-1).attributes.lista_przedmiotow)),
    JSON.parse(JSON.stringify(rendered[0].attributes.lista_przedmiotow)));

  const inline = { ...root.attrs, lista_przedmiotow: root.attrs.lista_przedmiotow.slice(1) };
  states[root.entity] = { state: 0, attributes: inline };
  card.hass = { states };
  assert.deepEqual(rendered.at(-1).attributes, inline);
});
