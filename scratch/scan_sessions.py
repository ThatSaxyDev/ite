import glob
import json
import os

base = os.path.expanduser("~/Library/Application Support/ite/sessions")
rows = []
for path in glob.glob(base + "/*.json"):
    try:
        d = json.load(open(path))
    except Exception:
        continue
    msgs = d.get("messages") or []
    empty_after = 0
    reasoning_only = 0
    total_assistant = 0
    for i, m in enumerate(msgs):
        if m.get("role") != "assistant":
            continue
        total_assistant += 1
        c = m.get("content")
        tc = m.get("tool_calls") or []
        rc = m.get("reasoning_content") or ""
        if (c in (None, "") and not tc):
            empty_after += 1
            if rc:
                reasoning_only += 1
    if empty_after:
        rows.append((os.path.getmtime(path), os.path.basename(path)[:8], d.get("updated_at"), total_assistant, empty_after, reasoning_only, d.get("turn_count")))
rows.sort()
import datetime
for r in rows[-25:]:
    print(datetime.datetime.fromtimestamp(r[0]).strftime("%m-%d %H:%M"), r[1], r[2], "asst", r[3], "empty", r[4], "reason_only", r[5], "turns", r[6])
