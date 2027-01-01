// v121: the publishers' own pages with the number of a US economic release, read by this server for econ_refresh.py (GitHub
// Actions) when the page refuses GitHub's computers, like api/claims.js. Not used by the site. No key, no database, nothing
// stored. Only the addresses below: `src` picks one, and `month` (BEA's monthly PCE release) is a year and a month, nothing else.
// Load: the job asks the page itself first, and only while a number is missing: a few requests on a release day.
const PAGES = {
  'umich': 'https://www.sca.isr.umich.edu/',
  'umich-csv': 'https://www.sca.isr.umich.edu/files/tbmics.csv',
  'cb': 'https://www.conference-board.org/topics/consumer-confidence',
  'ism': 'https://www.prnewswire.com/news/institute-for-supply-management/',
  'gdp': 'https://www.bea.gov/data/gdp/gross-domestic-product',
};
const MONTHS = ['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november', 'december'];
const UA = 'SwingDesk/1.0 (+https://swing-desk-tau.vercel.app)';
const UPSTREAM_MAX = 40;            // requests to the publishers in 10 minutes from one server
const MAX_BYTES = 3 * 1024 * 1024;  // under Vercel's 4.5 MB answer limit; the largest page is ~0.4 MB

let used = { since: 0, n: 0 };

function allow() {
  const now = Date.now();
  if (now - used.since > 600000) used = { since: now, n: 0 };
  if (used.n >= UPSTREAM_MAX) return false;
  used.n += 1;
  return true;
}

function fail(res, status, error) {
  res.statusCode = status;
  res.setHeader('Content-Type', 'application/json; charset=utf-8');
  res.setHeader('Cache-Control', 'no-store');
  res.setHeader('X-Robots-Tag', 'noindex');
  res.end(JSON.stringify({ error }));
}

function addressOf(url) {
  const m = /^\/api\/econ\?src=([a-z-]{2,10})$/.exec(url);
  if (m) return Object.prototype.hasOwnProperty.call(PAGES, m[1]) ? PAGES[m[1]] : null;
  const p = /^\/api\/econ\?src=pce&month=(20\d\d)-(0[1-9]|1[0-2])$/.exec(url);
  if (!p) return null;
  const year = Number(p[1]), month = Number(p[2]);      // December's data comes out in January
  return `https://www.bea.gov/news/${month === 12 ? year + 1 : year}/personal-income-and-outlays-${MONTHS[month - 1]}-${year}`;
}

module.exports = async (req, res) => {
  const address = addressOf(String(req.url || ''));
  if (!address) return fail(res, 400, 'bad request');
  if (!allow()) return fail(res, 429, 'too many requests');
  try {
    const r = await fetch(address, { headers: { 'User-Agent': UA }, signal: AbortSignal.timeout(20000) });
    if (!r.ok) return fail(res, 502, 'HTTP ' + r.status);
    const text = await r.text();
    if (!text || text.length > MAX_BYTES) return fail(res, 502, 'not the page');
    res.statusCode = 200;
    res.setHeader('Content-Type', 'text/plain; charset=utf-8');     // never opened as a page of this site
    res.setHeader('X-Content-Type-Options', 'nosniff');
    res.setHeader('Cache-Control', 'public, s-maxage=900');
    res.setHeader('X-Robots-Tag', 'noindex');
    return res.end(text);
  } catch (e) {
    return fail(res, 502, String(e.message || e).slice(0, 80));
  }
};
module.exports._reset = () => { used = { since: 0, n: 0 }; };
