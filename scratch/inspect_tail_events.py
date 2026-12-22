import json
import os
import sys

p = os.path.expanduser("~/Library/Application Support/ite/sessions/5bc3d872-a446-4c06-81a2-7dc9b7e515a5.json")
d = json.load(open(p))
events = d["transcript_state"]["events"]
for i, e in enumerate(events):
    msg = e.get("message", {})
    kind = e.get("kind")
    content = msg.get("content")
    tc = msg.get("tool_calls") or []
    rc = msg.get("reasoning_content") or ""
    summary = ""
    if isinstance(content, str):
        summary = content[:100].replace("\n", " ")
    print(i, e.get("created_at"), kind, msg.get("role"), "tc", len(tc), "clen", len(content) if isinstance(content, str) else content, "rlen", len(rc), "|", summary)
