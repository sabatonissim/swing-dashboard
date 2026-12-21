// v101: the Labor Department's weekly jobless-claims release (www.dol.gov/ui/data.pdf), read by this server for econ_refresh.py
// (GitHub Actions). Why: dol.gov answers from home but not GitHub's computers, so from 17.12.2026 the calendar's "previous"
// stayed at the database's 191K (week of 21.11) while the release said 181K. The job asks dol.gov first and comes here only
// when that fails. Not used by the site. No key, no database, nothing stored. One fixed address, no parameters.
// Load: at most ~10 runs on a release day, ~0.5 MB each, nothing on the other days (the job skips a week it already has).
const PDF_URL = 'https://www.dol.gov/ui/data.pdf';
const UA = 'SwingDesk/1.0 (+https://swing-desk-tau.vercel.app)';
const UPSTREAM_MAX = 30;            // requests to dol.gov in 10 minutes from one server (a release day = ~10)
const MAX_BYTES = 4 * 1024 * 1024;  // under Vercel's 4.5 MB answer limit; the release is ~0.5 MB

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

module.exports = async (req, res) => {
  // only /api/claims, with nothing after it: a parameter would be a way around the stored copy
  if (!/^\/api\/claims\/?$/.test(String(req.url || ''))) return fail(res, 400, 'bad request');
  if (!allow()) return fail(res, 429, 'too many requests');
  try {
    const r = await fetch(PDF_URL, { headers: { 'User-Agent': UA }, signal: AbortSignal.timeout(20000) });
    if (!r.ok) return fail(res, 502, 'HTTP ' + r.status);
    const buf = new Uint8Array(await r.arrayBuffer());
    if (buf.length > MAX_BYTES || String.fromCharCode(...buf.subarray(0, 5)) !== '%PDF-') return fail(res, 502, 'not the release');
    res.statusCode = 200;
    res.setHeader('Content-Type', 'application/pdf');
    res.setHeader('Cache-Control', 'public, s-maxage=900');
    res.setHeader('X-Robots-Tag', 'noindex');
    return res.end(buf);
  } catch (e) {
    return fail(res, 502, String(e.message || e).slice(0, 80));
  }
};
module.exports._reset = () => { used = { since: 0, n: 0 }; };
