/* Opening hours in Dutch time, near-me arrival checks, display names and one price format. */
const test = require('node:test');
const assert = require('node:assert/strict');
const hours = require('../scripts/budfinder-hours.js');
const data = require('../scripts/budfinder-data.js');

// 23 November 2026 is a Monday; the Netherlands is on UTC+1 in winter.
const at = (utc) => new Date(utc);
const week = ['10:00–01:00', '10:00–01:00', '10:00–01:00', '10:00–01:00', '10:00–01:00', '10:00–01:00', '12:00–23:00'];

test('open, closing soon and closed follow Dutch time, including hours past midnight', () => {
  assert.equal(hours.status(week, at('2026-11-23T08:00:00Z')).label, 'Closed · opens 10:00');
  assert.equal(hours.status(week, at('2026-11-23T12:00:00Z')).label, 'Open until 01:00');
  assert.equal(hours.status(week, at('2026-11-23T23:30:00Z')).label, 'Closing soon · 01:00');
  // 00:30 on Tuesday is still Monday's opening.
  assert.equal(hours.status(week, at('2026-11-23T23:30:00Z')).state, 'closing');
  assert.equal(hours.status(week, at('2026-11-24T00:30:00Z')).label, 'Closed · opens 10:00');
  // Sunday closes at 23:00; Monday opens at 10:00 the next day.
  assert.equal(hours.status(week, at('2026-11-29T22:30:00Z')).label, 'Closed · opens tomorrow 10:00');
});

test('near me checks the time you would arrive', () => {
  const late = hours.status(week, at('2026-11-23T23:30:00Z'), { travelMinutes: 40 });
  assert.equal(late.label, "Closes 01:00, before you'd get there");
  assert.ok(late.rank > hours.status(week, at('2026-11-23T12:00:00Z')).rank, 'a shop that will be shut ranks after an open one');
  const early = hours.status(week, at('2026-11-23T08:30:00Z'), { travelMinutes: 40 });
  assert.equal(early.state, 'open', 'a shop that opens before you get there counts as open');
  assert.equal(hours.status(null).state, 'unknown');
  assert.equal(hours.status(null).rank, 1, 'unknown hours sit between open and closed');
});

test('weekly hours collapse into short groups', () => {
  assert.equal(hours.summaryText(Array(7).fill('07:00–01:00')), 'Daily 07:00–01:00');
  assert.equal(hours.summaryText(week), 'Mon–Sat 10:00–01:00 · Sun 12:00–23:00');
  assert.equal(hours.summaryText(['10:00–23:00', '10:00–23:00', '10:00–23:00', '10:00–00:00', '10:00–00:00', '10:00–00:00', '10:00–23:00']),
    'Sun–Wed 10:00–23:00 · Thu–Sat 10:00–00:00');
  assert.equal(hours.summaryText(['Closed', '10:00–22:00', '10:00–22:00', '10:00–22:00', '10:00–22:00', '10:00–22:00', 'Closed']),
    'Tue–Sat 10:00–22:00 · Sun–Mon Closed');
  const entry = { days: hours.DAYS.map((day, index) => ({ day, hours: week[index] })) };
  assert.equal(hours.summaryText(entry), 'Mon–Sat 10:00–01:00 · Sun 12:00–23:00', 'opening_hours.json entries work too');
});

test('ALL-CAPS strain names are softened without breaking initials or numbered names', () => {
  const cases = {
    'AMNESIA G-13': 'Amnesia G-13', '7UP X LEMON UP': '7UP x Lemon Up', 'THE BIZZ 7ORANGES': 'The Bizz 7Oranges',
    'AMG MAC': 'AMG MAC', 'OGKB': 'OGKB', 'RBZL': 'RBZL', 'AK-47': 'AK-47', 'MAC #1': 'MAC #1',
    'amnesia haze': 'Amnesia Haze', 'Gelato 41': 'Gelato 41', 'SAMPLE BATCH A25': 'Sample Batch A25'
  };
  for (const [raw, shown] of Object.entries(cases)) assert.equal(data.strainName(raw), shown, raw);
});

test('one price format: whole euros, otherwise two decimals', () => {
  assert.deepEqual([7, 13.5, 9.75, 10.999, 0].map(value => data.euro(value)), ['€7', '€13.50', '€9.75', '€11', '€0']);
});

test("a visitor's chosen city is remembered, and choosing all cities clears it", () => {
  const store = new Map();
  const storage = { getItem: key => store.get(key) ?? null, setItem: (key, value) => store.set(key, value), removeItem: key => store.delete(key) };
  data.saveHomeCity(storage, 'Den Haag');
  assert.equal(data.homeCity(storage), 'Den Haag');
  data.saveHomeCity(storage, 'All Netherlands');
  assert.equal(data.homeCity(storage), '');
});
