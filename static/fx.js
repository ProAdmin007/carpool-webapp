// Animaties: knoppen die reageren, confetti na een afgeronde rit, tellers en balkjes.
// Los bestand (geen inline script i.v.m. de CSP). Met "minder beweging" op de telefoon blijft het rustig.
(function () {
  'use strict';
  var calm = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var COLORS = ['#108e77', '#2bb596', '#f2b134', '#5b8def', '#ef6f5e', '#b57bea'];
  function pick(list) { return list[Math.floor(Math.random() * list.length)]; }
  function store(key, value) { try { if (value === undefined) { var v = sessionStorage.getItem(key); sessionStorage.removeItem(key); return v; } sessionStorage.setItem(key, value); } catch (e) { return null; } }

  // Kleine knalletjes rond een knop.
  function burst(el) {
    var r = el.getBoundingClientRect();
    if (calm || r.bottom < 0 || r.top > innerHeight) return;
    for (var i = 0; i < 14; i++) {
      var d = document.createElement('span'), angle = (i / 14) * 2 * Math.PI, dist = 34 + Math.random() * 26;
      d.className = 'burst-dot';
      d.style.left = (r.left + r.width / 2) + 'px';
      d.style.top = (r.top + r.height / 2) + 'px';
      d.style.background = pick(COLORS);
      d.style.setProperty('--dx', Math.cos(angle) * (dist + r.width / 3) + 'px');
      d.style.setProperty('--dy', Math.sin(angle) * dist + 'px');
      document.body.appendChild(d);
      setTimeout(d.remove.bind(d), 900);
    }
  }

  // Confetti die van boven naar beneden dwarrelt.
  function confetti() {
    if (calm) return;
    for (var i = 0; i < 90; i++) {
      var c = document.createElement('span');
      c.className = 'confetti';
      c.style.left = Math.random() * 100 + 'vw';
      c.style.background = pick(COLORS);
      c.style.setProperty('--x', (Math.random() - 0.5) * 160 + 'px');
      c.style.setProperty('--r', (Math.random() - 0.5) * 1440 + 'deg');
      c.style.setProperty('--t', 1.8 + Math.random() * 1.6 + 's');
      c.style.setProperty('--d', Math.random() * 0.5 + 's');
      if (Math.random() < 0.4) { c.style.width = c.style.height = '9px'; c.style.borderRadius = '50%'; }
      document.body.appendChild(c);
      setTimeout(c.remove.bind(c), 4200);
    }
  }

  // Onthouden wat je aanklikte, zodat we het na het herladen van de pagina kunnen vieren.
  document.addEventListener('submit', function (e) {
    if (e.defaultPrevented) return;            // bv. "Weet je het zeker?" met Annuleren beantwoord
    var f = e.target, going = f.querySelector('input[name=going]');
    if (f.classList.contains('finish-form')) store('fx', 'confetti');
    else if (going && going.value === '1') {
      var forms = Array.prototype.slice.call(document.querySelectorAll('form[action="' + f.getAttribute('action') + '"]'));
      store('fx', 'going|' + f.getAttribute('action') + '|' + forms.indexOf(f));
    }
  });

  var fx = store('fx');
  var ok = document.querySelector('.alert.success');
  if (fx === 'confetti' && ok && /^Rit opgeslagen/.test(ok.textContent)) setTimeout(confetti, 250);
  if (fx && fx.indexOf('going|') === 0) {
    var parts = fx.split('|'), form = document.querySelectorAll('form[action="' + parts[1] + '"]')[+parts[2]];
    var btn = form && form.querySelector('.selected');
    if (btn) { btn.classList.add('just'); setTimeout(function () { burst(btn); }, 120); }
  }

  // Ja/Nee bij collega's en andere kleine knoppen: direct een kleine "pop".
  document.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('.mini-choice, .choice-btn');
    if (b) { b.classList.remove('just'); void b.offsetWidth; b.classList.add('just'); }
    var t = e.target.closest && e.target.closest('#theme-btn');
    if (t) { t.classList.remove('spin'); void t.offsetWidth; t.classList.add('spin'); }
  });

  // Getallen bij "Samen bespaard" tellen op als je erheen scrolt.
  function countUp(el) {
    var final = el.textContent, to = parseFloat(el.getAttribute('data-count'));
    var m = final.match(/^(\D*?)([\d.,]+)(.*)$/);   // bv. "€ 232" of "274 kg CO₂"
    if (calm || !m || !(to > 0)) return;
    var before = m[1], rest = m[3], start = null, dur = 1300;
    function step(t) {
      if (start === null) start = t;
      var p = Math.min(1, (t - start) / dur), eased = 1 - Math.pow(1 - p, 3);
      el.textContent = p < 1 ? before + Math.round(to * eased).toLocaleString('nl-NL') + rest : final;
      if (p < 1) requestAnimationFrame(step);
    }
    el.textContent = before + '0' + rest;
    requestAnimationFrame(step);
  }
  var savings = document.querySelector('.savings');
  if (savings) {
    var reveal = function () {
      savings.classList.add('inview');
      savings.querySelectorAll('[data-count]').forEach(countUp);
    };
    if ('IntersectionObserver' in window) {
      var io = new IntersectionObserver(function (entries) {
        if (entries[0].isIntersecting) { io.disconnect(); reveal(); }
      }, { threshold: 0.35 });
      io.observe(savings);
    } else reveal();
  }

  // Stand: balkjes "Zelf gereden" lopen vol als je het blok openklapt.
  document.querySelectorAll('details.stats-more').forEach(function (d) {
    function bars() {
      d.querySelectorAll('[data-pct]').forEach(function (b) {
        b.style.width = d.open ? b.getAttribute('data-pct') + '%' : '0';
      });
    }
    d.addEventListener('toggle', function () { requestAnimationFrame(function () { requestAnimationFrame(bars); }); });
    bars();
  });
})();
