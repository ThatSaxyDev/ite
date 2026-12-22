import json
import os
import sys

p = sys.argv[1]
if not os.path.isabs(p):
    p = os.path.expanduser("~/Library/Application Support/ite/sessions/" + p)
d = json.load(open(p))
msgs = d["messages"]
print("name:", d.get("name"), "turns:", d.get("turn_count"))
for i, m in enumerate(msgs):
    if m.get("role") != "assistant":
        continue
    rc = m.get("reasoning_content") or ""
    c = m.get("content")
    tc = m.get("tool_calls") or []
    print(i, "reason", len(rc), rc[:12], "content_len", len(c) if isinstance(c, str) else c, "tc", len(tc))
