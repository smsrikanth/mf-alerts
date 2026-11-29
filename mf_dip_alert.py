"""
Suggest dip thresholds per fund from its own NAV history.

For each fund and window (default 60/90/180/365 days) it replays the history
day by day, with your cooldown, and finds the least strict threshold that would
have alerted about TARGET times a year or fewer. Past volatility does not
guarantee future volatility, so treat the output as a starting point.

Run locally (needs internet):
  pip install requests
  python backtest_thresholds.py                  # all funds in schemes.json
  python backtest_thresholds.py --code 122639    # one fund
  python backtest_thresholds.py --target 2 --cooldown 45
  python backtest_thresholds.py --telegram       # also send results to Telegram
  python backtest_thresholds.py --apply          # write suggestions into schemes.json
Writes suggested_thresholds.json next to this script.
"""
import os
import sys
import json
import time
import bisect
import argparse
import datetime as dt

import requests

HERE = os.path.dirname(os.path.abspath(__file__))


def fetch(code):
    last = None
    for attempt in range(1, 4):
        try:
            r = requests.get(f"https://api.mfapi.in/mf/{code}", timeout=30)
            r.raise_for_status()
            resp = r.json()
            break
        except (requests.RequestException, ValueError) as e:
            last = e
            time.sleep(3 * attempt)
    else:
        raise RuntimeError(f"fetch failed for {code}: {last}")

    pts = {}
    for d in resp.get("data") or []:
        try:
            pts[dt.datetime.strptime(d["date"], "%d-%m-%Y").date()] = float(d["nav"])
        except (KeyError, ValueError, TypeError):
            continue
    if not pts:
        raise RuntimeError(f"no NAV data for {code} (wrong code?)")
    dates = sorted(pts)
    name = (resp.get("meta") or {}).get("scheme_name", code)
    return name, dates, [pts[d] for d in dates]


def window_returns(dates, navs, w):
    """[(date, pct change over the previous w days)] for every NAV date."""
    out = []
    for i, d in enumerate(dates):
        target = d - dt.timedelta(days=w)
        if target < dates[0]:
            continue
        j = bisect.bisect_right(dates, target) - 1
        out.append((d, (navs[i] / navs[j] - 1) * 100))
    return out


def count_alerts(rets, thr, cooldown):
    n, last = 0, None
    for d, r in rets:
        if r <= thr and (last is None or (d - last).days >= cooldown):
            n += 1
            last = d
    return n


def suggest(rets, target, cooldown):
    """Least strict threshold (closest to 0) with <= target alerts/year."""
    years = (rets[-1][0] - rets[0][0]).days / 365.25
    if years < 1:
        return None
    thr = -1.0
    while thr >= -80:
        n = count_alerts(rets, thr, cooldown)
        if n / years <= target:
            return thr, n / years, years
        thr -= 0.5
    return None


def apply_to_schemes(path, suggestions):
    """Merge suggested thresholds into schemes.json. Other fields are untouched, and
    windows with no suggestion (e.g. history too short) keep their existing value."""
    with open(path) as f:
        data = json.load(f)
    changed = []
    for entry in data:
        code = str(entry.get("code", ""))
        if code in suggestions:
            merged = {str(int(k)): v for k, v in (entry.get("thresholds") or {}).items()}
            merged.update(suggestions[code]["thresholds"])
            entry["thresholds"] = dict(sorted(merged.items(), key=lambda kv: int(kv[0])))
            changed.append(code)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return changed


LINES = []  # everything printed, so it can also be sent to Telegram


def say(text=""):
    print(text)
    LINES.append(text)


def send_telegram(text):
    """Send text to Telegram in chunks under the 4096-char limit. Never prints the token."""
    token, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not token or not chat:
        raise RuntimeError("TG_TOKEN / TG_CHAT_ID not set")
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3500 and cur:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    for c in chunks:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat, "text": c},
                timeout=15,
            )
            r.raise_for_status()
        except requests.RequestException as e:
            status = getattr(getattr(e, "response", None), "status_code", "n/a")
            raise RuntimeError(f"Telegram send failed (HTTP {status})") from None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--schemes", default=os.path.join(HERE, "schemes.json"))
    ap.add_argument("--code", help="test a single scheme code instead of schemes.json")
    ap.add_argument("--windows", default="60,90,180,365")
    ap.add_argument("--target", type=float, default=3.0, help="alerts per year (default 3)")
    ap.add_argument("--cooldown", type=int, default=30, help="days between alerts (default 30)")
    ap.add_argument("--apply", action="store_true",
                    help="write the suggested thresholds into schemes.json")
    ap.add_argument("--telegram", action="store_true", help="also send the results to Telegram")
    args = ap.parse_args()

    windows = [int(x) for x in args.windows.split(",")]
    if args.code:
        funds = [{"code": args.code, "name": ""}]
    else:
        with open(args.schemes) as f:
            funds = [x for x in json.load(f) if x.get("code")]

    say(f"Backtest: target {args.target:g} alerts/yr, cooldown {args.cooldown}d, windows {windows}")
    suggestions = {}
    for fund in funds:
        code = str(fund["code"])
        try:
            name, dates, navs = fetch(code)
        except RuntimeError as e:
            say(f"\n[{code}] {e}")
            continue
        label = fund.get("name") or name
        span = (dates[-1] - dates[0]).days / 365.25
        say(f"\n{label} ({code}) - {span:.1f} years of NAV history")
        found = {}
        for w in windows:
            rets = window_returns(dates, navs, w)
            res = suggest(rets, args.target, args.cooldown) if rets else None
            if not res:
                say(f"  {w:>3}d  not enough history")
                continue
            thr, per_year, years = res
            worst = min(r for _, r in rets)
            say(f"  {w:>3}d  suggested {thr:6.1f}%   ({per_year:.1f} alerts/yr)   worst ever {worst:6.1f}%")
            found[str(w)] = thr
        if found:
            suggestions[code] = {"name": label, "thresholds": found}
            say(f'  paste: "thresholds": {json.dumps(found)}')
        if span < 3:
            say("  note: under 3 years of history, treat as very rough")

    out = os.path.join(HERE, "suggested_thresholds.json")
    with open(out, "w") as f:
        json.dump(suggestions, f, indent=2)
    say(f"\nSaved {out}")
    say("Copy a fund's thresholds into its entry in schemes.json.")

    if args.apply:
        try:
            changed = apply_to_schemes(args.schemes, suggestions)
            say(f"schemes.json updated for {len(changed)} funds: {', '.join(changed) or 'none'}")
        except (OSError, ValueError, TypeError) as e:
            say(f"ERROR: could not update {args.schemes}: {e}")
            return 1
    else:
        say("schemes.json NOT changed (re-run with --apply to write these in).")

    if args.telegram:
        try:
            send_telegram("\n".join(LINES))
            print("Results sent to Telegram.")
        except RuntimeError as e:
            print(f"ERROR: {e}")
            return 1
    return 0 if suggestions else 1


if __name__ == "__main__":
    sys.exit(main())