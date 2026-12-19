// Toasts: glass capsules dropping from the top centre with a spring, at most three on screen.
// Host: the element passed to initToasts(), else the page's `#toasts` (looked up on first use).

import { springAnimate, SPRINGS, whenDone } from './motion.js';
import { Lens, gel } from './glass.js';
import { icon } from './icons.js';
import { escapeHtml } from './format.js';

const MAX = 3;
const ICONS = { info: 'info', success: 'check', warning: 'warn', error: 'warn' };
let root = null;

export function initToasts(el = document.getElementById('toasts')) {
  root = el;
}

/**
 * @param {'info'|'success'|'warning'|'error'} level
 * @param {string} text one short English sentence
 * @param {{action?:{label:string, run:Function}, ms?:number, sticky?:boolean}} opts
 */
export function toast(level, text, opts = {}) {
  if (!root) root = document.getElementById('toasts');
  if (!root || !text) return null;
  level = ICONS[level] ? level : 'info';
  for (const t of root.children) {
    if (t.dataset.text === text && !t.classList.contains('is-leaving')) {
      // A repeat: pulse the toast on screen, take the new action, re-arm with the toast's own duration.
      t.__gel && t.__gel.pulse();
      if (opts.action) setAction(t, opts.action);
      clearTimeout(t.__timer);
      if (!t.__sticky) t.__timer = setTimeout(() => dismiss(t), opts.ms || t.__ms);
      return t;
    }
  }
  const el = document.createElement('div');
  el.className = `toast toast-${level}`;
  el.dataset.text = text;
  el.setAttribute('role', level === 'error' ? 'alert' : 'status');
  el.tabIndex = 0;
  el.innerHTML = `<span class="toast-ic">${icon(ICONS[level])}</span><span class="toast-text">${escapeHtml(text)}</span>`;
  if (opts.action) setAction(el, opts.action);
  el.addEventListener('click', () => dismiss(el));
  // Keyboard: Escape or Delete dismisses the toast, like a click.
  el.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' && e.key !== 'Delete') return;
    e.preventDefault();
    e.stopPropagation();
    dismiss(el);
  });
  const live = Array.from(root.children).filter((t) => !t.classList.contains('is-leaving'));
  if (live.length >= MAX) dismiss(live.filter((t) => !t.__sticky).pop() || live[live.length - 1]);
  flip(() => root.prepend(el));
  const lens = new Lens(el, 'capsule', { strength: 0 });
  el.__lensRef = lens;
  el.__gel = gel(el, { amount: 0.6 });
  lens.animateStrength(1);
  springAnimate(el, [
    { transform: 'translateY(-40px) scale(0.74, 0.62)', opacity: 0 },
    { transform: 'translateY(0) scale(1)', opacity: 1 },
  ], SPRINGS.bouncy);
  el.__sticky = !!opts.sticky;
  el.__ms = level === 'error' ? 6000 : 3800;
  if (!opts.sticky) el.__timer = setTimeout(() => dismiss(el), opts.ms || el.__ms);
  return el;
}

/** Put the action button on a toast, replacing the one it has. */
function setAction(el, action) {
  const old = el.querySelector(':scope > .toast-action');
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'toast-action';
  b.textContent = action.label;
  b.addEventListener('click', (e) => {
    e.stopPropagation();
    action.run();
    dismiss(el);
  });
  if (old) old.replaceWith(b);
  else el.appendChild(b);
}

export function dismiss(el) {
  if (!el || el.classList.contains('is-leaving')) return;
  el.classList.add('is-leaving');
  clearTimeout(el.__timer);
  el.__lensRef && el.__lensRef.animateStrength(0, SPRINGS.sheetClose);
  const a = springAnimate(el, [
    { transform: 'translateY(0) scale(1)', opacity: 1 },
    { transform: 'translateY(-24px) scale(0.86)', opacity: 0 },
  ], SPRINGS.sheetClose);
  whenDone(a, () => {
    flip(() => el.remove());
    el.__lensRef && el.__lensRef.destroy();
  });
}

function flip(change) {
  const items = Array.from(root.children);
  const before = new Map(items.map((t) => [t, t.getBoundingClientRect().top]));
  change();
  for (const t of root.children) {
    if (!before.has(t) || t.classList.contains('is-leaving')) continue;
    const dy = before.get(t) - t.getBoundingClientRect().top;
    if (Math.abs(dy) > 0.5) springAnimate(t, [{ translate: `0 ${dy}px` }, { translate: '0 0' }], SPRINGS.bouncy, { composite: 'add', fill: 'none' });
  }
}
