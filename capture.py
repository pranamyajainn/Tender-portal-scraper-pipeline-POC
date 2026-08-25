"""
Capture a real run of the portal and save it as a replayable snapshot.

    python3 capture.py            # one permissive run
    python3 capture.py 3          # three runs, spaced out
    python3 capture.py --default run-20260825-113000.json

Permissive on purpose (no value floor, no day floor, every category, both
sources) so the snapshot holds as many genuinely-fetched tenders and detail
records as possible. The app then re-filters that real data live, so tightening
a control in the UI can only ever remove tenders - never invent one.
"""

import json
import os
import sys
import time
import warnings

warnings.filterwarnings("ignore")

import pipeline as P

PERMISSIVE = {
    "min_value_inr": 0,
    "min_days_to_close": 0,
    "categories": list(P.CATEGORY_GROUPS.keys()),
    "sources": ["live_feed", "closing_today"],
}

# Spread the detail fetches across every category group, so that whichever
# boxes the demo ticks, there are real records to replay. Read-only, and the
# 1.2s spacing between requests is the one tender_poc already uses.
CAPTURE_DETAIL_CAP = 30
PER_GROUP = 6


def stratified(kept):
    """Sample survivors across all five category groups, keeping run order."""
    chosen, taken = [], set()
    for gid, g in P.CATEGORY_GROUPS.items():
        n = 0
        for r in kept:
            if r["id"] in taken or n >= PER_GROUP:
                continue
            low = (r["title"] + " " + (r.get("org_chain") or "")).lower()
            if any(k in low for k in g["keywords"]):
                taken.add(r["id"])
                chosen.append(r)
                n += 1
    for r in kept:                      # top up with the newest survivors
        if r["id"] not in taken:
            taken.add(r["id"])
            chosen.append(r)
    order = dict((r["id"], i) for i, r in enumerate(kept))
    return sorted(chosen, key=lambda r: order[r["id"]])


def progress(ev):
    k = ev["type"]
    if k == "source_start":
        print("   reading %s ..." % ev["source"])
    elif k == "page_read" and ev["source"] == "closing_today" and ev["page"] % 5 == 0:
        print("      page %-3d  %4d tenders so far" % (ev["page"], ev["running_total"]))
    elif k == "source_done":
        print("   %-14s %4d tenders" % (ev["source"], ev["count"]))
    elif k == "discovery_done":
        print("   unique          %4d" % ev["unique"])
    elif k == "filter_done":
        print("   survived filter %4d   (dropped %d)" % (ev["kept"], ev["dropped"]))
        for r, n in sorted(ev["tally"].items(), key=lambda x: -x[1]):
            print("        %4d  %s" % (n, P.DROP_REASONS[r]))
    elif k == "detail_start":
        print("   opening %d detail pages ..." % ev["count"])
    elif k == "detail_record":
        r = ev["record"]
        print("      [%2d] %-9s %-14s %d files  %s"
              % (ev["index"], r["tender_id"] or "-", r["value"],
                 len(r["documents"]), r["title"][:44]))
    elif k == "detail_error":
        print("      [%2d] %s" % (ev["index"], ev["message"]))
    elif k == "captcha_stop":
        print("   STOPPED: %s" % ev["message"])
    elif k == "run_error":
        print("   ERROR: %s" % ev["message"])
    elif k == "summary":
        print("   read %d | worth opening %d | extracted %d | captcha pages %d | %ds"
              % (ev["read"], ev["worth_opening"], ev["extracted"],
                 ev["captcha_pages"], ev["seconds"]))


def capture_one():
    print("=" * 70)
    started = time.strftime("%H:%M:%S")
    print("capture starting %s" % started)
    res = P.run(PERMISSIVE, mode="live", emit=progress, pick=stratified,
                detail_cap=CAPTURE_DETAIL_CAP, pace_scale=0.0, capture=True)
    if res.get("stopped"):
        print("run stopped: %s" % res["stopped"])
        if res.get("error_detail"):
            print("   %s" % res["error_detail"])
        if res["stopped"] in ("captcha", "network", "error") and not res.get("rows"):
            return None
    if not res.get("rows"):
        print("nothing captured")
        return None

    res.pop("events", None)   # the app re-derives pacing; raw facts are enough
    os.makedirs(P.SNAP_DIR, exist_ok=True)
    fn = "run-%s.json" % time.strftime("%Y%m%d-%H%M%S")
    with open(P.snapshot_path(fn), "w") as f:
        json.dump(res, f, indent=1, default=str)
    print("saved snapshots/%s   rows=%d details=%d"
          % (fn, len(res["rows"]), len(res["details"])))
    return fn


def score(fn):
    """Richness of a snapshot: variety beats volume for a demo."""
    snap = P.load_snapshot(fn)
    if not snap:
        return -1, {}
    kept, _ = P.apply_filter(snap["rows"], PERMISSIVE)
    ids = set(r["id"] for r in kept)
    recs = [d for k, d in snap["details"].items()
            if k in ids and not d.get("error")]
    with_value = [d for d in recs if d.get("value_inr")]
    with_docs = [d for d in recs if d.get("documents")]
    big = [d for d in with_value if d["value_inr"] >= 1_00_00_000]
    mid = [d for d in with_value if 25_00_000 <= d["value_inr"] < 1_00_00_000]
    cats = set(d.get("prod_cat") or d.get("category") or "" for d in recs)
    locs = set(d.get("location") or "" for d in recs)
    files = sum(len(d.get("documents") or []) for d in recs)
    # survivors with a future deadline: without these the min-days dropdown
    # has nothing to move, because "closing today" rows are always -1.
    future = [r for r in kept if (r.get("days_left") or -1) >= 2
              and r["id"] in snap["details"]]
    groups = set()
    for r in kept:
        low = (r["title"] + " " + (r.get("org_chain") or "")).lower()
        for gid, g in P.CATEGORY_GROUPS.items():
            if any(k in low for k in g["keywords"]):
                groups.add(gid)
    s = (min(len(recs), 12) * 5
         + min(len(with_value), 10) * 6
         + min(len(with_docs), 10) * 5
         + min(len(big), 3) * 16          # the Rs 1 crore demo must not hit zero
         + min(len(mid), 5) * 6           # spread of values makes the floor bite gradually
         + min(len(future), 4) * 10       # makes the min-days dropdown demonstrable
         + len(groups) * 6                # every checkbox does something
         + min(len(cats), 6) * 3
         + min(len(locs), 6) * 3
         + min(files, 25) * 2)
    return s, {"rows": len(snap["rows"]), "survivors": len(kept), "records": len(recs),
               "priced": len(with_value), "with_files": len(with_docs),
               "over_1cr": len(big), "25L-1cr": len(mid), "future_deadline": len(future),
               "groups": len(groups), "locations": len(locs), "files": files}


def mark_default(fn):
    for s in P.list_snapshots():
        snap = P.load_snapshot(s["file"])
        want = (s["file"] == fn)
        if bool(snap.get("is_default")) != want:
            snap["is_default"] = want
            with open(P.snapshot_path(s["file"]), "w") as f:
                json.dump(snap, f, indent=1, default=str)
    print("default demo snapshot -> %s" % fn)


def report():
    print("\n%-28s %6s  %s" % ("snapshot", "score", "detail"))
    best, best_s = None, -1
    for s in P.list_snapshots():
        sc, info = score(s["file"])
        flag = " *" if s["is_default"] else "  "
        print("%-28s %6d%s %s" % (s["file"], sc, flag, info))
        if sc > best_s:
            best, best_s = s["file"], sc
    return best


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "--default":
        mark_default(args[1])
    elif args and args[0] == "--report":
        best = report()
        print("\nrichest: %s" % best)
    else:
        n = int(args[0]) if args else 1
        gap = int(args[1]) if len(args) > 1 else 780   # the feed refreshes every 15 min
        for i in range(n):
            if i:
                print("\nwaiting %ds for the feed to refresh ..." % gap)
                time.sleep(gap)
            capture_one()
        report()
