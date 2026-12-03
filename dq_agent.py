#!/usr/bin/env python3
"""DS2 Data Quality Check Agent.
Pulls a dataset through a DS2 connector API (endpoint + Authorization token
from env DS2_ENDPOINT / DS2_TOKEN), profiles it and writes a plain-language report.
Rule-based core. Optional LLM summary is a separate step (llm_summary.py), off by default.
"""
import json, os, sys, statistics as st, urllib.request, urllib.parse
from datetime import datetime, timedelta, timezone

NUM_RANGES = {"pm1": (0, 500), "pm10": (0, 1000), "pm25": (0, 500), "o3": (0, 600), "no2": (0, 600)}

def fetch_all(endpoint, token, page_size=500, max_pages=int(os.environ.get("DS2_MAX_PAGES","200"))):
    items, page = [], 1
    while page <= max_pages:
        q = urllib.parse.urlencode({"page": page, "pageSize": page_size})
        req = urllib.request.Request(f"{endpoint}{'&' if '?' in endpoint else '?'}{q}",
                                     headers={"Authorization": token})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.load(r)
        batch = data["items"] if isinstance(data, dict) and "items" in data else data
        items += batch
        total = data.get("total") if isinstance(data, dict) else None
        if not batch or (total is not None and len(items) >= total):
            break
        page += 1
    return items

def parse_time(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None

def iqr_outliers(vals):
    if len(vals) < 20:
        return 0, None
    q = st.quantiles(vals, n=4)
    lo, hi = q[0] - 3 * (q[2] - q[0]), q[2] + 3 * (q[2] - q[0])
    return sum(1 for v in vals if v < lo or v > hi), (round(lo, 1), round(hi, 1))

SENTINELS = (-9999, -999, 9999)

def profile(items):
    n = len(items)
    sent = {}
    for it in items:
        for k, v in it.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v in SENTINELS:
                sent[k] = sent.get(k, 0) + 1
                it[k] = None
    pre = [("high", f"{k}: {c} placeholder values (-9999) used instead of a real reading or null") for k, c in sorted(sent.items())]
    cols = sorted({k for it in items for k in it})
    issues, stats = list(pre), {}
    for c in cols:
        vals = [it.get(c) for it in items]
        nulls = sum(v is None or v == "" for v in vals)
        stats[c] = {"nulls": nulls, "null_pct": round(100 * nulls / n, 1) if n else 0}
        nums = [v for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if nums and len(nums) > 0.5 * n:
            stats[c].update(min=min(nums), max=max(nums), mean=round(st.fmean(nums), 2))
            if c in NUM_RANGES:
                lo, hi = NUM_RANGES[c]
                bad = sum(v < lo or v > hi for v in nums)
                if bad: issues.append(("high", f"{c}: {bad} values outside plausible range {lo}-{hi}"))
            neg = sum(v < 0 for v in nums)
            if neg and c not in NUM_RANGES: issues.append(("medium", f"{c}: {neg} negative values"))
            o, fence = iqr_outliers(nums)
            if o: issues.append(("medium", f"{c}: {o} extreme outliers beyond {fence}"))
            # stuck sensor: longest run of identical values
            run = best = 1
            for a, b in zip(nums, nums[1:]):
                run = run + 1 if a == b else 1
                best = max(best, run)
            if best >= 24 and len(set(nums)) > 5:
                issues.append(("medium", f"{c}: a run of {best} identical readings in a row (stuck sensor?)"))
        if nulls / max(n, 1) >= 0.2:
            issues.append(("high" if nulls / n >= 0.5 else "medium", f"{c}: {stats[c]['null_pct']}% missing"))
    # duplicates
    key_cols = [c for c in ("date-time", "time", "entity_id", "field_id") if c in cols]
    if key_cols:
        seen, dup = set(), 0
        for it in items:
            k = tuple(it.get(c) for c in key_cols)
            dup += k in seen
            seen.add(k)
        if dup: issues.append(("high", f"{dup} duplicate rows on key {key_cols}"))
    # time gaps and bad timestamps
    tcol = next((c for c in ("date-time", "time", "datetime", "timestamp", "date") if c in cols), None)
    if tcol:
        by_ent = {}
        badts = 0
        for it in items:
            t = parse_time(it.get(tcol))
            if t is None: badts += 1; continue
            by_ent.setdefault(it.get("entity_id") or it.get("field_id"), []).append(t)
        if badts: issues.append(("high", f"{badts} unparseable timestamps in '{tcol}'"))
        gaps = 0; longest = timedelta(0)
        for ts in by_ent.values():
            ts.sort()
            diffs = [b - a for a, b in zip(ts, ts[1:]) if b > a]
            if len(diffs) < 10: continue
            step = st.median(diffs)
            for d in diffs:
                if d > 3 * step: gaps += 1; longest = max(longest, d)
        if gaps: issues.append(("medium", f"{gaps} gaps in time series (longest {longest})"))
        future = sum(1 for ts in by_ent.values() for t in ts if t.astimezone(timezone.utc) > datetime.now(timezone.utc))
        if future: issues.append(("high", f"{future} timestamps in the future"))
    # cross-field logic
    if "pm10" in cols and "pm25" in cols:
        bad = sum(1 for it in items if isinstance(it.get("pm10"), (int, float)) and isinstance(it.get("pm25"), (int, float)) and it["pm25"] > it["pm10"])
        if bad: issues.append(("medium", f"{bad} rows where PM2.5 is larger than PM10 (physically inconsistent)"))
    return n, stats, issues

def score(n, issues):
    pen = sum({"high": 8, "medium": 3}.get(s, 1) for s, _ in issues)
    return max(0, 100 - pen)

def report(name, n, stats, issues):
    order = {"high": 0, "medium": 1}
    issues = sorted(issues, key=lambda x: order.get(x[0], 2))
    out = [f"# Data quality report: {name}", "", f"Rows checked: {n}", f"Quality score: {score(n, issues)}/100", ""]
    out.append("## What needs attention" if issues else "## No issues found")
    for sev, msg in issues:
        out.append(f"- [{sev.upper()}] {msg}")
    out += ["", "## Columns", "", "| column | missing % | min | max | mean |", "|---|---|---|---|---|"]
    for c, s in stats.items():
        out.append(f"| {c} | {s['null_pct']} | {s.get('min','')} | {s.get('max','')} | {s.get('mean','')} |")
    return "\n".join(out)

def html_report(name, n, stats, issues):
    import html as H
    sc = score(n, issues)
    col = "#1a9e5c" if sc >= 80 else "#e0a100" if sc >= 50 else "#d23c3c"
    li = "".join(f'<li class="{s}"><b>{s.upper()}</b> {H.escape(m)}</li>' for s, m in sorted(issues, key=lambda x: x[0] != "high"))
    rows = "".join(f"<tr><td>{H.escape(c)}</td><td>{v['null_pct']}</td><td>{v.get('min','')}</td><td>{v.get('max','')}</td><td>{v.get('mean','')}</td></tr>" for c, v in stats.items())
    return f"""<!doctype html><meta charset=utf-8><title>DS2 data quality</title>
<style>body{{font:16px system-ui;max-width:860px;margin:2rem auto;padding:0 1rem}}.score{{font-size:56px;color:{col};font-weight:700}}
li{{margin:.3rem 0}}li.high b{{color:#d23c3c}}li.medium b{{color:#e0a100}}td,th{{border-bottom:1px solid #ddd;padding:.3rem .6rem;text-align:left}}</style>
<h1>Data quality report</h1><p>{H.escape(name)} &middot; {n} rows</p><div class=score>{sc}/100</div>
<h2>What needs attention</h2><ul>{li or '<li>No issues found</li>'}</ul>
<h2>Columns</h2><table><tr><th>column<th>missing %<th>min<th>max<th>mean</tr>{rows}</table>"""

def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if args:
        items = json.load(open(args[0]))
        items = items["items"] if isinstance(items, dict) else items
        name = os.path.basename(args[0])
    else:
        items = fetch_all(os.environ["DS2_ENDPOINT"], os.environ["DS2_TOKEN"])
        name = os.environ.get("DS2_DATASET", "DS2 dataset")
    n, stats, issues = profile(items)
    print(report(name, n, stats, issues))
    if "--html" in sys.argv:
        open("report.html", "w").write(html_report(name, n, stats, issues))

if __name__ == "__main__":
    main()
