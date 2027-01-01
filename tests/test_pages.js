// v35: api/page.js with a fake API: what a search engine gets for each kind of page, and that the site's files fit together.
// No network and no packages. In GitHub Actions: node tests/test_pages.js (tests.yml). On the owner's computer, where there is
// no node: tests/local_check/check-pages.html runs this same file in the browser.
const fs = require('fs');
const path = require('path');
const page = require('../api/page.js');
const C = require('../api/_content.js');

const ROOT = path.join(__dirname, '..');
const read = (f) => fs.readFileSync(path.join(ROOT, f), 'utf8');
const SITE = 'https://swing-desk-tau.vercel.app';
let failed = 0;
let passed = 0;
function ok(cond, msg) {
  if (cond) passed += 1;
  else { failed += 1; console.log(`FAILED: ${msg}`); }
}

const KO = {
  known: true, ticker: 'KO', name: 'The Coca-Cola Company', sector: 'Consumer Staples', market_cap: 414e9,
  numbers: { as_of: '2026-11-03', close: 71.25, from_high: -3.2, chg_1m: 1.5, chg_3m: -2, rs: 72, stage: 2 },
  profile: {
    en: { summary: 'The Coca-Cola Company is a beverage company.', what: 'It sells concentrates.', revenue: 'Concentrate sales.', products: 'Coca-Cola, Sprite.', customers: '' },
    he: { summary: 'Coca-Cola היא חברת משקאות.', what: 'היא מוכרת תרכיזים.', revenue: 'מכירת תרכיזים.', products: 'Coca-Cola, Sprite.', customers: '' },
  },
  facts: { industry: 'Beverages', hq: 'Atlanta, GA', employees: 65900 },
  source: { kind: 'sec-10k', url: 'https://www.sec.gov/Archives/edgar/data/21344/x.htm', filed: '2026-02-20' },
  scan: { pattern: 'cup_handle', day: '2026-11-02' }, next_report: '2026-11-20',
  peers: [{ ticker: 'PEP', name: 'PepsiCo, Inc.', langs: ['en', 'he'] }, { ticker: 'XYZ', name: 'Only English Inc.', langs: ['en'] }],
};
const ONLY_EN = { ...KO, ticker: 'ENG', name: 'English Only Inc.', profile: { en: KO.profile.en } };
const NO_PROFILE = { known: true, ticker: 'BARE', name: 'Bare Inc.', sector: 'Energy', market_cap: 2e9, numbers: KO.numbers };
const NASTY = {
  ...KO, ticker: 'BAD', name: 'Bad"><script>alert(1)</script> Inc.',
  profile: { en: { summary: '<img src=x onerror=alert(1)> makes </script><script>alert(2)</script> things.', what: '<b>x</b>' } },
  source: { kind: 'sec-10k', url: 'javascript:alert(1)', filed: '2026-02-20' },
};
const ROWS = { KO, ENG: ONLY_EN, BARE: NO_PROFILE, BAD: NASTY };
const INDEX = {
  stocks: [
    { ticker: 'KO', name: 'The Coca-Cola Company', sector: 'Consumer Staples', langs: ['en', 'he'], day: '2026-11-03' },
    { ticker: 'ENG', name: 'English Only Inc.', sector: 'Energy', langs: ['en'], day: '2026-11-03' },
    { ticker: 'NOSEC', name: 'No Sector Inc.', sector: null, langs: ['en', 'he'], day: null },
  ],
};

let apiDown = false;
global.fetch = async (url) => {
  if (apiDown) throw new Error('down');
  const m = /\/api\/seo\/stock\/([^/?]+)/.exec(url);
  const body = m ? (ROWS[decodeURIComponent(m[1])] || { known: false, ticker: m[1] }) : (/\/api\/seo\/index/.test(url) ? INDEX : null);
  return { ok: !!body, status: body ? 200 : 404, json: async () => body };
};

async function get(query) {
  const res = { statusCode: 0, headers: {}, body: '', setHeader(k, v) { this.headers[k.toLowerCase()] = v; }, end(b) { this.body = b || ''; } };
  await page({ query, url: '/api/page' }, res);
  return res;
}
const has = (r, s) => r.body.includes(s);
const headOf = (r) => r.body.slice(0, r.body.indexOf('</head>'));
function linkedData(r) {
  const out = [];
  const re = /<script type="application\/ld\+json">([\s\S]*?)<\/script>/g;
  for (let m = re.exec(headOf(r)); m; m = re.exec(headOf(r))) out.push(JSON.parse(m[1]));
  return out;
}
const types = (r) => linkedData(r).flatMap((x) => x['@graph'].map((g) => g['@type']));

async function run() {
  // ---- the files fit together ----
  const index = read('index.html');
  const vercel = JSON.parse(read('vercel.json'));
  ok(/^<!DOCTYPE html>\n<html lang="en" dir="ltr">/.test(index), 'index.html starts with lang="en"');
  ['<!--seo-head-start-->', '<!--seo-head-end-->', '<div id="page-home">', '<div id="page-deepdive" style="display:none;">', '<div id="deepdive-content"></div>',
    '<div id="page-pulse" style="display:none;">', '<div id="page-backtest" style="display:none;">', '<div id="page-portfolio" style="display:none;">']
    .forEach((s) => ok(index.split(s).length === 2, `index.html has exactly one ${s} (api/page.js replaces it)`));
  // v80q: an observer made inside a drawing function that reports size 0 while hidden = a drawing loop forever
  // (the heatmap redrew 503 tiles ~15 times a second on every page). One observer; a hidden map is not drawn.
  {
    const hm = index.slice(index.indexOf('function renderHeatmap('), index.indexOf('// ---- Fear & Greed ----'));
    ok(hm.includes('!heatmapResizeObserver') && hm.includes('newWidth < 50'), 'renderHeatmap: one ResizeObserver, a hidden map (width 0) is not redrawn');
  }
  ok(index.includes('this.anim=tr.animate('), 'the index strip moves with a browser animation, not a frame loop');
  // v89 (security review 10.12.2026): &#39; from escH turns back into ' before an onclick runs — a value passed to a function
  // inside on*="..." must go through jsq() (or tkClean() for a ticker), never escH()
  const badHandlers = index.match(/on(?:click|keydown|change|input)="[^"]*'\$\{escH\(/g) || [];
  ok(!badHandlers.length, `escH inside a handler's quotes (use jsq): ${badHandlers.slice(0, 3).join(' | ')}`);
  const jsqSrc = /function jsq\(x\)\{[^\n]*\}/.exec(index);
  ok(!!jsqSrc, 'index.html has jsq');
  if (jsqSrc) {
    const escH = (x) => String(x == null ? '' : x).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const jsq = new Function('escH', `${jsqSrc[0]}; return jsq;`)(escH);
    const attr = jsq("A');alert(1);('").replace(/&#39;/g, "'").replace(/&quot;/g, '"').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
    let got = null;
    new Function('f', `f('${attr}')`)((v) => { got = v; });
    ok(got === "A');alert(1);('", `jsq keeps a quote inside the string: ${got}`);
  }
  ok(!read('.vercelignore').includes('sitemap.xml'), '.vercelignore: no static sitemap (a file would win over the rewrite)');
  ok(read('.vercelignore').includes('!api'), '.vercelignore lets api/ through');
  ok(read('robots.txt').includes('Disallow: /api/') && read('robots.txt').includes(`Sitemap: ${SITE}/sitemap.xml`), 'robots.txt');
  ok(vercel.functions['api/page.js'].includeFiles === 'index.html', 'the function gets index.html');
  const kinds = new Set();
  vercel.rewrites.forEach((r) => {
    const q = new URLSearchParams(r.destination.split('?')[1]);
    kinds.add(q.get('kind'));
    ok(r.destination.startsWith('/api/page?'), `rewrite ${r.source} goes to the function`);
    ok(r.source.startsWith('/he') === (q.get('lang') === 'he') || !q.get('lang'), `rewrite ${r.source} has the right language`);
  });
  ['stock', 'home', 'app', 'stocks', 'learn-index', 'learn', 'doc', 'sitemap'].forEach((k) => ok(kinds.has(k), `a rewrite goes to ${k}`));
  // v49: every screen of the app has an address. The same names in four places: the rewrites, APP_VIEWS (api/page.js),
  // and in index.html the addresses the app writes (APP_PATH_RE) and the titles it sets (PAGE_TITLES).
  const sources = vercel.rewrites.map((x) => x.source);
  Object.keys(page.APP_VIEWS).forEach((view) => {
    const v = page.APP_VIEWS[view];
    ok(sources.some((x) => x.startsWith('/:view(') && x.includes(view)) && sources.some((x) => x.startsWith('/he/:view(') && x.includes(view)), `rewrites for /${view} in both languages`);
    ok(index.includes(`\\/${view}`), `index.html knows the address /${view}`);
    ['en', 'he'].forEach((l) => ok(index.includes(`${l}: '${v[l].title}'`), `index.html has the ${l} title of /${view}`));
    v.subs.forEach((sub) => {
      ok(sources.includes(`/${view}/:sub(${v.subs.join('|')})`) && sources.includes(`/he/${view}/:sub(${v.subs.join('|')})`), `rewrites for /${view}/${sub}`);
      ok(index.includes(`'/${sub}'`), `index.html writes the address /${view}/${sub}`);
    });
  });
  const staticTitle = /<title>([^<]*)<\/title>/.exec(index)[1];
  ok(staticTitle === 'Swing Desk — Stock Scanner, Technical Analysis &amp; Market News', 'the English title in index.html');
  ok(index.includes('Swing Desk — Stock Scanner, Technical Analysis & Market News\', he: \'Swing Desk — סורק מניות'), 'HOME_TITLES in the script');
  const slugs = new Set(C.ARTICLES.map((a) => a.slug));
  const hrefs = [...index.matchAll(/href="(\/[^"]*)"/g)].map((m) => m[1]);
  hrefs.filter((h) => /\/learn\//.test(h)).forEach((h) => ok(slugs.has(h.split('/').pop()), `index.html links to a real guide: ${h}`));
  hrefs.filter((h) => /\/stock\//.test(h)).forEach((h) => ok(C.POPULAR.includes(h.split('/').pop()), `footer stock is in POPULAR: ${h}`));
  C.POPULAR.forEach((t) => ok(hrefs.includes(`/stock/${t}`) && hrefs.includes(`/he/stock/${t}`), `footer links to ${t} in both languages`));
  const staticLd = JSON.parse(/<script type="application\/ld\+json">([\s\S]*?)<\/script>/.exec(index)[1]);
  ok(staticLd['@graph'].length === 4, 'the JSON-LD in index.html parses');

  // v62: the holiday / early-close line on the home page = NYSE's own list (nyse.com/markets/hours-calendars, read 17.11.2026).
  // The same closed days are checked in tests/test_core.py against api_server._nyse_holidays.
  const nyseSrc = /function nyseSpecialDays\(year\)\{[\s\S]*?\n\}\n/.exec(index);
  ok(!!nyseSrc, 'index.html has nyseSpecialDays');
  if (nyseSrc) {
    const nyse = new Function(`${nyseSrc[0]}; return nyseSpecialDays;`)();
    const NYSE_OFFICIAL = {
      2026: { closed: ['01-01', '01-19', '02-16', '04-03', '05-25', '06-19', '07-03', '09-07', '11-26', '12-25'], early: ['11-27', '12-24'] },
      2027: { closed: ['01-01', '01-18', '02-15', '03-26', '05-31', '06-18', '07-05', '09-06', '11-25', '12-24'], early: ['11-26'] },
      2028: { closed: ['01-17', '02-21', '04-14', '05-29', '06-19', '07-04', '09-04', '11-23', '12-25'], early: ['07-03', '11-24'] },
    };
    Object.entries(NYSE_OFFICIAL).forEach(([y, want]) => {
      const got = nyse(Number(y));
      ['closed', 'early'].forEach((k) => {
        const days = Object.keys(got).filter((d) => got[d].kind === k).map((d) => d.slice(5)).sort().join(',');
        ok(days === want[k].join(','), `NYSE ${k} days ${y}: ${days}`);
      });
    });
  }

  // ---- names and text helpers ----
  const names = {
    'The Coca-Cola Company': 'Coca-Cola', 'JPMorgan Chase & Co.': 'JPMorgan Chase', 'Alphabet Inc.': 'Alphabet', 'Meta Platforms, Inc.': 'Meta Platforms',
    'UnitedHealth Group Incorporated': 'UnitedHealth', 'Uber Technologies, Inc.': 'Uber Technologies', 'Microsoft Corp': 'Microsoft', '3M Company': '3M',
    'AT&T Inc.': 'AT&T', 'Carnival Corporation & plc': 'Carnival', 'Procter & Gamble Company': 'Procter & Gamble', 'Johnson & Johnson': 'Johnson & Johnson',
    'KO': 'KO', 'Coca-Cola Company (The)': 'Coca-Cola', 'Home Depot, Inc. (The)': 'Home Depot', 'Berkshire Hathaway Inc. New': 'Berkshire Hathaway',
    'Astera Labs, Inc. Common Stock': 'Astera Labs', 'Goldman Sachs Group, Inc. (The)': 'Goldman Sachs',
  };
  Object.keys(names).forEach((n) => ok(page.shortName(n) === names[n], `shortName(${n}) = ${page.shortName(n)}`));
  ok(page.cut('short', 158) === 'short', 'cut keeps short text');
  const longCut = page.cut('word '.repeat(60), 100);
  ok(longCut.length <= 100 && longCut.endsWith('…') && !longCut.includes('word …'), `cut: ${longCut}`);

  // ---- a stock page ----
  let r = await get({ kind: 'stock', lang: 'en', ticker: 'KO' });
  ok(r.statusCode === 200, 'KO 200');
  ok(has(r, '<title>Coca-Cola (KO) Stock: Chart, Technical Analysis &amp; Earnings | Swing Desk</title>'), 'KO title');
  ok(has(r, `<link rel="canonical" href="${SITE}/stock/KO">`), 'KO canonical');
  ok(has(r, `hreflang="he" href="${SITE}/he/stock/KO"`) && has(r, `hreflang="en" href="${SITE}/stock/KO"`) && has(r, `hreflang="x-default" href="${SITE}/stock/KO"`), 'KO hreflang');
  ok(has(r, '<meta name="robots" content="index, follow">'), 'KO is listed');
  ok(has(r, '<html lang="en"'), 'KO html lang');
  ok(has(r, '<div id="page-home" style="display:none;">') && has(r, '<div id="page-deepdive">') && !has(r, '<div id="page-deepdive" style="display:none;">'), 'the analysis page is the one showing');
  ok(has(r, 'id="seo-stock"') && has(r, 'data-ticker="KO"') && has(r, 'data-lang="en"'), 'KO block');
  ['<h1>Coca-Cola', 'The Coca-Cola Company is a beverage company.', 'Atlanta, GA', '65,900', '$414.0B', '$71.25', '+1.5%', '-2.0%', '-3.2%', 'Stage 2 (uptrend)', 'Nov 20, 2026',
    'href="/learn/cup-and-handle">Cup &amp; Handle', 'href="/stock/PEP"', 'href="/stock/XYZ"', 'href="/stocks"', 'href="/learn/rs-rating"', C.DISCLAIMER.en, 'rel="nofollow noopener"', 'Nov 3, 2026']
    .forEach((s) => ok(has(r, s), `KO page has ${s}`));
  ok(/window\.__seoStock=\{"ticker":"KO","titles":\{"en":"Coca-Cola \(KO\)[^"]*","he":"מניית Coca-Cola \(KO\)/.test(r.body), 'the app gets both titles');
  ok(r.headers['cache-control'].includes('s-maxage=21600'), 'KO is kept by the CDN');
  ok(types(r).includes('Corporation') && types(r).includes('BreadcrumbList') && types(r).includes('WebPage'), 'KO structured data');
  const corp = linkedData(r)[0]['@graph'].find((g) => g['@type'] === 'Corporation');
  ok(corp.tickerSymbol === 'KO' && corp.numberOfEmployees.value === 65900, 'KO corporation');
  const head = headOf(r);
  ok(head.split('<title>').length === 2 && head.split('rel="canonical"').length === 2, 'one title and one canonical');
  const desc = /<meta name="description" content="([^"]*)"/.exec(r.body)[1];
  ok(desc.length <= 158 && desc.startsWith('Coca-Cola (KO):'), `KO description: ${desc}`);

  r = await get({ kind: 'stock', lang: 'he', ticker: 'KO' });
  ok(has(r, '<html lang="he"'), 'he html lang');
  ok(has(r, `<link rel="canonical" href="${SITE}/he/stock/KO">`), 'he canonical');
  ok(has(r, '<title>מניית Coca-Cola (KO)'), 'he title');
  ok(has(r, 'data-lang="he" dir="rtl"'), 'he block is right to left');
  ['Coca-Cola היא חברת משקאות.', 'איך העסק עובד', 'href="/he/learn/cup-and-handle">כוס וידית', 'href="/he/stock/PEP"', '20.11.2026', 'שלב 2 (מגמת עלייה)', 'צריכה בסיסית', C.DISCLAIMER.he]
    .forEach((s) => ok(has(r, s), `he page has ${s}`));
  ok(!has(r, 'href="/he/stock/XYZ"'), 'no link to a Hebrew page that is not listed');
  ok(!has(r, '>Beverages<'), 'no English industry name in the Hebrew facts');

  // addresses
  for (const [ticker, lang, to] of [['ko', 'en', '/stock/KO'], ['BRK.B', 'en', '/stock/BRK-B'], ['brk-b', 'he', '/he/stock/BRK-B']]) {
    r = await get({ kind: 'stock', lang, ticker });
    ok(r.statusCode === 301 && r.headers.location === to, `${ticker} -> ${to} (${r.statusCode} ${r.headers.location})`);
  }
  r = await get({ kind: 'stock', lang: 'en', ticker: '<img src=x>' });
  ok(r.statusCode === 404 && has(r, 'noindex') && !has(r, '<img src=x>'), 'a bad address is refused and not repeated in the page');
  r = await get({ kind: 'stock', lang: 'en', ticker: '^GSPC' });
  ok(r.statusCode === 200 && has(r, 'noindex, follow') && has(r, '<div id="page-deepdive">'), 'an index opens in the app, not listed');
  ok(!has(r, 'id="seo-stock"'), 'no block for an index');

  // unknown, thin, one language, API down
  r = await get({ kind: 'stock', lang: 'en', ticker: 'NOPE' });
  ok(r.statusCode === 200 && has(r, 'noindex, follow') && !has(r, 'id="seo-stock"') && r.headers['cache-control'].includes('s-maxage=3600'), 'unknown stock');
  ok(has(r, '<title>NOPE — stock analysis'), 'unknown stock title');
  r = await get({ kind: 'stock', lang: 'en', ticker: 'BARE' });
  ok(has(r, 'noindex, follow') && has(r, 'id="seo-stock"') && has(r, '$71.25') && !headOf(r).includes('hreflang'), 'a stock without a profile: works, not listed');
  r = await get({ kind: 'stock', lang: 'en', ticker: 'ENG' });
  ok(has(r, 'content="index, follow"') && !headOf(r).includes('hreflang="he"'), 'English only: listed, no Hebrew alternate');
  r = await get({ kind: 'stock', lang: 'he', ticker: 'ENG' });
  ok(has(r, 'noindex, follow') && !headOf(r).includes('hreflang'), 'no Hebrew profile: the Hebrew page is not listed');
  ok(has(r, 'dir="rtl"') && !has(r, 'It sells concentrates'), 'and shows no English profile text');
  apiDown = true;
  r = await get({ kind: 'stock', lang: 'en', ticker: 'KO' });
  ok(r.statusCode === 200 && has(r, 'content="index, follow"') && r.headers['cache-control'].includes('s-maxage=60'), 'API down: still a page, kept for a minute only');
  ok(has(r, '<title>KO — stock analysis'), 'API down: title');
  apiDown = false;

  // nothing from the data can reach the page as markup
  r = await get({ kind: 'stock', lang: 'en', ticker: 'BAD' });
  ok(!has(r, '<img src=x') && !has(r, '<script>alert') && !has(r, '<b>x</b>'), 'profile text is escaped');
  ok(!has(r, 'javascript:alert') || !/href="javascript:/.test(r.body), 'a bad source address is not a link');
  linkedData(r).forEach((x) => ok(!JSON.stringify(x).includes('\\u003c'), 'JSON-LD parses back'));
  ok(!/<\/script><script>alert/.test(headOf(r)), 'the JSON-LD cannot close its own script tag');

  // ---- the Hebrew home page ----
  r = await get({ kind: 'home', lang: 'he' });
  ok(has(r, '<html lang="he"') && has(r, `<link rel="canonical" href="${SITE}/he">`) && has(r, '<title>Swing Desk — סורק מניות'), 'he home');
  ok(has(r, '<div id="page-home">') && !has(r, 'id="seo-stock"'), 'he home shows the home page');
  ok(has(r, `hreflang="en" href="${SITE}/"`) && has(r, `hreflang="he" href="${SITE}/he"`), 'he home hreflang');
  ok(types(r).includes('WebSite'), 'he home structured data');
  // v58: a page the browser already has comes back as "not changed" (304), not 650 KB again
  const tag = r.headers.etag;
  ok(/^W\/"[0-9a-f]+-[0-9a-f]+"$/.test(tag || ''), `he home has an ETag (${tag})`);
  const again = { statusCode: 0, headers: {}, body: '', setHeader(k, v) { this.headers[k.toLowerCase()] = v; }, end(b) { this.body = b || ''; } };
  await page({ query: { kind: 'home', lang: 'he' }, url: '/api/page', headers: { 'if-none-match': tag } }, again);
  ok(again.statusCode === 304 && again.body === '', 'the same page asked with its ETag = 304, no body');
  const other = await get({ kind: 'home', lang: 'en' });
  ok(other.headers.etag && other.headers.etag !== tag, 'another page, another ETag');
  ok(page.etagOf('a') !== page.etagOf('b') && page.etagOf('ab') === page.etagOf('ab'), 'etagOf');

  // ---- v49: the app's other screens ----
  r = await get({ kind: 'app', lang: 'en', view: 'market' });
  ok(r.statusCode === 200 && has(r, `<link rel="canonical" href="${SITE}/market">`) && has(r, '<title>US Market Today'), 'market page');
  ok(has(r, '<div id="page-pulse">') && has(r, '<div id="page-home" style="display:none;">'), 'the market screen is the one showing');
  ok(has(r, 'content="index, follow"') && has(r, `hreflang="he" href="${SITE}/he/market"`), 'market page is listed, with its Hebrew twin');
  r = await get({ kind: 'app', lang: 'he', view: 'market', sub: 'calendar' });
  ok(has(r, '<html lang="he"') && has(r, `<link rel="canonical" href="${SITE}/he/market/calendar">`) && has(r, '<div id="page-pulse">'), 'he market calendar');
  ok(has(r, 'noindex, follow') && !headOf(r).includes('hreflang'), 'a tab of a screen is not listed');
  r = await get({ kind: 'app', lang: 'he', view: 'performance', sub: 'stats' });
  ok(r.statusCode === 200 && has(r, '<div id="page-backtest">') && has(r, '<title>תוצאות הסורק'), 'he performance stats');
  r = await get({ kind: 'app', lang: 'en', view: 'portfolio' });
  ok(r.statusCode === 200 && has(r, '<div id="page-portfolio">') && has(r, 'noindex, follow'), 'portfolio: works, not listed');
  r = await get({ kind: 'app', lang: 'en', view: 'stock' });
  ok(r.statusCode === 200 && has(r, '<div id="page-deepdive">') && has(r, '<div id="deepdive-content"></div>') && has(r, 'noindex, follow'), 'the analysis page with no stock');
  for (const q of [{ view: 'nope' }, { view: 'market', sub: 'nope' }, { view: 'portfolio', sub: 'stats' }, { view: 'constructor' }, {}]) {
    r = await get({ kind: 'app', lang: 'en', ...q });
    ok(r.statusCode === 404, `an unknown screen is refused: ${JSON.stringify(q)}`);
  }

  // ---- guides ----
  r = await get({ kind: 'learn-index', lang: 'en' });
  ok(r.statusCode === 200 && has(r, `<link rel="canonical" href="${SITE}/learn">`), 'learn index');
  C.ARTICLES.forEach((a) => ok(has(r, `href="/learn/${a.slug}"`), `the index lists ${a.slug}`));
  r = await get({ kind: 'learn-index', lang: 'he' });
  ok(has(r, 'dir="rtl"') && has(r, `<link rel="canonical" href="${SITE}/he/learn">`), 'he learn index');
  C.ARTICLES.forEach((a) => ok(has(r, `href="/he/learn/${a.slug}"`), `the Hebrew index lists ${a.slug}`));

  ok(C.ARTICLES.length === 24 && slugs.size === 24, `24 guides (${C.ARTICLES.length})`);
  ok(C.ARTICLES.every((a) => C.GROUPS.some((g) => g.id === a.group)), 'every guide is in a group');
  Object.keys(C.PATTERNS).forEach((p) => ok(slugs.has(C.PATTERNS[p].slug), `pattern ${p} has a guide`));
  const titles = new Set();
  for (const a of C.ARTICLES) {
    (a.related || []).forEach((s) => ok(slugs.has(s), `${a.slug} related ${s}`));
    for (const lang of ['en', 'he']) {
      const x = a[lang];
      const prefix = lang === 'he' ? '/he' : '';
      r = await get({ kind: 'learn', lang, slug: a.slug });
      ok(r.statusCode === 200, `${a.slug} ${lang} 200`);
      ok(has(r, `<link rel="canonical" href="${SITE}${prefix}/learn/${a.slug}">`), `${a.slug} ${lang} canonical`);
      ok(has(r, `<html lang="${lang}" dir="${lang === 'he' ? 'rtl' : 'ltr'}">`), `${a.slug} ${lang} direction`);
      ok(types(r).includes('Article') && types(r).includes('BreadcrumbList'), `${a.slug} ${lang} structured data`);
      ok(x.description.length >= 70 && x.description.length <= 200, `${a.slug} ${lang} description length ${x.description.length}`);
      ok(!titles.has(x.title), `${a.slug} ${lang} title is unique`);
      titles.add(x.title);
      const words = x.body.replace(/<[^>]+>/g, ' ').trim().split(/\s+/).length;
      ok(words >= 150, `${a.slug} ${lang} has text of its own: ${words} words`);
      ok(x.body.split('<h1').length === 1, `${a.slug} ${lang}: the page's only h1 comes from the template`);
      [...x.body.matchAll(/href="([^"]*)"/g)].map((m) => m[1]).forEach((h) => {
        ok(lang === 'he' ? h.startsWith('/he/') : !h.startsWith('/he'), `${a.slug} ${lang} links within its language: ${h}`);
        const m = /\/learn\/(.+)$/.exec(h);
        ok(!m || slugs.has(m[1]), `${a.slug} ${lang} links to a real guide: ${h}`);
      });
      ok(!/\b(you should|buy now|sell now|we recommend|good investment)\b/i.test(x.body), `${a.slug} ${lang}: no advice wording`);
      if (lang === 'he') {
        ok(/[א-ת]/.test(x.title) && /[א-ת]/.test(x.body), `${a.slug} he is in Hebrew`);
        ok(!/איתות/.test(x.body + x.title + x.description), `${a.slug} he: "סריקות", not "איתותים"`);
        ok(!/ממליצים|כדאי לקנות|כדאי למכור/.test(x.body), `${a.slug} he: no advice wording`);
      }
    }
  }
  r = await get({ kind: 'learn', lang: 'en', slug: 'no-such-guide' });
  ok(r.statusCode === 404 && has(r, 'noindex'), 'an unknown guide is a real 404');

  // ---- about, privacy, terms ----
  for (const doc of ['about', 'privacy', 'terms']) {
    for (const lang of ['en', 'he']) {
      r = await get({ kind: 'doc', lang, doc });
      const prefix = lang === 'he' ? '/he' : '';
      ok(r.statusCode === 200 && has(r, `<link rel="canonical" href="${SITE}${prefix}/${doc}">`), `${doc} ${lang}`);
      ok(has(r, C.DOCS[doc][lang].heading), `${doc} ${lang} heading`);
      ok(has(r, `href="${prefix}/privacy"`) && has(r, `href="${prefix}/terms"`), `${doc} ${lang} footer`);
    }
  }
  r = await get({ kind: 'doc', lang: 'en', doc: 'nothing' });
  ok(r.statusCode === 404, 'an unknown document');

  // ---- the list of stocks ----
  r = await get({ kind: 'stocks', lang: 'en' });
  ok(has(r, 'Consumer Staples') && has(r, 'href="/stock/KO"') && has(r, 'href="/stock/ENG"') && has(r, 'href="/stock/NOSEC"'), 'stocks list');
  r = await get({ kind: 'stocks', lang: 'he' });
  ok(has(r, 'צריכה בסיסית') && has(r, 'href="/he/stock/KO"') && !has(r, 'href="/he/stock/ENG"'), 'the Hebrew list has only pages listed in Hebrew');
  apiDown = true;
  r = await get({ kind: 'stocks', lang: 'en' });
  ok(r.statusCode === 200 && has(r, 'href="/stock/AAPL"') && r.headers['cache-control'].includes('s-maxage=60'), 'API down: the popular stocks');
  apiDown = false;

  // ---- sitemap ----
  r = await get({ kind: 'sitemap' });
  ok(r.headers['content-type'].includes('xml') && r.body.startsWith('<?xml'), 'sitemap is XML');
  [`${SITE}/`, `${SITE}/he`, `${SITE}/market`, `${SITE}/he/performance`, `${SITE}/learn`, `${SITE}/he/learn/cup-and-handle`, `${SITE}/about`, `${SITE}/he/terms`, `${SITE}/stock/KO`, `${SITE}/he/stock/KO`, `${SITE}/stock/ENG`]
    .forEach((u) => ok(has(r, `<loc>${u}</loc>`), `sitemap lists ${u}`));
  ok(!has(r, `<loc>${SITE}/he/stock/ENG</loc>`), 'sitemap: no page that asks not to be listed');
  ok(has(r, `<loc>${SITE}/stock/KO</loc><lastmod>2026-11-03</lastmod><xhtml:link rel="alternate" hreflang="en" href="${SITE}/stock/KO"/>`), 'sitemap: date and alternates');
  ok(!/<loc>[^<]*<\/loc><xhtml:link[^>]*hreflang="he"[^>]*\/><\/url>\s*<url><loc>[^<]*ENG/.test(r.body), 'sitemap: no alternates for one language');
  ok((r.body.match(/<url>/g) || []).length === (r.body.match(/<\/url>/g) || []).length, 'sitemap is balanced');
  apiDown = true;
  r = await get({ kind: 'sitemap' });
  ok(has(r, `<loc>${SITE}/learn</loc>`) && !has(r, '/stock/') && r.headers['cache-control'].includes('s-maxage=60'), 'API down: the fixed pages');
  apiDown = false;

  r = await get({ kind: 'nothing', lang: 'en' });
  ok(r.statusCode === 404, 'an unknown kind');

  // v64 (security review 18.11.2026): code from another site runs with the sign-in token in reach. Only Google's sign-in
  // script may (Google requires loading it from them). A library = a file of ours (chart.umd.min.js), TradingView = its own
  // frame (the TradingView block in <head>). A new outside script makes this fail on purpose: put the file in the site.
  const SCRIPT_HOSTS_OK = ['accounts.google.com'];
  const html = read('index.html');
  const outside = [];
  for (const m of html.matchAll(/<script\b[^>]*\bsrc\s*=\s*["']([^"']+)["']/gi)) {
    if (/^(https?:)?\/\//i.test(m[1])) outside.push(m[1]);
  }
  for (const m of html.matchAll(/\.src\s*=\s*['"`](https?:\/\/[^'"`]+)['"`]/gi)) outside.push(m[1]);   // a script added from code
  for (const u of outside) {
    const host = new URL(u, SITE).hostname;
    ok(SCRIPT_HOSTS_OK.includes(host), `a script from another site in index.html: ${u}`);
  }
  ok(!/s3\.tradingview\.com\/tv\.js/.test(html.replace(/\/\/[^\n]*/g, '')), 'tv.js is not loaded into the page');
  const csp = JSON.parse(read('vercel.json')).headers.flatMap((h) => h.headers).find((h) => h.key === 'Content-Security-Policy').value;
  const scriptSrc = (/script-src ([^;]+)/.exec(csp) || [, ''])[1].trim().split(/\s+/);
  ok(scriptSrc.every((s) => ["'self'", "'unsafe-inline'"].includes(s) || SCRIPT_HOSTS_OK.some((h) => s === `https://${h}`)),
    `CSP script-src allows only our files and Google sign-in: ${scriptSrc.join(' ')}`);
  ok(!/unsafe-eval/.test(csp) && /object-src 'none'/.test(csp) && /frame-ancestors 'none'/.test(csp), 'CSP keeps its locks');
  const shipped = read('.vercelignore').split(/\r?\n/).filter((l) => l.startsWith('!')).map((l) => l.slice(1).trim());
  for (const m of html.matchAll(/<script\b[^>]*\bsrc\s*=\s*["']\/([^"'/]+)["']/gi)) {
    let there = true;
    try { read(m[1]); } catch (e) { there = false; }
    ok(shipped.includes(m[1]) && there, `our script /${m[1]} is in the repository and in .vercelignore`);
  }
  // a notification opens a page of this site only (sw.js)
  const sw = read('sw.js');
  const swRe = /\/(\^[^\n]+?)\/\.test\(d\.url\)/.exec(sw);
  const inside = swRe ? new RegExp(swRe[1]) : null;
  ok(inside && inside.test('/stock/KO') && !inside.test('//other.site') && !inside.test('/\\other.site') && !inside.test('https://x'),
    'sw.js keeps notification links inside the site');

  // v73: api/ratings.js (the analysts' rating history for the job in GitHub): only a list of tickers, 20 at most
  const ratings = require('../api/ratings.js');
  const siteFetch = global.fetch;
  let asked = [];
  const now = Math.floor(Date.now() / 1000);
  const hist = (days) => ({ epochGradeDate: now - days * 86400, firm: 'F' + days, toGrade: 'Buy', fromGrade: 'Hold', action: 'up', secret: 'x' });
  global.fetch = async (url) => {
    asked.push(url);
    if (/fc\.yahoo/.test(url)) return { ok: false, status: 404, headers: { getSetCookie: () => ['A3=abc; Path=/'] } };
    if (/getcrumb/.test(url)) return { ok: true, status: 200, headers: {}, text: async () => 'crumb123' };
    if (/NOPE/.test(url)) return { ok: false, status: 404, headers: {}, json: async () => ({}) };
    return { ok: true, status: 200, headers: {}, json: async () => ({ quoteSummary: { result: [{ upgradeDowngradeHistory: { history: [hist(90), hist(1), hist(3)] } }] } }) };
  };
  const ask = async (url) => {
    const res = { statusCode: 0, headers: {}, body: '', setHeader(k, v) { this.headers[k.toLowerCase()] = v; }, end(b) { this.body = b || ''; } };
    await ratings({ url }, res);
    return res;
  };
  for (const bad of ['/api/ratings', '/api/ratings?t=', '/api/ratings?t=A&x=1', '/api/ratings?x=1&t=A', '/api/ratings?t=../x', '/api/ratings?t=' + Array.from({ length: 21 }, (_, i) => 'T' + i).join(',')]) {
    const r = await ask(bad);
    ok(r.statusCode === 400, `ratings refuses ${bad.slice(0, 40)}`);
  }
  ok(asked.length === 0, 'ratings: a refused request asks Yahoo nothing');
  const good = await ask('/api/ratings?t=NVDA,BRK-B');
  const body = JSON.parse(good.body);
  ok(good.statusCode === 200 && body.results.NVDA.length === 2 && body.results.NVDA[0].firm === 'F1' && /s-maxage/.test(good.headers['cache-control']), 'ratings: changes of the last days, newest first');
  ok(!/secret/.test(good.body) && !/crumb123/.test(good.body), 'ratings: only the listed fields');
  const part = await ask('/api/ratings?t=NVDA,NOPE');
  ok(part.statusCode === 200 && JSON.parse(part.body).failed.NOPE && part.headers['cache-control'] === 'no-store', 'ratings: a company that failed is listed, and the answer is not kept');
  ok(asked.filter((u) => /getcrumb/.test(u)).length === 1, 'ratings: one session for several requests');
  let last = 0;
  for (let i = 0; i < 70 && last !== 429; i += 1) last = (await ask('/api/ratings?t=' + Array.from({ length: 20 }, (_, k) => 'T' + k).join(','))).statusCode;
  ok(last === 429, 'ratings: a flood is stopped');
  ratings._reset();

  // v101: api/claims.js (the Labor Department's weekly claims release for econ_refresh.py): one fixed address, a PDF or an error
  const claims = require('../api/claims.js');
  let upstream = { ok: true, status: 200, body: '%PDF-1.7 release' };
  asked = [];
  global.fetch = async (url) => {
    asked.push(url);
    return { ok: upstream.ok, status: upstream.status, arrayBuffer: async () => new TextEncoder().encode(upstream.body).buffer };
  };
  const askC = async (url) => {
    const res = { statusCode: 0, headers: {}, body: '', setHeader(k, v) { this.headers[k.toLowerCase()] = v; }, end(b) { this.body = b || ''; } };
    await claims({ url }, res);
    return res;
  };
  for (const bad of ['/api/claims?x=1', '/api/claims?url=https://evil', '/api/claimsx', '/api/claims/../ratings']) {
    ok((await askC(bad)).statusCode === 400, `claims refuses ${bad}`);
  }
  ok(asked.length === 0, 'claims: a refused request asks dol.gov nothing');
  const pdfOk = await askC('/api/claims');
  ok(pdfOk.statusCode === 200 && pdfOk.headers['content-type'] === 'application/pdf' && String.fromCharCode(...pdfOk.body).startsWith('%PDF')
    && /s-maxage/.test(pdfOk.headers['cache-control']) && asked[0] === 'https://www.dol.gov/ui/data.pdf', 'claims: the release, kept a few minutes');
  upstream = { ok: false, status: 403, body: 'Access Denied' };
  const denied = await askC('/api/claims');
  ok(denied.statusCode === 502 && /403/.test(denied.body) && denied.headers['cache-control'] === 'no-store', 'claims: a refusal is told, not kept');
  upstream = { ok: true, status: 200, body: '<html>maintenance</html>' };
  ok((await askC('/api/claims')).statusCode === 502, 'claims: a page that is not the release is not passed on');
  let lastC = 0;
  for (let i = 0; i < 40 && lastC !== 429; i += 1) lastC = (await askC('/api/claims')).statusCode;
  ok(lastC === 429, 'claims: a flood is stopped');
  claims._reset();

  // v121: api/econ.js (the publishers' pages for econ_refresh.py): a closed list of addresses, passed on as plain text
  const econ = require('../api/econ.js');
  let pub = { ok: true, status: 200, body: '<html>Services PMI at 55.8%; November 2026</html>' };
  asked = [];
  global.fetch = async (url) => { asked.push(url); return { ok: pub.ok, status: pub.status, text: async () => pub.body }; };
  const askE = async (url) => {
    const res = { statusCode: 0, headers: {}, body: '', setHeader(k, v) { this.headers[k.toLowerCase()] = v; }, end(b) { this.body = b || ''; } };
    await econ({ url }, res);
    return res;
  };
  for (const bad of ['/api/econ', '/api/econ?src=https://evil', '/api/econ?src=evil', '/api/econ?src=constructor', '/api/econ?src=pce', '/api/econ?src=pce&month=2026-13',
    '/api/econ?src=pce&month=2026-11/../x', '/api/econ?src=ism&x=1']) {
    ok((await askE(bad)).statusCode === 400, `econ refuses ${bad}`);
  }
  ok(asked.length === 0, 'econ: a refused request asks nobody');
  const ismOk = await askE('/api/econ?src=ism');
  ok(ismOk.statusCode === 200 && /^text\/plain/.test(ismOk.headers['content-type']) && ismOk.headers['x-content-type-options'] === 'nosniff'
    && /s-maxage/.test(ismOk.headers['cache-control']) && /^https:\/\/www\.prnewswire\.com\//.test(asked[0]), 'econ: the page as plain text, kept a few minutes');
  await askE('/api/econ?src=pce&month=2026-11');
  await askE('/api/econ?src=pce&month=2026-12');
  ok(asked[1] === 'https://www.bea.gov/news/2026/personal-income-and-outlays-november-2026'
    && asked[2] === 'https://www.bea.gov/news/2027/personal-income-and-outlays-december-2026', "econ: BEA's page of the month");
  pub = { ok: false, status: 403, body: '' };
  const noE = await askE('/api/econ?src=cb');
  ok(noE.statusCode === 502 && /403/.test(noE.body) && noE.headers['cache-control'] === 'no-store', 'econ: a refusal is told, not kept');
  let lastE = 0;
  for (let i = 0; i < 50 && lastE !== 429; i += 1) lastE = (await askE('/api/econ?src=umich')).statusCode;
  ok(lastE === 429, 'econ: a flood is stopped');
  econ._reset();

  // v113: api/translate.js (headlines for api_server.py when Google refuses its address)
  const translate = require('../api/translate.js');
  let google = { gtx: 429, dict: 200, he: 'המניות עלו' };
  asked = [];
  global.fetch = async (url) => {
    asked.push(url);
    const gtx = /googleapis/.test(url), status = gtx ? google.gtx : google.dict;
    return { ok: status === 200, status, json: async () => (gtx ? [[[google.he], [' היום']]] : [[google.he, 'en']]) };
  };
  const askT = async (url) => {
    const res = { statusCode: 0, headers: {}, body: '', setHeader(k, v) { this.headers[k.toLowerCase()] = v; }, end(b) { this.body = b || ''; } };
    await translate({ url }, res);
    return res;
  };
  for (const bad of ['/api/translate', '/api/translate?q=', '/api/translate?q=Stocks&x=1', '/api/translate?x=1&q=Stocks', '/api/translate?q=%', '/api/translate?q=123', '/api/translate?q=' + 'ab'.repeat(400)]) {
    ok((await askT(bad)).statusCode === 400, `translate refuses ${bad.slice(0, 40)}`);
  }
  ok(asked.length === 0, 'translate: a refused request asks Google nothing');
  const he2 = await askT('/api/translate?q=Stocks+rise%20%26%20fall');
  ok(he2.statusCode === 200 && JSON.parse(he2.body).he === 'המניות עלו' && JSON.parse(he2.body).via === 'dict' && /s-maxage/.test(he2.headers['cache-control'])
    && asked[1].endsWith('Stocks%20rise%20%26%20fall'), 'translate: the second address answers when the first refuses, and the answer is kept');
  google = { gtx: 200, dict: 200, he: 'המניות עלו' };
  ok(JSON.parse((await askT('/api/translate?q=Stocks')).body).he === 'המניות עלו היום', 'translate: all the parts of a sentence');
  google = { gtx: 429, dict: 200, he: 'Stocks rise' };
  const noHe = await askT('/api/translate?q=Stocks');
  ok(noHe.statusCode === 502 && /429/.test(noHe.body) && noHe.headers['cache-control'] === 'no-store', 'translate: English back is a failure, told and not kept');
  google = { gtx: 200, dict: 200, he: 'המניות עלו' };
  const many = await askT('/api/translate?q=Stocks&q=Bonds%20fall');
  ok(many.statusCode === 200 && JSON.parse(many.body).items.length === 2 && /s-maxage/.test(many.headers['cache-control']), 'translate: several headlines in one request');
  const oneBad = global.fetch;
  global.fetch = async (url) => (/Bonds/.test(url) ? { ok: false, status: 500 } : oneBad(url));
  const partT = await askT('/api/translate?q=Stocks&q=Bonds%20fall');
  ok(JSON.parse(partT.body).items[1] === null && JSON.parse(partT.body).items[0] && partT.headers['cache-control'] === 'no-store', 'translate: the one that failed is null, and the answer is not kept');
  global.fetch = oneBad;
  ok((await askT('/api/translate?q=' + Array(13).fill('Stocks').join('&q='))).statusCode === 400, 'translate: 12 headlines at most');
  let lastT = 0;
  for (let i = 0; i < 420 && lastT !== 429; i += 1) lastT = (await askT('/api/translate?q=Stocks')).statusCode;
  ok(lastT === 429, 'translate: a flood is stopped');
  translate._reset();
  global.fetch = siteFetch;

  console.log(`pages: ${passed} passed, ${failed} failed`);
  if (typeof process !== 'undefined') process.exitCode = failed ? 1 : 0;
  return failed;
}

module.exports = run().catch((e) => {
  console.log(`CRASHED: ${e && e.stack}`);
  if (typeof process !== 'undefined') process.exitCode = 1;
  return 1;
});
