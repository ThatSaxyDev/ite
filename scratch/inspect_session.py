import json
import os
import sys

p = sys.argv[1]
if not os.path.isabs(p):
    p = os.path.expanduser("~/Library/Application Support/ite/sessions/" + p)
data = json.load(open(p))
print(type(data).__name__)
if isinstance(data, dict):
    for k, v in data.items():
        print(k, type(v).__name__, (len(v) if hasattr(v, "__len__") else v))
    msgs = data.get("messages") or []
    print("messages:", len(msgs))
    tail = int(sys.argv[2]) if len(sys.argv) > 2 else 30
    for i, m in enumerate(msgs):
        if i < len(msgs) - tail:
            continue
        role = m.get("role")
        content = m.get("content")
        tc = m.get("tool_calls")
        txt = content if isinstance(content, str) else json.dumps(content)
        print("---", i, role, "len", len(txt or ""), "tc", len(tc) if tc else 0)
        print("   content:", repr((txt or "")[:400]))
        if m.get("reasoning_content"):
            print("   reasoning:", repr(m["reasoning_content"][:300]))
        if tc:
            for c in tc:
                print("   call:", json.dumps(c)[:300])
        if role == "tool":
            print("   tool_call_id:", m.get("tool_call_id"), "is_error:", m.get("is_error"))
