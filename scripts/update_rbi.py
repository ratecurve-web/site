#!/usr/bin/env python3
"""RateCurve robot: reads the RBI press-release list and keeps public/data/*.json up to date.

Modes
  --check   Fast check with no browser. Prints need_browser=true/false (for GitHub Actions).
  (default) Full run. Downloads any new G-Sec cut-off PDF with a headless browser and reads it.
  --fixture-list FILE --fixture-pdf-text FILE   Offline test mode (no network).

Data written: public/data/auctions.json, public/data/notices.json
Only writes a file when its content really changed, so the site is rebuilt only when needed.
"""
import argparse
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "public", "data")
LIST_URL = "https://www.rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx"
BASE = "https://www.rbi.org.in/Scripts/"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# Titles worth showing in the "RBI notices" list
NOTICE_RE = re.compile(
    r"auction|treasury bill|t-bill|government stock|state government securities|state development|"
    r"open market operation|\bomo\b|variable rate|\bvrr\b|\bvrrr\b|repo|liquidity|monetary policy|"
    r"weighted average|cut-off|calendar|switch|buyback|buy-back|conversion",
    re.I,
)
GSEC_CUTOFF_RE = re.compile(r"government stock\s*-?\s*auction results\s*:?\s*cut-?off", re.I)


# ---------------------------------------------------------------- helpers
def load_json(name, default):
    path = os.path.join(DATA, name)
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_if_changed(name, obj, ignore_keys=("generated_at",)):
    """Write JSON only if something other than ignore_keys changed. Returns True if written."""
    path = os.path.join(DATA, name)
    old = load_json(name, None)

    def strip(o):
        return {k: v for k, v in o.items() if k not in ignore_keys} if isinstance(o, dict) else o

    if old is not None and strip(old) == strip(obj):
        return False
    os.makedirs(DATA, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.write("\n")
    return True


def now_iso():
    return dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")


def fetch_list_html():
    req = urllib.request.Request(LIST_URL, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read().decode("utf-8", "replace")


# ---------------------------------------------------------------- list page parsing
DATE_RE = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{1,2}),?\s+(\d{4})\b")
MONTHS = {m: i + 1 for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}


def to_iso(m):
    return "%04d-%02d-%02d" % (int(m.group(3)), MONTHS[m.group(1)], int(m.group(2)))


def parse_list(page):
    """Return a list of dicts: title, date (ISO or ''), page_url, pdf_url (or '').

    The RBI list is plain HTML: date header rows, then one row per release with a title link
    (BS_PressReleaseDisplay.aspx?prid=...) and a small PDF icon whose alt text is 'PDF - <title>'
    preceded by the PDF href. We read it defensively and never crash on a layout surprise.
    """
    items = []
    # position of every date header
    dates = [(m.start(), to_iso(m)) for m in DATE_RE.finditer(page)]

    def date_before(pos):
        best = ""
        for p, d in dates:
            if p <= pos:
                best = d
            else:
                break
        return best

    # title links
    link_re = re.compile(
        r"<a[^>]+href=(['\"]?)([^'\" >]*prid=\d+[^'\" >]*)\1[^>]*>(.*?)</a>",
        re.I | re.S,
    )
    seen = set()
    for m in link_re.finditer(page):
        href, inner = m.group(2), m.group(3)
        title = html.unescape(re.sub(r"<[^>]+>", " ", inner))
        title = re.sub(r"\s+", " ", title).strip()
        if not title or title.lower() in ("archives", "more"):
            continue
        if href.startswith("http"):
            url = href
        elif href.startswith("/"):
            url = "https://www.rbi.org.in" + href
        else:
            url = BASE + href.replace("Scripts/", "").lstrip("/")
        if url in seen:
            continue
        seen.add(url)
        # the PDF link for this row sits in the same table row, after the title link
        tail = page[m.end(): m.end() + 1500]
        end = tail.find("</tr>")
        if end != -1:
            tail = tail[:end]
        pdf = ""
        pm = re.search(r"href=['\"]?([^'\" >]+\.pdf)['\"]?", tail, re.I)
        if pm:
            pdf = pm.group(1)
        items.append({"title": title, "date": date_before(m.start()), "page_url": url, "pdf_url": pdf})

    # PDF links from the icon alt text (more reliable for the PDF itself)
    pdfs = {}
    for m in re.finditer(r"<img[^>]+alt=['\"]PDF - ([^'\"]*)['\"]", page, re.I):
        before = page[max(0, m.start() - 500): m.start()]
        hm = list(re.finditer(r"href=['\"]([^'\"]+)['\"]", before, re.I))
        if hm:
            pdfs[re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()] = hm[-1].group(1)
    for it in items:
        if not it["pdf_url"] and it["title"] in pdfs:
            it["pdf_url"] = pdfs[it["title"]]
        if it["pdf_url"] and not it["pdf_url"].startswith("http"):
            it["pdf_url"] = BASE + it["pdf_url"].lstrip("/")
    return items


# ---------------------------------------------------------------- PDF text parsing
def num(s):
    return float(s.replace(",", ""))


def _amounts(text, start_pat, end_pats):
    """All rupee amounts between a start label and the next label (handles wrapped lines)."""
    m = re.search(start_pat, text, re.I)
    if not m:
        return []
    seg = text[m.end():]
    ends = [e.start() for e in (re.search(p, seg, re.I) for p in end_pats) if e]
    if ends:
        seg = seg[:min(ends)]
    return [num(x) for x in re.findall(r"₹\s*([\d,]+(?:\.\d+)?)", seg)]


def parse_gsec_cutoff(text):
    """Parse 'Government Stock - Auction Results: Cut-off'. Handles 1 to 5 securities and wrapped lines."""
    hdr_end = text.lower().find("notified amount")
    head = text[:hdr_end] if hdr_end > 0 else text
    names, pending = [], []
    for m in re.finditer(r"(\d+\.\d+)\s*%\s*(GS|FRB|GOI)\b[ \t]*(\d{4})?", head):
        coupon, kind, yr = m.group(1), m.group(2), m.group(3)
        if kind == "GOI" and not yr:
            pending.append(coupon)  # green bond: name wraps, year comes later as 'SGrB 2056'
            continue
        label = "%s%% %s %s" % (coupon, kind, yr or "")
        label = label.strip()
        if label not in names:
            names.append(label)
    for coupon, yr in zip(pending, re.findall(r"SGrB\s*(\d{4})", head)):
        names.append("%s%% GOI SGrB %s" % (coupon, yr))
    if not names:
        return None
    n = len(names)

    cut = re.findall(r"(\d{2,3}\.\d{2,4})\s*/\s*(\d{1,2}\.\d{3,4})\s*%", text)
    if len(cut) != n:
        return None  # layout not understood: caller logs the text so it can be fixed
    notified = _amounts(text, r"Notified\s+Amount", [r"Cut[\s-]*off\s+Price"])
    accepted = _amounts(text, r"Amount\s+accepted", [r"Devolvement"])
    securities = []
    for i, nm in enumerate(names):
        price, yld = num(cut[i][0]), num(cut[i][1])
        if not (30 < price < 200 and 2 < yld < 20):
            return None
        securities.append({
            "name": nm, "cutoff_price": price, "cutoff_yield": yld,
            "notified_cr": notified[i] if i < len(notified) else None,
            "accepted_cr": accepted[i] if i < len(accepted) else None,
        })
    pr = re.search(r"Press Release:\s*([\d\-/]+)", text)
    devolvement = ""
    dm = re.search(r"Devolvement\s+on\s+Primary\s+Dealers", text, re.I)
    if dm:
        toks = []
        for t in re.findall(r"[A-Za-z0-9,\.₹]+", text[dm.end(): dm.end() + 300]):
            if t.upper() == "NIL" or re.fullmatch(r"₹?[\d,\.]+|crore", t, re.I):
                toks.append(t)
            else:
                break
        devolvement = "NIL" if toks and all(t.upper() == "NIL" for t in toks) else " ".join(toks)
    return {"securities": securities, "devolvement": devolvement, "press_release": pr.group(1) if pr else ""}


# ---------------------------------------------------------------- browser download
def download_pdf_text(pdf_url):
    """Download an RBI PDF with a real headless browser (plain curl is blocked) and return its text."""
    from playwright.sync_api import sync_playwright  # imported late: only needed here

    out = os.path.join(ROOT, "_tmp.pdf")
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context(user_agent=UA, accept_downloads=True)
        page = ctx.new_page()
        page.goto("https://www.rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx",
                  wait_until="domcontentloaded", timeout=60000)
        with page.expect_download(timeout=45000) as dl:
            try:
                page.goto(pdf_url, timeout=45000)
            except Exception as e:  # "Download is starting" is expected
                print("note:", str(e)[:100])
        dl.value.save_as(out)
        b.close()
    r = subprocess.run(["pdftotext", "-layout", out, "-"], capture_output=True, text=True)
    try:
        os.remove(out)
    except OSError:
        pass
    return r.stdout


# ---------------------------------------------------------------- main
def build(items, auctions, fetch_text):
    """Update the auctions + notices structures. fetch_text(url) -> pdf text. Returns (auctions, notices)."""
    skipped = list(auctions.get("unreadable", []))
    known = {a["pdf_url"] for a in auctions.get("gsec", []) if a.get("pdf_url")} | set(skipped)
    gsec = list(auctions.get("gsec", []))
    todo = [it for it in items if GSEC_CUTOFF_RE.search(it["title"]) and it["pdf_url"] and it["pdf_url"] not in known]
    for it in todo[:6]:  # newest first; cap work per run
        text = ""
        try:
            text = fetch_text(it["pdf_url"])
            parsed = parse_gsec_cutoff(text)
        except Exception as e:
            print("PDF failed:", it["pdf_url"], str(e)[:150])
            parsed = None
        if parsed:
            gsec.append({
                "date": it["date"], "title": it["title"], "pdf_url": it["pdf_url"],
                "page_url": it["page_url"], **parsed,
            })
        else:
            print("Could not read:", it["pdf_url"], "(dated %s)" % it["date"])
            print("PDFTEXT>>>")
            print(text[:1800])
            print("<<<PDFTEXT")
            skipped.append(it["pdf_url"])  # do not retry every 15 minutes
        known.add(it["pdf_url"])
    gsec.sort(key=lambda a: (a.get("date", ""), a.get("press_release", "")), reverse=True)
    out_auc = {"generated_at": now_iso(), "source": "Reserve Bank of India press releases", "gsec": gsec[:40], "unreadable": skipped[-60:]}

    notices = []
    for it in items:
        if NOTICE_RE.search(it["title"]):
            notices.append({"date": it["date"], "title": it["title"], "url": it["page_url"]})
    out_not = {"generated_at": now_iso(), "source": "Reserve Bank of India press releases", "items": notices[:30]}
    return out_auc, out_not


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--fixture-list")
    ap.add_argument("--fixture-pdf-text")
    a = ap.parse_args()

    page = open(a.fixture_list, encoding="utf-8").read() if a.fixture_list else fetch_list_html()
    items = parse_list(page)
    print("Parsed %d releases from list page." % len(items))
    if not items:
        # Diagnostics so the layout can be fixed, then stop WITHOUT touching any data file.
        print("DIAG page length:", len(page), "| 'prid=' count:", page.count("prid="), "| '.pdf' count:", page.lower().count(".pdf"))
        print("DIAG start of page:", re.sub(r"\s+", " ", page[:400]))
        for m in list(re.finditer(r"prid=", page))[:3]:
            print("DIAG around prid:", re.sub(r"\s+", " ", page[max(0, m.start() - 200): m.start() + 250]))
        sys.exit(1)
    auctions = load_json("auctions.json", {"gsec": []})

    if a.check:
        known = {x["pdf_url"] for x in auctions.get("gsec", []) if x.get("pdf_url")} | set(auctions.get("unreadable", []))
        need = any(GSEC_CUTOFF_RE.search(i["title"]) and i["pdf_url"] and i["pdf_url"] not in known for i in items)
        line = "need_browser=%s" % ("true" if need else "false")
        print(line)
        gh = os.environ.get("GITHUB_OUTPUT")
        if gh:
            with open(gh, "a") as f:
                f.write(line + "\n")
        # notices can still be refreshed without a browser
        _, notes = build(items, auctions, lambda u: "")
        print("notices updated:", save_if_changed("notices.json", notes))
        return

    if a.fixture_pdf_text:
        fetch = lambda u: open(a.fixture_pdf_text, encoding="utf-8").read()
    else:
        fetch = download_pdf_text
    new_auc, new_not = build(items, auctions, fetch)
    print("auctions updated:", save_if_changed("auctions.json", new_auc))
    print("notices updated:", save_if_changed("notices.json", new_not))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # never leave a half-written state; Actions will email on failure
        print("ERROR:", e)
        sys.exit(1)
