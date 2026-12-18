"""merge_official_closes.py -- created 2026-12-18

Fills MISSING official closes in history/official_closes.json from a Schwab
daily-candle pull (schwab_closes_fetch.py output). Runs on the PC inside
schwab_capture_auto.bat, before the capture and the integrity check, so the
previous session's closes no longer depend on the cloud task's GitHub write.

Rules
- Only fills dates that are trading sessions, strictly before today, and not
  already on file. Never overwrites an existing close (Robinhood values stay).
- Cross-checks every overlapping date: a difference over 0.05% is printed as
  a WARNING (it does not change the file).
- Backs the file up as .bak.<timestamp> before writing; writes nothing if
  there is nothing to add.
- Usage: py merge_official_closes.py <pull.json> [--dry-run]
"""
import json, os, shutil, sys
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import market_calendar as mc

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "history", "official_closes.json")
TOL = 0.0005

def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dry = "--dry-run" in sys.argv
    if not args:
        print("usage: merge_official_closes.py <pull.json> [--dry-run]"); return 2
    try:
        pull = json.load(open(args[0], encoding="utf-8-sig"))
    except Exception as e:
        print(f"closes: could not read pull ({type(e).__name__}: {e}) -- nothing merged"); return 1
    doc = json.load(open(PATH, encoding="utf-8"))
    closes = doc["closes"]
    today = date.today()
    added, warns, checked = [], [], 0
    for sym, series in sorted(pull.items()):
        have = closes.get(sym)
        if have is None:
            continue                      # only symbols the pipeline already tracks
        for d, px in sorted(series.items()):
            dd = date.fromisoformat(d)
            if dd >= today or not mc.is_trading_day(dd) or px is None:
                continue
            if d in have:
                checked += 1
                old = float(have[d])
                if old and abs(float(px) - old) / old > TOL:
                    warns.append(f"{sym} {d}: on file {old} vs Schwab {px}")
                continue
            if dd < min(date.fromisoformat(k) for k in have):
                continue                  # never backfill before the file's own history
            have[d] = round(float(px), 4)
            added.append(f"{sym} {d} {px}")
    for w in warns:
        print("WARNING closes mismatch:", w)
    print(f"closes: cross-checked {checked}, mismatches {len(warns)}, added {len(added)}")
    for a in added:
        print("  +", a)
    if not added or dry:
        if dry and added: print("  (dry run -- file not written)")
        return 0
    for sym in closes:
        closes[sym] = dict(sorted(closes[sym].items()))
    doc["_pulled"] = today.isoformat()
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    shutil.copy2(PATH, f"{PATH}.bak.{stamp}")
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\r\n") as f:
        json.dump(doc, f, indent=2)
    os.replace(tmp, PATH)
    print(f"closes: wrote {PATH} (backup .bak.{stamp})")
    return 0

if __name__ == "__main__":
    sys.exit(main())
