import json
import os
import sys

p = sys.argv[1]
if not os.path.isabs(p):
    p = os.path.expanduser("~/Library/Application Support/ite/sessions/" + p)
d = json.load(open(p))
print("TOTAL USAGE:", json.dumps(d.get("total_usage")))
print("transcript_state keys:", list((d.get("transcript_state") or {}).keys()))
msgs = d["messages"]
for i, m in enumerate(msgs):
    role = m.get("role")
    content = m.get("content")
    tc = m.get("tool_calls") or []
    rc = m.get("reasoning_content")
    first = (content if isinstance(content, str) else json.dumps(content))[:90].replace("\n", " ")
    print(
        i,
        role,
        "clen=", len(content) if isinstance(content, str) else len(json.dumps(content)),
        "tc=", len(tc),
        "reason=", (len(rc) if rc else 0),
        "|", first,
    )
