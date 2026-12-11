const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const data = require('../scripts/budfinder-data.js');
const source = fs.readFileSync(require.resolve('../scripts/budfinder-map.js'), 'utf8');

function load(context, names) {
  for (const name of names) {
    const match = source.match(new RegExp(`^    function ${name}\\([^]*?^    }`, 'm'));
    assert.ok(match, name);
    vm.runInContext(match[0], context);
  }
}

test('saved shops migrate map favourites once and honour later removals in either view', () => {
  const memory = new Map([['budfinder_explorer_selected_shops', '["2"]']]);
  const storage = { getItem: key => memory.get(key), setItem: (key, value) => memory.set(key, value) };
  const context = vm.createContext({
    window: { BudfinderData: data }, localStorage: storage,
    locations: [{ db_shop_id: 1 }, { db_shop_id: 2 }], favorites: [0],
    loadStoredJson: (key, fallback) => memory.has(key) ? JSON.parse(memory.get(key)) : fallback,
    saveStoredJson: (key, value) => memory.set(key, JSON.stringify(value))
  });
  load(context, ['syncSavedShopFavorites', 'saveMapShop']);
  context.syncSavedShopFavorites();
  assert.deepEqual(data.savedShopIds(storage).sort(), ['1', '2']);
  data.saveShopIds(storage, ['2']);
  context.syncSavedShopFavorites();
  assert.deepEqual(Array.from(context.favorites), [1]);
  context.saveMapShop(0, true);
  assert.deepEqual(data.savedShopIds(storage).sort(), ['1', '2']);
  context.saveMapShop(1, false);
  assert.deepEqual(data.savedShopIds(storage), ['1']);
});

test('adding a searched strain carries its grower and listed price into a saved route', () => {
  const context = vm.createContext({
    locations: [{ db_shop_id: 1, name: 'Alpha' }], journeyPlanner: { stops: [] },
    strainFilterText: 'Toad Venom', offeringAttributeFilterKind: '', sharedMenuFilters: { grower: 'Karma' },
    getJourneyLocationRef: () => 'db:1', getJourneyStopIndexByLocationIndex: () => -1,
    getCanonicalStrainName: name => name, getPopupStrainsForLocation: () => ['Toad Venom', 'Other'],
    normaliseText: value => String(value || '').toLowerCase(),
    openRouteTools() {}, setJourneyStatus() {}, renderJourneyPlanner() {},
    isCoffeeShopLocation: () => true, getPopupStrainDetail: () => ({ priceEntries: [{ amount: 10 }] }),
    getShopAverageSpend: () => 99, isLeftOutOfComparisons: () => false,
    activeOfferingsRows: [
      { shop_id: 1, strain_name: 'Toad Venom', grower: '', price_amount: 10 },
      { shop_id: 1, strain_name: 'Toad Venom', grower: 'Karma', price_amount: 28 }
    ],
    findJourneyLocationIndexByRef: () => 0, normaliseShelfStrainNames: names => names
  });
  load(context, ['addJourneyStopByIndex', 'normaliseJourneyStops', 'getOfferingPriceEntry',
    'priceAmountFromEntries', 'getJourneyStopSpend']);
  assert.equal(context.addJourneyStopByIndex(0), true);
  const stop = context.journeyPlanner.stops[0];
  assert.deepEqual(Array.from(stop.strains), ['Toad Venom']);
  assert.equal(stop.grower, 'Karma');
  assert.equal(context.getJourneyStopSpend(stop, context.locations[0]), 28);
  const restored = context.normaliseJourneyStops([JSON.parse(JSON.stringify(stop))])[0];
  assert.equal(restored.grower, 'Karma');
  assert.equal(context.getJourneyStopSpend(restored, context.locations[0]), 28);
});

test('route place choices put the active city first and retain other cities', () => {
  const context = vm.createContext({
    locations: [
      { name: 'Alpha', city: 'Rotterdam', coords: [1, 1] },
      { name: 'Zeta', city: 'Amsterdam', coords: [2, 2] }
    ],
    sharedMenuFilters: { city: 'Amsterdam' }, normaliseText: value => value.toLowerCase(),
    isClosedLocation: () => false, compareStringsAlpha: (a, b) => a.localeCompare(b),
    getJourneyLocationTypeLabel: () => 'Coffeeshop'
  });
  load(context, ['getJourneyLocationOptions']);
  assert.deepEqual(Array.from(context.getJourneyLocationOptions(), item => item.loc.name), ['Zeta', 'Alpha']);
});

test('a location chosen as the route start survives saving and rejects invalid coordinates', () => {
  const start = JSON.parse(JSON.stringify({ type: 'position', coords: [52.37, 4.89] }));
  const context = vm.createContext({ journeyPlanner: { start } });
  load(context, ['getJourneyStartPoint', 'journeySelectValueForStart']);
  assert.deepEqual(Array.from(context.getJourneyStartPoint().coords), [52.37, 4.89]);
  assert.equal(context.journeySelectValueForStart(start), 'position');
  context.journeyPlanner.start.coords = [200, 4.89];
  assert.equal(context.getJourneyStartPoint(), null);
});
