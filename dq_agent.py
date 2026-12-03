#!/usr/bin/env python3
"""DS2 Data Quality Check Agent.
Pulls a dataset through a DS2 connector API (endpoint + Authorization token
from env DS2_ENDPOINT / DS2_TOKEN), profiles it and writes a plain-language report.
Rule-based core, Python standard library only, no API key.
Optional LLM summary is a separate step (llm_summary.py), off by default.

Usage:
  DS2_ENDPOINT=... DS2_TOKEN=... python3 dq_agent.py [--html]
  python3 dq_agent.py data.json [--html]
"""
import html as H
import json
import math
import os
import statistics as st
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# Plausible physical ranges (ug/m3) for known pollutant columns.
NUM_RANGES = {"pm1": (0, 500), "pm10": (0, 1000), "pm25": (0, 500), "o3": (0, 600), "no2": (0, 600)}
# Placeholder values some providers use instead of null. One place to edit.
SENTINELS = (-9999, -999, 9999)
TIME_COLS = ("date-time", "time", "datetime", "timestamp", "date")
STATION_COLS = ("field_id", "entity_id", "station", "station_id")

STUCK_MIN_RUN = 24        # identical consecutive readings (hours) before we flag a stuck sensor
STUCK_MIN_VALUE = 2       # runs at or below this value are ignored (clean air reads low and flat)
OUTLIER_K = 3             # IQR multiplier on the log scale, per station
PM_TOLERANCE = (1.1, 1)   # flag pm25 > pm10 * 1.1 + 1 (allows rounding / instrument noise)
MAX_EXAMPLES = 3

# Score: each finding costs WEIGHT[sev] * min(1, 0.2 + 8 * share_affected). INFO costs nothing.
WEIGHT = {"high": 15, "medium": 6, "low": 2, "info": 0}
SCORE_EXPLAIN = ("Score = 100 minus, for each finding, its weight (high 15, medium 6, low 2, info 0) "
                 "scaled by the share of values affected (20% of the weight at minimum, full weight at 10% or more).")


# ---------------------------------------------------------------- fetching

def fetch_all(endpoint, token, page_size=1000, max_pages=None):
    """Return (items, pages_fetched, complete). complete=False means we stopped at max_pages."""
    if max_pages is None:
        max_pages = int(os.environ.get("DS2_MAX_PAGES", "1000"))
    items, page, complete = [], 1, False
    while page <= max_pages:
        q = urllib.parse.urlencode({"page": page, "pageSize": page_size})
        url = f"{endpoint}{'&' if '?' in endpoint else '?'}{q}"
        req = urllib.request.Request(url, headers={"Authorization": token})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.load(r)
        if isinstance(data, list):
            batch, total = data, None
        elif isinstance(data, dict) and isinstance(data.get("items"), list):
            batch, total = data["items"], data.get("total")
        else:
            shape = f"dict with keys {sorted(data)[:10]}" if isinstance(data, dict) else type(data).__name__
            raise RuntimeError(f"Unexpected response on page {page}: expected a list or a dict with "
                               f"an 'items' list, got {shape}")
        if not batch:
            complete = True
            page -= 1
            break
        items += batch
        print(f"page {page}: {len(batch)} rows (total so far {len(items)})", file=sys.stderr)
        if total is not None and len(items) >= total:
            complete = True
            break
        if len(batch) < page_size:   # short page = last page (the next request returns HTTP 500)
            complete = True
            break
        page += 1
    return items, min(page, max_pages), complete


# ---------------------------------------------------------------- helpers

def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def is_sentinel(v):
    return is_num(v) and v in SENTINELS


def parse_time(s):
    """Parse ISO-ish timestamps. Returns a naive UTC-comparable datetime or None."""
    if s is None or s == "":
        return None
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None
    if t.tzinfo is not None:  # normalise so naive and aware values can be compared
        t = t.astimezone(timezone.utc).replace(tzinfo=None)
    return t


def pct(a, b):
    return round(100 * a / b, 2) if b else 0.0


def issue(sev, msg, affected, denom, examples=()):
    return {"sev": sev, "msg": msg, "affected": affected, "denom": max(denom, 1),
            "examples": list(examples)[:MAX_EXAMPLES]}


def fmt_dt(t):
    return t.strftime("%Y-%m-%d %H:%M") if t else "?"


def log_fence(vals):
    """Upper fence on the log scale (PM data is right-skewed). Lower fence floored at 0."""
    lv = [math.log1p(max(v, 0)) for v in vals]
    q1, _, q3 = st.quantiles(lv, n=4)
    hi = math.expm1(q3 + OUTLIER_K * (q3 - q1))
    return 0.0, hi


# ---------------------------------------------------------------- profiling

def profile(items):
    n = len(items)
    cols = sorted({k for it in items for k in it})
    tcol = next((c for c in TIME_COLS if c in cols), None)
    scol = next((c for c in STATION_COLS if c in cols), None)
    meta_cols = {tcol, scol}
    issues, stats = [], {}

    def station(it):
        v = it.get(scol) if scol else None
        return "all" if v is None or v == "" else str(v)

    # Parse each timestamp once; group rows by station, sorted by time.
    times = [parse_time(it.get(tcol)) if tcol else None for it in items]
    groups = {}
    for i, it in enumerate(items):
        groups.setdefault(station(it), []).append(i)
    for idx in groups.values():
        idx.sort(key=lambda i: (times[i] is None, times[i] or datetime.min))

    good_times = [t for t in times if t is not None]
    coverage = {"rows": n, "stations": len(groups) if scol else None,
                "start": min(good_times) if good_times else None,
                "end": max(good_times) if good_times else None,
                "time_col": tcol, "station_col": scol}

    def clean(it, c):
        v = it.get(c)
        return None if is_sentinel(v) or v == "" else v

    # ---- per column checks
    for c in cols:
        raw = [it.get(c) for it in items]
        sent_rows = [i for i, v in enumerate(raw) if is_sentinel(v)]
        nulls = sum(1 for v in raw if v is None or v == "")
        vals = [clean(it, c) for it in items]
        nums = [v for v in vals if is_num(v)]
        stats[c] = {"null_pct": pct(nulls, n), "placeholders": len(sent_rows)}
        if c in meta_cols:
            continue

        # Placeholder values, reported once (not counted again as missing).
        if sent_rows:
            seen = sorted({raw[i] for i in sent_rows})
            per_st = {}
            for i in sent_rows:
                per_st[station(items[i])] = per_st.get(station(items[i]), 0) + 1
            worst = ", ".join(f"{s}: {k}" for s, k in sorted(per_st.items(), key=lambda x: -x[1])[:3])
            issues.append(issue("high", f"{c}: {len(sent_rows)} placeholder values ({', '.join(map(str, seen))}) "
                                        f"used instead of a real reading or null" + (f"; most at {worst}" if scol else ""),
                                len(sent_rows), n, [items[i] for i in sent_rows]))

        # Missing values per station. A station with no real reading at all = does not report it (INFO).
        if scol:
            not_reporting, measured_rows, measured_nulls, st_missing = [], 0, 0, []
            for s, idx in groups.items():
                real = sum(1 for i in idx if vals[i] is not None)
                if real == 0 and not any(is_sentinel(raw[i]) for i in idx):
                    not_reporting.append(s)
                    continue
                miss = sum(1 for i in idx if raw[i] is None or raw[i] == "")
                measured_rows += len(idx)
                measured_nulls += miss
                if miss:
                    st_missing.append((s, pct(miss, len(idx))))
            if not_reporting and len(not_reporting) < len(groups):
                issues.append(issue("info", f"{c}: not reported at all by {len(not_reporting)} of {len(groups)} "
                                            f"stations ({', '.join(sorted(not_reporting))}); not counted as missing",
                                    0, n))
            elif not_reporting:
                issues.append(issue("info", f"{c}: no station reports this column", 0, n))
            stats[c]["missing_measured_pct"] = pct(measured_nulls, measured_rows)
            share = measured_nulls / max(measured_rows, 1)
            if share >= 0.05:
                worst = ", ".join(f"{s}: {p}%" for s, p in sorted(st_missing, key=lambda x: -x[1])[:3])
                ex = [items[i] for i in range(n) if raw[i] is None and station(items[i]) not in not_reporting]
                issues.append(issue("high" if share >= 0.5 else "medium",
                                    f"{c}: {pct(measured_nulls, measured_rows)}% missing at stations that do "
                                    f"report it (worst: {worst})", measured_nulls, measured_rows, ex))
        else:
            if nulls / max(n, 1) >= 0.05:
                ex = [items[i] for i in range(n) if raw[i] is None or raw[i] == ""]
                issues.append(issue("high" if nulls / n >= 0.5 else "medium",
                                    f"{c}: {pct(nulls, n)}% missing", nulls, n, ex))

        if len(nums) < 20:
            continue
        stats[c].update(min=min(nums), max=max(nums), mean=round(st.fmean(nums), 2))

        # Plausible range / negative values.
        if c in NUM_RANGES:
            lo, hi = NUM_RANGES[c]
            bad = [it for it, v in zip(items, vals) if is_num(v) and (v < lo or v > hi)]
            if bad:
                issues.append(issue("high", f"{c}: {len(bad)} values outside plausible range {lo}-{hi}",
                                    len(bad), len(nums), bad))
        else:
            neg = [it for it, v in zip(items, vals) if is_num(v) and v < 0]
            if neg:
                issues.append(issue("medium", f"{c}: {len(neg)} negative values", len(neg), len(nums), neg))

        # Unusually high values, per station, log-scale IQR fence (floor 0).
        out_rows, fences = [], []
        for s, idx in groups.items():
            sv = [vals[i] for i in idx if is_num(vals[i])]
            if len(sv) < 20:
                continue
            _, hi = log_fence(sv)
            fences.append(hi)
            out_rows += [items[i] for i in idx if is_num(vals[i]) and vals[i] > hi]
        if out_rows:
            fence_txt = (f"above {round(min(fences), 1)}-{round(max(fences), 1)} depending on station"
                         if scol and len(fences) > 1 else f"above {round(fences[0], 1)}")
            issues.append(issue("low", f"{c}: {len(out_rows)} unusually high readings, worth checking "
                                       f"({fence_txt}); may be real pollution episodes",
                                len(out_rows), len(nums), out_rows))

        # Stuck sensor: per station, time-sorted, None ends a run, ignore low flat readings.
        if len(set(nums)) > 5:
            runs = []  # (length, station, first_index)
            for s, idx in groups.items():
                run, start, prev = 0, None, None
                for i in idx + [None]:
                    v = vals[i] if i is not None else None
                    if v is not None and v == prev:
                        run += 1
                    else:
                        if run >= STUCK_MIN_RUN and is_num(prev) and abs(prev) > STUCK_MIN_VALUE:
                            runs.append((run, s, start))
                        run, start = (1, i) if v is not None else (0, None)
                    prev = v
            if runs:
                runs.sort(reverse=True)
                where = ", ".join(f"{s} ({k} in a row)" for k, s, _ in runs[:3])
                affected = sum(k for k, _, _ in runs)
                issues.append(issue("medium", f"{c}: {len(runs)} run(s) of {STUCK_MIN_RUN}+ identical readings "
                                              f"(stuck sensor?): {where}",
                                    affected, len(nums), [items[i] for _, _, i in runs]))

    # ---- duplicates on (time, station)
    key_cols = [c for c in (tcol, scol) if c]
    if key_cols:
        seen, dups = set(), []
        for it in items:
            k = tuple(it.get(c) for c in key_cols)
            if k in seen:
                dups.append(it)
            seen.add(k)
        if dups:
            issues.append(issue("high", f"{len(dups)} duplicate records on key {key_cols}", len(dups), n, dups))

    # ---- timestamps: unparseable, future, gaps
    if tcol:
        bad = [it for it, t in zip(items, times) if t is None]
        if bad:
            issues.append(issue("high", f"{len(bad)} unparseable or empty timestamps in '{tcol}'",
                                len(bad), n, bad))
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        fut = [it for it, t in zip(items, times) if t is not None and t > now]
        if fut:
            issues.append(issue("high", f"{len(fut)} timestamps in the future", len(fut), n, fut))

        gaps, missing_slots, longest, gap_ex = 0, 0, timedelta(0), []
        for s, idx in groups.items():
            ts = sorted({times[i] for i in idx if times[i] is not None})
            diffs = [(a, b) for a, b in zip(ts, ts[1:])]
            if len(diffs) < 10:
                continue
            step = st.median([b - a for a, b in diffs])
            if step <= timedelta(0):
                continue
            for a, b in diffs:
                d = b - a
                if d > 3 * step:
                    gaps += 1
                    missing_slots += int(d / step) - 1
                    if d > longest:
                        longest = d
                    gap_ex.append((d, {"station": s, "last reading": fmt_dt(a), "next reading": fmt_dt(b),
                                       "gap": str(d)}))
        if gaps:
            gap_ex = [e for _, e in sorted(gap_ex, key=lambda x: x[0], reverse=True)]
            issues.append(issue("medium", f"{gaps} gaps in the time series, about {missing_slots} missing "
                                          f"time slots (longest {longest})",
                                missing_slots, n + missing_slots, gap_ex))

    # ---- cross-field logic
    if "pm10" in cols and "pm25" in cols:
        f, a = PM_TOLERANCE
        both = [(it, clean(it, "pm10"), clean(it, "pm25")) for it in items]
        both = [(it, p10, p25) for it, p10, p25 in both if is_num(p10) and is_num(p25)]
        bad = [it for it, p10, p25 in both if p25 > p10 * f + a]
        if bad:
            issues.append(issue("medium", f"{len(bad)} rows where PM2.5 is larger than PM10 beyond a "
                                          f"tolerance of x{f}+{a} (physically inconsistent)",
                                len(bad), len(both), bad))

    for i in issues:
        i["pct"] = pct(i["affected"], i["denom"])
    return n, stats, issues, coverage


def score(issues):
    pen = 0.0
    for i in issues:
        share = i["affected"] / i["denom"]
        pen += WEIGHT.get(i["sev"], 2) * min(1.0, 0.2 + 8 * share)
    return max(0, min(100, round(100 - pen)))


# ---------------------------------------------------------------- reporting

SEV_ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}


def sorted_issues(issues):
    return sorted(issues, key=lambda i: (SEV_ORDER.get(i["sev"], 9), -i["pct"]))


def coverage_line(cov, source):
    parts = [f"{cov['rows']} rows checked"]
    if cov["stations"] is not None:
        parts.append(f"{cov['stations']} stations")
    if cov["start"]:
        parts.append(f"{fmt_dt(cov['start'])} to {fmt_dt(cov['end'])}")
    if source.get("pages") is not None:
        parts.append(f"{source['pages']} pages fetched")
    if source.get("complete") is False:
        parts.append(f"SAMPLE: first {cov['rows']} rows of an unknown total (stopped at DS2_MAX_PAGES)")
    elif source.get("complete") is True:
        parts.append("full dataset")
    else:
        parts.append("full file")
    return " | ".join(parts)


def show(v):
    return round(v, 2) if isinstance(v, float) else v


def ex_line(row):
    return ", ".join(f"{k}={show(row[k])}" for k in row)


def finding_label(i):
    return "" if i["sev"] == "info" else f" ({i['pct']}% of values)"


def report(name, n, stats, issues, cov, source):
    sc = score(issues)
    issues = sorted_issues(issues)
    real = [i for i in issues if i["sev"] != "info"]
    out = [f"# Data quality report: {name}", "",
           f"Coverage: {coverage_line(cov, source)}",
           f"Quality score: {sc}/100", SCORE_EXPLAIN, ""]
    out.append("## What needs attention" if real else "## No issues found")
    for i in issues:
        if i["sev"] == "info":
            continue
        out.append(f"- [{i['sev'].upper()}] {i['msg']}{finding_label(i)}")
        for e in i["examples"]:
            out.append(f"    e.g. {ex_line(e)}")
    info = [i for i in issues if i["sev"] == "info"]
    if info:
        out += ["", "## For information (does not affect the score)"]
        out += [f"- [INFO] {i['msg']}" for i in info]
    out += ["", "## Columns", "", "| column | missing % (all rows) | placeholders | min | max | mean |",
            "|---|---|---|---|---|---|"]
    for c, s in stats.items():
        out.append(f"| {c} | {s['null_pct']} | {s['placeholders']} | {s.get('min', '')} | "
                   f"{s.get('max', '')} | {s.get('mean', '')} |")
    return "\n".join(out)


def ex_table(examples):
    if not examples:
        return ""
    keys = list(dict.fromkeys(k for e in examples for k in e))
    head = "".join(f"<th>{H.escape(str(k))}</th>" for k in keys)
    body = "".join("<tr>" + "".join(f"<td>{H.escape(str(show(e.get(k, ''))))}</td>" for k in keys) + "</tr>"
                   for e in examples)
    return f'<table class="ex"><tr>{head}</tr>{body}</table>'


def html_report(name, n, stats, issues, cov, source):
    sc = score(issues)
    col = "#1a9e5c" if sc >= 80 else "#e0a100" if sc >= 50 else "#d23c3c"
    issues = sorted_issues(issues)
    li = "".join(f'<li class="{i["sev"]}"><b>{i["sev"].upper()}</b> {H.escape(i["msg"])}'
                 f'<span class="pct">{H.escape(finding_label(i))}</span>{ex_table(i["examples"])}</li>'
                 for i in issues if i["sev"] != "info")
    info = "".join(f'<li class="info"><b>INFO</b> {H.escape(i["msg"])}</li>' for i in issues if i["sev"] == "info")
    rows = "".join(f"<tr><td>{H.escape(c)}</td><td>{v['null_pct']}</td><td>{v['placeholders']}</td>"
                   f"<td>{v.get('min', '')}</td><td>{v.get('max', '')}</td><td>{v.get('mean', '')}</td></tr>"
                   for c, v in stats.items())
    info_html = f"<h2>For information (does not affect the score)</h2><ul>{info}</ul>" if info else ""
    return f"""<!doctype html><meta charset=utf-8><title>DS2 data quality</title>
<style>body{{font:16px system-ui;max-width:960px;margin:2rem auto;padding:0 1rem}}.score{{font-size:56px;color:{col};font-weight:700}}
.cov{{background:#f3f4f6;padding:.5rem .8rem;border-radius:6px}}.expl{{color:#555;font-size:14px}}
li{{margin:.6rem 0}}li.high b{{color:#d23c3c}}li.medium b{{color:#e0a100}}li.low b{{color:#2b6cb0}}li.info b{{color:#666}}
.pct{{color:#555}}td,th{{border-bottom:1px solid #ddd;padding:.3rem .6rem;text-align:left}}
table.ex{{font-size:13px;margin:.3rem 0 0;color:#333}}table.ex th{{color:#777;font-weight:500}}</style>
<h1>Data quality report</h1><p>{H.escape(name)}</p>
<p class=cov>{H.escape(coverage_line(cov, source))}</p>
<div class=score>{sc}/100</div><p class=expl>{H.escape(SCORE_EXPLAIN)}</p>
<h2>What needs attention</h2><ul>{li or '<li>No issues found</li>'}</ul>
{info_html}
<h2>Columns</h2><table><tr><th>column<th>missing % (all rows)<th>placeholders<th>min<th>max<th>mean</tr>{rows}</table>"""


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if args:
        with open(args[0], encoding="utf-8") as f:
            items = json.load(f)
        if isinstance(items, dict):
            items = items.get("items", [])
        name = os.path.basename(args[0])
        source = {"pages": None, "complete": None}
    else:
        endpoint, token = os.environ.get("DS2_ENDPOINT"), os.environ.get("DS2_TOKEN")
        if not endpoint or not token:
            sys.exit("Set DS2_ENDPOINT and DS2_TOKEN, or pass a JSON file as an argument.")
        items, pages, complete = fetch_all(endpoint, token)
        name = os.environ.get("DS2_DATASET", "DS2 dataset")
        source = {"pages": pages, "complete": complete}
    items = [it for it in items if isinstance(it, dict)]
    n, stats, issues, cov = profile(items)
    print(report(name, n, stats, issues, cov, source))
    if "--html" in sys.argv:
        with open("report.html", "w", encoding="utf-8") as f:
            f.write(html_report(name, n, stats, issues, cov, source))
        print("\nWrote report.html", file=sys.stderr)


if __name__ == "__main__":
    main()

