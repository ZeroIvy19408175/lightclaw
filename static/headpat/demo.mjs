import { Headpat } from './headpat.mjs';

const svg = document.querySelector('#avatar');
const crown = document.querySelector('#crown');
const status = document.querySelector('#result');
const headpat = new Headpat();
let clear;
function react() {
  svg.setAttribute('data-pat', '');
  status.textContent = 'Prrr!';
  clearTimeout(clear);
  clear = setTimeout(() => {
    svg.removeAttribute('data-pat');
    status.textContent = '';
  }, 1350);
}
svg.addEventListener('pointermove', (event) => {
  const r = crown.getBoundingClientRect();
  const area = { x: r.x + r.width / 2, y: r.y + r.height / 2, rx: r.width / 2, ry: r.height / 2 };
  if (headpat.sample(event.clientX, event.clientY, performance.now() / 1000, area,
    event.pointerType === 'mouse' && !!event.buttons)) react();
}, { passive: true });
for (const event of ['pointerleave', 'pointercancel', 'pointerup']) {
  svg.addEventListener(event, () => headpat.reset(), { passive: true });
}
document.querySelector('#preview').addEventListener('click', react);
