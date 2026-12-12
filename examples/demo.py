#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""demo.py —— 用合成数据把整条链路跑一遍，不依赖任何真实账号。

    python examples/demo.py

它做的事正好是「抠门」的两个动作：
1. 造一批「大输出、会失败」的调用记录，看 specialize 怎么把它们挑出来；
2. 记几条规划错误，看 ctx tune 怎么把它们折成规则。

全程在临时目录里，跑完就删，不碰 scripts/ 旁边的 state/。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
CHIEF = os.path.join(REPO, "scripts", "chief.py")


def chief(root: str, *argv: str) -> dict:
    env = dict(os.environ)
    env["CHIEF_ROOT"] = root
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run([sys.executable, CHIEF, "--json", *argv],
                          capture_output=True, env=env, timeout=180)
    text = proc.stdout.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except ValueError:
        return {"ok": False, "raw": text[:400], "stderr": proc.stderr.decode("utf-8", "replace")[:400]}


def seed_metrics(root: str) -> None:
    """直接写指标日志：模拟某个工具「输出极大、失败率还高」。"""
    path = os.path.join(root, "state", "chief", "metrics.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    rows = []
    # 一个又大又爱失败的工具
    for i in range(6):
        rows.append({"at": "2026-01-01T00:00:0%d" % i, "job": "r-%04d" % i, "tool": "tree_ls",
                     "exit": 0 if i % 3 else 1, "ms": 300, "out_chars": 42000,
                     "timed_out": False, "decision": "allow", "risk": 0,
                     "ok": bool(i % 3), "stdout_head": "", "stderr_head": ""})
    # 一个又快又稳的小工具
    for i in range(8):
        rows.append({"at": "2026-01-01T00:01:0%d" % i, "job": "r-1%03d" % i, "tool": "read_slice",
                     "exit": 0, "ms": 20, "out_chars": 600, "timed_out": False,
                     "decision": "allow", "risk": 0, "ok": True,
                     "stdout_head": "", "stderr_head": ""})
    # 一个慢工具
    for i in range(4):
        rows.append({"at": "2026-01-01T00:02:0%d" % i, "job": "r-2%03d" % i, "tool": "full_test",
                     "exit": 0, "ms": 9000, "out_chars": 3000, "timed_out": False,
                     "decision": "allow", "risk": 0, "ok": True,
                     "stdout_head": "", "stderr_head": ""})
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def main() -> int:
    root = tempfile.mkdtemp(prefix="koumen-demo-")
    try:
        print("临时根目录: %s\n" % root)

        seed_metrics(root)
        for kind, what, why in [
            ("scope_too_big", "一次要求改 9 个模块", "没拆就直接开工"),
            ("scope_too_big", "又想吃下整个重构", "同上，第二次"),
            ("no_verify", "改完直接说完成", "没跑测试"),
        ]:
            chief(root, "plan", "record", "--kind", kind, "--what", what, "--why", why)

        spec = chief(root, "metrics", "specialize", "--min-calls", "3")
        print("[specialize] 可见工具预算: %s" % spec.get("budget", {}).get("max_tools_visible"))
        for plan in spec.get("plans") or []:
            print("  %-12s %-10s 成本/成功 %6d 字符  成功率 %.2f  p95 %5dms"
                  % (plan["tool"], plan["action"], plan["cost_per_success_chars"],
                     plan["success_rate"], plan["p95_ms"]))
            print("              理由: %s" % plan["why"])

        tune = chief(root, "ctx", "tune")
        print("\n[ctx tune] 候选版本 v%s，改动 %d 条"
              % (tune.get("candidate_version"), len(tune.get("changes") or [])))
        for change in (tune.get("changes") or []):
            print("  + %s\n      证据: %s" % (change["rule"], change["evidence"]))

        applied = chief(root, "ctx", "apply", "--version", str(tune.get("candidate_version")))
        print("\n[ctx apply] v%s 生效" % applied.get("version"))
        print(applied.get("brief", ""))
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
