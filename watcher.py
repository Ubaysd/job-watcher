"""Job watcher: détecte les nouvelles offres sur les sites carrières et alerte sur Telegram.

Usage:
  python watcher.py            # run normal (1er passage par source = baseline silencieuse)
  python watcher.py --report   # liste l'état de chaque source, sans alerte
  python watcher.py --test     # envoie un message Telegram de test
"""
import json, os, re, sys, time, unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).parent
STATE_FILE = ROOT / "state.json"
CFG = yaml.safe_load((ROOT / "companies.yaml").read_text(encoding="utf-8"))
F = CFG["filters"]
INC = re.compile(F["title_include"], re.I)
EXC = re.compile(F["title_exclude"], re.I)
UA = {"User-Agent": "Mozilla/5.0 (job-watcher)"}
S = requests.Session()
S.headers.update(UA)
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
# 2 nouvelles tentatives (après 3 s puis 6 s) sur délai dépassé ou erreur serveur 5xx
S.mount("https://", HTTPAdapter(max_retries=Retry(total=2, connect=2, read=2, backoff_factor=3,
                                                  status_forcelist=[500, 502, 503, 504],
                                                  allowed_methods=None, raise_on_status=False)))


# ---------- Fetchers : renvoient une liste de dicts {id, title, url, location} ----------

def lever(slug):
    r = S.get(f"https://api.lever.co/v0/postings/{slug}?mode=json", timeout=40)
    if r.status_code == 404:  # sites hébergés sur l'instance européenne de Lever
        r = S.get(f"https://api.eu.lever.co/v0/postings/{slug}?mode=json", timeout=40)
    r.raise_for_status()
    return [{"id": j["id"], "title": j["text"], "url": j["hostedUrl"],
             "location": (j.get("categories") or {}).get("location", "")} for j in r.json()]


def greenhouse(slug):
    r = S.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", timeout=40)
    r.raise_for_status()
    return [{"id": str(j["id"]), "title": j["title"], "url": j["absolute_url"],
             "location": (j.get("location") or {}).get("name", "")} for j in r.json()["jobs"]]


def ashby(slug):
    r = S.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=40)
    r.raise_for_status()
    return [{"id": j["id"], "title": j["title"], "url": j.get("jobUrl", ""),
             "location": j.get("location", "")} for j in r.json().get("jobs", [])]


def smartrecruiters(slug):
    out, offset = [], 0
    while True:
        r = S.get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                  params={"limit": 100, "offset": offset, "country": "fr"}, timeout=40)
        r.raise_for_status()
        d = r.json()
        for j in d.get("content", []):
            loc = j.get("location") or {}
            out.append({"id": j["id"], "title": j["name"],
                        "url": f"https://jobs.smartrecruiters.com/{slug}/{j['id']}",
                        "location": f"{loc.get('city', '')} {loc.get('country', '')}"})
        offset += 100
        if offset >= d.get("totalFound", 0) or offset > 1000:
            return out


BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
COOKIE_BTNS = ["#onetrust-accept-btn-handler", "#didomi-notice-agree-button",
               "button:has-text('Tout accepter')", "button:has-text('Accepter')",
               "button:has-text('Accept all')", "button:has-text('Accept')"]
DEBUG = ROOT / "debug"


def _debug_shot(p, name):
    try:
        DEBUG.mkdir(exist_ok=True)
        p.screenshot(path=str(DEBUG / (re.sub(r"\W+", "_", name) + ".png")), full_page=True)
    except Exception:
        pass


def workday(c, ctx):
    """Ouvre le site Workday comme un visiteur (cookies), puis appelle son API depuis le navigateur."""
    p = ctx.new_page()
    try:
        p.goto(f"https://{c['host']}/{c['site']}", wait_until="domcontentloaded", timeout=45000)
        p.wait_for_timeout(4000)
        base = f"https://{c['host']}/wday/cxs/{c['tenant']}/{c['site']}/jobs"
        out, offset = [], 0
        while offset < 100:
            r = p.request.post(base, data={"appliedFacets": {}, "limit": 20, "offset": offset,
                                           "searchText": "product"},
                               headers={"Accept": "application/json"})
            if not r.ok:
                _debug_shot(p, c["name"])
                raise RuntimeError(f"HTTP {r.status} sur l'API Workday")
            posts = r.json().get("jobPostings", [])
            for j in posts:
                path = j.get("externalPath", "")
                loc = j.get("locationsText", "")
                title = j.get("title", "")
                # "2 Locations" : détail de l'offre (seulement si le titre nous intéresse)
                if re.search(r"\d+\s+locations", loc, re.I) and INC.search(title) and not EXC.search(title):
                    d = p.request.get(f"https://{c['host']}/wday/cxs/{c['tenant']}/{c['site']}{path}",
                                      headers={"Accept": "application/json"})
                    if d.ok:
                        info = d.json().get("jobPostingInfo", {})
                        locs = [info.get("location", "")] + list(info.get("additionalLocations", []) or [])
                        loc = "; ".join(x for x in locs if x) or loc
                out.append({"id": path, "title": title,
                            "url": f"https://{c['host']}/{c['site']}{path}",
                            "location": loc})
            if len(posts) < 20:
                break
            offset += 20
            p.wait_for_timeout(1500)
        return out
    finally:
        p.close()


def page(c, ctx):
    p = ctx.new_page()
    try:
        p.goto(c["url"], wait_until="domcontentloaded", timeout=60000)
        for sel in COOKIE_BTNS:  # bandeau cookies : on accepte s'il est là
            try:
                p.click(sel, timeout=1500)
                break
            except Exception:
                pass
        p.wait_for_timeout(8000)  # laisse le temps au JS de charger la liste d'offres
        p.mouse.wheel(0, 20000)
        p.wait_for_timeout(2000)
        links = p.eval_on_selector_all(
            "a[href]", "els => els.map(e => [e.href, (e.innerText || '').trim()])")
        rx = re.compile(c["link_regex"])
        seen, out = set(), []
        for href, text in links:
            href = href.split("#")[0]
            if rx.search(href) and href not in seen:
                seen.add(href)
                out.append({"id": href, "title": text.split("\n")[0][:150] or href,
                            "url": href, "location": ""})
        if not out:
            _debug_shot(p, c["name"])
        return out
    except Exception:
        _debug_shot(p, c["name"])
        raise
    finally:
        p.close()


def _norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9+.&']+", " ", s).strip()


BIG = [_norm(l) for l in (ROOT / "big_companies.txt").read_text(encoding="utf-8").splitlines()
       if l.strip() and not l.startswith("#")]
BIG_RX = re.compile(r"\b(" + "|".join(re.escape(b) for b in BIG) + r")\b")


def linkedin(_c=None):
    from bs4 import BeautifulSoup
    cfg = CFG["linkedin"]
    out, ids = [], set()
    # une seule recherche qui regroupe tous les mots-clés (OR) -> 1 à 2 requêtes par passage
    query = " OR ".join(f'"{k}"' for k in cfg["keywords"])
    # (lieu, filtre LinkedIn) : IDF sur site/hybride/remote, puis France en full remote (f_WT=2)
    searches = [("Île-de-France, France", None), ("France", "2")]
    for li_loc, wt in searches:
        kw = query
        for p in range(cfg.get("pages", 1)):
            url = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
            params = {"keywords": kw, "location": li_loc, "f_TPR": "r7200",  # fenêtre 2h
                      "sortBy": "DD", "start": p * 25}
            if wt:
                params["f_WT"] = wt
            r = S.get(url, params=params, timeout=40)
            if r.status_code == 429:  # nouvel essai unique après 45 s
                time.sleep(45)
                r = S.get(url, params=params, timeout=40)
            if r.status_code == 429:
                raise RuntimeError("LinkedIn rate-limit (429)")
            r.raise_for_status()
            cards = BeautifulSoup(r.text, "html.parser").select("li")
            for li in cards:
                urn = li.select_one("[data-entity-urn]")
                a = li.select_one("a.base-card__full-link") or li.select_one("a[href*='/jobs/view/']")
                t = li.select_one(".base-search-card__title")
                co = li.select_one(".base-search-card__subtitle")
                loc = li.select_one(".job-search-card__location")
                if not (urn and a and t):
                    continue
                jid = urn["data-entity-urn"].split(":")[-1]
                company = co.get_text(strip=True) if co else ""
                if jid in ids or not BIG_RX.search(_norm(company)):
                    continue
                ids.add(jid)
                loc_txt = loc.get_text(strip=True) if loc else li_loc
                if wt == "2":  # recherche filtrée "remote" par LinkedIn
                    loc_txt += " (Remote)"
                out.append({"id": jid, "title": t.get_text(strip=True), "company": company,
                            "url": f"https://www.linkedin.com/jobs/view/{jid}",
                            "location": loc_txt})
            if len(cards) < 25:
                break
            time.sleep(4)
        time.sleep(4)
    return out


def oracle(c):
    url = (f"https://{c['host']}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
           f"?onlyData=true&expand=requisitionList&finder=findReqs;siteNumber={c['site']},"
           f"keyword=product,limit=100,sortBy=POSTING_DATES_DESC")
    r = S.get(url, timeout=40)
    r.raise_for_status()
    items = r.json().get("items", [])
    reqs = items[0].get("requisitionList", []) if items else []
    return [{"id": str(j["Id"]), "title": j.get("Title", ""),
             "url": f"https://careers.oracle.com/jobs/#en/sites/jobsearch/job/{j['Id']}",
             "location": j.get("PrimaryLocation", "")} for j in reqs]


API = {"lever": lever, "greenhouse": greenhouse, "ashby": ashby, "smartrecruiters": smartrecruiters}


def discover(c):
    """Teste chaque slug sur chaque ATS public ; retient le premier qui renvoie des offres."""
    for slug in c.get("slugs", [c["name"].lower()]):
        for ats, fn in API.items():
            try:
                if fn(slug):
                    return ats, slug
            except Exception:
                pass
    return None, None


# ---------- Filtres / alertes ----------

IDF = re.compile(
    r"paris|[iî]le[- ]de[- ]france|hauts[- ]de[- ]seine|seine[- ]saint[- ]denis|val[- ]de[- ]marne|yvelines|"
    r"essonne|val[- ]d.oise|seine[- ]et[- ]marne|la d[ée]fense|saint[- ]ouen|nanterre|courbevoie|puteaux|"
    r"issy|boulogne[- ]billancourt|levallois|montrouge|charenton|neuilly|clichy|saint[- ]denis|pantin|rueil|"
    r"v[ée]lizy|meudon|guyancourt|maisons[- ]alfort|villejuif|ch[âa]tillon|gennevilliers|rungis|malakoff|"
    r"suresnes|fontenay[- ]sous[- ]bois|montreuil|massy|saclay|clayes[- ]sous[- ]bois|limours|"
    r"saint[- ]quentin[- ]en[- ]yvelines|cr[ée]teil|ivry|vincennes|bobigny|noisy|saint[- ]cloud|s[èe]vres|"
    r"versailles|marne[- ]la[- ]vall[ée]e|roissy|orly|cergy|[ée]vry|\b(75|77|78|91|92|93|94|95)\d{3}\b", re.I)
REMOTE = re.compile(r"remote|t[ée]l[ée]travail|full[- ]?remote|100 ?% ?(remote|t[ée]l[ée]travail)|"
                    r"work from home|anywhere|[àa] distance", re.I)
ZONE = re.compile(r"\b(france|fr|europe|european union|emea|eu|worldwide|global)\b", re.I)


def location_ok(loc):
    """Règle : IDF (sur site / hybride / remote) OU full remote France / Europe / EMEA.
    Les autres régions françaises et les autres pays sont écartés, sauf en full remote France/Europe."""
    loc = (loc or "").strip()
    if not loc:
        return True  # lieu inconnu (pages carrières) : gardé pour ne rien rater
    for seg in re.split(r"[;|\n]", loc):  # offres multi-sites : un seul site OK suffit
        if IDF.search(seg):
            return True
        if REMOTE.search(seg):
            if ZONE.search(seg):
                return True
            # "Remote" sans pays : gardé ; "Remote (US)", "Remote, Canada" : écarté
            rest = re.sub(REMOTE.pattern + r"|hybrid|hybride|[-,/()\s.]+", " ", seg, flags=re.I).strip()
            if not rest:
                return True
    return False


def relevant(j):
    t = j["title"]
    if not INC.search(t) or EXC.search(t):
        return False
    return location_ok(j["location"])


FILTER_VERSION = 2  # incrémenter quand les filtres changent : offres.csv est re-filtré une fois


def clean_csv():
    """Retire de offres.csv les offres qui ne passent plus les filtres actuels."""
    import csv
    out = ROOT / "offres.csv"
    if not out.exists():
        return "offres.csv absent"
    rows_ = list(csv.reader(out.open(encoding="utf-8")))
    kept = [rows_[0]] + [r for r in rows_[1:] if len(r) > 3 and relevant({"title": r[2], "location": r[3]})]
    with out.open("w", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerows(kept)
    return f"offres.csv : {len(rows_) - 1} -> {len(kept) - 1} offres"


def telegram(text):
    tok, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        print("[telegram non configuré]\n" + text)
        return
    for i in range(0, len(text), 3900):  # limite Telegram 4096 caractères
        S.post(f"https://api.telegram.org/bot{tok}/sendMessage",
               data={"chat_id": chat, "text": text[i:i + 3900],
                     "disable_web_page_preview": "true"}, timeout=40)


# ---------- Main ----------

def main():
    args = set(sys.argv[1:])
    if "--test" in args:
        telegram("✅ Job watcher : Telegram OK")
        return
    if "--clean" in args:
        print(clean_csv())
        return
    report = "--report" in args
    backfill = "--backfill" in args  # écrit toutes les offres pertinentes en ligne dans offres.csv, sans Telegram
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    state.setdefault("seen", {}); state.setdefault("ats", {}); state.setdefault("status", {})
    if state.get("filter_version") != FILTER_VERSION and not report:
        print("Filtres modifiés, nettoyage unique -> " + clean_csv())
        state["filter_version"] = FILTER_VERSION

    def run_api(c):
        n = c["name"]
        ats, slug = c.get("ats"), c.get("slug")
        if ats == "auto":
            ats, slug = state["ats"].get(n, [None, None])
            if not ats:
                ats, slug = discover(c)
                if not ats:
                    raise RuntimeError("aucun ATS public trouvé (Lever/Greenhouse/Ashby/SmartRecruiters)")
                state["ats"][n] = [ats, slug]
        if ats == "oracle":
            return oracle(c)
        if ats == "linkedin":
            return linkedin(c)
        return API[ats](slug)

    results = {}
    api_cos = [c for c in CFG["companies"] if c["ats"] not in ("page", "workday")]
    # sources limitées en fréquence (LinkedIn, Workday : every_minutes) ; les autres toutes les 15 min
    last = state.setdefault("last_run", {})

    def due(c):
        every = c.get("every_minutes") or (CFG["linkedin"].get("every_minutes", 60) if c["ats"] == "linkedin" else 0)
        if not every or time.time() - last.get(c["name"], 0) >= every * 60 - 300:
            last[c["name"]] = time.time()
            return True
        return False

    api_cos = [c for c in api_cos if due(c)]
    page_cos = [c for c in CFG["companies"] if c["ats"] in ("page", "workday") and due(c)]

    def safe(c):
        try:
            return c["name"], run_api(c), None
        except Exception as e:
            return c["name"], None, str(e)[:200]

    with ThreadPoolExecutor(8) as ex:
        for name, jobs, err in ex.map(safe, api_cos):
            results[name] = (jobs, err)

    if page_cos:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            b = pw.chromium.launch()
            ctx = b.new_context(user_agent=BROWSER_UA, locale="fr-FR",
                                viewport={"width": 1366, "height": 900})
            for c in page_cos:
                try:
                    fn = workday if c["ats"] == "workday" else page
                    results[c["name"]] = (fn(c, ctx), None)
                except Exception as e:
                    results[c["name"]] = (None, str(e)[:200])
            b.close()

    alerts, errors = [], []
    alerted = set(state.get("alerted", []))
    rows = []
    for c in CFG["companies"]:
        n = c["name"]
        if n not in results:  # source sautée à ce passage (LinkedIn hors créneau)
            if report:
                print(f"{n:20} SKIP  (source interrogée 1 fois par heure)")
            continue
        jobs, err = results[n]
        if not err and jobs == [] and c["ats"] == "page":
            err = "0 lien trouvé : vérifier url/link_regex"
        fails = state.setdefault("fails", {})
        if err:
            fails[n] = fails.get(n, 0) + 1
            state["status"][n] = "error"
            if fails[n] == 3:  # alerte uniquement si la panne dure (3 passages de suite)
                errors.append(f"⚠️ {n} en échec depuis 3 passages : {err}")
            if report:
                print(f"{n:20} ERREUR  {err}")
            continue
        if fails.get(n, 0) >= 3:
            errors.append(f"✅ {n} fonctionne de nouveau")
        fails[n] = 0
        state["status"][n] = "ok"
        keep = [j for j in jobs if relevant(j)]
        seen = set(state["seen"].get(n, []))
        baseline = n not in state["seen"]
        new = keep if backfill else [j for j in keep if j["id"] not in seen]
        state["seen"][n] = sorted(seen | {j["id"] for j in jobs})[-3000:]
        if report:
            ats = state["ats"].get(n, [c["ats"]])[0]
            print(f"{n:20} OK  ats={ats:15} offres={len(jobs):4} pertinentes={len(keep)}")
        if new and (backfill or not baseline) and not report:
            for j in new:
                co = j.get("company") or n
                key = _norm(co.split()[0] + " " + j["title"])  # anti-doublon source directe / LinkedIn
                if key in alerted:
                    continue
                alerted.add(key)
                rows.append([time.strftime("%Y-%m-%d %H:%M", time.gmtime()), co, j["title"],
                             j["location"] or "", j["url"], n])
                alerts.append(f"🆕 {co} — {j['title']}\n📍 {j['location'] or '-'}  ({n})\n{j['url']}")
    state["alerted"] = sorted(alerted)[-5000:]
    names = {c["name"] for c in CFG["companies"]}  # oublie les sources retirées de la config
    for k in ("status", "fails"):
        state[k] = {n: v for n, v in state.get(k, {}).items() if n in names}

    if rows:  # historique lisible, synchronisé vers Google Drive par la tâche planifiée
        import csv
        out = ROOT / "offres.csv"
        new_file = not out.exists()
        with out.open("a", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            if new_file:
                w.writerow(["detecte_utc", "entreprise", "poste", "lieu", "lien_postuler", "source"])
            w.writerows(rows)
    if not report and not backfill:
        if alerts:
            telegram("\n\n".join(alerts))
        if errors:
            telegram("\n".join(errors))
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    print(f"{len(alerts)} nouvelle(s) offre(s), {len(errors)} nouvelle(s) erreur(s)")


if __name__ == "__main__":
    main()
