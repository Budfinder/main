/* The map keeps what a visitor was doing: route, target, filters and view. */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require.resolve('../scripts/budfinder-map.js'), 'utf8');
const html = fs.readFileSync(require.resolve('../map.html'), 'utf8');
const fn = name => {
  const match = source.match(new RegExp(`^    (?:async )?function ${name}\\([^]*?^    }`, 'm'));
  assert.ok(match, name);
  return match[0];
};
const plain = value => JSON.parse(JSON.stringify(value));
const day = 86400000;

function run(names, globals) {
  const context = vm.createContext({ URL, URLSearchParams, Date, ...globals });
  vm.runInContext(names.map(fn).join('\n'), context);
  return context;
}

function outing(memory = new Map(), extra = {}) {
  return run(['persistOuting', 'restoreOuting', 'findJourneyLocationIndexByRef', 'normaliseJourneyStops', 'getJourneyLocationRef'], {
    memory, MAP_OUTING_STORAGE_KEY: 'outing', MAP_SESSION_MAX_AGE_MS: 90 * day,
    outingReady: false, targetRef: '', journeyPlanner: { start: null, stops: [] },
    locations: [{ name: 'Alpha', db_shop_id: 11 }, { name: 'Bravo', db_shop_id: 22 }, { name: 'Charlie', db_shop_id: 33 }],
    loadStoredJson: (key, fallback) => memory.get(key) || fallback,
    saveStoredJson: (key, value) => memory.set(key, plain(value)), removeStorageKey: key => memory.delete(key),
    isCoffeeShopLocation: () => true, normaliseShelfStrainNames: names => names, normaliseText: value => String(value).toLowerCase(),
    ...extra
  });
}

test('the route and target come back after the page is reloaded', () => {
  const first = outing();
  first.restoreOuting();
  first.targetRef = 'db:22';
  first.journeyPlanner = { start: { type: 'location', ref: 'db:11' }, stops: [{ ref: 'db:22', strains: ['White Widow'] }, { ref: 'db:33', strains: [] }] };
  first.persistOuting();
  const again = outing(first.memory);
  again.restoreOuting();
  assert.equal(again.targetRef, 'db:22');
  assert.deepEqual(plain(again.journeyPlanner), {
    start: { type: 'location', ref: 'db:11' }, stops: [{ ref: 'db:22', strains: ['White Widow'] }, { ref: 'db:33', strains: [] }]
  });
  again.targetRef = ''; again.journeyPlanner = { start: null, stops: [] }; again.persistOuting();
  assert.equal(first.memory.has('outing'), false, 'nothing is kept once the route and target are gone');
});

test('a saved outing is never overwritten before shops are linked to their menus', () => {
  const memory = new Map([['outing', { updatedAt: Date.now(), target: 'db:22', start: null, stops: [{ ref: 'db:33', strains: [] }] }]]);
  const offline = outing(memory, { locations: [{ name: 'Alpha', shop_key: 'cs-alpha' }] });
  offline.restoreOuting(); offline.persistOuting();
  assert.equal(offline.outingReady, false);
  assert.equal(memory.get('outing').target, 'db:22', 'the saved target is still there for next time');
});

test('an old outing, or a shop no longer on the map, is let go', () => {
  const old = outing(new Map([['outing', { updatedAt: Date.now() - 91 * day, target: 'db:22', stops: [{ ref: 'db:22' }] }]]));
  old.restoreOuting();
  assert.equal(old.targetRef, ''); assert.equal(old.journeyPlanner.stops.length, 0);
  const gone = outing(new Map([['outing', { updatedAt: Date.now(), target: 'db:99', stops: [{ ref: 'db:99' }, { ref: 'db:11' }] }]]));
  gone.restoreOuting();
  assert.equal(gone.targetRef, ''); assert.deepEqual(plain(gone.journeyPlanner.stops).map(stop => stop.ref), ['db:11']);
});

function links(search) {
  return run(['parseShopIdList', 'loadExplorerFocusContext', 'hasExplicitMapContextInUrl'], {
    window: { location: { search } }, localStorage: { removeItem() {} }, MAP_FOCUS_SHOPS_STORAGE_KEY: 'focus', spotlightShopId: ''
  });
}

test('Open on map adds a shop to the map without replacing the search and filters', () => {
  const shop = links('?shops=12&city=Amsterdam&source=static');
  assert.equal(shop.loadExplorerFocusContext(), null, 'the other shops stay on the map');
  assert.equal(shop.spotlightShopId, '12');
  assert.equal(shop.hasExplicitMapContextInUrl(), false, 'so the saved filters are restored');
  const menus = links('?shops=12&city=Amsterdam&explore=1&source=menus');
  menus.loadExplorerFocusContext();
  assert.equal(menus.hasExplicitMapContextInUrl(), false);
  const filtered = links('?shops=12&explore=1&filter_price=under10');
  filtered.loadExplorerFocusContext();
  assert.equal(filtered.hasExplicitMapContextInUrl(), true, 'filters sent with the link still win');
});

test('a shop opened by its link is not zoomed away from by the opening city view', () => {
  const open = spotlightShopId => {
    const calls = [];
    const context = run(['focusInitialMapViewport'], {
      spotlightShopId, calls, map: { once() {} }, markers: [{}], locations: [{ db_shop_id: 12 }], initialViewportRestored: false,
      sessionViewRestored: false, initialCameraSettled: false, reframeInitialViewUntil: 0, hasExplorerFocus: () => false,
      frameInitialView: () => calls.push('city'), waitForInitialMapTiles: () => calls.push('ready')
    });
    context.focusInitialMapViewport();
    return [calls.join(), context.reframeInitialViewUntil > 0];
  };
  assert.deepEqual(open('12'), ['ready', false]);
  assert.deepEqual(open(''), ['city,ready', true]);
  assert.deepEqual(open('99'), ['city,ready', true], 'an unknown shop still gets the city view');
});

test('links to several shops or a strain still set their own view', () => {
  for (const search of ['?shops=12,13', '?shops=12&strain=Amnesia%20Haze', '?shops=12&search=Haze']) {
    const link = links(search);
    assert.ok(link.loadExplorerFocusContext(), search);
    assert.equal(link.spotlightShopId, '', search);
    assert.equal(link.hasExplicitMapContextInUrl(), true, search);
  }
});

test('filters follow the visitor to another city, without the old city or view', () => {
  const state = { searchText: 'Haze', strainFilterText: 'Haze', url: '?x=1', viewport: { lat: 52.37, lng: 4.9, zoom: 15 },
    mapSearchViewCity: 'Amsterdam', selectedDestinationRef: 'db:1', explorerFocusShopIds: ['1'], sharedMenuFilters: { city: 'Amsterdam', price: 'under15' } };
  const load = path => run(['loadPersistedMapSession'], {
    MAP_SESSION_STORAGE_KEY: 's', MAP_SESSION_MAX_AGE_MS: 90 * day, getMapSessionDatasetKey: key => key, csvLabelFromPath: key => key,
    loadStoredJson: () => ({ datasets: { Amsterdam: { updatedAt: Date.now(), state }, 'Den Haag': { updatedAt: Date.now() - day, state: { searchText: 'old' } } } })
  }).loadPersistedMapSession(path);
  assert.deepEqual(plain(load('Amsterdam')), state);
  const hague = plain(load('Den Haag'));
  assert.equal(hague.strainFilterText, 'Haze'); assert.equal(hague.sharedMenuFilters.price, 'under15');
  assert.equal(hague.sharedMenuFilters.city, ''); assert.equal(hague.mapSearchViewCity, 'Den Haag');
  assert.equal(hague.viewport, null); assert.equal(hague.url, ''); assert.deepEqual(hague.explorerFocusShopIds, []);
});

test('changing a filter leaves the map where it is, unless the location changes', async () => {
  const change = async (filters, next, options) => {
    let fits = 0;
    const idle = Object.fromEntries(['rememberMapFilterState', 'syncMapSearchUrl', 'updateMarkers', 'updateDestinationDropdown',
      'updateDestinationSearchStatus', 'refreshDestinationCards', 'updateControlsSummary', 'schedulePersistMapSession'].map(name => [name, () => {}]));
    const context = run(['setSharedMenuFilters'], {
      ...idle, sharedMenuFilters: filters, sharedMenuFilterControl: null, menuExplore: { clean: value => ({ ...value }) },
      hasMapSearchQuery: () => false, normaliseText: value => String(value || '').toLowerCase(),
      loadActiveOfferingsRows: async () => [], document: { getElementById: () => null }, fitMapToVisibleMarkers: () => { fits += 1; }
    });
    await context.setSharedMenuFilters(next, options);
    assert.deepEqual(plain(context.sharedMenuFilters), next);
    return fits;
  };
  assert.equal(await change({ city: '', price: '' }, { city: '', price: 'under15' }), 0, 'price');
  assert.equal(await change({ city: 'Den Haag', price: '' }, { city: 'Den Haag', price: 'under15' }), 0, 'price within a city');
  assert.equal(await change({ city: '', price: 'under15' }, { city: 'Den Haag', price: 'under15' }), 1, 'choosing a city');
  assert.equal(await change({ city: 'Den Haag' }, { city: '' }), 1, 'back to all cities');
  assert.equal(await change({ city: '', age: 'fresh' }, { city: '', age: '' }, { showMatches: true }), 1, 'asking for older menus shows them');
});

test('a target stays until it is dismissed, and only changes when asked', () => {
  const saved = [];
  const context = run(['getTargetIndex', 'setMapTarget', 'keptMapIndexes', 'findJourneyLocationIndexByRef', 'getJourneyLocationRef'], {
    targetRef: '', spotlightShopId: '', locations: [{ name: 'Alpha', db_shop_id: 11 }, { name: 'Bravo', db_shop_id: 22 }],
    persistOuting() { saved.push(context.targetRef); }, updateMarkers() {}, syncMapTarget() {}, setRouteStatus() {}
  });
  context.setMapTarget(1); context.setMapTarget(1);
  assert.equal(context.getTargetIndex(), 1); assert.deepEqual(saved, ['db:22'], 'saved once');
  context.spotlightShopId = '11';
  assert.deepEqual([...context.keptMapIndexes()].sort(), [0, 1], 'both stay on the map whatever the filters say');
  context.setMapTarget(null);
  assert.equal(context.getTargetIndex(), null); assert.deepEqual(saved, ['db:22', '']);
  const marker = source.match(/\.on\('popupopen', \(\) => \{[^]*?\n {10}\}\)/)[0];
  assert.doesNotMatch(marker, /setMapTarget/, 'looking at a shop does not change the target');
  assert.match(source, /data-target-index="\$\{index\}">Directions/);
  assert.match(source, /class="popup-target-btn" data-index="\$\{i\}"/);
});

function clearing() {
  const button = { textContent: 'Clear filters', attrs: {}, setAttribute(key, value) { this.attrs[key] = value; } };
  const context = run(['serialiseMapFilterState', 'mapFilterSearchText', 'mapFiltersKey', 'syncClearFiltersButton', 'undoClearMapFilters'], {
    button, clearedMapFilters: null, mapSearchEntityKind: '', current: { strainFilterText: 'Haze', sharedMenuFilters: { price: 'under15' } },
    document: { getElementById: () => button }, captureMapFilterState: () => ({ ...context.current }),
    async restoreMapFilterState(state) { context.current = { ...state }; }, setRouteStatus() {}, schedulePersistMapSession() {}
  });
  context.clear = () => {
    const state = context.captureMapFilterState();
    context.current = { strainFilterText: '', sharedMenuFilters: {} };
    context.clearedMapFilters = { state, entityKind: 'strain', key: context.mapFiltersKey() };
    context.syncClearFiltersButton();
  };
  return context;
}

test('Clear filters can be undone, even after looking at a shop', async () => {
  const h = clearing(); h.clear();
  assert.equal(h.button.textContent, 'Undo clear');
  h.current.selectedDestination = 4; h.syncClearFiltersButton();
  assert.equal(h.button.textContent, 'Undo clear', 'opening a shop is not a filter change');
  await h.undoClearMapFilters();
  assert.equal(h.current.strainFilterText, 'Haze'); assert.equal(h.current.sharedMenuFilters.price, 'under15');
  assert.equal(h.mapSearchEntityKind, 'strain'); assert.equal(h.button.textContent, 'Clear filters');
});

test('choosing new filters after clearing ends the undo', () => {
  const h = clearing(); h.clear();
  h.current.strainFilterText = 'White Widow'; h.syncClearFiltersButton();
  assert.equal(h.button.textContent, 'Clear filters'); assert.equal(h.clearedMapFilters, null);
});

test('clearing a route can be undone, and clearing saved data forgets it', () => {
  const button = { hidden: true, textContent: '' };
  const context = run(['syncClearRouteButton', 'clearOrRestoreRoute'], {
    clearedRoute: null, journeyPlanner: { start: null, stops: [{ ref: 'db:11' }] }, document: { getElementById: () => button },
    renderJourneyPlanner() { context.syncClearRouteButton(); }, setJourneyStatus() {}
  });
  context.syncClearRouteButton(); assert.equal(button.hidden, false); assert.equal(button.textContent, 'Clear route');
  context.clearOrRestoreRoute();
  assert.equal(context.journeyPlanner.stops.length, 0); assert.equal(button.textContent, 'Undo clear route');
  context.clearOrRestoreRoute();
  assert.equal(context.journeyPlanner.stops.length, 1); assert.equal(button.textContent, 'Clear route');
  assert.match(html, /id="journey-clear-btn"/);
  assert.match(fn('getSavedDataStorageKeys'), /MAP_OUTING_STORAGE_KEY/);
  assert.match(fn('clearSavedDataFromBrowser'), /journeyPlanner = \{ start: null, stops: \[\] \}/);
});
