document.documentElement.classList.add('js');
// Show only the fields that apply to the chosen sport and weather source.
document.querySelectorAll('[data-plan]').forEach(form => {
  const sync = () => form.querySelectorAll('[data-sports]').forEach(f => {
    f.hidden = f.disabled = !f.dataset.sports.split(' ').includes(form.sport.value);
  });
  form.addEventListener('change', e => { if (e.target.name === 'sport') sync(); }); sync();
});
document.querySelectorAll('[data-weather]').forEach(box => {
    const sync = () => box.querySelectorAll('[data-show]').forEach(el => {
    el.hidden = !el.dataset.show.split(' ').includes(box.querySelector('[name=weather_mode]:checked').value);
  });
  box.addEventListener('change', sync); sync();
});
// Confirmations fade by themselves, but wait while you point at or tab into them.
document.querySelectorAll('.toast').forEach(toast => {
  let timer;
  const close = () => { toast.classList.add('gone'); setTimeout(() => toast.remove(), 300); };
  const start = () => { clearTimeout(timer); timer = setTimeout(close, 6000); };
  const x = document.createElement('button');
  x.className = 'icon'; x.textContent = '✕'; x.setAttribute('aria-label', 'Dismiss');
  x.addEventListener('click', close);
  toast.append(x);
  for (const e of ['pointerenter', 'focusin']) toast.addEventListener(e, () => clearTimeout(timer));
  for (const e of ['pointerleave', 'focusout']) toast.addEventListener(e, start);
  start();
});
// Turn the new plan form into steps. Without this script it stays one long form that still works.
document.querySelectorAll('[data-steps]').forEach(form => {
  const steps = [...form.querySelectorAll('[data-step]')], submit = form.querySelector('[data-submit]');
  const list = document.createElement('ol'), back = document.createElement('button'), next = document.createElement('button');
  let at = 0;
  form.noValidate = true;
  list.className = 'stepper';
  steps.forEach((step, i) => {
    const li = document.createElement('li'), b = document.createElement('button');
    b.type = 'button'; b.innerHTML = `<b>${i + 1}</b><span>${step.dataset.step}</span>`;
    b.addEventListener('click', () => go(i));
    li.append(b); list.append(li); step.tabIndex = -1;
  });
  back.type = next.type = 'button';
  back.className = 'btn big quiet'; back.textContent = 'Back'; back.addEventListener('click', () => show(at - 1));
  next.className = 'btn big forward'; next.textContent = 'Next'; next.addEventListener('click', () => go(at + 1));
  submit.classList.add('forward');
  submit.before(back, next); form.before(list);

  const filled = leg => [...leg.querySelectorAll('[data-duration], [type=file]')].some(i => i.value);
  const show = (i, focus = true) => {
    at = i;
    steps.forEach((s, k) => { s.hidden = k !== i; });
    [...list.children].forEach((li, k) => {
      li.className = k < i ? 'done' : '';
      li.firstChild.toggleAttribute('aria-current', k === i);
      if (k === i) li.firstChild.setAttribute('aria-current', 'step');
    });
    back.hidden = i === 0; next.hidden = i === steps.length - 1; submit.hidden = !next.hidden;
    if (focus) { steps[i].focus({preventScroll: true}); list.scrollIntoView({block: 'nearest'}); }
  };
  // Each step is checked as you leave it, so problems show up next to the field that caused them.
  const check = i => {
    const legs = [...steps[i].querySelectorAll('fieldset[data-sports]')].filter(l => !l.hidden);
    if (legs.length) {
      form.querySelectorAll('[data-duration]').forEach(d => d.setCustomValidity(''));
      if (!legs.some(filled)) legs[0].querySelector('[data-duration]').setCustomValidity(
        legs.length > 1 ? 'Fill in at least one leg with a duration or a file.' : 'Enter a duration, or add a workout file or a route.');
    }
    const bad = [...steps[i].querySelectorAll('input, select')].find(f => !f.closest('[hidden]:not([data-step])') && !f.checkValidity());
    if (bad) { show(i, false); bad.reportValidity(); }
    return !bad;
  };
  const go = i => { for (let k = at; k < i; k++) if (!check(k)) return; show(i); };
  form.addEventListener('input', () => form.querySelectorAll('[data-duration]').forEach(d => d.setCustomValidity('')));
  form.addEventListener('submit', e => {
    if (at < steps.length - 1) { e.preventDefault(); go(at + 1); return; }
    if (!steps.every((_, i) => check(i))) e.preventDefault();
  });
  show(+form.dataset.start, false);
});
// Recovery items only matter once recovery is part of the plan.
document.querySelectorAll('[name=recovery]').forEach(box => {
  const sync = () => box.form.querySelectorAll('[data-after]').forEach(el => { el.hidden = !box.checked; });
  box.addEventListener('change', sync); sync();
});
// The product form asks about bags and water only for things you mix.
document.querySelectorAll('[data-product]').forEach(form => {
  const sync = () => {
    const type = form.type.value, mix = ['drink', 'electrolyte', 'recovery'].includes(type);
    form.querySelector('[data-protein]').hidden = type !== 'recovery';
    form.querySelector('[data-strong]').hidden = type === 'recovery';
    if (!mix) form.querySelector('[name=bag][value=""]').checked = true;
    const bag = form.bag.value === 'yes';
    form.querySelectorAll('[data-mix]').forEach(el => { el.hidden = !mix; });
    form.querySelectorAll('[data-bag]').forEach(el => { el.hidden = (el.dataset.bag === 'yes') !== bag; });
  };
  form.addEventListener('change', sync); sync();
});
document.querySelectorAll('[data-confirm]').forEach(f =>
  f.addEventListener('submit', e => { if (!confirm(f.dataset.confirm)) e.preventDefault(); }));
// Links to the folded plan open it.
const unfold = () => { const d = location.hash === '#plan' && document.getElementById('plan'); if (d) { d.open = true; d.scrollIntoView(); } };
addEventListener('hashchange', unfold); unfold();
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
// On a phone the history chart scrolls sideways, so start at the newest session.
document.querySelectorAll('.scroll:has(.had)').forEach(box => { box.scrollLeft = box.scrollWidth; });
document.querySelectorAll('[data-busy]').forEach(f => f.addEventListener('submit', () => {
  const b = f.querySelector('button');
  b.textContent = f.dataset.busy;
  setTimeout(() => { b.disabled = true; });
}));
addEventListener('pageshow', e => { if (e.persisted) location.reload(); });
const quiz = document.getElementById('quiz');
if (quiz) {
  const form = quiz.querySelector('[data-quiz]'), error = quiz.querySelector('[data-error]');
  const questions = quiz.querySelector('[data-questions]'), result = quiz.querySelector('[data-result]');
  document.querySelectorAll('[data-open=quiz]').forEach(b => b.addEventListener('click', () => {
    questions.hidden = false; result.hidden = error.hidden = true;
    quiz.showModal(); quiz.scrollTop = 0;
  }));
  quiz.querySelectorAll('[data-close]').forEach(b => b.addEventListener('click', () => quiz.close()));
  form.addEventListener('submit', async e => {
    e.preventDefault();
    let reply;
    try {
      const r = await fetch(form.action, {method: 'POST', body: new FormData(form)});
      reply = await r.json();
    } catch { reply = {error: "That didn't save. Reload the page and try again."}; }
    if (reply.error) { error.textContent = reply.error; error.hidden = false; return; }
    quiz.querySelector('[data-html]').innerHTML = document.getElementById('sodium').innerHTML = reply.html;
    document.querySelector('[data-open=quiz]').textContent = 'Answer again';
    questions.hidden = true; result.hidden = false; quiz.scrollTop = 0;
    result.querySelector('button').focus();
  });
}
