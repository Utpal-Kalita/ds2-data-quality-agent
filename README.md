# DS2 Data Quality Check Agent (solo: Utpal Kalita)
Theme: quality check. An agent on top of the DS2 connector that profiles a pilot dataset and explains what is wrong with it in plain words.
Run: DS2_ENDPOINT=<connector API url> DS2_TOKEN=<token> python3 dq_agent.py --html
Offline: python3 dq_agent.py sample_faulty.json --html
Checks: missing values, duplicate rows, out-of-range and sentinel values, extreme outliers, stuck sensors, time gaps, bad timestamps, cross-field logic (PM2.5 > PM10).
No API key needed. Pure Python standard library.

## Result on real DS2 data (full run)
Dataset: "Greek Air Quality Data V2" (agronit.gr), fetched through the DS2 connector: 280,560 rows, 10 stations, 2021-01-01 to 2025-12-31 (281 pages of 1000 rows; a short page marks the end). Quality score: 30/100.
Main findings: -9999 placeholder readings (pm10 31,858, pm25 32,000, o3 35,314, no2 9,977), o3 31% and no2 28% missing, 3,356 rows where PM2.5 is clearly higher than PM10, and 2 PM2.5 readings above 500. Each finding shows affected % and example rows. Score = 100 minus a weight per finding scaled by the share of values affected.
See report_real.html / report_real.png. Set DS2_MAX_PAGES to limit pages. `sample_faulty.json` is synthetic data with injected faults for an offline demo (report_sample.html / .png).

## Optional AI summary
`llm_summary.py report.txt report.html` sends only the aggregated findings (counts, percentages, titles; no rows, endpoint or token) to the Gemini API and adds one plain-language paragraph to the report. Set GEMINI_API_KEY or GEMINI_KEY_FILE. Without a key, or if the call fails, it does nothing and the report is unchanged. See report_real_ai.html.

## Second dataset
"Greek Irrigation Data" (nested JSON, limit/offset paging, 1,584 field-seasons, 264 fields) was flattened to one row per field-season and checked with the same agent: score 92/100 (see report_irrigation.html).
