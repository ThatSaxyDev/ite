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
    prefixes = {}
    empty = 0
    for m in msgs:
        if m.get("role") != "assistant":
            continue
        c = m.get("content")
        tc = m.get("tool_calls") or []
        rc = m.get("reasoning_content") or ""
        if rc:
            pre = rc[:6]
            prefixes[pre] = prefixes.get(pre, 0) + 1
        if c in (None, "") and not tc:
            # find following system message?
            empty += 1
    if empty:
        rows.append((os.path.getmtime(path), os.path.basename(path)[:8], d.get("updated_at"), empty, prefixes, d.get("name")))
rows.sort()
for r in rows[-30:]:
    print(datetime.datetime.fromtimestamp(r[0]).strftime("%m-%d %H:%M"), r[1], r[2], "empty", r[3], "prefixes", r[4], "|", (r[5] or "")[:40])
