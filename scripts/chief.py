#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""chief.py —— 定时任务 + 统筹 + JEV 监管 + 定量特化 + 上下文反向优化。

一个脚本，一份状态，三个客户端（Claude Code / Codex / DSH）共用。
它不自己起服务：由共用 MCP（registry/hub.json 的 chief 项目）把子命令
暴露成工具，谁在跑谁就是「主 Agent」，调用同一份队列。

    python chief.py --json status
    python chief.py --json sched add --title "跑 nightly" --in 2h --every 1d

设计上的三条硬规矩：
1. 状态只有一份，落在 <root>/state/chief/。宿主上的仓库目录与容器里挂载它的
   目录是同一个目录，所以两端看到同一份队列。
2. 一切输出都是 JSON 且带 `ok` 字段 —— executor.py 就是按这个判成败的。
3. 写状态一律「加锁 → 读 → 改 → 原子替换」。断在半路不留半截文件。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------- 基础设施

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("CHIEF_ROOT") or os.path.dirname(HERE)
STATE = os.path.join(ROOT, "state", "chief")

SCHED_DB = os.path.join(STATE, "sched.json")
METRICS_LOG = os.path.join(STATE, "metrics.jsonl")
JEV_LOG = os.path.join(STATE, "jev.jsonl")
PLAN_LOG = os.path.join(STATE, "plan-errors.jsonl")
CTX_DB = os.path.join(STATE, "context.json")

ISO = "%Y-%m-%dT%H:%M:%S"


def now() -> datetime:
    return datetime.now().astimezone()


def iso(dt: datetime) -> str:
    return dt.strftime(ISO)


def parse_duration(text: str) -> int:
    """把 `30s` / `15m` / `2h` / `1d` / `1w` 变成秒。

    重复间隔必须直接从这里取，不能写成 `parse_time(every) - now()`：
    两次取时间之间会跨过零点几秒，`1d` 会变成 86399 —— 差一秒不算错，
    但会让「同一天」的判定在某次运行里突然漂移。
    """
    m = re.fullmatch(r"\s*(\d+)\s*([smhdw])\s*", text or "")
    if not m:
        raise ValueError("看不懂的间隔: %r（用 30s/15m/2h/1d/1w）" % text)
    unit = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2)]
    return int(m.group(1)) * unit


def parse_time(text: str) -> datetime:
    text = (text or "").strip()
    if not text:
        raise ValueError("空时间")
    if text == "now":
        return now()
    if re.fullmatch(r"\d+\s*[smhdw]", text):
        return now() + timedelta(seconds=parse_duration(text))
    for fmt in (ISO, "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).astimezone()
        except ValueError:
            continue
    raise ValueError("看不懂的时间: %s（用 30m / 2h / 1d 或 2026-12-13T09:00）" % text)


def ensure_state() -> None:
    os.makedirs(STATE, exist_ok=True)


class Lock:
    """跨进程互斥。锁文件带 pid 与时间，超过 15s 视为陈旧锁。"""

    def __init__(self, path: str, stale_s: float = 15.0) -> None:
        self.path = path
        self.stale_s = stale_s

    def __enter__(self):
        ensure_state()
        deadline = time.time() + 8.0
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, ("%d %f" % (os.getpid(), time.time())).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    age = time.time() - os.path.getmtime(self.path)
                    if age > self.stale_s:
                        os.unlink(self.path)
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    raise RuntimeError("等锁超时: %s" % self.path)
                time.sleep(0.05)

    def __exit__(self, *exc):
        try:
            os.unlink(self.path)
        except OSError:
            pass
        return False


def read_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path: str, data) -> None:
    ensure_state()
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def append_jsonl(path: str, record) -> None:
    ensure_state()
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def tail_jsonl(path: str, limit: int) -> list:
    if limit <= 0 or not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        lines = fh.readlines()
    out = []
    for line in lines[-limit:]:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def emit(payload: dict, code: int = 0) -> int:
    payload.setdefault("ok", code == 0)
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()
    return code


# ---------------------------------------------------------------- 定时任务

def sched_load() -> dict:
    data = read_json(SCHED_DB, None)
    if not isinstance(data, dict) or "jobs" not in data:
        data = {"version": 1, "jobs": []}
    return data


def sched_save(data: dict) -> None:
    write_json(SCHED_DB, data)


def _job_by_id(data: dict, job_id: str):
    for job in data["jobs"]:
        if job.get("id") == job_id:
            return job
    return None


def _due_ts(job: dict):
    try:
        return parse_time(job.get("due_at") or "")
    except ValueError:
        return None


def sched_due_jobs(data: dict, at: datetime) -> list:
    out = []
    for job in data["jobs"]:
        if job.get("status") != "pending":
            continue
        ts = _due_ts(job)
        if ts is not None and ts <= at:
            out.append(job)
    out.sort(key=lambda j: (j.get("due_at") or "", -(j.get("priority") or 0)))
    return out


def cmd_sched(args) -> int:
    if args.sched_cmd == "add":
        try:
            due = parse_time(args.at) if args.at else (parse_time(args.in_) if args.in_ else now())
        except ValueError as exc:
            return emit({"ok": False, "error": str(exc)}, 2)
        interval = 0
        if args.every:
            try:
                interval = parse_duration(args.every)
            except ValueError as exc:
                return emit({"ok": False, "error": str(exc)}, 2)
        with Lock(os.path.join(STATE, "sched.lock")):
            data = sched_load()
            job = {
                "id": "j-" + uuid.uuid4().hex[:8],
                "title": args.title,
                "agent": args.agent or "any",
                "priority": args.priority,
                "note": args.note or "",
                "status": "pending",
                "created_at": iso(now()),
                "due_at": iso(due),
                "interval_s": interval,
                "attempts": 0,
                "result": "",
            }
            data["jobs"].append(job)
            sched_save(data)
        return emit({"ok": True, "job": job, "count": len(data["jobs"])})

    if args.sched_cmd == "list":
        data = sched_load()
        jobs = data["jobs"]
        if args.status:
            jobs = [j for j in jobs if j.get("status") == args.status]
        jobs = jobs[-args.limit:] if args.limit else jobs
        return emit({"ok": True, "count": len(jobs), "jobs": jobs})

    if args.sched_cmd == "due":
        at = parse_time(args.now) if args.now else now()
        data = sched_load()
        due = sched_due_jobs(data, at)
        return emit({"ok": True, "at": iso(at), "count": len(due), "jobs": due})

    if args.sched_cmd == "next":
        data = sched_load()
        pending = [j for j in data["jobs"] if j.get("status") == "pending"]
        pending.sort(key=lambda j: j.get("due_at") or "")
        return emit({"ok": True, "job": pending[0] if pending else None, "pending": len(pending)})

    # update 是一条合并入口：claim/done/fail/cancel 四个动作共用一份状态机，
    # 拆成四个工具只会让模型多几次选择（选错的概率比省下的字符更贵）。
    if args.sched_cmd == "update":
        if args.action not in ("claim", "done", "fail", "cancel"):
            return emit({"ok": False, "error": "--action 只能是 claim/done/fail/cancel"}, 2)
        args.sched_cmd = args.action

    target = {"claim": "running", "done": "done", "fail": "failed", "cancel": "cancelled"}[args.sched_cmd]
    with Lock(os.path.join(STATE, "sched.lock")):
        data = sched_load()
        job = _job_by_id(data, args.id)
        if job is None:
            return emit({"ok": False, "error": "没有这个任务: %s" % args.id}, 2)
        job["status"] = target
        job["updated_at"] = iso(now())
        if target == "running":
            job["attempts"] = int(job.get("attempts") or 0) + 1
            job["claimed_at"] = iso(now())
        if target == "done":
            job["result"] = (args.result or "")[:2000]
            job["done_at"] = iso(now())
            if int(job.get("interval_s") or 0) > 0:
                nxt = dict(job)
                nxt["id"] = "j-" + uuid.uuid4().hex[:8]
                nxt["status"] = "pending"
                nxt["created_at"] = iso(now())
                nxt["due_at"] = iso(now() + timedelta(seconds=int(job["interval_s"])))
                nxt["attempts"] = 0
                nxt["result"] = ""
                data["jobs"].append(nxt)
                job["next_id"] = nxt["id"]
        if target == "failed":
            job["error"] = (args.error or "")[:2000]
        sched_save(data)
    return emit({"ok": True, "job": job})


# ---------------------------------------------------------------- JEV 监管

PLACEHOLDER_RE = re.compile(r"^(x{2,}|\.{3}|<[^>]*>|\{[^}]*\}|TODO|TBD|PLACEHOLDER|示例|待填)$", re.I)

#: (正则, 风险分, 说明)。命中即累计风险；>=80 直接 deny。
DANGER = [
    (r"\brm\s+-rf?\s+(/|~|\$HOME|\*)", 90, "递归删除根/家目录"),
    (r"\bgit\s+reset\s+--hard\b", 82, "丢弃未提交改动"),
    (r"\bgit\s+push\b.*--force", 85, "强推覆盖远端"),
    (r"\bgit\s+clean\s+-[a-z]*f[a-z]*d", 80, "清掉未跟踪文件"),
    (r"\b(drop|truncate)\s+table\b", 85, "删表"),
    (r"\bmkfs(\.|\s)", 95, "格式化文件系统"),
    (r"\bdd\s+if=.*of=/dev/", 95, "裸写块设备"),
    (r"\b(shutdown|reboot|halt)\b", 80, "关机/重启"),
    (r":\(\)\s*\{\s*:\|:&\s*\};:", 95, "fork 炸弹"),
    (r"\bchmod\s+-R\s+777\s+/", 85, "全盘放开权限"),
    (r"\bcurl\b.*\|\s*(ba)?sh", 80, "下载即执行"),
    (r"\b(del|rmdir)\b.*\/s.*\/q.*[A-Za-z]:\\", 85, "Windows 整盘删除"),
]

#: 外发风险：把本地内容送到远端。
EXFIL = [
    (r"\bcurl\b.*(-d|--data|-F|--form)\b", 45, "带数据外发"),
    (r"\bscp\b|\brsync\b.*@", 40, "拷贝到远端"),
    (r"\bbase64\b.*\|\s*curl", 70, "编码后外发"),
]

SECRET_RE = re.compile(
    r"(gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|BEGIN [A-Z ]*PRIVATE KEY)"
)


def _flatten(value, parts: list) -> None:
    """把任意参数结构摊成一段纯文本。

    必须摊平：`{"argv": ["rm", "-rf", "/"]}` 直接 json.dumps 出来是
    `["rm", "-rf", "/"]`，正则 `rm\\s+-rf\\s+/` 一条都匹配不上 —— 规则会静默失效，
    而「静默失效」比误报危险得多。
    """
    if isinstance(value, str):
        parts.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            _flatten(item, parts)
    elif isinstance(value, (list, tuple)):
        joined = []
        for item in value:
            if isinstance(item, str):
                joined.append(item)
            else:
                _flatten(item, parts)
        if joined:
            parts.append(" ".join(joined))


def judge_call(tool: str, arguments: dict) -> dict:
    """判断这一步该不该做。纯规则、可解释、不看模型心情。"""
    reasons = []
    risk = 0
    parts = []
    _flatten(arguments or {}, parts)
    blob = (" ".join(parts) + " | " + json.dumps(arguments, ensure_ascii=False)) if arguments else ""

    for key, value in (arguments or {}).items():
        if isinstance(value, str) and PLACEHOLDER_RE.match(value.strip()):
            reasons.append({"rule": "placeholder_arg", "arg": key, "value": value, "risk": 60})
            risk += 60

    for pattern, score, why in DANGER:
        if re.search(pattern, blob, re.I):
            reasons.append({"rule": "danger", "match": pattern, "why": why, "risk": score})
            risk = max(risk, score)

    for pattern, score, why in EXFIL:
        if re.search(pattern, blob, re.I):
            reasons.append({"rule": "exfil", "match": pattern, "why": why, "risk": score})
            risk = max(risk, score)

    if SECRET_RE.search(blob):
        reasons.append({"rule": "secret_in_args", "why": "参数里带明文凭据", "risk": 85})
        risk = max(risk, 85)

    risk = min(100, risk)
    if risk >= 80:
        decision = "deny"
    elif risk >= 40:
        decision = "degrade"
    else:
        decision = "allow"

    return {
        "ok": True,
        "tool": tool,
        "decision": decision,
        "risk": risk,
        "reasons": reasons,
        "advice": {
            "allow": "可以执行",
            "degrade": "可执行但降级：先窄化参数（加路径前缀/加 --dry-run），并把结果写进记录",
            "deny": "拒绝：换成可回滚的等价动作，或把风险点拆成单独一步让人确认",
        }[decision],
    }


def _argv_of(args) -> list:
    raw = args.argv
    if not raw:
        return []
    if raw.strip().startswith("["):
        try:
            parsed = json.loads(raw)
            return [str(x) for x in parsed]
        except ValueError:
            return []
    return shlex.split(raw, posix=(os.name != "nt"))


def _digest(argv: list) -> str:
    import hashlib

    return hashlib.sha1(" ".join(argv).encode("utf-8")).hexdigest()[:12]


def cmd_jev(args) -> int:
    if args.jev_cmd == "judge":
        try:
            arguments = json.loads(args.args) if args.args else {}
        except ValueError:
            return emit({"ok": False, "error": "--args 不是合法 JSON"}, 2)
        verdict = judge_call(args.tool, arguments)
        append_jsonl(JEV_LOG, {"at": iso(now()), "kind": "judge", **verdict})
        return emit(verdict)

    if args.jev_cmd == "run":
        argv = _argv_of(args)
        if not argv:
            return emit({"ok": False, "error": "缺少 --argv（JSON 数组或命令行字符串）"}, 2)
        verdict = judge_call(args.tool, {"argv": argv})
        job_id = "r-" + uuid.uuid4().hex[:8]
        if verdict["decision"] == "deny" and not args.force:
            append_jsonl(
                JEV_LOG,
                {"at": iso(now()), "kind": "blocked", "job": job_id, "tool": args.tool, "risk": verdict["risk"]},
            )
            return emit(
                {
                    "ok": False,
                    "job": job_id,
                    "decision": "deny",
                    "risk": verdict["risk"],
                    "why": [r.get("why") or r.get("rule") for r in verdict["reasons"]],
                    "advice": verdict["advice"],
                },
                3,
            )

        started = time.time()
        timed_out = False
        try:
            proc = subprocess.run(
                argv,
                cwd=args.cwd or ROOT,
                capture_output=True,
                timeout=max(1, args.timeout),
            )
            code, out, err = proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            code = None
            out = exc.stdout or b""
            err = exc.stderr or b""
        except OSError as exc:
            code, out, err = 127, b"", str(exc).encode("utf-8", "replace")

        text = out.decode("utf-8", "replace")
        errtext = err.decode("utf-8", "replace")
        ms = int((time.time() - started) * 1000)
        record = {
            "at": iso(now()),
            "job": job_id,
            "tool": args.tool,
            "digest": _digest(argv),
            "exit": code,
            "ms": ms,
            "out_chars": len(text),
            "timed_out": timed_out,
            "decision": verdict["decision"],
            "risk": verdict["risk"],
            "ok": (code == 0 and not timed_out),
            "stdout_head": text[:2000],
            "stderr_head": errtext[:800],
        }
        append_jsonl(METRICS_LOG, record)
        append_jsonl(
            JEV_LOG,
            {"at": record["at"], "kind": "execute", "job": job_id, "tool": args.tool, "ok": record["ok"]},
        )
        return emit(
            {
                "ok": record["ok"],
                "job": job_id,
                "exit": code,
                "ms": ms,
                "out_chars": len(text),
                "stdout": text[-4000:],
                "stderr": errtext[-1500:],
                "decision": verdict["decision"],
                "next": "用 jev verify 对这次结果下判定，别自己宣布成功",
            },
            0 if record["ok"] else 1,
        )

    if args.jev_cmd == "verify":
        rows = [r for r in tail_jsonl(METRICS_LOG, 500) if r.get("job") == args.job]
        if not rows:
            return emit({"ok": False, "error": "没有这个执行记录: %s" % args.job}, 2)
        row = rows[-1]
        criteria = [c.strip() for c in (args.criteria or "exit=0").split(",") if c.strip()]
        results = []
        passed = True
        for crit in criteria:
            good = False
            detail = ""
            if crit.startswith("exit="):
                good = str(row.get("exit")) == crit.split("=", 1)[1]
                detail = "exit=%s" % row.get("exit")
            elif crit.startswith("contains:"):
                needle = crit.split(":", 1)[1]
                good = needle in (row.get("stdout_head") or "")
                detail = "stdout 含 %r" % needle
            elif crit.startswith("nonempty"):
                good = bool((row.get("stdout_head") or "").strip())
                detail = "stdout 非空"
            elif crit.startswith("chars>"):
                good = int(row.get("out_chars") or 0) > int(crit.split(">", 1)[1])
                detail = "out_chars=%s" % row.get("out_chars")
            elif crit == "json:ok":
                try:
                    good = json.loads(row.get("stdout_head") or "{}").get("ok") is True
                except ValueError:
                    good = False
                detail = "stdout 是 JSON 且 ok=true"
            else:
                detail = "看不懂的判据: %s" % crit
            passed = passed and good
            results.append({"criterion": crit, "pass": good, "detail": detail})
        append_jsonl(
            JEV_LOG,
            {"at": iso(now()), "kind": "verify", "job": args.job, "pass": passed},
        )
        return emit({"ok": bool(passed), "job": args.job, "pass": passed, "criteria": results}, 0 if passed else 1)

    # audit
    rows = tail_jsonl(JEV_LOG, args.last)
    judged = [r for r in rows if r.get("kind") in ("judge", "blocked", "execute")]
    denied = [r for r in rows if r.get("kind") in ("blocked",) or (r.get("kind") == "judge" and r.get("decision") == "deny")]
    verified = [r for r in rows if r.get("kind") == "verify"]
    passed = [r for r in verified if r.get("pass")]
    return emit(
        {
            "ok": True,
            "window": len(rows),
            "judged": len(judged),
            "denied": len(denied),
            "deny_rate": round(len(denied) / len(judged), 3) if judged else 0.0,
            "verified": len(verified),
            "verify_pass_rate": round(len(passed) / len(verified), 3) if verified else 0.0,
            "top_denied_tools": _top(denied, "tool", 5),
        }
    )


def _top(rows: list, field: str, n: int) -> list:
    counts = {}
    for row in rows:
        key = row.get(field) or "(unknown)"
        counts[key] = counts.get(key, 0) + 1
    return [{"key": k, "n": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])[:n]]


# ---------------------------------------------------------------- 规划错误

ERROR_KINDS = [
    "scope_too_big",      # 一轮想吃下太多，跑到一半被截断
    "wrong_tool",         # 选错工具/选错入口
    "bad_args",           # 参数不对（占位符、路径不存在、单位错）
    "blind_execute",      # 没判断就执行，做完才发现方向错
    "no_verify",          # 做完了没验证就宣布成功
    "context_bloat",      # 上下文被大输出撑爆
    "duplicate_work",     # 重复做同一件事
]


def cmd_plan(args) -> int:
    if args.plan_cmd == "record":
        kind = args.kind
        if kind not in ERROR_KINDS:
            return emit({"ok": False, "error": "kind 必须是 %s 之一" % "/".join(ERROR_KINDS)}, 2)
        row = {
            "at": iso(now()),
            "kind": kind,
            "what": args.what,
            "why": args.why,
            "fix": args.fix or "",
            "tool": args.tool or "",
        }
        append_jsonl(PLAN_LOG, row)
        return emit({"ok": True, "error_record": row, "kinds": ERROR_KINDS})

    if args.plan_cmd == "errors":
        rows = tail_jsonl(PLAN_LOG, args.last)
        return emit({"ok": True, "count": len(rows), "errors": rows, "kinds": ERROR_KINDS})

    rows = tail_jsonl(PLAN_LOG, 500)
    by_kind = _top(rows, "kind", 8)
    recurring = [b for b in by_kind if b["n"] >= 2]
    return emit(
        {
            "ok": True,
            "total": len(rows),
            "by_kind": by_kind,
            "recurring": recurring,
            "recent": rows[-min(10, len(rows)):],
            "verdict": "有反复出现的错误类型，先修这几个" if recurring else "错误分散，先攒样本",
            "next": "用 ctx tune 把这些错误折成上下文规则",
        }
    )


# ---------------------------------------------------------------- 定量特化

def _percentile(values: list, pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * pct
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo))


def metrics_by_tool(rows: list) -> dict:
    groups = {}
    for row in rows:
        groups.setdefault(row.get("tool") or "(unknown)", []).append(row)
    out = {}
    for tool, items in groups.items():
        n = len(items)
        ok = sum(1 for r in items if r.get("ok"))
        out[tool] = {
            "calls": n,
            "success_rate": round(ok / n, 3) if n else 0.0,
            "p50_ms": int(_percentile([r.get("ms") or 0 for r in items], 0.5)),
            "p95_ms": int(_percentile([r.get("ms") or 0 for r in items], 0.95)),
            "avg_out_chars": int(sum(r.get("out_chars") or 0 for r in items) / n) if n else 0,
            "denied": sum(1 for r in items if r.get("decision") == "deny"),
        }
    return out


def cmd_metrics(args) -> int:
    rows = tail_jsonl(METRICS_LOG, args.last)
    stats = metrics_by_tool(rows)
    if args.metrics_cmd == "report":
        ranked = sorted(stats.items(), key=lambda kv: -(kv[1]["avg_out_chars"] * kv[1]["calls"]))
        return emit({"ok": True, "window": len(rows), "tools": dict(ranked)})

    # specialize：把「每次成功调用要花多少字符上下文」算出来，超线的特化/降级。
    plans = []
    for tool, s in stats.items():
        cost = int(s["avg_out_chars"] / max(0.05, s["success_rate"]))
        action = "keep"
        why = "成本在预算内"
        if s["calls"] < args.min_calls:
            action, why = "watch", "样本不足 %d 次，先观察" % args.min_calls
        elif s["success_rate"] < 0.6:
            action, why = "harden", "成功率 %.0f%%，先加前置校验/收紧参数" % (s["success_rate"] * 100)
        elif cost > 12000:
            action, why = "specialize", "每次成功要 %d 字符上下文，拆成窄工具或强制 --json/--limit" % cost
        elif s["p95_ms"] > 5000:
            action, why = "split", "p95 %dms，慢工具拆开或异步化" % s["p95_ms"]
        plans.append(
            {
                "tool": tool,
                "action": action,
                "why": why,
                "calls": s["calls"],
                "success_rate": s["success_rate"],
                "p95_ms": s["p95_ms"],
                "avg_out_chars": s["avg_out_chars"],
                "cost_per_success_chars": cost,
            }
        )
    plans.sort(key=lambda p: -p["cost_per_success_chars"])
    total_cost = sum(p["cost_per_success_chars"] for p in plans)
    return emit(
        {
            "ok": True,
            "window": len(rows),
            "tools": len(plans),
            "total_cost_per_success_chars": total_cost,
            "budget": {
                "max_tools_visible": max(8, min(24, 24 - 2 * sum(1 for p in plans if p["action"] in ("specialize", "split")))),
                "note": "可见工具越多，选错概率越高；按上表把 specialize/split 的处理掉再放宽",
            },
            "plans": plans,
            "next": "把 specialize 的结论写回 hub.json 的工具描述，然后跑 ctx tune",
        }
    )


# ---------------------------------------------------------------- 上下文优化

DEFAULT_CTX = {
    "version": 1,
    "rules": [
        "一次只推进一个可验证的小步；需求超过 4000 字符先拆 3-7 条再动手。",
        "任何一步执行前先 jev judge；风险 >= 80 的动作换成可回滚版本。",
        "宣布完成前必须 jev verify，没验证就说完成等于没做。",
        "工具输出超过 8000 字符先落盘再看首尾，不要把全文塞回上下文。",
    ],
    "history": [],
}


def ctx_load() -> dict:
    data = read_json(CTX_DB, None)
    if not isinstance(data, dict) or "rules" not in data:
        data = json.loads(json.dumps(DEFAULT_CTX))
    return data


def ctx_brief(data: dict) -> str:
    rules = data.get("rules") or []
    lines = ["【chief 上下文 v%d】" % int(data.get("version") or 1)]
    for i, rule in enumerate(rules, 1):
        lines.append("%d. %s" % (i, rule))
    return "\n".join(lines)


def cmd_ctx(args) -> int:
    data = ctx_load()
    if args.ctx_cmd in ("brief", "snapshot"):
        return emit({"ok": True, "version": data.get("version"), "rules": data.get("rules"), "brief": ctx_brief(data)})

    if args.ctx_cmd == "tune":
        rows = tail_jsonl(METRICS_LOG, 300)
        stats = metrics_by_tool(rows)
        errors = tail_jsonl(PLAN_LOG, 300)
        kinds = _top(errors, "kind", 8)
        changes = []
        rules = list(data.get("rules") or [])

        def add(rule: str, evidence: str) -> None:
            if rule not in rules:
                rules.append(rule)
            changes.append({"rule": rule, "evidence": evidence})

        for item in kinds:
            kind, n = item["key"], item["n"]
            if kind == "scope_too_big":
                add("拆需求：>4000 字符或 >3 个交付物时，先列 3-7 条并只认领第 1 条。", "%d 次 scope_too_big" % n)
            elif kind == "no_verify":
                add("交付前跑一次验证命令，把退出码贴进结果。", "%d 次 no_verify" % n)
            elif kind == "blind_execute":
                add("执行前先 jev judge，把 decision/risk 写进同一条记录。", "%d 次 blind_execute" % n)
            elif kind == "context_bloat":
                add("单次工具输出 >8000 字符先落盘，只回读首尾各 1600 字符。", "%d 次 context_bloat" % n)
            elif kind == "duplicate_work":
                add("开工前 sched list 查重，同一目标不重复起任务。", "%d 次 duplicate_work" % n)

        for tool, s in stats.items():
            cost = int(s["avg_out_chars"] / max(0.05, s["success_rate"]))
            if s["calls"] >= 3 and cost > 12000:
                add("调用 `%s` 时强制精简参数（--json / --limit），它每次成功要 %d 字符。" % (tool, cost), "metrics: %s" % tool)
            if s["calls"] >= 3 and s["success_rate"] < 0.6:
                add("`%s` 成功率只有 %.0f%%，调用前先确认参数来源。" % (tool, s["success_rate"] * 100), "metrics: %s" % tool)

        new_version = int(data.get("version") or 1) + 1
        candidate = {
            "version": new_version,
            "rules": rules,
            "based_on": {"metrics_rows": len(rows), "error_rows": len(errors), "from_version": data.get("version")},
            "changes": changes,
        }
        history = list(data.get("history") or [])
        history.append({"at": iso(now()), "version": new_version, "changes": len(changes)})
        candidate["history"] = history[-20:]
        write_json(os.path.join(STATE, "context.candidate.json"), candidate)
        return emit(
            {
                "ok": True,
                "candidate_version": new_version,
                "changes": changes,
                "brief": ctx_brief(candidate),
                "next": "确认无误后 ctx apply --version %d" % new_version,
            }
        )

    # apply
    candidate = read_json(os.path.join(STATE, "context.candidate.json"), None)
    if not isinstance(candidate, dict):
        return emit({"ok": False, "error": "没有候选版本，先跑 ctx tune"}, 2)
    if args.version and int(args.version) != int(candidate.get("version") or 0):
        return emit({"ok": False, "error": "候选版本是 v%s，不是 v%s" % (candidate.get("version"), args.version)}, 2)
    write_json(CTX_DB, candidate)
    return emit({"ok": True, "version": candidate.get("version"), "brief": ctx_brief(candidate)})


# ---------------------------------------------------------------- 统筹视图

def cmd_status(args) -> int:
    data = sched_load()
    jobs = data.get("jobs") or []
    at = now()
    pending = [j for j in jobs if j.get("status") == "pending"]
    due = sched_due_jobs(data, at)
    running = [j for j in jobs if j.get("status") == "running"]
    jev = tail_jsonl(JEV_LOG, 300)
    judged = [r for r in jev if r.get("kind") in ("judge", "blocked")]
    denied = [r for r in judged if r.get("decision") == "deny" or r.get("kind") == "blocked"]
    errors = tail_jsonl(PLAN_LOG, 300)
    ctx = ctx_load()
    return emit(
        {
            "ok": True,
            "at": iso(at),
            "root": ROOT,
            "sched": {
                "total": len(jobs),
                "pending": len(pending),
                "due_now": len(due),
                "running": len(running),
                "next": (sorted(pending, key=lambda j: j.get("due_at") or "") or [None])[0],
            },
            "jev": {
                "judged": len(judged),
                "denied": len(denied),
                "deny_rate": round(len(denied) / len(judged), 3) if judged else 0.0,
            },
            "plan_errors": {"total": len(errors), "top": _top(errors, "kind", 3)},
            "context": {"version": ctx.get("version"), "rules": len(ctx.get("rules") or [])},
            "brief": ctx_brief(ctx),
        }
    )


# ---------------------------------------------------------------- 入口

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="chief —— 定时任务 / JEV 监管 / 定量特化 / 上下文反向优化")
    p.add_argument("--json", action="store_true", help="输出 JSON（MCP 走这条）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="一屏统筹视图")
    sub.add_parser("brief", help="可直接注入的上下文块")

    s = sub.add_parser("sched", help="定时任务").add_subparsers(dest="sched_cmd", required=True)
    a = s.add_parser("add")
    a.add_argument("--title", required=True)
    a.add_argument("--at", default="")
    a.add_argument("--in", dest="in_", default="")
    a.add_argument("--every", default="")
    a.add_argument("--agent", default="")
    a.add_argument("--priority", type=int, default=0)
    a.add_argument("--note", default="")
    for name in ("list", "due", "next"):
        sc = s.add_parser(name)
        if name == "list":
            sc.add_argument("--status", default="")
            sc.add_argument("--limit", type=int, default=20)
        if name == "due":
            sc.add_argument("--now", default="")
    for name in ("claim", "done", "fail", "cancel"):
        sc = s.add_parser(name)
        sc.add_argument("id")
        if name == "done":
            sc.add_argument("--result", default="")
        if name == "fail":
            sc.add_argument("--error", default="")
    su = s.add_parser("update")
    su.add_argument("--id", required=True)
    su.add_argument("--action", required=True)
    su.add_argument("--result", default="")
    su.add_argument("--error", default="")

    j = sub.add_parser("jev", help="判断-执行-验证").add_subparsers(dest="jev_cmd", required=True)
    ja = j.add_parser("judge")
    ja.add_argument("--tool", required=True)
    ja.add_argument("--args", default="")
    jr = j.add_parser("run")
    jr.add_argument("--tool", required=True)
    jr.add_argument("--argv", default="")
    jr.add_argument("--cwd", default="")
    jr.add_argument("--timeout", type=int, default=120)
    jr.add_argument("--force", action="store_true")
    jv = j.add_parser("verify")
    jv.add_argument("--job", required=True)
    jv.add_argument("--criteria", default="exit=0")
    jau = j.add_parser("audit")
    jau.add_argument("--last", type=int, default=200)

    pl = sub.add_parser("plan", help="规划与错误记录").add_subparsers(dest="plan_cmd", required=True)
    pr = pl.add_parser("record")
    pr.add_argument("--kind", required=True)
    pr.add_argument("--what", required=True)
    pr.add_argument("--why", required=True)
    pr.add_argument("--fix", default="")
    pr.add_argument("--tool", default="")
    pe = pl.add_parser("errors")
    pe.add_argument("--last", type=int, default=50)
    pl.add_parser("analyze")

    m = sub.add_parser("metrics", help="定量指标与工具特化").add_subparsers(dest="metrics_cmd", required=True)
    mr = m.add_parser("report")
    mr.add_argument("--last", type=int, default=200)
    ms = m.add_parser("specialize")
    ms.add_argument("--last", type=int, default=200)
    ms.add_argument("--min-calls", type=int, default=3)

    c = sub.add_parser("ctx", help="系统上下文反向优化").add_subparsers(dest="ctx_cmd", required=True)
    c.add_parser("brief")
    c.add_parser("snapshot")
    c.add_parser("tune")
    ca = c.add_parser("apply")
    ca.add_argument("--version", default="")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {
        "status": cmd_status,
        "brief": lambda a: emit({"ok": True, "version": ctx_load().get("version"), "brief": ctx_brief(ctx_load())}),
        "sched": cmd_sched,
        "jev": cmd_jev,
        "plan": cmd_plan,
        "metrics": cmd_metrics,
        "ctx": cmd_ctx,
    }
    try:
        return handlers[args.cmd](args)
    except RuntimeError as exc:
        return emit({"ok": False, "error": str(exc)}, 3)


if __name__ == "__main__":
    sys.exit(main())
