#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""probe.py —— 不装客户端，直接按 MCP stdio 协议打一遍 server.py。

    python mcp/probe.py
    python mcp/probe.py --tool chief__metrics_specialize --arguments '{"min_calls":"2"}'

客户端的「工具没出来」有一半是握手、协议版本或 schema 的问题。
装进客户端再看，只能看到结果、看不到原因；这里把
initialize → tools/list → tools/call 三步拆开断言，坏了能指出坏在哪一步。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "server.py")
REGISTRY = os.path.join(HERE, "registry", "hub.example.json")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--client", default="claude-code")
    parser.add_argument("--tool", default="chief__status")
    parser.add_argument("--arguments", default="{}")
    args = parser.parse_args()

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "probe", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": args.tool, "arguments": json.loads(args.arguments)}},
    ]
    stdin = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"

    proc = subprocess.run(
        [sys.executable, SERVER, "--client", args.client, "--registry", REGISTRY],
        input=stdin.encode("utf-8"), capture_output=True, timeout=180)
    out = proc.stdout.decode("utf-8", "replace")
    err = proc.stderr.decode("utf-8", "replace")

    replies = {}
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "id" in msg:
                replies[msg["id"]] = msg

    stats = {"pass": 0}
    failures = []

    def check(name, ok, detail=""):
        print("  %s %s%s" % ("ok  " if ok else "FAIL", name,
                             "" if ok else "  ← " + str(detail)[:300]))
        if ok:
            stats["pass"] += 1
        else:
            failures.append(name)

    init = replies.get(1) or {}
    check("initialize 握手", bool((init.get("result") or {}).get("serverInfo")), init or err[:300])
    check("协议版本回填", bool((init.get("result") or {}).get("protocolVersion")), init)

    listed = replies.get(2) or {}
    tools = (listed.get("result") or {}).get("tools") or []
    names = [t.get("name") for t in tools]
    secret = [t for t in tools if t.get("name", "").startswith("redact__") and args.client != "claude-code"]
    check("tools/list 有返回", bool(tools), listed or err[:300])
    check("工具名带命名空间", all("__" in n for n in names), names[:5])
    check("每个工具都有 object schema",
          all((t.get("inputSchema") or {}).get("type") == "object" for t in tools), names[:5])
    check("不可见的项目没漏出来", not secret, [t["name"] for t in secret])

    called = replies.get(3) or {}
    content = (called.get("result") or {}).get("content") or []
    text = content[0].get("text", "") if content else ""
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    check("tools/call 返回内容", bool(content), called or err[:300])
    check("tools/call 结果是 JSON", payload is not None, text[:300])
    if isinstance(payload, dict):
        check("payload ok=true", payload.get("ok") is True, str(payload)[:300])

    print("\n%d passed, %d failed" % (stats["pass"], len(failures)))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
