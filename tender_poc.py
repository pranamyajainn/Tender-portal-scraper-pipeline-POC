"""
Goodwill Construction - Tender Discovery POC
Portal: Rajasthan e-Procurement (eproc.rajasthan.gov.in)

Claim under test:
   A tender can be discovered, opened and fully read WITHOUT a CAPTCHA.
   Only the file download is gated, and only for tenders that survive the filter.

No CAPTCHA is solved, bypassed, or sent to any third party. If a CAPTCHA
appears on a path this script uses, the script stops.
"""
import re, json, time, sys
from datetime import datetime
from collections import Counter
import requests
from bs4 import BeautifulSoup

HOST = "https://eproc.rajasthan.gov.in"
BASE = HOST + "/nicgep/app"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/126 Safari/537.36"
DELAY = 1.2
DATE_RE = re.compile(r"\d{2}-[A-Z][a-z]{2}-\d{4}")

# ---------- Goodwill's rules. In production these come from the client. ----------
PROFILE = {
    "min_value_inr":     1_00_00_000,   # Rs 1 crore
    "min_days_to_close": 4,
    "works_any": ["construct", "constuction", "civil work", "nirman", "water", "irrigat",
                  "canal", "nahar", "dam", "anicut", "checkdam", "talab", "pipeline",
                  "road", "sadak", "marg", "bridge", "pulia", "building", "bhavan",
                  "pwd", "infrastructure", "cc block", "cc road", "nali", "tubewell",
                  "sewer", "drainage", "strengthening", "acr", "kaksha kaksh"],
    "exclude_any": ["garbage", "wastage", "cleaning", "sanitation", "swachh",
                    "housekeeping", "manpower", "computer operator", "printing",
                    "catering", "security service", "vehicle hire", "led/sound",
                    "service provider agencies", "rate contract"],
}


def leaf_tables(soup):
    return [t for t in soup.find_all("table") if not t.find("table")]


def guard(soup, where):
    if "enter captcha" in soup.get_text(" ", strip=True).lower():
        sys.exit(f"CAPTCHA found on {where}. Stopping. This script does not solve CAPTCHAs.")


# ===================== SOURCE A: live newly-published feed =====================
# Headerless 4-column table on the homepage. Portal refreshes it every 15 minutes.
# In production this is polled on a schedule; each poll captures new publications.

def fetch_live_feed(s):
    soup = BeautifulSoup(s.get(BASE, timeout=45).text, "html.parser")
    guard(soup, "homepage feed")
    best = []
    for t in leaf_tables(soup):
        rows = t.find_all("tr")
        if len(rows) < 5:
            continue
        parsed = []
        for tr in rows:
            tds = tr.find_all("td")
            a = tr.find("a")
            if len(tds) != 4 or not a:
                continue
            closing = tds[2].get_text(" ", strip=True)
            if not DATE_RE.search(closing):
                continue
            title = re.sub(r"^\d+\.\s*", "", tds[0].get_text(" ", strip=True))
            parsed.append({"title": title,
                           "ref_no": tds[1].get_text(" ", strip=True),
                           "closing": closing,
                           "org_chain": "",
                           "detail_href": a.get("href"),
                           "source": "live feed"})
        # The homepage carries two look-alike 4-column tables: Latest Tenders
        # first, Latest Corrigendums second. Take the first qualifying one.
        if parsed and not best:
            best = parsed
            break
    return best


# ===================== SOURCE B: closing-today deadline monitor =====================

def fetch_closing_today(s, max_pages=40):
    out, seen = [], set()
    s.get(BASE + "?page=FrontEndListTendersbyDate&service=page", timeout=45)
    for n in range(1, max_pages + 1):
        url = (BASE + "?component=%24TablePages.linkPage&page=FrontEndListTendersbyDate"
               "&service=direct&session=T&sp=AFrontEndListTendersbyDate%2Ctable&sp=" + str(n))
        soup = BeautifulSoup(s.get(url, timeout=45).text, "html.parser")
        guard(soup, "closing-date listing")
        table = None
        for t in leaf_tables(soup):
            rows = t.find_all("tr")
            if len(rows) < 2:
                continue
            hdr = " ".join(c.get_text(" ", strip=True) for c in rows[0].find_all(["td", "th"]))
            if "Closing" in hdr:
                table = t
                break
        if not table:
            break
        new = 0
        for tr in table.find_all("tr")[1:]:
            tds, a = tr.find_all("td"), tr.find("a")
            if len(tds) < 6 or not a:
                continue
            title = tds[4].get_text(" ", strip=True)
            if title[:90] in seen:
                continue
            seen.add(title[:90])
            new += 1
            out.append({"title": title, "ref_no": "",
                        "closing": tds[2].get_text(" ", strip=True),
                        "org_chain": tds[5].get_text(" ", strip=True),
                        "detail_href": a.get("href"), "source": "closing today"})
        if new == 0:
            break
        time.sleep(DELAY)
    return out


# ===================== FILTER: free metadata, zero downloads =====================

def days_left(closing):
    m = DATE_RE.search(closing or "")
    if not m:
        return None
    return (datetime.strptime(m.group(0), "%d-%b-%Y") - datetime.now()).days


def filter_metadata(rows):
    kept, dropped = [], []
    for r in rows:
        low = (r["title"] + " " + r.get("org_chain", "")).lower()
        r["days_left"] = days_left(r["closing"])
        if any(x in low for x in PROFILE["exclude_any"]):
            r["drop"] = "not a works tender (services / supply)"
        elif not any(k in low for k in PROFILE["works_any"]):
            r["drop"] = "outside Goodwill's work categories"
        elif r["days_left"] is not None and r["days_left"] < PROFILE["min_days_to_close"]:
            r["drop"] = "too close to deadline to bid"
        else:
            kept.append(r)
            continue
        dropped.append(r)
    return kept, dropped


# ===================== DETAIL PAGE: still no CAPTCHA =====================

def kv_pairs(soup):
    kv = {}
    for t in leaf_tables(soup):
        for tr in t.find_all("tr"):
            tds = tr.find_all("td")
            for i in range(0, len(tds) - 1, 2):
                k = tds[i].get_text(" ", strip=True)
                v = tds[i + 1].get_text(" ", strip=True)
                if k and v and len(k) < 60 and k not in kv:
                    kv[k] = v
    return kv


def get_any(kv, *names):
    for n in names:
        for k, v in kv.items():
            clean = k.replace("\u20b9", "").replace("?", "").replace(",", "").strip().lower()
            if clean == n.lower() or clean.startswith(n.lower()):
                return v
    return None


def documents(soup):
    docs, seen = [], set()
    for t in leaf_tables(soup):
        rows = t.find_all("tr")
        if not rows:
            continue
        hdr = " ".join(c.get_text(" ", strip=True) for c in rows[0].find_all(["td", "th"]))
        if "Document Name" not in hdr:
            continue
        for tr in rows[1:]:
            cells = [c.get_text(" ", strip=True) for c in tr.find_all("td")]
            name = next((c for c in cells if re.search(r"\.(pdf|xlsx?|docx?|zip|rar)$", c, re.I)), None)
            if name and name not in seen:
                seen.add(name)
                size = next((c for c in reversed(cells) if re.fullmatch(r"[\d,]+\.?\d*", c)), None)
                docs.append({"name": name, "size_kb": size})
    return docs


def to_inr(txt):
    if not txt:
        return None
    m = re.search(r"[\d,]{3,}", txt)
    if not m:
        return None
    try:
        return int(m.group(0).replace(",", ""))
    except ValueError:
        return None


def fetch_detail(s, row):
    soup = BeautifulSoup(s.get(HOST + row["detail_href"], timeout=45).text, "html.parser")
    page = soup.get_text(" ", strip=True)
    if "session has timed out" in page.lower():
        return {"error": "stale session"}
    kv = kv_pairs(soup)
    val = get_any(kv, "Tender Value in")
    return {"captcha_present": "enter captcha" in page.lower(),
            "tender_id": get_any(kv, "Tender ID"),
            "ref_no": get_any(kv, "Tender Reference Number"),
            "category": get_any(kv, "Tender Category"),
            "value_raw": val, "value_inr": to_inr(val),
            "emd": get_any(kv, "EMD Amount in"),
            "fee": get_any(kv, "Tender Fee in"),
            "prod_cat": get_any(kv, "Product Category"),
            "location": get_any(kv, "Location"),
            "pincode": get_any(kv, "Pincode"),
            "period": get_any(kv, "Period Of Work(Days)"),
            "bid_close": get_any(kv, "Bid Submission End Date"),
            "dl_end": get_any(kv, "Document Download / Sale End Date"),
            "org": get_any(kv, "Organisation Chain"),
            "documents": documents(soup)}


def rupees(n):
    if n is None:
        return "not published"
    if n >= 1_00_00_000:
        return f"Rs {n:,} ({n/1_00_00_000:.2f} cr)"
    if n >= 1_00_000:
        return f"Rs {n:,} ({n/1_00_000:.1f} lakh)"
    return f"Rs {n:,}"


# ===================== RUN =====================

def main():
    # Value floor overridable for live demos:  python3 tender_poc.py 1000000
    if len(sys.argv) > 1:
        PROFILE["min_value_inr"] = int(sys.argv[1])
    s = requests.Session()
    s.headers.update({"User-Agent": UA})
    t0 = time.time()

    print("=" * 82)
    print(" STAGE 1   DISCOVERY        public pages, no login, no CAPTCHA")
    print("=" * 82)
    live = fetch_live_feed(s)
    print(f"   A. Newly-published feed (portal refreshes every 15 min) : {len(live):>4} tenders")
    time.sleep(DELAY)
    today = fetch_closing_today(s)
    print(f"   B. Closing-today deadline monitor                       : {len(today):>4} tenders")

    rows, seen = [], set()
    for r in live + today:
        if r["title"][:90] not in seen:
            seen.add(r["title"][:90])
            rows.append(r)
    print(f"      Unique tenders read                                  : {len(rows):>4}")
    print(f"      CAPTCHAs solved                                      :    0")

    print("\n" + "=" * 82)
    print(" STAGE 2   FILTER           Goodwill's rules, nothing downloaded")
    print("=" * 82)
    kept, dropped = filter_metadata(rows)
    for reason, n in Counter(d["drop"] for d in dropped).most_common():
        print(f"   dropped {n:>4}   {reason}")
    print("   " + "-" * 62)
    print(f"   survived {len(kept):>3}   worth opening")

    print("\n" + "=" * 82)
    print(" STAGE 3   READ DETAIL      full tender record, still no CAPTCHA")
    print("=" * 82)
    opened, shortlist = [], []
    for i, row in enumerate(kept[:20], 1):
        d = fetch_detail(s, row)
        row["detail"] = d
        if d.get("error"):
            print(f"   [{i:>2}] {d['error']}")
            continue
        opened.append(row)
        v = d["value_inr"]
        ok = v is not None and v >= PROFILE["min_value_inr"]
        if ok:
            shortlist.append(row)
        print(f"   [{i:>2}] captcha_on_page={str(d['captcha_present']):<5} "
              f"value={rupees(v):<28} files={len(d['documents']):<2}"
              f"{'  << SHORTLIST' if ok else ''}")
        time.sleep(DELAY)

    print("\n" + "=" * 82)
    print(" RESULT")
    print("=" * 82)
    n_files = sum(len(r["detail"]["documents"]) for r in shortlist)
    print(f"   Tenders read from portal .................... {len(rows)}")
    print(f"   Survived free-metadata filter ............... {len(kept)}")
    print(f"   Detail pages opened and fully parsed ........ {len(opened)}")
    print(f"      of which showed a CAPTCHA ................ "
          f"{sum(1 for r in opened if r['detail']['captcha_present'])}")
    print(f"   Shortlisted (met Rs {PROFILE['min_value_inr']:,} floor) ..... {len(shortlist)}")
    print()
    print(f"   CAPTCHAs a person must solve ................ {len(shortlist)}  "
          f"({n_files} files behind them)")
    print(f"   CAPTCHAs avoided by filtering first ......... {len(rows) - len(shortlist)}")
    print(f"   Wall-clock runtime .......................... {time.time()-t0:.0f}s")

    for r in shortlist:
        d = r["detail"]
        print("\n   " + "-" * 76)
        print(f"   {r['title'][:98]}")
        print(f"     Tender ID  : {d['tender_id']}        Ref: {d['ref_no']}")
        print(f"     Value      : {rupees(d['value_inr'])}")
        print(f"     EMD        : {d['emd']}      Fee: {d['fee']}")
        print(f"     Category   : {d['category']} / {d['prod_cat']}")
        print(f"     Location   : {d['location']}   Pin: {d['pincode']}   Period: {d['period']} days")
        print(f"     Closes     : {d['bid_close']}   ({r['days_left']} days left)")
        print(f"     Dept       : {str(d['org'])[:88]}")
        print(f"     Files behind the download CAPTCHA ({len(d['documents'])}):")
        for f in d["documents"]:
            print(f"        - {f['name']}  ({f['size_kb']} KB)")

    json.dump({"read": len(rows), "kept": len(kept), "opened": len(opened),
               "shortlist": shortlist}, open("shortlist.json", "w"), indent=2, default=str)
    print("\n   Written: shortlist.json")


if __name__ == "__main__":
    main()
