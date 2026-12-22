import json
import os
import sys

p = sys.argv[1]
if not os.path.isabs(p):
    p = os.path.expanduser("~/Library/Application Support/ite/sessions/" + p)
d = json.load(open(p))
ts = d.get("transcript_state") or {}
print("active_start", ts.get("active_start"))
events = ts.get("events") or []
print("events", len(events))
print(json.dumps(events[:3], indent=1)[:1500])
print("...")
for e in events[-25:]:
    print(json.dumps(e)[:400])
