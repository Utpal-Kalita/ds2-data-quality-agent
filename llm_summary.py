#!/usr/bin/env python3
"""Optional AI summary for a dq_agent report. Off by default; the report works without it.
Sends ONLY the aggregated findings (counts, percentages, finding titles) to the Gemini API,
never the dataset rows, endpoint or token. If the key is missing or the call fails, it exits quietly.
Usage: python3 llm_summary.py report.txt [report.html]
Key: env GEMINI_API_KEY, or a file path in GEMINI_KEY_FILE. Free tier is enough.
"""
import html, json, os, sys, urllib.request

MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

def aggregated(text):
    keep = []
    for line in text.splitlines():
        if line.startswith("    e.g.") or line.startswith("| ") or line.startswith("## Columns"):
            continue
        keep.append(line)
    return "\n".join(keep)[:6000]

def summarise(text):
    key = os.environ.get("GEMINI_API_KEY")
    if not key and os.environ.get("GEMINI_KEY_FILE"):
        key = open(os.environ["GEMINI_KEY_FILE"], encoding="utf-8").read().strip()
    if not key:
        return None
    prompt = ("You are a data quality assistant. Below is a rule-based data quality report for a dataset. "
              "Write one plain-language paragraph (max 90 words) for a data owner: what is wrong, how much it matters, "
              "and what to fix first. Use only the facts in the report. Do not invent causes.\n\n" + aggregated(text))
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                       "generationConfig": {"temperature": 0.2, "maxOutputTokens": 400}}).encode()
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
        data=body, headers={"Content-Type": "application/json", "x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            data = json.load(r)
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception as e:  # key, quota or network problems must never break the report
        print(f"AI summary skipped: {type(e).__name__}", file=sys.stderr)
        return None

def main():
    text = open(sys.argv[1], encoding="utf-8").read()
    s = summarise(text)
    if not s:
        return
    print(s)
    if len(sys.argv) > 2:
        p = sys.argv[2]
        page = open(p, encoding="utf-8").read()
        box = f'<div style="background:#eef6ff;border-left:4px solid #3b82f6;padding:10px 14px;margin:14px 0"><b>AI summary</b> (written by an LLM from the findings only): {html.escape(s)}</div>'
        marker = "<h2>What needs attention"
        page = page.replace(marker, box + marker, 1) if marker in page else page + box
        open(p, "w", encoding="utf-8").write(page)

if __name__ == "__main__":
    main()
