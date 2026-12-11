/* Opening hours in Dutch time: "open now", "closes before you get there" and short weekly summaries.
   Shared by the map, Menus & prices and the generated shop and city pages. Hours come from
   database/opening_hours.json as seven { day, hours } entries such as "10:00–01:00" or "Closed". */
(function (root) {
  'use strict';

  const DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
  const SHORT_DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const CLOSING_SOON_MINUTES = 45;
  const RANGE = /^(\d{1,2}):(\d{2})\s*[–—-]\s*(\d{1,2}):(\d{2})$/;

  // Coffeeshops keep Dutch time, wherever the visitor is.
  function dutchClock(now = new Date()) {
    try {
      const parts = new Intl.DateTimeFormat('en-GB', {
        timeZone: 'Europe/Amsterdam', weekday: 'long', hour: '2-digit', minute: '2-digit', hourCycle: 'h23'
      }).formatToParts(now);
      const part = type => (parts.find(item => item.type === type) || {}).value;
      const day = DAYS.indexOf(part('weekday'));
      const minutes = (Number(part('hour')) % 24) * 60 + Number(part('minute'));
      if (day >= 0 && Number.isFinite(minutes)) return { day, minutes };
    } catch (_) { /* Fall back to the device clock. */ }
    return { day: (now.getDay() + 6) % 7, minutes: now.getHours() * 60 + now.getMinutes() };
  }

  /** "10:00–01:00" → { open: 600, close: 1500 }; "Closed" → null; anything else → undefined. */
  function parseRange(text) {
    const value = String(text == null ? '' : text).trim();
    if (/^closed$/i.test(value)) return null;
    const match = value.match(RANGE);
    if (!match) return undefined;
    const open = Number(match[1]) * 60 + Number(match[2]);
    let close = Number(match[3]) * 60 + Number(match[4]);
    if (close <= open) close += 1440; // past midnight
    return { open, close };
  }

  /** Seven hours strings, Monday first, from an opening_hours.json entry, its days list or seven strings. */
  function weekHours(source) {
    const days = source && !Array.isArray(source) && Array.isArray(source.days) ? source.days : source;
    if (!Array.isArray(days) || !days.length) return null;
    if (days.every(day => typeof day === 'string')) return days.length === 7 ? days.slice() : null;
    const byName = new Map(days.filter(day => day && day.day).map(day => [String(day.day).toLowerCase(), day.hours]));
    const week = DAYS.map(name => byName.get(name.toLowerCase()));
    return week.every(hours => hours != null && parseRange(hours) !== undefined) ? week.map(String) : null;
  }

  function clock(minutes) {
    const value = ((Math.round(minutes) % 1440) + 1440) % 1440;
    return `${String(Math.floor(value / 60)).padStart(2, '0')}:${String(value % 60).padStart(2, '0')}`;
  }

  function dayWords(offsetDays, dayIndex) {
    if (offsetDays <= 0) return '';
    if (offsetDays === 1) return 'tomorrow ';
    return `${SHORT_DAYS[dayIndex]} `;
  }

  /**
   * Where a shop stands now, and when you would arrive.
   * options.travelMinutes: how long it takes to get there; a shop that closes first counts as closed.
   * state: open | closing (open, but closes soon or before you arrive) | closed | unknown
   */
  function status(source, now = new Date(), options = {}) {
    const week = weekHours(source);
    if (!week) return { state: 'unknown', label: '', short: '', rank: 1 };
    const ranges = week.map(parseRange);
    const { day, minutes } = dutchClock(now);
    const travel = Math.max(0, Number(options.travelMinutes) || 0);
    const spans = [];
    for (let offset = -1; offset <= 7; offset += 1) {
      const index = (((day + offset) % 7) + 7) % 7;
      const range = ranges[index];
      if (range) spans.push({ start: offset * 1440 + range.open, end: offset * 1440 + range.close, offset, index });
    }
    if (!spans.length) return { state: 'closed', label: 'Closed all week', short: 'Closed', rank: 3 };
    const current = spans.find(span => span.start <= minutes && minutes < span.end);
    const next = spans.find(span => span.start > minutes);
    const opens = next
      ? `${dayWords(Math.floor(next.start / 1440), next.index)}${clock(next.start)}`.trim()
      : '';
    if (current) {
      const left = current.end - minutes;
      const closes = clock(current.end);
      if (travel && minutes + travel >= current.end) {
        return {
          state: 'closing', closesAt: closes, minutesToClose: left, rank: 2,
          label: `Closes ${closes}, before you'd get there`, short: `Closes ${closes}`
        };
      }
      if (left <= CLOSING_SOON_MINUTES) {
        return { state: 'closing', closesAt: closes, minutesToClose: left, rank: 0, label: `Closing soon · ${closes}`, short: `Closes ${closes}` };
      }
      return { state: 'open', closesAt: closes, minutesToClose: left, rank: 0, label: `Open until ${closes}`, short: `Open until ${closes}` };
    }
    const wait = next ? next.start - minutes : Infinity;
    if (travel && next && wait <= travel) {
      // Opens before you would get there.
      return { state: 'open', opensAt: opens, minutesToOpen: wait, rank: 0, label: `Opens ${opens}, before you'd arrive`, short: `Opens ${opens}` };
    }
    return {
      state: 'closed', opensAt: opens, minutesToOpen: wait, rank: 3,
      label: opens ? `Closed · opens ${opens}` : 'Closed', short: opens ? `Opens ${opens}` : 'Closed'
    };
  }

  /** "Daily 10:00–00:00" or "Mon–Wed 10:00–23:00 · Thu–Sat 10:00–00:00 · Sun 12:00–23:00". */
  function summary(source) {
    const week = weekHours(source);
    if (!week) return [];
    const tidy = hours => (/^closed$/i.test(hours) ? 'Closed' : hours.replace(/\s*[–—-]\s*/, '–'));
    const groups = [];
    week.forEach((hours, index) => {
      const last = groups[groups.length - 1];
      if (last && last.hours === tidy(hours)) last.to = index;
      else groups.push({ from: index, to: index, hours: tidy(hours) });
    });
    if (groups.length === 1) return [{ days: 'Daily', hours: groups[0].hours }];
    // Sunday often matches Monday: "Sun–Wed" reads better than "Mon–Wed … Sun".
    if (groups.length > 2 && groups[0].hours === groups[groups.length - 1].hours && groups[0].from === 0 && groups[groups.length - 1].to === 6) {
      const tail = groups.pop();
      groups[0] = { from: tail.from, to: groups[0].to, hours: groups[0].hours };
      if (groups[0].hours === 'Closed') groups.push(groups.shift()); // "Tue–Sat 10:00–22:00 · Sun–Mon Closed"
    }
    return groups.map(group => ({
      days: group.from === group.to ? SHORT_DAYS[group.from] : `${SHORT_DAYS[group.from]}–${SHORT_DAYS[group.to]}`,
      hours: group.hours
    }));
  }

  function summaryText(source) {
    return summary(source).map(group => `${group.days} ${group.hours}`).join(' · ');
  }

  /** Fill [data-hours] elements on the generated pages, and keep them current while the page is open. */
  function fillPage(doc) {
    const elements = Array.from(doc.querySelectorAll('[data-hours]'));
    if (!elements.length) return;
    const render = () => {
      const now = new Date();
      elements.forEach(element => {
        let week = null;
        try { week = JSON.parse(element.getAttribute('data-hours')); } catch (_) { week = null; }
        const result = status(week, now);
        if (result.state === 'unknown') return;
        element.textContent = element.hasAttribute('data-hours-short') ? result.short : result.label;
        element.classList.remove('is-open', 'is-closing', 'is-closed');
        element.classList.add(`is-${result.state}`);
        element.hidden = false;
      });
    };
    render();
    root.setInterval(render, 60 * 1000);
  }

  const api = Object.freeze({ DAYS, dutchClock, parseRange, weekHours, status, summary, summaryText, fillPage });
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root && typeof root === 'object' && root.document) {
    root.BudfinderHours = api;
    const start = () => fillPage(root.document);
    if (root.document.readyState === 'loading') root.document.addEventListener('DOMContentLoaded', start);
    else start();
  }
})(typeof window === 'object' ? window : null);
