/* Front-end for the review downloader.
   Talks to the local Flask server; progress arrives as Server-Sent Events. */

const $ = (id) => document.getElementById(id);

const setup = $('setup'), progress = $('progress'), results = $('results');
let startedAt = 0;
let peakReviews = 0;

/* ---------- helpers ---------- */

function mmss(sec) {
  if (!sec || sec < 0) return '0:00';
  const m = Math.floor(sec / 60), s = sec % 60;
  if (m < 60) return `${m}:${String(s).padStart(2, '0')}`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

function showError(msg) {
  const el = $('form-error');
  el.textContent = msg;
  el.hidden = false;
}

function log(line) {
  const el = $('log');
  el.textContent += line + '\n';
  el.scrollTop = el.scrollHeight;
}

/* An ASIN is the 10-char code after /dp/ or /product-reviews/. Accept a
   pasted URL so the user never has to dig it out by hand. */
function extractAsin(raw) {
  const v = (raw || '').trim();
  const m = v.match(/\/(?:dp|gp\/product|product-reviews)\/([A-Z0-9]{10})/i);
  if (m) return m[1].toUpperCase();
  const bare = v.toUpperCase();
  return /^[A-Z0-9]{10}$/.test(bare) ? bare : '';
}

function selectedStars() {
  return [...document.querySelectorAll('#stars input:checked')].map((c) => +c.value);
}

/* ---------- star quick-picks ---------- */

document.querySelectorAll('[data-pick]').forEach((btn) => {
  btn.addEventListener('click', () => {
    const pick = btn.dataset.pick;
    const want = { all: [5, 4, 3, 2, 1], positive: [5, 4], critical: [3, 2, 1], none: [] }[pick];
    document.querySelectorAll('#stars input').forEach((c) => {
      c.checked = want.includes(+c.value);
    });
  });
});

/* ---------- marketplace detection ---------- */

$('detect').addEventListener('click', async () => {
  const asin = extractAsin($('asin').value);
  const note = $('detect-note');
  if (!asin) { showError('Enter a 10-character ASIN or a product link first.'); return; }
  $('form-error').hidden = true;

  note.hidden = false;
  note.className = 'note';
  note.textContent = 'Checking the marketplaces…';
  $('detect').disabled = true;

  try {
    const r = await fetch('/api/detect?asin=' + encodeURIComponent(asin));
    const d = await r.json();
    if (d.ok) {
      $('domain').value = d.domain;
      note.className = 'note ok';
      note.textContent = `Found on ${d.domain} — marketplace set for you.`;
    } else {
      note.className = 'note warn';
      note.textContent = d.error;
    }
  } catch {
    note.className = 'note warn';
    note.textContent = 'Could not reach Amazon to check. Pick the marketplace yourself.';
  } finally {
    $('detect').disabled = false;
  }
});

/* ---------- start / stop ---------- */

$('start').addEventListener('click', async () => {
  const asin = extractAsin($('asin').value);
  if (!asin) { showError('That is not a valid ASIN. It is 10 characters, e.g. B08H2Y91P1.'); return; }

  const stars = selectedStars();
  if (!stars.length) { showError('Pick at least one star rating to download.'); return; }
  $('form-error').hidden = true;

  const body = {
    asin,
    domain: $('domain').value,
    stars,
    coverage: $('coverage').value,
    formats: ['csv', 'json', 'xlsx'],
  };

  $('start').disabled = true;
  $('start').textContent = 'Starting…';

  try {
    const r = await fetch('/api/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const d = await r.json();
    if (!d.ok) { showError(d.error || 'Could not start.'); resetStart(); return; }

    startedAt = Date.now();
    peakReviews = 0;
    $('log').textContent = '';
    setup.hidden = true;
    results.hidden = true;
    progress.hidden = false;
  } catch (e) {
    showError('Could not reach the app. Is the black window still open?');
    resetStart();
  }
});

function resetStart() {
  $('start').disabled = false;
  $('start').textContent = 'Start download';
}

$('stop').addEventListener('click', () => {
  $('stop').disabled = true;
  $('stop').textContent = 'Stopping…';
  fetch('/api/stop', { method: 'POST' });
});

$('again').addEventListener('click', () => {
  results.hidden = true;
  progress.hidden = true;
  setup.hidden = false;
  resetStart();
});

/* ---------- live progress ---------- */

const STAGE_TEXT = {
  starting: 'Getting ready…',
  signin: 'Waiting for you to sign in',
  scraping: 'Downloading reviews',
  exporting: 'Saving your files',
  done: 'Finished',
  error: 'Something went wrong',
};

const es = new EventSource('/api/events');

es.onmessage = (ev) => {
  let d;
  try { d = JSON.parse(ev.data); } catch { return; }

  if (d.stage && STAGE_TEXT[d.stage]) $('stage').textContent = STAGE_TEXT[d.stage];
  if (d.message) {
    if (d.stage === 'log') log(d.message);
    else { $('message').textContent = d.message; log(d.message); }
  }

  if (typeof d.reviews === 'number') {
    peakReviews = Math.max(peakReviews, d.reviews);
    $('s-reviews').textContent = peakReviews.toLocaleString();
  }
  if (d.reviews_total) $('s-total').textContent = d.reviews_total.toLocaleString();

  if (typeof d.percent === 'number') {
    $('bar').style.width = Math.max(2, d.percent) + '%';
    $('s-pct').textContent = d.percent + '%';
  }

  if (d.segment_index && d.segment_total) {
    $('s-seg').textContent = `${d.segment_index}/${d.segment_total}`;
  }
  if (d.segment_label) {
    $('current').hidden = false;
    $('current-label').textContent = 'Now: ' + d.segment_label;
  }

  if (typeof d.elapsed === 'number') {
    $('s-elapsed').textContent = mmss(d.elapsed);
    // Straight-line estimate from progress so far. Rough by nature, so it is
    // labelled "est." and hidden until there is enough signal to mean anything.
    if (d.percent > 4 && d.percent < 100) {
      const total = d.elapsed / (d.percent / 100);
      $('s-eta').textContent = mmss(Math.round(total - d.elapsed));
    }
  }

  if (d.stage === 'done') finish(d);
  if (d.stage === 'error') {
    $('current').hidden = true;
    $('message').textContent = d.message;
  }
};

es.onerror = () => { $('stage').textContent = 'Connection lost — is the app still running?'; };

/* ---------- results ---------- */

function finish(d) {
  $('current').hidden = true;
  $('bar').style.width = '100%';
  $('s-eta').textContent = '—';

  const s = d.summary || {};
  const cells = [
    ['reviews saved', (s.reviews_downloaded || 0).toLocaleString()],
    ['average rating', s.average_rating ?? '—'],
    ['verified', (s.verified_purchases || 0).toLocaleString()],
    ['with photos', (s.with_images || 0).toLocaleString()],
  ];
  if (s.reviews_reported_by_amazon) {
    cells.push(['of Amazon’s total', s.reviews_reported_by_amazon.toLocaleString()]);
    cells.push(['coverage', (s.coverage_pct ?? 0) + '%']);
  }
  $('result-summary').innerHTML = cells
    .map(([lbl, num]) => `<div class="stat"><span class="num">${num}</span><span class="lbl">${lbl}</span></div>`)
    .join('');

  $('downloads').innerHTML = (d.files || [])
    .map((f) => {
      const kind = f.split('.').pop().toUpperCase();
      return `<a class="dl" href="/api/download/${encodeURIComponent(f)}">Download ${kind}</a>`;
    })
    .join('');

  // Be honest when Amazon truncated a pool rather than implying completeness.
  const capped = s.capped_segments || [];
  const note = $('cap-note');
  if (capped.length) {
    const stars = [...new Set(capped.map((c) => c.split('/')[0]).filter((x) => x.endsWith('_star')))]
      .map((x) => x.replace('_star', '').replace('five', '5').replace('four', '4')
        .replace('three', '3').replace('two', '2').replace('one', '1'));
    note.hidden = false;
    note.textContent =
      'Note: Amazon limits how deep any single filter can go, and it cut off '
      + (stars.length ? `the ${stars.join(', ')} star ` : 'some ')
      + 'reviews. Those counts are a floor, not the full total — everything else is complete.';
  } else {
    note.hidden = true;
  }

  results.hidden = false;
  $('stop').disabled = false;
  $('stop').textContent = 'Stop';
  resetStart();
}
