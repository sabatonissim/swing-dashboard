// v113 (28.12.2026): one headline, English -> Hebrew, asked from this server for api_server.py. Why: the translation services
// refused Render's address (HTTP 429 to every request, Google and MyMemory alike), so alerts and the stock page's headlines
// stayed in English. The server asks Google itself first and comes here when that fails.
// Vercel keeps every good answer for 30 days, so a headline translated once does not depend on Google again, also after a
// restart of the server. No key, no database. Checked every morning by data_health.py ("translate.vercel").
// Load: at most 8 headlines for a stock page: 100 pages a day = ~24,000 requests a month (Vercel's free plan: 1,000,000).
const MAX_CHARS = 700;              // the longest text the server sends is ~450 characters, a little more after prep_en
const UPSTREAM_MAX = 400;           // requests to Google in 10 minutes from one server
const UA = 'Mozilla/5.0';
const HEBREW = /[\u05d0-\u05ea]/;

let used = { since: 0, n: 0 };

function allow() {
  const now = Date.now();
  if (now - used.since > 600000) used = { since: now, n: 0 };
  if (used.n >= UPSTREAM_MAX) return false;
  used.n += 1;
  return true;
}

function answer(res, status, body, cache) {
  res.statusCode = status;
  res.setHeader('Content-Type', 'application/json; charset=utf-8');
  res.setHeader('Cache-Control', cache || 'no-store');
  res.setHeader('X-Robots-Tag', 'noindex');
  res.end(JSON.stringify(body));
}

async function get(url) {
  const r = await fetch(url, { headers: { 'User-Agent': UA }, signal: AbortSignal.timeout(4000) });
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}

const SERVICES = [
  ['gtx', async (q) => ((await get('https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=he&dt=t&q=' + q))[0] || [])
    .map((x) => (x && x[0]) || '').join('')],
  ['dict', async (q) => {
    let j = await get('https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl=en&tl=he&q=' + q);
    j = Array.isArray(j) ? j[0] : null;
    return Array.isArray(j) ? j[0] : j;
  }],
];

module.exports = async (req, res) => {
  // only /api/translate?q=...: another parameter would be a way around the stored copy
  const m = /^[^?]*\?q=([^&]+)$/.exec(String(req.url || ''));
  let text = '';
  try { text = m ? decodeURIComponent(m[1].replace(/\+/g, ' ')).trim() : ''; } catch (e) { text = ''; }
  if (!text || text.length > MAX_CHARS || !/[A-Za-z]{2}/.test(text)) return answer(res, 400, { error: 'bad request' });
  const failed = {};
  for (const [name, ask] of SERVICES) {
    if (!allow()) return answer(res, 429, { error: 'too many requests' });
    try {
      const he = await ask(encodeURIComponent(text));
      if (typeof he === 'string' && HEBREW.test(he)) return answer(res, 200, { he, via: name }, 'public, s-maxage=2592000');
      failed[name] = 'no Hebrew';
    } catch (e) {
      failed[name] = String(e.message || e).slice(0, 60);
    }
  }
  return answer(res, 502, { error: 'no translation', failed });
};
module.exports._reset = () => { used = { since: 0, n: 0 }; };
