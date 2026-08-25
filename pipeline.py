"""
Choreography layer for the Goodwill tender demo.

This module contains NO network logic. Every request to the portal is made by a
fetch function imported unchanged from tender_poc:

    tender_poc.fetch_live_feed      - homepage "Latest Tenders" feed
    tender_poc.fetch_closing_today  - "Tenders by Closing Date" listing
    tender_poc.fetch_detail         - a single tender's detail page
    tender_poc.guard                - CAPTCHA tripwire (exits; we surface the stop)

What this module adds:
  * a settings model driven by the UI controls
  * one run() that produces an identical event stream whether the rows came
    from the live portal or from a recorded snapshot
  * snapshot capture, so a recorded run can be replayed without fabricating
    anything: replay only ever shows tenders that were genuinely fetched.
"""

import hashlib
import json
import os
import re
import time
from collections import Counter, OrderedDict
from datetime import datetime

import requests
from bs4 import BeautifulSoup

import tender_poc as tp

HERE = os.path.dirname(os.path.abspath(__file__))
SNAP_DIR = os.path.join(HERE, "snapshots")

# How many detail pages a demo run opens. The original script caps at 20; we
# cap lower so stage 3 stays watchable, and say so on screen when we trim.
DEMO_DETAIL_CAP = 12


# --------------------------------------------------------------------------
# Work categories: the UI checkboxes, mapped onto the existing keyword list.
# The union of these groups is exactly tender_poc.PROFILE["works_any"], so the
# rules the demo applies are the rules the verified script applies.
# --------------------------------------------------------------------------

CATEGORY_GROUPS = OrderedDict([
    ("roads", {
        "label": "Roads and bridges",
        "keywords": ["road", "sadak", "marg", "bridge", "pulia", "cc road", "strengthening"],
    }),
    ("water", {
        "label": "Water and irrigation",
        "keywords": ["water", "irrigat", "canal", "nahar", "dam", "anicut",
                     "checkdam", "talab", "tubewell"],
    }),
    ("buildings", {
        "label": "Buildings",
        "keywords": ["building", "bhavan", "acr", "kaksha kaksh"],
    }),
    ("pipelines", {
        "label": "Pipelines and drainage",
        "keywords": ["pipeline", "sewer", "drainage", "nali"],
    }),
    ("civil", {
        "label": "Other civil works",
        "keywords": ["construct", "constuction", "civil work", "nirman",
                     "pwd", "infrastructure", "cc block"],
    }),
])

_grouped = set()
for _g in CATEGORY_GROUPS.values():
    _grouped.update(_g["keywords"])
assert _grouped == set(tp.PROFILE["works_any"]), (
    "category groups have drifted from tender_poc.PROFILE['works_any']: "
    + str(_grouped.symmetric_difference(set(tp.PROFILE["works_any"])))
)

VALUE_CHOICES = [
    {"value": 0,            "label": "No minimum"},
    {"value": 5_00_000,     "label": "₹5 lakh"},
    {"value": 10_00_000,    "label": "₹10 lakh"},
    {"value": 25_00_000,    "label": "₹25 lakh"},
    {"value": 50_00_000,    "label": "₹50 lakh"},
    {"value": 1_00_00_000,  "label": "₹1 crore"},
    {"value": 5_00_00_000,  "label": "₹5 crore"},
    {"value": 10_00_00_000, "label": "₹10 crore"},
]

DAYS_CHOICES = [
    {"value": 0,  "label": "Any"},
    {"value": 2,  "label": "2 days"},
    {"value": 4,  "label": "4 days"},
    {"value": 7,  "label": "7 days"},
    {"value": 15, "label": "15 days"},
]

SOURCES = [
    {"id": "live_feed",
     "label": "Newly published",
     "sub": "refreshes every 15 minutes"},
    {"id": "closing_today",
     "label": "Closing today",
     "sub": "the deadline list"},
]

DROP_REASONS = OrderedDict([
    ("deadline",  "too close to the deadline"),
    ("category",  "outside Goodwill's work categories"),
    ("notworks",  "not a works tender"),
    ("value",     "below your minimum value"),
])

DEFAULT_SETTINGS = {
    "min_value_inr": 0,
    "min_days_to_close": 0,
    "categories": list(CATEGORY_GROUPS.keys()),
    "sources": [s["id"] for s in SOURCES],
}


def normalise_settings(raw):
    """Coerce whatever the browser sent into a safe settings dict."""
    s = dict(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return s
    try:
        v = int(raw.get("min_value_inr", 0))
        s["min_value_inr"] = v if any(c["value"] == v for c in VALUE_CHOICES) else 0
    except (TypeError, ValueError):
        pass
    try:
        d = int(raw.get("min_days_to_close", 0))
        s["min_days_to_close"] = d if any(c["value"] == d for c in DAYS_CHOICES) else 0
    except (TypeError, ValueError):
        pass
    cats = raw.get("categories")
    if isinstance(cats, list):
        s["categories"] = [c for c in cats if c in CATEGORY_GROUPS]
    srcs = raw.get("sources")
    if isinstance(srcs, list):
        s["sources"] = [x for x in srcs if x in (o["id"] for o in SOURCES)]
    return s


def active_keywords(settings):
    words = []
    for key in settings["categories"]:
        words.extend(CATEGORY_GROUPS[key]["keywords"])
    return words


# --------------------------------------------------------------------------
# Display formatting: Indian money, human dates. Nothing technical on screen.
# --------------------------------------------------------------------------

MONTHS = {"Jan": "January", "Feb": "February", "Mar": "March", "Apr": "April",
          "May": "May", "Jun": "June", "Jul": "July", "Aug": "August",
          "Sep": "September", "Oct": "October", "Nov": "November", "Dec": "December"}


def money(n):
    """1_23_45_678 -> '₹1.23 crore'."""
    if n is None:
        return "Not published"
    if n >= 1_00_00_000:
        txt = ("%.2f" % (n / 1_00_00_000.0)).rstrip("0").rstrip(".")
        return "₹%s crore" % txt
    if n >= 1_00_000:
        txt = ("%.2f" % (n / 1_00_000.0)).rstrip("0").rstrip(".")
        return "₹%s lakh" % txt
    return "₹%s" % format(n, ",")


def money_from_text(txt):
    return money(tp.to_inr(txt)) if txt else "Not published"


def human_date(raw):
    """'01-Sep-2026 06:00 PM' -> '1 September 2026, 6:00 PM'."""
    if not raw:
        return None
    m = re.search(r"(\d{2})-([A-Z][a-z]{2})-(\d{4})", raw)
    if not m:
        return raw
    day = str(int(m.group(1)))
    month = MONTHS.get(m.group(2), m.group(2))
    out = "%s %s %s" % (day, month, m.group(3))
    tm = re.search(r"(\d{1,2}):(\d{2})\s*([AP]M)", raw, re.I)
    if tm:
        out += ", %s:%s %s" % (str(int(tm.group(1))), tm.group(2), tm.group(3).upper())
    return out


def file_size(kb_text):
    """'15,328' (KB) -> '15.0 MB'."""
    if not kb_text:
        return None
    try:
        kb = float(str(kb_text).replace(",", ""))
    except ValueError:
        return None
    if kb >= 1024:
        return "%.1f MB" % (kb / 1024.0)
    return "%d KB" % round(kb)


_ID_TAIL = re.compile(r"\s*\[\s*\d{4}_[A-Za-z]+_\d+(?:_\d+)?\s*\]\s*$")


def clean_title(t):
    """The portal publishes '[Title] [Ref][Tender ID]'. Show only the title.

    Display only - the reference number and tender ID get their own fields, and
    filtering still runs against the raw title so no keyword is lost.
    """
    if not t:
        return t
    t = t.strip()
    if t.startswith("[") and "]" in t:
        inner = t[1:t.index("]")].strip()
        if inner:
            t = inner
    t = _ID_TAIL.sub("", t).strip()
    return re.sub(r"\s{2,}", " ", t)


def clean_org(v):
    """The portal joins the department chain with '||'. Read it out plainly."""
    if not v:
        return None
    parts = [p.strip() for p in str(v).split("||") if p.strip()]
    return " · ".join(parts) if parts else None


def days_phrase(d):
    if d is None:
        return "Closing date not published"
    if d <= -2:
        return "Deadline passed"
    if d == -1:
        return "Closes today"
    if d == 0:
        return "Closes tomorrow"
    return "%d days left" % d


def row_id(row):
    key = (row.get("title", "")[:120] + "|" + (row.get("closing") or "")
           + "|" + (row.get("source") or ""))
    return hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:12]


# --------------------------------------------------------------------------
# Filtering: same rules as tender_poc.filter_metadata, with the value floor,
# the day floor and the keyword groups driven by the UI instead of hardcoded.
# --------------------------------------------------------------------------

def apply_filter(rows, settings):
    kept, dropped = [], []
    words = active_keywords(settings)
    excludes = tp.PROFILE["exclude_any"]
    min_days = settings["min_days_to_close"]
    for r in rows:
        low = (r.get("title", "") + " " + (r.get("org_chain") or "")).lower()
        d = r.get("days_left")
        if any(x in low for x in excludes):
            reason = "notworks"
        elif not words or not any(k in low for k in words):
            reason = "category"
        elif min_days > 0 and d is not None and d < min_days:
            # "Any" means no deadline rule at all. tender_poc's own floor is 4,
            # and this is the identical comparison for every value the UI offers;
            # it only differs at 0, which the script never uses.
            reason = "deadline"
        else:
            kept.append(r)
            continue
        out = dict(r)
        out["drop"] = reason
        dropped.append(out)
    return kept, dropped


# --------------------------------------------------------------------------
# Progress observation.
#
# fetch_closing_today() walks its pages internally and returns only when done.
# To show an honest climbing counter we watch the session it was handed, and
# count each page's new rows with tender_poc's own helpers and its own dedup
# key. The final total is snapped to the value the function actually returns,
# so the number on screen is always the real one.
# --------------------------------------------------------------------------

class ObservedSession(requests.Session):
    def __init__(self, on_get=None):
        requests.Session.__init__(self)
        self._on_get = on_get

    def get(self, url, **kwargs):
        resp = requests.Session.get(self, url, **kwargs)
        if self._on_get is not None:
            try:
                self._on_get(url, resp)
            except Exception:
                pass
        return resp


def _count_new_rows(html, seen):
    """Mirror of the row acceptance and dedup inside fetch_closing_today."""
    soup = BeautifulSoup(html, "html.parser")
    table = None
    for t in tp.leaf_tables(soup):
        rows = t.find_all("tr")
        if len(rows) < 2:
            continue
        hdr = " ".join(c.get_text(" ", strip=True) for c in rows[0].find_all(["td", "th"]))
        if "Closing" in hdr:
            table = t
            break
    if table is None:
        return 0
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
    return new


class Captcha(Exception):
    """Raised when tender_poc.guard() stops a run. We never continue past it."""


def _guarded(fn, *args, **kwargs):
    """Run a tender_poc fetch. guard() calls sys.exit; turn that into a stop."""
    try:
        return fn(*args, **kwargs)
    except SystemExit as e:
        raise Captcha(str(e) or "A CAPTCHA appeared on a page this run uses.")


# --------------------------------------------------------------------------
# Snapshots
# --------------------------------------------------------------------------

def snapshot_path(name):
    return os.path.join(SNAP_DIR, name)


def list_snapshots():
    if not os.path.isdir(SNAP_DIR):
        return []
    out = []
    for fn in sorted(os.listdir(SNAP_DIR)):
        if not (fn.startswith("run-") and fn.endswith(".json")):
            continue
        try:
            with open(snapshot_path(fn)) as f:
                snap = json.load(f)
        except Exception:
            continue
        out.append({
            "file": fn,
            "captured_at_display": snap.get("captured_at_display", fn),
            "rows": len(snap.get("rows", [])),
            "details": len(snap.get("details", {})),
            "is_default": bool(snap.get("is_default")),
        })
    out.sort(key=lambda s: (not s["is_default"], s["file"]))
    return out


def default_snapshot_file():
    for s in list_snapshots():
        if s["is_default"]:
            return s["file"]
    snaps = list_snapshots()
    return snaps[0]["file"] if snaps else None


def load_snapshot(name=None):
    name = name or default_snapshot_file()
    if not name:
        return None
    path = snapshot_path(os.path.basename(name))
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------

def _dedup(rows):
    out, seen = [], set()
    for r in rows:
        key = r["title"][:90]
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def discover_live(settings, emit, pace):
    """Hit the portal. Returns (rows, session, timeline)."""
    state = {"phase": None, "page": 0, "seen": set(), "count": 0, "t0": time.time()}
    timeline = {"live_feed": {"count": 0, "seconds": 0.0},
                "closing_today": {"count": 0, "seconds": 0.0, "pages": []}}

    def on_get(url, resp):
        if state["phase"] != "closing_today":
            return
        if "component=" not in url:
            return  # the seed request, no listing table on it
        state["page"] += 1
        state["count"] += _count_new_rows(resp.text, state["seen"])
        timeline["closing_today"]["pages"].append(
            {"page": state["page"], "cum": state["count"],
             "t": round(time.time() - state["t0"], 2)})
        emit("page_read", source="closing_today", page=state["page"],
             running_total=state["count"])

    s = ObservedSession(on_get=on_get)
    s.headers.update({"User-Agent": tp.UA})

    live_rows, today_rows = [], []

    if "live_feed" in settings["sources"]:
        emit("source_start", source="live_feed")
        t0 = time.time()
        live_rows = _guarded(tp.fetch_live_feed, s)
        timeline["live_feed"] = {"count": len(live_rows),
                                 "seconds": round(time.time() - t0, 2)}
        emit("page_read", source="live_feed", page=1, running_total=len(live_rows))
        emit("source_done", source="live_feed", count=len(live_rows))
        time.sleep(tp.DELAY)

    if "closing_today" in settings["sources"]:
        emit("source_start", source="closing_today")
        state["phase"] = "closing_today"
        state["t0"] = time.time()
        t0 = time.time()
        today_rows = _guarded(tp.fetch_closing_today, s)
        state["phase"] = None
        timeline["closing_today"]["count"] = len(today_rows)
        timeline["closing_today"]["seconds"] = round(time.time() - t0, 2)
        if len(today_rows) != state["count"]:
            emit("page_read", source="closing_today", page=state["page"],
                 running_total=len(today_rows))
        emit("source_done", source="closing_today", count=len(today_rows))

    rows = []
    for r in live_rows + today_rows:
        r = dict(r)
        r["days_left"] = tp.days_left(r.get("closing"))
        r["id"] = row_id(r)
        rows.append(r)
    return _dedup(rows), s, timeline


def discover_replay(snapshot, settings, emit, pace):
    """Replay a recorded discovery with its recorded page rhythm."""
    src = snapshot.get("sources", {})
    rows_all = snapshot.get("rows", [])

    def rows_of(source_id):
        want = "live feed" if source_id == "live_feed" else "closing today"
        return [r for r in rows_all if r.get("source") == want]

    chosen = []

    if "live_feed" in settings["sources"]:
        emit("source_start", source="live_feed")
        pace(0.9)
        got = rows_of("live_feed")
        emit("page_read", source="live_feed", page=1, running_total=len(got))
        emit("source_done", source="live_feed", count=len(got))
        chosen.extend(got)
        pace(0.5)

    if "closing_today" in settings["sources"]:
        emit("source_start", source="closing_today")
        pages = src.get("closing_today", {}).get("pages", [])
        got = rows_of("closing_today")
        if pages:
            step = min(0.42, max(0.16, 7.0 / max(1, len(pages))))
            for p in pages:
                pace(step)
                emit("page_read", source="closing_today", page=p["page"],
                     running_total=p["cum"])
            if pages[-1]["cum"] != len(got):
                emit("page_read", source="closing_today",
                     page=pages[-1]["page"], running_total=len(got))
        else:
            pace(1.0)
            emit("page_read", source="closing_today", page=1, running_total=len(got))
        emit("source_done", source="closing_today", count=len(got))
        chosen.extend(got)

    return _dedup([dict(r) for r in chosen])


# --------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------

def run(settings, mode="replay", snapshot=None, emit=None, should_stop=None,
        detail_cap=DEMO_DETAIL_CAP, pace_scale=1.0, capture=False, pick=None):
    """Drive the whole pipeline, emitting the same events in both modes.

    Returns a result dict; with capture=True it is a snapshot ready to save.
    """
    settings = normalise_settings(settings)
    events = []
    t_start = time.time()

    def _emit(kind, **payload):
        payload["type"] = kind
        payload["t"] = round(time.time() - t_start, 2)
        events.append(payload)
        if emit is not None:
            emit(payload)

    def stopped():
        return should_stop is not None and should_stop()

    def pace(seconds):
        """Presentation pacing. Real data, watchable speed."""
        if seconds <= 0:
            return
        target = seconds * pace_scale
        end = time.time() + target
        while time.time() < end:
            if stopped():
                raise _Stopped()
            time.sleep(min(0.05, max(0.0, end - time.time())))

    captcha_pages = 0
    result = {"schema": 1, "mode": mode, "settings_used": settings}

    try:
        _emit("run_start", mode=mode,
              settings=settings,
              snapshot_label=(snapshot or {}).get("captured_at_display") if mode == "replay" else None)

        # ---------------- stage 1: watching the portals ----------------
        _emit("stage", stage=1)
        if mode == "live":
            rows, session, timeline = discover_live(settings, _emit, pace)
        else:
            if not snapshot:
                raise RuntimeError("no snapshot")
            session, timeline = None, snapshot.get("sources", {})
            rows = discover_replay(snapshot, settings, _emit, pace)

        _emit("discovery_done", unique=len(rows))
        pace(1.4)

        # ---------------- stage 2: applying the rules ----------------
        _emit("stage", stage=2)
        kept, dropped = apply_filter(rows, settings)
        tally = Counter(d["drop"] for d in dropped)
        _emit("filter_start", total=len(rows), will_drop=len(dropped), will_keep=len(kept))

        if dropped:
            budget = 9.0
            step = max(0.035, min(0.30, budget / len(dropped)))
            running = Counter()
            for i, d in enumerate(dropped):
                running[d["drop"]] += 1
                _emit("filter_drop",
                      title=clean_title(d["title"]),
                      reason=d["drop"],
                      reason_text=DROP_REASONS[d["drop"]],
                      tally=dict(running),
                      remaining=len(rows) - (i + 1))
                pace(step)
        _emit("filter_done", kept=len(kept), dropped=len(dropped), tally=dict(tally))
        pace(1.6)

        # ---------------- stage 3: reading each tender ----------------
        _emit("stage", stage=3)
        details = dict((snapshot or {}).get("details", {}))
        if mode == "live":
            to_open = (pick(kept) if pick else kept)[:detail_cap]
        else:
            # Replay never invents a tender. Only rows whose detail page was
            # genuinely fetched during the recorded run can be opened.
            to_open = [r for r in kept
                       if r.get("id") in details
                       and not (details.get(r["id"]) or {}).get("error")][:detail_cap]
        _emit("detail_start", count=len(to_open), survivors=len(kept),
              capped=len(kept) > len(to_open))
        opened, shortlist, below_floor = [], [], []

        for i, row in enumerate(to_open, 1):
            if stopped():
                raise _Stopped()
            rid = row.get("id") or row_id(row)
            _emit("detail_open", index=i, of=len(to_open), title=clean_title(row["title"]),
                  source=row.get("source"))

            if mode == "live":
                pace(0.5)
                d = tp.fetch_detail(session, row)
                details[rid] = d
            else:
                d = details.get(rid)
                pace(1.1)

            if d is None:
                _emit("detail_error", index=i, title=clean_title(row["title"]),
                      message="This tender's page was not part of the recorded run.")
                continue
            if d.get("error"):
                _emit("detail_error", index=i, title=clean_title(row["title"]),
                      message="The portal ended the session for this tender. Skipped.")
                if mode == "live":
                    time.sleep(tp.DELAY)
                continue
            if d.get("captcha_present"):
                captcha_pages += 1

            row = dict(row)
            row["detail_id"] = rid
            opened.append(row)
            card = detail_card(row, d)
            _emit("detail_record", index=i, record=card)
            pace(1.3)

            floor = settings["min_value_inr"]
            v = d.get("value_inr")
            passes = (floor == 0) or (v is not None and v >= floor)
            if passes:
                shortlist.append((row, d, card))
            else:
                below_floor.append((row, d, card))
            _emit("detail_verdict", index=i, shortlisted=passes,
                  reason_text=None if passes else DROP_REASONS["value"],
                  shortlist_count=len(shortlist))
            pace(0.7)
            if mode == "live":
                time.sleep(tp.DELAY)

        _emit("detail_done", opened=len(opened), shortlisted=len(shortlist),
              below_floor=len(below_floor), captcha_pages=captcha_pages)
        pace(1.6)

        # ---------------- stage 4: the human step ----------------
        _emit("stage", stage=4)
        gate_items = []
        total_files = 0
        total_kb = 0.0
        for row, d, card in shortlist:
            files = card["documents"]
            total_files += len(files)
            for f in files:
                try:
                    total_kb += float(str(f.get("size_kb_raw") or 0).replace(",", ""))
                except ValueError:
                    pass
            gate_items.append({"title": clean_title(row["title"]), "tender_id": card["tender_id"],
                               "value": card["value"], "documents": files})
        minutes = max(1, int(round(len(shortlist) * 0.75)))
        _emit("gate", count=len(shortlist), files=total_files,
              total_size=file_size(total_kb) if total_kb else None,
              minutes=minutes, items=gate_items)
        pace(5.5)

        # ---------------- stage 5: what happens next ----------------
        _emit("stage", stage=5)
        pace(4.5)

        # ---------------- closing summary ----------------
        _emit("stage", stage=6)
        elapsed = time.time() - t_start
        _emit("summary",
              read=len(rows),
              filtered_out=len(dropped),          # read - filtered_out == worth_opening
              below_floor=len(below_floor),
              recorded_seconds=(snapshot or {}).get("run_seconds") if mode == "replay" else None,
              worth_opening=len(kept),
              extracted=len(opened),
              shortlisted=len(shortlist),
              captchas_for_person=len(shortlist),
              captchas_avoided=max(0, len(rows) - len(shortlist)),
              captchas_solved=0,
              captcha_pages=captcha_pages,
              seconds=int(round(elapsed)))
        _emit("run_done", seconds=int(round(elapsed)))
        result["run_seconds"] = int(round(elapsed))

        result.update({
            "rows": [_clean_row(r) for r in rows],
            "details": details,
            "sources": timeline,
            "captcha_pages_seen": captcha_pages,
            "events": events,
        })

    except Captcha as e:
        _emit("captcha_stop", message=str(e))
        result["stopped"] = "captcha"
    except _Stopped:
        result["stopped"] = "cancelled"
    except (requests.RequestException, OSError) as e:
        _emit("run_error",
              message="Could not reach the portal just now. Nothing was changed there.")
        result["stopped"] = "network"
        result["error_detail"] = str(e)[:400]
    except Exception as e:  # never show a traceback on screen
        _emit("run_error", message="Something went wrong reading the portal. Nothing was changed there.")
        result["stopped"] = "error"
        result["error_detail"] = "%s: %s" % (type(e).__name__, str(e)[:400])

    if capture:
        now = datetime.now()
        result["captured_at"] = now.isoformat(timespec="seconds")
        result["captured_at_display"] = human_stamp(now)
        result["run_date"] = now.strftime("%Y-%m-%d")
    return result


class _Stopped(Exception):
    pass


def human_stamp(dt):
    day = str(int(dt.strftime("%d")))
    month = MONTHS[dt.strftime("%b")]
    hour = int(dt.strftime("%I"))
    return "%s %s %s, %d:%s %s" % (day, month, dt.strftime("%Y"), hour,
                                   dt.strftime("%M"), dt.strftime("%p"))


def _clean_row(r):
    """What a snapshot stores for a listing row. No session tokens."""
    return {"id": r.get("id") or row_id(r),
            "title": r.get("title"),
            "ref_no": r.get("ref_no"),
            "closing": r.get("closing"),
            "org_chain": r.get("org_chain"),
            "source": r.get("source"),
            "days_left": r.get("days_left")}


def detail_card(row, d):
    """Everything stage 3 puts on screen, already formatted for a human."""
    docs = []
    for f in d.get("documents") or []:
        docs.append({"name": f.get("name"),
                     "size": file_size(f.get("size_kb")) or "size not published",
                     "size_kb_raw": f.get("size_kb")})
    period = d.get("period")
    return {
        "title": clean_title(row.get("title")),
        "tender_id": d.get("tender_id") or "Not published",
        "ref_no": d.get("ref_no") or row.get("ref_no") or "Not published",
        "value": money(d.get("value_inr")),
        "value_inr": d.get("value_inr"),
        "emd": money_from_text(d.get("emd")),
        "fee": money_from_text(d.get("fee")),
        "category": " / ".join([x for x in [d.get("category"), d.get("prod_cat")] if x]) or "Not published",
        "location": ", ".join([x for x in [d.get("location"), d.get("pincode")] if x]) or "Not published",
        "period": ("%s days" % period) if period else "Not published",
        "closes": human_date(d.get("bid_close")) or human_date(row.get("closing")) or "Not published",
        "days_left": row.get("days_left"),
        "days_phrase": days_phrase(row.get("days_left")),
        "department": clean_org(d.get("org")) or "Not published",
        "documents": docs,
        "captcha_on_page": bool(d.get("captcha_present")),
        "source": row.get("source"),
    }
