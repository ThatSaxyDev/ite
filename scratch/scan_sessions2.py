import glob
import json
import os
import datetime

base = os.path.expanduser("~/Library/Application Support/ite/sessions")
rows = []
for path in glob.glob(base + "/*.json"):
    try:
        d = json.load(open(path))
    except Exception:
        continue
    msgs = d.get("messages") or []
    runs = []
    cur = 0
    for m in msgs:
        if m.get("role") != "assistant":
            continue
        c = m.get("content")
        tc = m.get("tool_calls") or []
        if c in (None, "") and not tc:
            cur += 1
        else:
            if cur:
                runs.append(cur)
            cur = 0
    if cur:
        runs.append(cur)
    if any(r >= 2 for r in runs):
        rows.append((os.path.getmtime(path), os.path.basename(path)[:8], d.get("updated_at"), runs, len(msgs)))
rows.sort()
for r in rows[-20:]:
    print(datetime.datetime.fromtimestamp(r[0]).strftime("%m-%d %H:%M"), r[1], r[2], "runs", r[3], "msgs", r[4])
