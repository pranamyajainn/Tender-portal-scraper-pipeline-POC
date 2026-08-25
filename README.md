# Tender Discovery POC — Rajasthan e-Procurement

Proves one claim, with live data: **a tender can be discovered, opened and fully
read without solving a CAPTCHA.** Only the file download is gated, and only for
tenders that survive the filter.

## Demo web app

Start it with `python3 app.py` and open the localhost address it prints; it opens by itself.
Switch between **Replay a recorded run** (default, for recording) and **Read the portal now**
(live) with the Mode toggle at the top right of the settings panel.

## Run the script directly

```bash
pip install requests beautifulsoup4
python3 tender_poc.py            # Goodwill's real Rs 1 crore floor
python3 tender_poc.py 1000000    # lower floor, to show the shortlist card in a demo
```

Runtime about 90 seconds. Writes `shortlist.json`.

## What it does

| Stage | Action | CAPTCHA |
|---|---|---|
| 1 | Read the newly-published feed and the closing-today listing | No |
| 2 | Filter on value, category, keywords, days remaining | No |
| 3 | Open each survivor's detail page, extract the full record | No |
| 4 | Download the files | **Yes — human, not automated** |

Stage 4 is deliberately not implemented. The script solves no CAPTCHAs, bypasses
none, and sends none to any third party. If a CAPTCHA appears on a path it uses,
it exits.

## Measured on a live run, 25 Aug 2026

```
Tenders read from portal .................... 301
Survived free-metadata filter ............... 6
Detail pages opened and fully parsed ........ 6
   of which showed a CAPTCHA ................ 0
CAPTCHAs avoided by filtering first ......... 301
Wall-clock runtime .......................... 92s
```

## One complete extracted record

```
TITLE      : Construction of 1 ACR at GSSS Raghunathpura Block Kishangarh Ajmer
tender_id  : 2026_RCSCE_592532_9
ref_no     : NIT14 2026-27 ADPC SMSA Ajmer
category   : Works / Civil Works
value      : Rs 12,38,000
emd        : Rs 24,760          fee: Rs 1,000
location   : Ajmer              pincode: 305001
period     : 180 days
closes     : 01-Sep-2026 06:00 PM
org        : Rajasthan Council of School Education
documents  : Tendernotice_1.pdf (15,328 KB)
             BOQ_1052040.xls (401 KB)
```

Every field the eligibility engine needs, pulled with zero CAPTCHAs.

## Portal facts established by this build

- Homepage "Latest Tenders" feed: **no CAPTCHA**, refreshes every 15 min, 10 newest published.
- "Tenders by Closing Date": **no CAPTCHA**, but only lists tenders closing today. Caps at ~50 pages.
- Tender detail page: **no CAPTCHA**. Full metadata plus document manifest.
- "Active Tenders" bulk list: CAPTCHA.
- "Tenders by Organisation": CAPTCHA.
- Search by location: CAPTCHA.
- Document download: CAPTCHA.

Detail links are session-bound (`sp=` token). Fetched cold they return "Stale Session",
so a cookie jar must be carried from the listing page. Ordinary session handling.

## Known limits

- One portal. Parsers are portal-specific by design.
- Discovery relies on polling the 15-minute feed. A tender published and closed
  inside one polling window would be missed. Production polls every 15 min.
- Filter keywords are a placeholder. Goodwill's real rules replace them.
- No document reading or eligibility matching yet. That is the next build, and it
  needs real tender packages plus Goodwill's indexed records.
