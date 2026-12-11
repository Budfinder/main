/* Skunkworks experiment: a cone on the blue dot showing which way you face. */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const skunk = require('../scripts/budfinder-skunkworks.js');
const source = fs.readFileSync(require.resolve('../scripts/budfinder-map.js'), 'utf8');
const css = fs.readFileSync(require.resolve('../styles/budfinder-map-refinements.css'), 'utf8');
const skunkHtml = fs.readFileSync(require.resolve('../skunkworks.html'), 'utf8');
const skunkPage = fs.readFileSync(require.resolve('../scripts/budfinder-skunkworks-page.js'), 'utf8');
const fn = name => {
  const match = source.match(new RegExp(`^    (?:async )?function ${name}\\([^]*?^    }`, 'm'));
  assert.ok(match, name);
  return match[0];
};
const HELPERS = ['compassHeadingFromEvent', 'gpsHeadingFromCoords', 'pickHeading', 'smoothHeading'];

function run(names, globals = {}) {
  const context = vm.createContext({ Date, Promise, ...globals });
  vm.runInContext(names.map(fn).join('\n'), context);
  return context;
}

function memoryStorage(entries = {}) {
  const data = new Map(Object.entries(entries));
  return { getItem: key => (data.has(key) ? data.get(key) : null), setItem: (key, value) => data.set(key, String(value)) };
}

test('the direction cone is off until this device turns it on', () => {
  const storage = memoryStorage();
  assert.equal(skunk.readHeadingCone(storage), false);
  skunk.writeHeadingCone(storage, true);
  assert.equal(skunk.readHeadingCone(storage), true);
  skunk.writeHeadingCone(storage, false);
  assert.equal(skunk.readHeadingCone(storage), false);
  assert.equal(skunk.readHeadingCone({ getItem() { throw new Error('blocked'); } }), false, 'blocked storage means off');
});

test('iPhone and Android compass readings both become degrees clockwise from north', () => {
  const { compassHeadingFromEvent: heading } = run(HELPERS);
  assert.equal(heading({ webkitCompassHeading: 90 }), 90, 'iPhone facing east');
  assert.equal(heading({ absolute: true, alpha: 90 }), 270, 'Android alpha runs anticlockwise, so 90 is west');
  assert.equal(heading({ absolute: true, alpha: 0 }), 0);
  assert.equal(heading({ webkitCompassHeading: 350 }, 90), 80, 'a sideways screen adds its angle and wraps');
  assert.equal(heading({ absolute: false, alpha: 120 }), null, 'a relative reading has no north');
  assert.equal(heading({ alpha: null, absolute: true }), null);
  assert.equal(heading(null), null);
});

test('GPS gives a direction only while you are moving', () => {
  const { gpsHeadingFromCoords: gps } = run(HELPERS);
  assert.equal(gps({ heading: 45, speed: 1.4 }), 45, 'walking north-east');
  assert.equal(gps({ heading: 45, speed: 0.2 }), null, 'standing still');
  assert.equal(gps({ heading: NaN, speed: 0 }), null);
  assert.equal(gps({ heading: null, speed: 2 }), null, 'null is not north');
  assert.equal(gps({ heading: 400, speed: null }), 40, 'an unknown speed still trusts the heading');
  assert.equal(gps(null), null);
});

test('a live compass wins, then the last walking direction shows for a minute', () => {
  const { pickHeading: pick } = run(HELPERS);
  const now = 1_000_000;
  assert.deepEqual({ ...pick({ compass: { deg: 10, at: now - 1000 }, gps: { deg: 200, at: now } }, now) }, { deg: 10, source: 'compass' });
  assert.deepEqual({ ...pick({ compass: { deg: 10, at: now - 5000 }, gps: { deg: 200, at: now - 30000 } }, now) }, { deg: 200, source: 'gps' });
  assert.equal(pick({ compass: null, gps: { deg: 200, at: now - 61000 } }, now), null, 'an old direction is dropped');
  assert.equal(pick({ compass: null, gps: null }, now), null);
});

test('the cone turns the short way round through north', () => {
  const { smoothHeading: smooth } = run(HELPERS);
  assert.equal(smooth(null, 30), 30, 'the first reading is shown as it is');
  assert.equal(smooth(350, 10, 1), 370, 'from 350° to 10° it moves 20° forward, not 340° back');
  assert.equal(smooth(10, 350, 1), -10);
  assert.equal(smooth(0, 90, 0.5), 45, 'compass readings are eased');
  assert.equal(smooth(20, NaN), 20, 'a broken reading changes nothing');
});

test('the blue dot shows a cone only when the setting is on and a direction is known', () => {
  const wrap = {
    classes: new Set(), style: { values: {}, setProperty(key, value) { this.values[key] = value; } },
    classList: { add: c => wrap.classes.add(c), remove: c => wrap.classes.delete(c), contains: c => wrap.classes.has(c) }
  };
  const marker = { getElement: () => ({ querySelector: selector => (selector === '.me-marker-wrap' ? wrap : null) }) };
  const context = run([...HELPERS, 'renderHeadingCone', 'noteGpsHeading'], {
    meLocationMarker: marker, headingConeEnabled: false,
    headingState: { compass: null, gps: null, shown: null, listening: '', permission: 'unknown' }
  });
  context.headingState.compass = { deg: 90, at: Date.now() };
  context.renderHeadingCone();
  assert.equal(wrap.classes.has('has-heading'), false, 'off by default: no cone even with a compass');

  context.headingConeEnabled = true;
  context.renderHeadingCone();
  assert.equal(wrap.classes.has('has-heading'), true);
  assert.equal(wrap.style.values['--me-heading'], '90.0deg');

  context.headingState.compass = null;
  context.noteGpsHeading({ heading: 180, speed: 1.2 });
  context.renderHeadingCone();
  assert.equal(wrap.style.values['--me-heading'], '180.0deg', 'GPS direction is shown at once');

  context.headingConeEnabled = false;
  context.renderHeadingCone();
  assert.equal(wrap.classes.has('has-heading'), false, 'turning it off hides the cone');
});

test('an iPhone is asked for compass access, and can be asked again on the next tap', async () => {
  const listeners = [];
  let asks = 0;
  let answer = 'denied';
  const window = {
    DeviceOrientationEvent: { requestPermission: () => { asks += 1; return Promise.resolve(answer); } },
    addEventListener: (type, handler) => listeners.push(type), removeEventListener() {}
  };
  const context = run(['startHeadingTracking', 'onCompassReading'], {
    window, headingConeEnabled: true,
    headingState: { compass: null, gps: null, shown: null, listening: '', permission: 'unknown' }
  });
  context.startHeadingTracking();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(context.headingState.permission, 'denied');
  assert.deepEqual(listeners, [], 'no compass yet; GPS direction still works');

  answer = 'granted';
  context.startHeadingTracking();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(asks, 2, 'the next tap asked again');
  assert.deepEqual(listeners, ['deviceorientation']);
});

test('a browser with the absolute compass listens without asking', () => {
  const listeners = [];
  let asks = 0;
  const window = {
    ondeviceorientationabsolute: null,
    DeviceOrientationEvent: { requestPermission: () => { asks += 1; return Promise.resolve('denied'); } },
    addEventListener: type => listeners.push(type)
  };
  const context = run(['startHeadingTracking', 'onCompassReading'], {
    window, headingConeEnabled: true,
    headingState: { compass: null, gps: null, shown: null, listening: '', permission: 'unknown' }
  });
  context.startHeadingTracking();
  assert.equal(asks, 0);
  assert.deepEqual(listeners, ['deviceorientationabsolute']);
});

test('nothing listens to the compass while the setting is off', () => {
  const listeners = [];
  const window = { DeviceOrientationEvent: {}, ondeviceorientationabsolute: null, addEventListener: type => listeners.push(type) };
  const context = run(['startHeadingTracking', 'onCompassReading'], {
    window, headingConeEnabled: false,
    headingState: { compass: null, gps: null, shown: null, listening: '', permission: 'unknown' }
  });
  context.startHeadingTracking();
  assert.deepEqual(listeners, []);
  context.headingConeEnabled = true;
  context.startHeadingTracking();
  assert.deepEqual(listeners, ['deviceorientationabsolute'], 'Android uses the absolute compass with no prompt');
});

test('the map and Skunkworks page are wired to the setting', () => {
  assert.match(fn('createMeMarkerIcon'), /me-marker-heading/);
  assert.match(fn('stopLocationTracking'), /stopHeadingTracking\(\)/, 'stopping location stops the compass');
  assert.match(fn('requestUserLocation'), /startHeadingTracking\(\)/);
  assert.match(fn('addLocationMapControl'), /L\.DomEvent\.stop\(event\);\s*startHeadingTracking\(\);/, 'Locate me asks before any wait');
  assert.match(source, /event\.key === skunkApi\.HEADING_CONE_KEY/, 'another tab turning it on or off is noticed');
  assert.match(css, /\.me-marker-wrap\.has-heading \.me-marker-heading \{ display: block; \}/);
  assert.match(skunkHtml, /<input id="skunk-heading-cone" type="checkbox" \/>/);
  assert.doesNotMatch(skunkHtml, /id="skunk-heading-cone"[^>]*checked/, 'the box starts unticked');
  assert.match(skunkPage, /api\.writeHeadingCone\(localStorage, event\.target\.checked\)/);
});
