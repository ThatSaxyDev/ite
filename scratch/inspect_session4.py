import json
import os
import sys

p = sys.argv[1]
if not os.path.isabs(p):
    p = os.path.expanduser("~/Library/Application Support/ite/sessions/" + p)
d = json.load(open(p))
msgs = d["messages"]
for i in map(int, sys.argv[2:]):
    m = msgs[i]
    print("=" * 20, i, m.get("role"))
    for k, v in m.items():
        if isinstance(v, str) and len(v) > 300:
            v = v[:300] + f"...[{len(v)}]"
        print(" ", k, "=", repr(v))
