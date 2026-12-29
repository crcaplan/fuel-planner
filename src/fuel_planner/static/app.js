// Show only the fields that apply to the chosen sport and weather source.
document.querySelectorAll('[data-plan]').forEach(form => {
  const sync = () => form.querySelectorAll('[data-sports]').forEach(f => {
    f.hidden = f.disabled = !f.dataset.sports.split(' ').includes(form.sport.value);
  });
  form.sport.addEventListener('change', sync); sync();
});
document.querySelectorAll('[data-weather]').forEach(box => {
  const mode = box.querySelector('select');
  const sync = () => box.querySelectorAll('[data-show]').forEach(el => {
    el.hidden = !el.dataset.show.split(' ').includes(mode.value);
  });
  mode.addEventListener('change', sync); sync();
});
document.querySelectorAll('[data-confirm]').forEach(f =>
  f.addEventListener('submit', e => { if (!confirm(f.dataset.confirm)) e.preventDefault(); }));
document.querySelectorAll('[data-print]').forEach(b => b.addEventListener('click', () => print()));
const tip = document.getElementById('tip');
document.querySelectorAll('.chart').forEach(svg => {
  svg.addEventListener('pointermove', e => {
    const el = e.target.closest('[data-tip]');
    tip.hidden = !el;
    if (!el) return;
    tip.textContent = el.dataset.tip;
    tip.style.left = Math.max(8, Math.min(e.clientX + 12, innerWidth - tip.offsetWidth - 8)) + 'px';
    tip.style.top = e.clientY - tip.offsetHeight - 12 + 'px';
  });
  svg.addEventListener('pointerleave', () => { tip.hidden = true; });
});
document.querySelectorAll('[data-busy]').forEach(f => f.addEventListener('submit', () => {
  const b = f.querySelector('button');
  b.textContent = f.dataset.busy;
  setTimeout(() => { b.disabled = true; });
}));
addEventListener('pageshow', e => { if (e.persisted) location.reload(); });
