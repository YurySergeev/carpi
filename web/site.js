// Shared behaviour, copied from the main site (YurySergeev.github.io, script.js) on 2026-12-15.
// Keep in step with it by hand. Differences: no mobile menu (this page shows only the name and
// the shifter on phones), the count-up targets the hero totals, and a "modechange" event tells
// app.js to redraw its charts.

const root = document.documentElement;
const topbar = document.getElementById('topbar');
const hero = document.querySelector('.hero');

// ---------- Top bar: clear at the very top, black while over the hero, white after it ----------
let ticking = false;
const updateBar = () => {
  ticking = false;
  const pastHero = hero.getBoundingClientRect().bottom <= topbar.offsetHeight;
  topbar.classList.toggle('is-solid', pastHero);
  topbar.classList.toggle('is-dark', !pastHero && window.scrollY > 4);
};
window.addEventListener('scroll', () => {
  if (!ticking) { ticking = true; requestAnimationFrame(updateBar); }
}, { passive: true });
updateBar();

// ---------- Highlight the nav link for the section in view ----------
const nav = document.getElementById('site-nav');
const navLinks = new Map(
  [...nav.querySelectorAll('a[href^="#"]')].map((link) => [link.hash.slice(1), link])
);

const setActive = (id) => {
  navLinks.forEach((link, key) => {
    const isActive = key === id;
    link.classList.toggle('is-active', isActive);
    if (isActive) link.setAttribute('aria-current', 'true');
    else link.removeAttribute('aria-current');
  });
};

if ('IntersectionObserver' in window) {
  const sectionObserver = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (entry.isIntersecting) setActive(entry.target.id);   // "top" (the hero) clears the marker
    }
  }, { rootMargin: '-40% 0px -55% 0px' });

  [hero, ...[...navLinks.keys()].map((id) => document.getElementById(id))]
    .filter(Boolean)
    .forEach((section) => sectionObserver.observe(section));
}

// ---------- Reveal on scroll: fade-ups and red section lines ----------
const revealTargets = document.querySelectorAll('[data-reveal], .section-label');

if ('IntersectionObserver' in window) {
  const revealObserver = new IntersectionObserver((entries, observer) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      entry.target.classList.add('is-in');
      observer.unobserve(entry.target);
    }
  }, { rootMargin: '0px 0px -10% 0px', threshold: 0.15 });
  revealTargets.forEach((el) => revealObserver.observe(el));
} else {
  revealTargets.forEach((el) => el.classList.add('is-in'));
}

// ---------- Drive / Sport mode (the gear shifter in the top bar) ----------
// Same origin and same storage key as the main site, so the choice carries between the pages.
const shifter = document.querySelector('.shifter');
const shiftLights = document.querySelector('.shift-lights');
const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
const isSport = () => root.dataset.mode === 'sport';

const syncShifter = () => {
  const sport = isSport();
  shifter.setAttribute('aria-pressed', String(sport));
  shifter.title = sport ? 'Shift to Drive' : 'Shift to Sport';
};

// Light the strip under the bar, left to right, then flash red
const revLights = () => {
  shiftLights.classList.remove('is-revving');
  void shiftLights.offsetWidth;            // restart the animation if it is still running
  shiftLights.classList.add('is-revving');
};

// Count the hero totals up from zero, like a gauge sweep. app.js stores each final text in
// data-value; until the data has loaded there is nothing to count.
const revTotals = () => {
  document.querySelectorAll('.totals dd[data-value]').forEach((dd) => {
    const final = dd.dataset.value;
    const match = final.match(/^([\d,]+)(.*)$/s);
    if (!match) return;
    const target = Number(match[1].replace(/,/g, ''));
    const grouped = match[1].includes(',');
    const suffix = match[2];
    const start = performance.now();
    const duration = 900;
    const frame = (now) => {
      const t = Math.min((now - start) / duration, 1);
      const value = Math.round(target * (1 - (1 - t) ** 3));   // ease out
      dd.textContent = (grouped ? value.toLocaleString('en-US') : String(value)) + suffix;
      if (t < 1) requestAnimationFrame(frame);
      else dd.textContent = final;
    };
    requestAnimationFrame(frame);
  });
};

// Until someone has shifted once (a saved mode), the S lamp pulses to invite a click
let hasShifted = true;
try { hasShifted = localStorage.getItem('mode') !== null; } catch (error) { /* storage blocked: skip the hint */ }
shifter.classList.toggle('is-inviting', !hasShifted);

let shiftTimer;
const setMode = (sport) => {
  shifter.classList.remove('is-inviting');           // the hint has done its job
  root.classList.add('mode-shifting');               // cross-fade colors for half a second
  clearTimeout(shiftTimer);
  shiftTimer = setTimeout(() => root.classList.remove('mode-shifting'), 600);

  if (sport) root.dataset.mode = 'sport';
  else delete root.dataset.mode;
  try { localStorage.setItem('mode', sport ? 'sport' : 'drive'); } catch (error) { /* private mode: just don't remember */ }
  syncShifter();
  document.dispatchEvent(new CustomEvent('modechange', { detail: { sport } }));   // app.js redraws its charts

  if (sport && !reducedMotion.matches) {
    revLights();
    revTotals();
  }
};

shifter.addEventListener('click', () => setMode(!isSport()));
syncShifter();

// ---------- Wake the free-tier analyzer (Render sleeps it after 15 idle min) ----------
const warmLinks = document.querySelectorAll('a[data-warm]');
if (warmLinks.length) {
  const warmed = new Set();
  const warm = (url) => {
    if (warmed.has(url)) return;
    warmed.add(url);
    fetch(url, { mode: 'no-cors', cache: 'no-store' }).catch(() => {});
  };
  window.addEventListener('load', () => warmLinks.forEach((a) => warm(a.href)), { once: true });
}
