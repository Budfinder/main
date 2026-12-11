const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '..');
const source = fs.readFileSync(path.join(root, 'scripts/budfinder-theme.js'), 'utf8');

function loadTheme() {
  const vars = new Map();
  const documentElement = { dataset: {}, style: { setProperty: (name, value) => vars.set(name, value) } };
  const document = {
    readyState: 'complete',
    documentElement,
    querySelectorAll: () => [],
    addEventListener() {},
    createElement: () => ({})
  };
  const window = { addEventListener() {}, dispatchEvent() {} };
  const localStorage = { getItem: () => null, setItem() {} };
  vm.runInNewContext(source, { window, document, localStorage, CustomEvent: class {}, JSON });
  return { api: window.BudfinderTheme, vars };
}

function luminance(hex) {
  return [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map(v => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4))
    .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
}

function contrast(a, b) {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

test('every light theme gives accent and secondary text readable contrast', () => {
  const { api, vars } = loadTheme();
  const light = [];
  for (const { key } of api.options) {
    api.applyTheme(key, { save: false, dispatch: false });
    const isLight = luminance(vars.get('--page-bg')) > 0.4;
    if (!isLight) {
      assert.equal(vars.get('--accent-text'), vars.get('--accent'), `${key}: dark themes keep their accent for text`);
      continue;
    }
    light.push(key);
    const backgrounds = [vars.get('--bg-top'), vars.get('--bg-mid'), vars.get('--bg-bottom'), '#fffaf1'];
    for (const name of ['--accent-text', '--secondary-text']) {
      const colour = vars.get(name);
      const worst = Math.min(...backgrounds.map(bg => contrast(colour, bg)));
      assert.ok(worst >= 4.5, `${key} ${name} ${colour} is only ${worst.toFixed(2)}:1`);
    }
  }
  assert.ok(light.length >= 20, 'the light themes were all checked');
});
