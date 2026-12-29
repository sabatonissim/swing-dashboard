# CLAUDE.md — Swing Desk (תקציר עבודה)

> **מסמך חי ומקוצר** (נטען בכל שיחה — לשמור קצר, ~25 אלף תווים לכל היותר). הפירוט המלא לא נמחק, הוא ב:
> - **`docs/REFERENCE.md`** — ארכיטקטורה מלאה, קבצים, מסד נתונים, כל ה-API, הסורק (תבניות, יומן דוחות), החדשות, הפרונט, טבלת החלטות, מגבלות, TODO, תכנון לוח האירועים.
> - **`docs/HISTORY.md`** — כל סבב/גרסה (v5–v18): מה נמצא, מה תוקן, איך נבדק, לקחים. לחפש שם (Grep) לפני שנוגעים באזור שכבר טופל.
> **כלל:** פרט חדש → לקובץ ה-docs המתאים; כאן רק מה שצריך בכל שיחה. ⚠️ **הריפו ציבורי — בלי סודות** (`JWT_SECRET`, `DATABASE_URL`, טוקנים).

---

## 0. כללי עבודה עם המשתמש (חובה)
- המשתמש **לא מפתח**. לכתוב לו **תמיד בעברית פשוטה**, עם צעדים של "ללחוץ על כך וכך".
- התיקייה המקומית `C:\Users\sabat\נסים\דשבורד` **לא מחוברת ל-Git** — המשתמש מעלה ל-GitHub ידנית, **כל פעם את כל התיקייה בבת אחת** (המשתמש 17.12) ⇒ commit אחד, **סדר העלאה לא משנה** ואין צורך ברשימה לפי סדר. **בסוף כל שינוי: אילו קבצים השתנו (לידיעה), החריגים בלבד (קובץ ב-`WORKFLOW\`; קובץ שמתחיל בנקודה = בעורך של GitHub), ומה לבדוק באתר.** כל קובץ בתיקייה עולה — קבצי עזר זמניים רק בסקרצ'פד. קבצי workflow נמצאים מקומית ב-`WORKFLOW\` ונכנסים ב-GitHub ל-`.github/workflows/`. `ארכיון\` = ישן, לא בשימוש.
- **לא לפרוס** ל-Render/Vercel (המשתמש עושה). **לפני שינוי גדול — להסביר ולקבל אישור.**
- בלי הרשמה לשירותים חדשים ובלי תשלום; בלי מפתחות/סיסמאות בצ'אט.
- תוכן האתר **עובדתי ואנליטי, בלי המלצות קנייה/מכירה**.
- **לחשוב קדימה, לא רק על המשימה (בקשת המשתמש, 5.11; הוא לא יעלה על זה בעצמו, זו האחריות שלנו):** כל דבר שרץ שוב ושוב (משימה, רענון, דף, פיצ'ר) — לפני שבונים, לחשב כמות × פעמים ביום × 30 מול טבלת המגבלות (`docs/REFERENCE.md` §11א), גם כשיהיו יותר מניות ומבקרים, ולכתוב את החישוב בבקשת האישור. בתחילת שיחה: לבקש את מספרי Neon ו-Vercel Usage. בסוף סבב: מה עלול להיתקע הלאה. בעיה שנמצאה ⇒ גם איך היא תתגלה מעצמה בפעם הבאה.
- **בסוף כל סבב — לעדכן את CLAUDE.md** (תקציר) ואת `docs/HISTORY.md` (פירוט).
- **בתחילת כל שיחת עבודה — לקרוא את `https://swing-dashboard-3btx.onrender.com/api/data-health`** ולספר למשתמש על כל שורה `warn`/`fail` (גם `live.speed` — בקשות איטיות היום, v87) (`info` = רק לידיעה; `checked_at` ישן מיום עסקים = הבדיקה עצמה לא רצה). טעות נתונים חדשה שנמצאה באתר → להוסיף לה כלל ב-`data_health.py`.
- **אין Python במחשב** (גם לא node), **אבל יש בדיקה אמיתית (v34): `tests/local_check/`** — שרת קבצים ב-PowerShell + Pyodide בדפדפן המובנה: תחביר, pyflakes, כל `tests/test_core.py`, ה-middleware, והפרונט המקומי מול נתונים חיים (הוראות בראש `serve.ps1`); `check-pages.html` (v35) מריץ את `tests/test_pages.js` ושומר דפים אמיתיים בכתובות שלהם. **להריץ לפני שמוסרים שינוי פייתון או שינוי ב-`api/`.** מעבר לזה: PowerShell (רשת, SEC, Yahoo מהבית עובד), הדפדפן המובנה על האתר החי (הזרקת JS לבדיקה, בלי לשנות את האתר).

## 1. מה זה ואיפה
Swing Desk — דשבורד מסחר סווינג (סורק תבניות טכניות, חדשות מאקרו + סיכום AI, לוח אירועים כלכליים, יומן דוחות, ניתוח מניה, תיק דמו, התחברות Google). שוק אמריקאי.
- אתר: https://swing-desk-tau.vercel.app (Vercel, **נפרס אוטומטית מ-`main`** בגיטהאב). API: https://swing-dashboard-3btx.onrender.com (Render חינמי, נפרס אוטומטית מ-push).
- DB: Neon Postgres, branch **`live`** (לא `production`/`old-production`).
- משימות רקע: GitHub Actions (ריפו ציבורי `sabatonissim/swing-dashboard` → דקות ללא הגבלה), מופעלות ע"י **`scheduler.py` בתוך השרת** (אומת עובד 26.10: `/api/scheduler/status`) — לא ע"י `schedule` של GitHub (מאחר שעות).

## 2. קבצים (כולם בשורש הריפו)
| קובץ | רץ ב | תפקיד |
|---|---|---|
| `index.html` | Vercel | כל הפרונט (קובץ יחיד, vanilla JS) |
| `api_server.py` | Render | FastAPI. **מכיל עותק "תאום" של גלאי הסורק** לניתוח המניה (Deep Dive) |
| `pipeline_a_scanner.py` | Actions (`stock-scanner.yml`, `earnings-refresh.yml` = `--quick`, `earnings-fast.yml` = `--earnings-fast`) | סורק תבניות, יומן דוחות + הכנסות מהודעות SEC, `stock_estimates` (צפי EPS) |
| `pipeline_b_news_aggregator.py` | Actions (`news-aggregator.yml`) | חדשות RSS → סיווג → תרגום → `macro_news`; מפעיל `ai_digest` |
| `ai_digest.py`, `llm_provider.py` | Actions | סיכום AI יומי מצטבר (NVIDIA חינמי, ספק ניתן להחלפה) |
| `econ_calendar.py` | Render | לוח אירועים כלכליים (לוחות BLS/BEA/Census/FOMC + ערכים מהמסד) |
| `calendar_refresh.py` (v82) | Actions (צעד שני ב-`econ-refresh.yml`, עובד כל 3 ימים) | תאריכי הפרסום הרשמיים של השנה הבאה (BLS/BEA/Census/הפד) + השוואת חגי NYSE → `econ_snapshots` `official-schedule`; נבדק ומוזג בשרת (`apply_collected`) |
| `econ_refresh.py` | Actions (`econ-refresh.yml`) | מוריד סדרות "בפועל/קודם" ושומר ב-`econ_snapshots`. FRED לא עונה מאף מקום → BLS API, NY Fed, DBnomics, DOL, Census |
| `scheduler.py` | Render | מפעיל workflows בשעות ET מדויקות (`GITHUB_DISPATCH_TOKEN`); v88b: `retry_failed` = ריצה שנכשלה ב-GitHub מתחילה שוב פעם אחת |
| **`translation_fixes.py`** | Render + Actions | תיקוני תרגום משותפים. **להעלות לפני/יחד עם `api_server.py`** — בלעדיו השרת לא עולה |
| **`news_links.py`** | Render + Actions | קישור Google News → כתובת הכתבה האמיתית (`article_url`); v28b: כללי ניקוי כותרות משותפים (זבל/פרסומות/סלוגן מקור). **כמו translation_fixes — בלעדיו השרת לא עולה** |
| **`fundamentals.py`** (v21) | Render + Actions (`fundamentals-refresh.yml`, לילי) | בניית הנתונים הפונדמנטליים (SEC + תוספות Yahoo) + טבלת `fundamentals_cache` + חימום לילי (`python fundamentals.py`). **בלעדיו השרת לא עולה** |
| `market_breadth.py` (v22) | Actions (`market-breadth.yml`, כל שעה במסחר) | רוחב השוק: % מניות S&P 500 מעל ממוצע 50/200, שיאים/שפלים, עולות/יורדות → `market_breadth`; v23: SPY/VIX → `market_regime`, עקום תשואות האוצר → `treasury_yields` |
| `insider_trades.py` (v22) | Actions (`insider-refresh.yml`, כל 30 דק') | Form 4 של SEC: קניות/מכירות בשוק (P/S) של בעלי עניין → `insider_trades` (פיד חי + סריקה/מילוי 6 חודשים) |
| **`breaking_news.py`** (v90) | Render | הכללים של התראות "חדשות שמזיזות שוק" (סוגי אירועים, אישור, SEC; v91 `alert_covers` = "(מזיז שוק)" בסיכום; v92 תנועה חריגה במדדים `MOVE_LIMITS`); הלולאה ב-`api_server.py`, ההתראות שנשלחו בטבלה `breaking_alerts`. **בלעדיו השרת לא עולה** |
| **`push_alerts.py`** (v19) | Render + Actions | התראות Push: מנויי מכשירים, התראות מחיר, איתות על מניה מרשימת המעקב. **בלעדיו השרת לא עולה** (כמו translation_fixes) |
| `sw.js`, `manifest.json`, `icon-192.png`, `icon-512.png`, `icon-maskable-512.png` (v19) | Vercel | אפליקציה להתקנה (PWA) + קבלת התראות. `sw.js` לא שומר במטמון את ה-API, והעמוד "רשת קודם" |
| `ai_stock_notes.py` (v25) | Actions (`ai-stock-notes.yml`, 17:30 ET) | סיכום AI יומי למניות (איתותים, מעקב, עסקאות) → `ai_stock_notes` |
| `company_profiles.py` (v30) | Actions (`company-profiles.yml`, 02:30+13:00 ET) | פרופיל חברה: פרק "Business" בדוח השנתי ל-SEC (10-K/20-F; אחרת ויקיפדיה) → AI מסדר ל-5 חלקים בעברית/אנגלית → `company_profiles`. **לא מ-Yahoo (בקשת המשתמש)** |
| `analyst_ratings.py` (v39) | Actions (`analyst-ratings.yml`, 09:50+17:40 ET) | שינויי דירוג/יעד של אנליסטים (Yahoo `upgrades_downgrades`, חברות ≥$10B מ-`stock_estimates`) → `analyst_ratings`; הסעיף האחרון בסיכום היומי, נתונים כמו שהם (לא AI) |
| `earnings_guidance.py` (v40) | Actions (צעד שני ב-`earnings-fast.yml` וב-`earnings-refresh.yml`) | גיידנס מהודעת הרווחים ל-SEC (AI + בדיקה מול הטקסט) + צפי האנליסטים לרבעון הבא/לשנה שנשמר **לפני** הדוח → `earnings_guidance`; `/api/earnings-guidance?day=` |
| `themes.py` (v80) | Actions (`themes.yml`, 16:40 ET בימי מסחר) | נושאים חמים: 21 סלים של מניות (שבבי AI, סייבר, קוואנטים...) + ויקיפדיה + כותרות + רדיט (ApeWisdom) + ענפי S&P + מילים שעולות (v80d) → `theme_snapshots`; `/api/themes`, ראשון ב"מניות וקרנות". **נושא/מניה = שורה ב-`THEMES`; שינוי ב-`THEME_LABEL_RULES` = גם `THEME_LABEL_RULES_TEXT` ב-`index.html` (בדיקה משווה)** |
| `fund_holdings.py` (v25) | Actions (`fund-holdings.yml`, בוקר) | 13F של 11 קרנות מוכרות → `fund_holdings`, `fund_filings`, `cusip_map` |
| `tests/` (v25) | Actions (`tests.yml`, כל push) | בדיקות: קומפילציה, השרת נטען, תאומי הגלאים זהים (`tests/fixtures/*.csv`). כלים מקומיים ב-`tests/local_check/` (לא רצים ב-Actions): `serve.ps1`, `scan_measure.ps1`, **`scan_compare.ps1` (v91b — השוואת כללי סריקה מול S&P, ל-16.12)** |
| **`price_splits.py`** (v65, v93, v103) | Render + Actions | v103: `price_pinned_by_deal` (מניה בעסקת מזומן). v93: גם `fill_missing_close`/`install_close_fix` (נר יומי בלי סגירה, §27.3קכ). `fix_unadjusted_splits`: פיצול מניה ש-Yahoo עוד לא החיל על המחירים הישנים (EMBJ 17.11: "‎−76%") → מחלק את המחירים שלפני הפיצול. בסורק (`_yf_frames` עם `actions=True`, `_fetch_ticker_data`) ובשרת (כל `.history` יומי של עמוד המניה). **בלעדיו השרת והסורק לא עולים** |
| **`db_meter.py`** (v38) | Render + Actions | סופר מה כל endpoint/ג'וב קורא מהמסד → `db_usage`, נכתב על חיבור שנסגר ממילא; `usage.db` בבדיקת הבריאות. **בלעדיו השרת לא עולה.** ג'וב חדש = `db_meter.install()` ב-`__main__` |
| **`visits.py`** (v70) | Render | יומן ביקורים: קבלה, וכתיבה פעם בשעה לטבלה `visits` שבעל האתר קורא ב-Neon (בלי מסך, בלי סיסמה). **בלעדיו השרת לא עולה** |
| `data_health.py` (v32) | Actions (`data-health.yml`, ימי חול 07:30 ET) | בדיקת נתונים: טריות, כמויות, חשבון, ערכים בלתי אפשריים. **רק קורא**; כותב רק ל-`data_health`; `/api/data-health`. האתר לא משתמש בזה |
| `cleanup_stale_signals.py` | Actions (ידני) | תחזוקה |
| `vercel.json` | Vercel | כותרות אבטחה (CSP מלא נאכף מ-v34) |
| **`.vercelignore`** (v34) | Vercel | רשימה סגורה של מה שעולה לאתר. **קובץ אתר חדש (תמונה, עמוד) = להוסיף כאן**, אחרת 404. בלעדיו כל הקוד וה-docs מוגשים מכתובת האתר. **⚠️ כפתור ההעלאה של GitHub מדלג בשקט על קבצים שמתחילים בנקודה (נמצא 18.11: הקובץ לא עודכן מאז 4.11) — שינוי כאן = הוראות עריכה בעורך של GitHub (עיפרון), לא ברשימת ההעלאה** |
| `robots.txt` (v34) | Vercel | לגוגל. מפת האתר היא `/sitemap.xml` של `api/page.js`; **לא לשים קובץ בשם הזה** (קובץ גובר על rewrite) |
| `api/geo.js` (v29) | Vercel (Function) | מחזיר את מדינת הגולש (`x-vercel-ip-country`) לבחירת שפה בכניסה ראשונה |
| **`api/page.js`** (v35) | Vercel (Function) | כל העמודים שגוגל קורא: `/stock/KO`, `/he/...`, `/stocks`, `/learn`, `/about`, `/privacy`, `/terms`, `/sitemap.xml`. הטקסטים ב-`api/_content.js`, `api/_learn_patterns.js`, `api/_learn_market.js` (שם שמתחיל ב-`_` = לא כתובת). בלי `index.html` בפריסה הוא נופל (`functions.includeFiles` ב-`vercel.json`) |
| `favicon.svg`, `favicon-32.png`, `apple-touch-icon.png`, `logo.png`, `og-image.png` | Vercel | לוגו S (לבן על שחור), תמונת שיתוף 1200×630 |
| `api/claims.js` (v101) | Vercel (Function) | ההודעה השבועית על דרישות אבטלה (`www.dol.gov/ui/data.pdf`) עבור `econ_refresh.py`, כש-dol.gov חוסם את GitHub. כתובת אחת, בלי פרמטרים. האתר לא משתמש בזה |
| `api/translate.js` (v113) | Vercel (Function) | תרגום כותרת אחת לעברית עבור השרת, כש-Google חוסם את Render; תשובה נשמרת 30 יום |
| `api/ratings.js` (v73) | Vercel (Function) | היסטוריית דירוגי אנליסטים מ-Yahoo עבור `analyst_ratings.py` (ל-GitHub Yahoo מגיש תשובה ישנה). האתר לא משתמש בזה |
| `docs/REFERENCE.md`, `docs/HISTORY.md` | — | תיעוד מפורט (ראה למעלה) |

## 3. כללי קוד קריטיים (שבירה = באגים שכבר קרו)
**מה הגרף בעמוד המניה מצייר (v100):** השרת בוחר (`chart_marks`, `_chart_marks`), לא הדפדפן; כלל חדש לשרטוט = שם + שורה בבדיקה עם מספרי המשתמש. **סורק ↔ Deep Dive (תאומים):** כל שינוי בגלאי בסורק → אותו שינוי בפונקציה התאומה ב-`api_server.py` (`_scanner_rule_*`, `fit_trendline`↔`_fit_trendline`, `find_cup`↔`_find_cup`, קבועי `TRENDLINE_*`↔`_TL_*`). אחרת הסריקה ו-Deep Dive מציגים תבניות שונות (מקרה KDP). חיפוש קווי מגמה: עד **250** נרות (מקסימום, לא אורך כפוי); **אף שפל לא חוצה את הקו ביותר מ-0.5%** (`TRENDLINE_TOLERANCE`↔`_TL_TOLERANCE`). אזורי תמיכה/התנגדות (`_sr_zones`, מלבן בגרף) — תצוגה בלבד, אין תאום בסורק. **מחירים אמיתיים (`auto_adjust=False`) בסורק וב-Deep Dive** — כמו TradingView; מחירים מתואמי דיבידנד הזיזו פתילים (KO ‎−0.58%). פריצת התנגדות אופקית: רמה = ≥2 שיאים (`MIN_LEVEL_TOUCHES`, תאומים); פריצה = **הסגירה הראשונה מעל הרמה מאז הנגיעה האחרונה** (סורק: היום; Deep Dive: עד 20 נרות, אחרת "מתקרב" לרמה שמעל). קו אופקי בגרף יושב על הפתיל של הנגיעה הראשונה — **ראש הפתיל** לקו התנגדות, תחתיתו לקו עם `"wick": "low"` (תמיכה); מוסתר אם בטווח 2.5% מאזור.
**נתון ישן = נתון שגוי (v31d):** טבלה של "שורה נוכחית לכל מניה" חייבת סינון גיל בקריאה (`stock_estimates`, `stock_leaders`, `ai_stock_notes`, `universe_movers`). מניה שנופלת בריצה — לכתוב ללוג מי ולמה, לא לדלג בשקט.
**מספר שגוי גרוע מריק:** הכנסות/EPS רק מתקופה מאומתת; הכנסה מהודעת רווחים רק בטווח 0.8–1.25 מהצפי השמור; P/E רק מחישוב אמין. לא להציג רבעון קודם כאילו חדש.
**פונדמנטלס (v21, HISTORY §27.3טז):** הבנייה ב-`fundamentals.py` (לא ב-`api_server.py`). תגיות הכנסה: "סה"כ" קודם, ואז הטרייה ביותר; רבעונים מ-YTD לפי **תאריך התחלה** לכל תגית (לא `fy/fp` — הם של הדוח המגיש). שינוי לוגיקה → להעלות `CACHE_VERSION`. שרת: זיכרון → `fundamentals_cache` (מוגש מיד, ריענון ברקע >12ש') → בנייה; שווי/P/E מוכפלים לפי המחיר הנוכחי (`price_at_build`). P/E: הפסד/מעל 300 → `trailing_pe_nm` (מ-v88 האתר מציג מעל 300 כמספר + "רווח קטן מאוד").
**Yahoo `.info` חסום מ-Render** (תמיד): מפסק זרם 15 דק' ב-`_get_info_with_retry`. שווי שוק/P/E מ-SEC (מניות × מחיר; P/E = שווי ÷ רווח 4 רבעונים). **Forward P/E (NTM)** מטבלת `stock_estimates` שהסורק ממלא (שם `.info` עובד): `f=ימים שנותרו בשנת הכספים/365`, `NTM EPS = f·EPS(שנה נוכחית)+(1−f)·EPS(הבאה)`.
**SEC XBRL:** לבחור את יחידת המידה עם הכי הרבה רשומות (לא הראשונה — KO מכיל יחידה ישנה `pure`).
**פרונט:**
- כל טקסט חיצוני (חדשות, שמות חברות, תיאורים, AI) דרך `escH()`; קישורים דרך `safeUrl()`.
- הפריסה **LTR קבועה בשתי השפות** (חוץ מדף הבית: שם סידור העמודות של העברית בשתי השפות, v79d; שורות הכותרת לפי השפה, v79e); עברית מקבלת `rtl-text` אוטומטית (`hebDir` + MutationObserver). "שורות טקסט" (flex שכל ילדיו inline) מקבלות `rtl-row` → בעברית מתחילות מימין. **לא** להשתמש ב-`margin/padding/inset/border-inline-*` (מתהפכים בתוך rtl-text) — רק left/right.
- כל ווידג'ט שמחזיק נתונים חייב להיות מרונדר מחדש ב-`applyLang()` (בלי לבנות מחדש דברים כבדים — `loadFromApi` קורא לה כל 5 דק').
- גופן קוד = `'JetBrains Mono','Heebo',monospace` (אין בו עברית, v88). מחיר/תאריך בתוך משפט עברי = `<bdi dir="ltr">` לבד, בלי מילים עבריות בתוכו.
- טקסט על רקע ענבר: `var(--on-amber)`. צבעים רק ממשתני `:root` (כהה) / `:root[data-theme="light"]`.
- לא לשים `color` inline על `.compare-btn`. SVG של הגרף: `direction:ltr`.
- **צבעי גרף הניתוח (בקשת המשתמש):** כל מבנה (קווים אופקיים, קווי מגמה, אזורים, כוס/W) = `var(--struct)` צהוב בהיר; ממוצע 150 = `var(--ma150)` כחול TradingView (`#2962ff`) **בכל הגרפים** (גם ב-3 ווידג'טי TradingView); ממוצעים אחרים = `var(--sky)`. בגרף: התבנית הראשית + תבנית נוספת אחת בלבד.
- כל ווידג'ט TradingView עם `autosize:true` (גודל קבוע = גרף חתוך אחרי שינוי גודל חלון, HISTORY §27.3י).
- גרף TradingView בניתוח מניה: `_ddMountChart` אידמפוטנטי (`data-tv-key`), ResizeObserver, ושומר שבונה מחדש פעם אחת אחרי 8 שנ' אם לא הופיע.
- Deep Dive נטען בהדרגה (מחיר/גרף קודם; סקטור/מבנה טכני/פונדמנטלס מתמלאים; `_ddLoadId` מבטל תשובות ישנות).
**חדשות מרכזיות (פס אדום):** רק לפי סוגי אירועים + ≥3 מקורות (אחד מרכזי) או הודעה רשמית — `_KEY_EVENT_RULES` ב-`api_server.py`, `/api/key-news`; "Critical" באתר = שייך לאירוע כזה (לא התווית השמורה). לא לחזור למילים בודדות. HISTORY §27.3יא.
**תרגום:** Google מתרגם משפט שלם; לפני — `EN_REWRITES`, אחרי — `HE_FIXES` (ב-`translation_fixes.py`). **אסור** להחזיר מסכות placeholder (Google קרא "Q1Q" כרבעון ראשון). תרגום שגוי חדש באתר → להוסיף לרשימות.
**אבטחה:** SQL רק עם פרמטרים; `/api/article-preview` רק לכתובות שב-`macro_news`; admin עם `X-Admin-Token` (`hmac.compare_digest`); workflows עם `permissions: contents: read`.
**Neon — רשת (v35b):** 5 GB בחודש של נתונים שיוצאים מהמסד; מעבר לזה הוא מושעה. קריאה שחוזרת: בלי `SELECT *` על הרבה שורות, רק מה שהשתנה, והמסד יסנן/יספור במקום Python. **Neon:** לפתוח חיבור DB סמוך לכתיבה (auto-suspend). **המסד נרדם רק אחרי 5 דק' שקטות, ו-100 CU-hrs בחודש (ב-0.25 CU: ער 24/7 = 180): שום לולאה ברקע לא נוגעת במסד בקצב של פחות מ-5 דק' (v34), וכל תשובה ציבורית שנקראת שוב ושוב עם `_cached_answer`** (ברירת מחדל: עד hh:07/hh:37, אז המסד ער ממילא). לא על תשובות של משתמש מחובר.
**שווי שוק (v34):** ספירת המניות ב-companyfacts של SEC לחברות עם כמה סוגי מניות ישנה או חלקית — `pick_shares` + `reconcile_market_cap` (מול הערך השמור מ-Yahoo). לא לחשב שווי מספירה בלי לעבור דרכם.
**זיכרון Render (512MB, קרס 26.10):** קובץ companyfacts של SEC = 2–8MB, ~פי 10 בזיכרון. `_get_fundamentals_cached`: single-flight לכל טיקר + עד 2 בניות במקביל (`_FUND_MAX_PARALLEL`) + תקרת קאש. השוואת סקטור **לא** בונה פונדמנטלס לעמיתים (קאש או `stock_estimates`). לא להוסיף מקומות שמריצים `_build_fundamentals` לרשימת מניות.
**בדיקות מהמחשב הביתי:** לא להריץ עשרות קריאות API ברצף — Cloudflare של Render חוסם את ה-IP (429 `Cf-Mitigated: challenge`).

## 4. משתני סביבה (שמות בלבד — הערכים סודיים)
Render: `DATABASE_URL`, `JWT_SECRET` (≥32), `ALLOWED_ORIGINS`, `GITHUB_DISPATCH_TOKEN`, `ADMIN_TOKEN` (אופציונלי), `GOOGLE_CLIENT_ID` (אופציונלי), `TRUSTED_PROXY_HOPS`, `ENABLE_DOCS`, **`VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`** (v19 התראות; נוצרו מקומית לקובץ `C:\Users\sabat\נסים\מפתחות-התראות-סודי.txt` — מחוץ לריפו).
GitHub Secrets: `DATABASE_URL`, `LLM_API_KEY`, **`VAPID_PRIVATE_KEY`** (v19), **`BACKUP_KEY`** (v35c); Variables: `LLM_MODELS` ו-`LLM_MODELS_DIGEST` (הומלץ 21.12 לפי probe עם עברית: שניהם `qwen/qwen4-35b-a3b,nvidia/nemotron-3.5-lightning-30b-a3b`. ב-probe: ultra-550b = HTTP 400, minimax/kimi/glm/bolt = timeout, gemma = 404; lightning תרגם "Tuesday" ל"יום שני". מצב נוכחי: `ai.models` בבדיקת הבריאות), `LLM_BASE_URL`, `DIGEST_TZ`, `AI_DIGEST_MIN_HOURS`. אופציונלי: `FRED_API_KEY`, `BLS_API_KEY` (המשתמש לא נרשם).

## 5. טבלאות עיקריות
`scanned_stocks` (איתותים + `sim_*` לתיק דמו), `earnings_calendar` (`revenue_period_end = report_date` ⇒ הכנסה מהודעת SEC), `macro_news` (`summary_he/en`, `body_*`, `source_name`), `ai_daily_digests`, `econ_events`, `econ_snapshots` (`series-<id>` + snapshot הלוח), `universe_movers`, `users`, `watchlist` (אישי), `analytics_events`, `scheduler_runs`, **`stock_estimates` (חדש v18)**, **`push_subscriptions`, `price_alerts`, `push_log` (v19)**, **`watch_earnings` (v20d)**, **`fundamentals_cache` (v21)**, **`market_breadth`, `insider_trades`, `insider_filings_seen`, `insider_sweep_state` (v22)**, **`market_regime`, `treasury_yields` (v23)**, **`trades` (v24)**, **`stock_leaders`, `ai_stock_notes`, `fund_filings`, `fund_holdings`, `cusip_map`, `ipo_calendar` (v25)**, **`company_profiles`, `company_profile_requests` (v30)**, **`data_health` (v32)**, **`db_usage` (v38)**, **`analyst_ratings` (v39)**, **`earnings_guidance` (v40)**, **`visits` (v70)**, **`daily_counts` (v72)**, **`theme_snapshots` (v80)**, **`earnings_history`, `estimate_history` (v80o, לא נמחקות)**, **`theme_timeline` (v82, שורה אחת)**. פירוט: REFERENCE §5.

## 6. סטטוס ופתוח (עודכן 29.12.2026 — v114)
> **ההיסטוריה המלאה של הסעיף הזה** (v19–v97: מה נבנה, "לבדוק אחרי העלאה", מספרי מכסות, החלטות המשתמש) עברה ב-17.12 ל-`docs/HISTORY.md` **§28** — מילה במילה. לחפש שם (Grep) לפני שנוגעים באזור. כאן רק מה שפתוח, המספרים האחרונים והכללים.

**פתוח עכשיו:**
**v114 — הועלה ואומת באתר 29.12 (`0d0b531`, Deploy Check ירוק; HISTORY §27.3קמב). Tests אדום בגלל בדיקה חדשה שפנתה ל-Yahoo האמיתי ב-GitHub, לא בגלל האתר; v114b (רק קבצי `tests/`) מתקן, מחכה להעלאה ⇒ Tests צריך להיות ירוק:** כותרת שאינה באנגלית לא מוצגת בחדשות מניה (`is_foreign_language` ב-`news_links.py`); מונה כשלים לכל כתובת בהתראות (`feed_names` ב-`breaking_news.py`), וחיפוש Google News ששותק 10 בדיקות (~30 דק') = `live.breaking` warn.
**v113 + v112b — הועלו ואומתו 28.12 (`67f2666`, Tests ו-Deploy Check ירוקים; HISTORY §27.3קמא, סוף §27.3קמ):** שירותי התרגום חוסמים את Render (429) ⇒ התראות וחדשות מניה יצאו באנגלית. עכשיו שכבות (`_TRANSLATORS`): `api/translate.js` ב-Vercel → Google → MyMemory → דפדפן הגולש; התראה בלי תרגום = ניסוח מהכלל (`fallback_he`). מתגלה לבד: `translate.vercel` בבדיקת הבוקר, `live.stock_news.translate.status`. **אומת:** Google עונה ל-Vercel (40/40), חדשות 5 מניות בעברית; Google עדיין חוסם את Render. **v113b — הועלה ואומת 28.12 (`84c0453`):** כל כותרות העמוד בבקשה אחת (`_translate_batch`), Vercel ראשון ו-Google ישירות גיבוי; עמוד 2–3.5 שנ׳ (היה 4–15), תרגום לכל היותר 1.2. **אומת 29.12:** `translate.vercel` ok; חיפוש Google News ענה 17/17 (ב-28.12 סירב ל-2 מ-6) ⇒ אין צורך עכשיו להעביר אותו דרך Vercel, רק אם `live.stock_news` יראה סירובים שוב.
**v112 — הועלה 28.12 (`9b92bdb`, Tests ו-Deploy Check ירוקים; HISTORY §27.3קמ):** התראות "מזיז שוק": תחילת תקיפה צבאית של ארה"ב על מדינה (`us_strike:<מדינה>`, דרג S ב-`breaking_news.py`) = התראה אחרי 3 מקורות מרכזיים בלי תנאי של תנועה בשוק, פעם למדינה ב-14 יום; איראן נשארת ב-`war`. התראה בעברית: ניסיונות תרגום חוזרים (`_brk_translate`, `untranslated` ב-`live.breaking`) ושפת המכשיר מסונכרנת לאתר (`syncPushLang`, `/api/push/lang`). לבדוק: התראה אמיתית בעברית, `live.breaking` ok אחרי ההעלאה.
**v111b — הועלה 28.12 (`1f61b77`, Tests ו-Deploy Check ירוקים; סוף HISTORY §27.3קלט):** שתי אזהרות שווא בבדיקת הבריאות (`calendar.collector` = עמוד NYSE עבר ל-2027–2029; `value.profiles` = DOC/HST/SYRE אומתו בדוחות). 29.12: `value.profiles` ok; `calendar.collector` עדיין warn מהאיסוף הקודם (רץ כל 3 ימים) — אם נשאר warn אחרי 1.1, התיקון לא עבד.
**v111 — הועלה 28.12 (`0b2851c`, Tests ו-Deploy Check ירוקים; הייצוא נוסה באתר החי; HISTORY §27.3קלט):** "ייצוא לאקסל" בשתי הלשוניות של "התיק שלי" (`exportTradesExcel`, קובץ `.xlsx` אמיתי שנבנה בדפדפן, במקום ייצוא CSV). נתון חדש בעמוד = גם ב-`pfExcelSheets`. לבדוק: חשבון מחובר אמיתי, הורדה באייפון.
**v110 — הועלה 28.12 (`a97dbba`, Tests ו-Deploy Check ירוקים; HISTORY §27.3קלח):** "קודם" של דרישות האבטלה ב-24.12 היה 1,671K (מספר אחר מההודעה) במקום 181K. אומת 28.12: "קודם" = 181K באתר; `econ.claims` ok ב-29.12. **גם:** הסיכום של שבת/ראשון מקבל את לוח השבוע הקרוב (`week_ahead` ב-`ai_digest.py`), בלי מבנה כפוי; לבדוק ב-2–3.1 את `market.week_ahead` ב-`/api/daily-digest` ואת הטקסט. **לעתיד, אחרי דומיין (בקשת המשתמש):** אתר שסוכני AI קוראים; מתחילים בעמוד עם כתובת קבועה לכל סיכום.
**v109 — הועלה ואומת 27.12 (`d298ecd`; HISTORY §27.3קלז):** לחיצה על מניה פותחת ישר את הניתוח (`openTickerAnalysis`, משורת סריקה `openScanStock`); חלון הצד רק לידיעות. תיבת "מהסריקה", השוואה, מחשבון ו"חזרה" בעמוד הניתוח; "★ הסר מעקב". לא נבדק: אייפון, חשבון מחובר (המשתמש בודק).
0. **v107 — הועלה 24.12 (`a5bf84f`, Tests ו-Deploy Check ירוקים; HISTORY §27.3קלה):** `/api/technical-setup/PTC` מחזיר `price_pinned` ✓. `earnings.nasdaq` ו-`ipo.source` ok ב-25.12 (Yahoo, SEC). **דירוגי אנליסטים נעצרו (24.12):** Yahoo מגיש היסטוריה ישנה גם מהבית וגם דרך Vercel; חזרו: ב-29.12 `value.analyst_ratings` ok, השינוי החדש ביותר מ-28.12 (דרך Vercel); חיפוש מקור אחר נעשה ב-27.12, אין חלופה חינמית טובה (StockAnalysis אוסר גישה אוטומטית; HISTORY §27.3קלז). יומן הדוחות פונה ל-Nasdaq/Yahoo **רק בסריקה המלאה** (09:45, 16:10 ET), לא ב-`--quick`; ההנפקות ב-`market-breadth.yml` (מ-10:00 ET). ה-SEC נותן רק הנפקות שתומחרו, בלי תאריכים צפויים.
1. **v105+v106 — אומתו 23–24.12:** S&P באתר = Yahoo; רוחב השוק 406 עלו / 94 ירדו (היה 1/0); `live.breaking` ok; `scan.extras` 380 מניות (מ-Yahoo, ‏Nasdaq לא עונה גם מ-GitHub); `ai.models` נקי (probe 24.12; Qwen נשאר ראשון, איטי יותר אבל Lightning טועה בימים). **v108 — אומת 27.12 (`f823e13`; HISTORY §27.3קלו):** תרגום חדשות מניה 3.9 שנ׳ (היה 20.2); שירות תרגום שנכשל פעמיים ברצף מדולג 10 דק׳. Google ענה 32/32, אז סיבת האיטיות של 24.12 לא הוכחה: אם תחזור, לקרוא `live.stock_news.translate`. יומן הדוחות ריק קדימה = חג (עד 30.12).
2. **אפשר להציע:** תאריכי הנפקות צפויים כש-Nasdaq לא עונה (טווח מחיר יש ב-S-1/A ב-SEC, תאריך תמחור אין).
3. **לבדוק:** 30.12 שוב את `FOCUS_WEAK_PATTERNS` (ב-9–15.12 לא החזיק, n6).
4. **החלטות שלא לפתוח שוב:** דיקטה ו-Qwen קטע-קטע נפסלו (v104); עוד מעברי עריכה של Qwen לא יעזרו, רק מודל אחר ובאישור (v103b); השרטוטים של v100 לא משפרים את הסורק (נמדד 21.12).
5. **Deploy Check אדום = לא לבדוק תיקונים באתר עד שהוא ירוק** (v97): Render → Manual Deploy → Deploy latest commit (או Vercel → Redeploy). הפירוט המלא של v94–v105 שהיה כאן: HISTORY §28, "תוספת 23.12".
6. **30.12:** להריץ `tests/local_check/scan_compare.ps1` + סעיף "NEW days"; אם B2 (HISTORY §27.3קיח) מחזיק — להציע את השער בסורק. עיקרון המשתמש: שוק יורד = מעט סריקות שעובדות, לא בכוח.
7. **`live.breaking`:** התראה אמיתית (חדשות / תנועה חריגה) עוד לא נראתה — כשתהיה: שורה ב-`breaking_alerts` וסימון "(מזיז שוק)" בסיכום.
8. **נדחה (להציע שוב בזמן):** בודק עיוור יומי לאתר החי (Playwright, אחרי ש-Deploy Check הוכיח את עצמו); תרגום/סיכום במודל AI בתשלום (המשתמש: "כן, בהמשך"; `compare` ב-`ai_digest.py`); שמירת שרטוטים / TradingView Advanced Charts (כשיהיה דומיין); מייל שבועי וסרטון יומי (`video/`, אחרי דומיין); היסטוריית P/E צפוי רב-שנתית (אין מקור חינמי).
9. **חוסמים לפני ציבור:** דומיין + שם (רשימת מעבר: HISTORY §27.3לח), Search Console, `LEGAL_CONTACT_EMAIL` (`api/_content.js`), רישוי נתוני Yahoo/חדשות/תרגום, Vercel Pro (Hobby אסור למסחרי), NVIDIA בתשלום, עו"ד (שיווק השקעות, פרטיות), `SEC_HEADERS` עם מייל אמיתי (6 קבצים), סיסמת Neon חדשה, טוקן בעוגיית HttpOnly.
10. **תחזוקה שנתית:** הלוחות (BLS/BEA/Census/FOMC) מתעדכנים לבד דרך `calendar_refresh.py` — לקרוא `calendar.collector`/`calendar.tables` בבדיקת הבריאות. שם יו"ר הפד (Warsh) ב-`SYSTEM` של `ai_digest.py` — ידני כשיתחלף.

**מספרים אחרונים (להשוות בתחילת שיחה):** Neon 29.12 (מ-1.12): Compute 62.65, Network 503MB, Storage 245MB (~2.2 ביום ⇒ דצמבר ~67 מתוך 100; ב-20.12: 42.41, 322MB, 242MB; מגבלות: 100 CU-hrs, 5GB רשת, 512MB אחסון). Render 16.12: 347/750 שעות ⇒ ~720 בסוף החודש — **לא להוסיף שירות שני**. Vercel 30 יום (29.12): 205MB, 3.1K בקשות. מבקרים: רק המשתמש עצמו (אין מבקרים מבחוץ ⇒ לא להחליט החלטות מוצר לפי נתוני השימוש).

**כללים שנלמדו (הפירוט וההקשר: HISTORY §28):**
- **תהליך:** שינוי תצוגה = ציור לפני/אחרי ואישור לפני בנייה; "אפשר X?" = לענות, לא לבנות; פגם עיצובי = לתקן בתוך הסידור הקיים; לא לפתוח שיחה בסבב כותרות. לוגים של Actions נעולים (403) — לא לבקש מהמשתמש לחפש שורה בלוג; דבר שחייבים לראות = שורה ב-`/api/data-health`. "הכול עלה" נבדק ב-`api.github.com/.../git/trees/main?recursive=1` (hash) + רשימת הריצות; "העליתי" בלי commit חדש = githubstatus.com.
- **מסד ועומס:** כתובת ציבורית שקוראת מהמסד = פרמטרים מרשימה סגורה + `_cached_answer`, בלי `SELECT *`; ג'וב שעובר על מניות = חיבור אחד לריצה; לשאול את המסד מה חסר, לא להוריד את מה שיש; לולאת רקע חדשה = `db_meter.set_source(...)` + `_BUDGET_EXEMPT`, ולא נוגעת במסד בקצב של פחות מ-5 דק'; ג'וב חדש = `db_meter.install()`, `market_days_only` או `weekdays_only`, ואם צריך `retry_failed=True`; thread בשרת שקורא מהמסד = `contextvars.copy_context`; SQL חדש שלא נבדק מול Postgres = בתוך savepoint.
- **נתונים:** חוזה עתידי (`=F`) = שינוי רק דרך `futures_contract` (שורה ב-`FUTURES_ROOTS`), לא מהנרות של `ES=F` (v102); קובץ חדש שמוריד מחירים = `install_close_fix()`, ו-`.history` יומי דרך `price_splits`; לוגיקת פונדמנטלס = `CACHE_VERSION`; `_FUND_DB_STALE_SEC` ≥ 24 ש'; `sim_levels`/`simulate_trade` = `SIM_RULES_VERSION`; נוסחת הציון = `SCORE_RULES_VERSION`; כלל בסורק = גם במדריך (`api/_learn_*.js`); תלונה על שרטוט = מניה ל-`tests/fixtures/` + בדיקה עם המספרים של המשתמש; לפני שפוסלים תחזית שנראית מוזרה — לפתוח את ההודעה ב-SEC; מקור שעונה מהבית ולא מ-GitHub (dol.gov, Yahoo) = נתיב דרך פונקציה ב-Vercel (`api/claims.js`, `api/ratings.js`) + הסיבה בשורה בבדיקת הבריאות, לא רק בלוג; שינוי בכללי EPS מהודעות = למדוד שוב על הודעות אמיתיות.
- **חדשות ו-AI:** כותרת זבל / כותרת טובה שנעלמה = כלל ב-`news_links.py` (`home_topic`, `PROMO_RE`...) + שורה בבדיקה, לא בהנחיה למודל; תרגום שגוי = `EN_REWRITES`/`HE_FIXES` (אידמפוטנטי; לבדוק את `prep_en` של המשפט כולו ואת "עלו" וגם "ירידה"); מקום חדש שמציג `summary_he` = דרך `fix_he`; שם חברה משובש = `_NAMES_HE` / `COMPANY_WORD_NAMES`; תרגום מספק חדש = `half_translated` + `cut_short`; התראה חדשה = `_push_once`/`_send_all` עם `kind` (`KIND_HE`); "(מזיז שוק)" שגוי = `alert_covers` + בדיקה; כישלון של שלב AI = הסיבה נשמרת בשדה שנראה בתשובה הציבורית (`he_error`), לא רק בלוג; בחירת מודל = לפי probe עם מבחן עברית (`ai.models`).
- **פרונט:** ערך בתוך `on*="..."` = `jsq()`, טיקר = `tkClean()`; קישור חדשות = `newsHref`; כפתור חדש = `var(--btn)` (ענבר רק ל"שימו לב"; לא לבן טהור); גופן קוד עם Heebo; חלון חדש = שורה ב-`WINDOWS` של `kbd`, רשת גדולה = `GRID`, כפתור קטן = רשימת אזור המגע בטלפון; בלוק חדש בדף הבית = גם בכלל ה-900px (`flex:0 0 auto` + `order`); לא לשנות את סדר דף הבית בלי בקשה, והסידור שלו קבוע בשתי השפות; מסך/לשונית חדשים = `vercel.json`, `APP_VIEWS`, `APP_PATH_RE` + `PAGE_TITLES`/`PULSE_SUB`, `serve.ps1`; בקשה חדשה בעמוד מניה = לבחור לה שלב, בקשת דף הבית בטעינה = `homeGate()`; ResizeObserver לא בתוך פונקציית ציור; שם חדש ב-`index.html` = לבדוק בקונסול "already been declared"; סקריפט חיצוני = קובץ אצלנו, לא CDN; גרף Chart.js בלי `tooltip.enabled:true`; קובץ אתר חדש = `.vercelignore` (בעורך של GitHub); כפתור בתיק הדמו = גם `DEMO_CHOICES`; נושא חדש = שורה ב-`THEMES` (+`THEME_LABEL_RULES_TEXT`).
- **פרטיות (`visits.py`):** צעד חדש = `track(...)` + `EVENTS`/`EVENTS_HE`; סוג מידע חדש = גם במדיניות הפרטיות; `daily_counts` נשאר אנונימי (בלי מזהה ובלי זמן מדויק); לא לשנות את המפתח `swing_consent2` ולא לשאול שוב.
- **ידוע ולא תקלה:** פריסת Render "Timed Out" = Manual Deploy (עכשיו Deploy Check מתריע); תשובות שמורות מתחדשות ב-hh:07/hh:37 — אחרי ריצה ידנית לחכות; Cloudflare של Render חוסם רצף קריאות מהבית; `live.breaking` warn בדקות שאחרי אתחול; אנליסטים: Yahoo מגיש היסטוריה ישנה לאזור ארה״ב ⇒ `api/ratings.js` רץ ב-`fra1` (לא להוריד).

## 7. איפה למצוא מה (docs)
| נושא | איפה |
|---|---|
| סכמת DB מלאה, כל ה-endpoints | REFERENCE §5, §6 |
| הסורק: universe, 15 תבניות, סדר עדיפויות, כוס, יומן דוחות, Deep Dive §7.1 | REFERENCE §7 |
| חדשות, סיווג, Critical | REFERENCE §8; תרגום — `translation_fixes.py` + HISTORY §27.3ג |
| פרונט: עמודים, התחברות, מצב בהיר, בורר השוואה | REFERENCE §9; HISTORY §19, §26 |
| החלטות ארכיטקטורה (למה) / מגבלות / TODO | REFERENCE §10, §12, §13 |
| לוח אירועים — תכנון, ספקים, "בפועל" | REFERENCE §16; HISTORY §22, §26.7, §27 |
| תיק דמו / בדיקה היסטורית | HISTORY §18 |
| התחברות Google, תזמון (`scheduler.py`) | HISTORY §19 |
| AI (ספק, הגנות, probe, סיכום מצטבר) | HISTORY §20, §23 |
| אבטחה/משפטי/פרטיות | HISTORY §21, §27.3ב-ג |
| Vercel↔GitHub, SEO, לוגו, סריקות אתר | HISTORY §23–§26 |
| מה אומת ומה לא, לפי גרסה | HISTORY §15 ואילך |
