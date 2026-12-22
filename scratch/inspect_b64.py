import base64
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
    rc = m.get("reasoning_content") or ""
    print("=" * 20, i, m.get("role"), "len", len(rc))
    print("prefix:", rc[:20])
    body = rc[6:] if rc.startswith("rt1.1.") else rc
    pad = "=" * (-len(body) % 4)
    try:
        raw = base64.b64decode(body + pad)
        print("decoded bytes:", len(raw))
        print(raw[:600])
    except Exception as exc:
        print("decode failed:", exc)
