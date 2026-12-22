import glob
import json
import os
import sys

base = os.path.expanduser("~/Library/Application Support/ite/sessions")
prefix = sys.argv[1]
path = None
for p in glob.glob(base + "/*.json"):
    if os.path.basename(p).startswith(prefix):
        path = p
        break
d = json.load(open(path))
msgs = d["messages"]
print("session", os.path.basename(path), "name:", d.get("name"))
for i, m in enumerate(msgs):
    if m.get("role") != "assistant":
        continue
    c = m.get("content")
    tc = m.get("tool_calls") or []
    rc = m.get("reasoning_content") or ""
    if c in (None, "") and not tc:
        print("---- empty at", i, "keys:", list(m.keys()), "reasoning prefix:", rc[:20], "len", len(rc))
        # show surrounding
        for j in range(max(0, i - 2), min(len(msgs), i + 2)):
            mm = msgs[j]
            cc = mm.get("content")
            print("   ctx", j, mm.get("role"), "tc", len(mm.get("tool_calls") or []), "len", len(cc) if isinstance(cc, str) else cc, repr((cc if isinstance(cc, str) else json.dumps(cc))[:120]))
