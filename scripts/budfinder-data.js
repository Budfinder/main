/* Shared public-data rules keep the map, menu explorer and directory in agreement. */
(function (root) {
  'use strict';

  // Normalise source identifiers without changing the public display names.
  function sourceToken(value) {
    let text = String(value || '');
    try { text = decodeURIComponent(text); } catch (_) { /* Retain malformed source text. */ }
    return text.toLowerCase().replace(/^cs-/, '').replace(/&/g, 'and').replace(/[^a-z0-9]/g, '');
  }

  // The menu image's own file name, leaving out its folder: a successor's menus can sit in
  // the old shop's folder (Tyson 2.0's are under Softland/). Mirrors _home_menu_file_token.
  function menuFileToken(imageUrl) {
    const path = String(imageUrl || '').split('?')[0].split('#')[0];
    return sourceToken(path.slice(path.lastIndexOf('/') + 1));
  }

  // Hidden, closed, failed and wrongly attributed menus must not contribute matches.
  function unavailableShopIds(shops) {
    const rows = Array.isArray(shops) ? shops : [];
    const tokens = shop => [sourceToken(shop.name), sourceToken(shop.shop_key)].filter(token => token.length >= 5);
    const closed = shop => shop.is_closed === true || Number(shop.is_closed) === 1 || String(shop.is_closed).toLowerCase() === 'true';
    const closedTokens = [...new Set(rows.filter(closed).flatMap(tokens))];
    return new Set(rows.filter(shop => {
      const ownTokens = new Set(tokens(shop));
      const hidden = shop.show_in_admin != null && (shop.show_in_admin === false || Number(shop.show_in_admin) === 0 || ['false', 'no', 'n', 'off'].includes(String(shop.show_in_admin).trim().toLowerCase()));
      const badStatus = ['closed', 'archived', 'archive', 'previous', 'old', 'error', 'failed'].includes(String(shop.menu_status || '').trim().toLowerCase());
      const wrongSource = closedTokens.some(token => !ownTokens.has(token) && menuFileToken(shop.image_url).includes(token));
      return closed(shop) || hidden || badStatus || wrongSource;
    }).map(shop => String(shop.shop_id)));
  }

  // Only HTTP(S) destinations can become public links; an archive is never an official site.
  function webUrl(value) {
    try {
      const url = new URL(String(value || ''));
      return ['https:', 'http:'].includes(url.protocol) ? url.href : '';
    } catch (_) { return ''; }
  }

  // Require explicit official-site metadata instead of guessing from an unfamiliar hostname.
  function linkLabel(value, official = false) {
    const url = webUrl(value);
    if (!url) return '';
    const host = new URL(url).hostname.replace(/^www\./, '');
    if (host === 'coffeeshopmenus.org' || host.endsWith('.coffeeshopmenus.org')) return 'Menu source';
    if (host === 'coffeeshopdirect.com' || host.endsWith('.coffeeshopdirect.com')) return 'Shop directory';
    return official ? 'Official shop website' : 'External website';
  }

  const SAVED_SHOPS_KEY = 'budfinder_explorer_selected_shops';
  function savedShopIds(storage) {
    try {
      const value = JSON.parse(storage.getItem(SAVED_SHOPS_KEY) || '[]');
      return [...new Set((Array.isArray(value) ? value : []).map(String).filter(id => /^\d+$/.test(id)))];
    } catch (_) { return []; }
  }

  function saveShopIds(storage, ids) {
    const clean = [...new Set(ids.map(String).filter(id => /^\d+$/.test(id)))];
    try { storage.setItem(SAVED_SHOPS_KEY, JSON.stringify(clean)); } catch (_) {}
    return clean;
  }

  // ALL-CAPS menu names are softened for display; these stay in capitals. Keep in step with build_static_pages.py.
  const CAPS_KEEP = new Set(['OG', 'AK', 'LA', 'LC', 'PH', 'NL', 'RS', 'BX', 'FW', 'UK', 'USA', 'XXL', 'BCN', 'THC', 'CBD',
    'GSC', 'SFV', 'GMO', 'MAC', 'AMG', 'OGKB', 'LSD']);
  const CAPS_WORDS = new Set(['UP', 'OF', 'IN', 'ON', 'MY', 'TO', 'NO', 'GO', 'DO', 'BY', 'IS', 'IT', 'OR', 'AN', 'AT', 'THE',
    'AND', 'ICE', 'BOX', 'RED', 'TOP', 'PIE', 'GUM', 'POP', 'DOG', 'SUN', 'SKY', 'HOT', 'BIG', 'OLD', 'NEW', 'MAD']);
  const capitalise = text => text.charAt(0) + text.slice(1).toLowerCase();

  function softenCaps(word) {
    if (word === 'X') return 'x'; // a cross, as in "Gelato x Runtz"
    return word.split(/([-/])/).map(part => {
      if (!/[A-Z]/.test(part) || CAPS_KEEP.has(part)) return part;
      if (/\d/.test(part)) {
        const match = part.match(/^(\d+)([A-Z]{4,})$/); // 2FACE → 2Face; G13 and AK47 stay
        return match ? match[1] + capitalise(match[2]) : part;
      }
      if (!/[AEIOUY]/.test(part) || (part.length <= 3 && !CAPS_WORDS.has(part))) return part; // initials
      return capitalise(part);
    }).join('');
  }

  /** Display name for a strain: title-case lower-case names, soften ALL-CAPS ones, keep mixed capitals. */
  function strainName(value) {
    const name = String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
    if (name && name === name.toLowerCase()) return name.split(' ').map(part => part.charAt(0).toUpperCase() + part.slice(1)).join(' ');
    if (name === name.toUpperCase() && /[A-Z]{4,}/.test(name)) return name.split(' ').map(softenCaps).join(' ');
    return name;
  }

  /** One price format everywhere: €7, €13.50. */
  function euro(value, symbol = '€') {
    const amount = Number(value);
    if (!Number.isFinite(amount)) return '';
    const rounded = Math.round((amount + 1e-9) * 100) / 100;
    return `${symbol}${Number.isInteger(rounded) ? rounded : rounded.toFixed(2)}`;
  }

  // The city a visitor last chose (map area, city filter or Settings), so strain results start there.
  const HOME_CITY_KEY = 'budfinder_home_city';
  function homeCity(storage) {
    try { return String(storage.getItem(HOME_CITY_KEY) || '').trim(); } catch (_) { return ''; }
  }
  function saveHomeCity(storage, city) {
    const clean = String(city || '').replace(/\s+/g, ' ').trim();
    try {
      if (clean && !/^(all|netherlands|all netherlands|all cities)$/i.test(clean)) storage.setItem(HOME_CITY_KEY, clean);
      else storage.removeItem(HOME_CITY_KEY);
    } catch (_) { /* Storage can be blocked; the page still works. */ }
    return clean;
  }

  // Generated shop and city pages (build_static_pages.py writes database/shop_pages.json).
  let shopPagesPromise = null;
  function shopPages(fetcher = typeof fetch === 'function' ? fetch : null) {
    if (!shopPagesPromise) {
      shopPagesPromise = fetcher
        ? fetcher('database/shop_pages.json', { cache: 'no-cache' })
          .then(response => (response.ok ? response.json() : {}))
          .then(data => ({ shops: (data && data.shops) || {}, cities: (data && data.cities) || {}, points: (data && data.points) || {} }))
          .catch(() => ({ shops: {}, cities: {}, points: {} }))
        : Promise.resolve({ shops: {}, cities: {}, points: {} });
    }
    return shopPagesPromise;
  }

  const api = Object.freeze({ unavailableShopIds, webUrl, linkLabel, savedShopIds, saveShopIds, strainName, euro,
    homeCity, saveHomeCity, shopPages });
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.BudfinderData = api;
})(typeof window === 'object' ? window : globalThis);
