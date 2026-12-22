import json
import os
import sys

p = sys.argv[1]
if not os.path.isabs(p):
    p = os.path.expanduser("~/Library/Application Support/ite/sessions/" + p)
d = json.load(open(p))
msgs = d["messages"]
print("total_usage", d.get("total_usage"))
reasoning_turns = 0
reasoning_chars = 0
content_chars = 0
for i, m in enumerate(msgs):
    if m.get("role") != "assistant":
        continue
    rc = m.get("reasoning_content") or ""
    c = m.get("content") or ""
    tc = m.get("tool_calls") or []
    if rc:
        reasoning_turns += 1
        reasoning_chars += len(rc)
    content_chars += len(c) if isinstance(c, str) else 0
    print(i, "reason_chars=", len(rc), "content_chars=", len(c) if isinstance(c, str) else -1, "tc=", len(tc), "reason_prefix=", rc[:8])
print("assistant turns", sum(1 for m in msgs if m.get("role") == "assistant"))
print("reasoning_turns", reasoning_turns, "reasoning_chars", reasoning_chars, "content_chars", content_chars)
