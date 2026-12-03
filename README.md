# DS2 Data Quality Check Agent (solo: Utpal Kalita)
Theme: quality check. An agent on top of the DS2 connector that profiles a pilot dataset and explains what is wrong with it in plain words.
Run: DS2_ENDPOINT=<connector API url> DS2_TOKEN=<token> python3 dq_agent.py --html
Offline: python3 dq_agent.py sample_faulty.json --html
Checks: missing values, duplicate rows, out-of-range and sentinel values, extreme outliers, stuck sensors, time gaps, bad timestamps, cross-field logic (PM2.5 > PM10).
No API key needed. Pure Python standard library.

## Result on real DS2 data
Run on the first 20,000 rows of "Greek Air Quality Data V2" (agronit.gr, via the DS2 connector): score 43/100. Found -9999 placeholder values (pm10 2036, pm25 2056, no2 564, o3 31), no2 and o3 mostly missing, extreme outliers, and 183 rows where PM2.5 > PM10. See report_real.html / report_real.png.
Set DS2_MAX_PAGES to limit how many pages are fetched (the server returns 1000 rows per page).
`sample_faulty.json` is synthetic data with injected faults, for an offline demo.
