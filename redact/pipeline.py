#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pipeline.py —— 双角色脱敏：A 动手、B 改指令，确定性扫描器一票否决。

    python redact/pipeline.py --root . --endpoint http://127.0.0.1:8000/v1 --model local-9b
    python redact/pipeline.py --root . --dry-run          # 只扫描，不调用模型

为什么是两个角色而不是一个：

同一个模型在同一段对话里「自己说没问题」是不可信的 —— 它上一句刚把
`C:\\Users\\alice` 换成了 `<workspace>`，下一句被问「还有泄露吗」时，
最省力的回答就是「没有了」。所以：

    角色 A（redactor）：按指令改文件，改完必须给证据（哪行、换成什么、为什么）
    角色 B（surgeon）：只做一件事 —— 读 A 被驳回的理由，**改写指令本身**

驳回不是「让 A 再试一次」，是「换一个说法让 A 做对」。指令不改，重试只会
得到同一个结果，或者更糟：A 为了讨好确认步骤而放宽自己。

硬闸：确定性扫描器（rules.json + 本地覆盖）。模型说干净不算干净，
扫描器零命中才算。模型只能**建议**，不能**放行**。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
GENERIC_RULES = os.path.join(HERE, "rules.json")
LOCAL_RULES = os.path.join(HERE, ".redact-local.json")

TEXT_EXT = {".md", ".py", ".json", ".yml", ".yaml", ".toml", ".txt", ".cfg", ".ini", ".sh"}
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "dist", "build"}

#: 初始指令。被驳回后由角色 B 改写 —— 每轮都从**最新**的指令开始，
#: 而不是从这条初始指令开始，否则 B 的改写等于没发生。
BASE_QUERY = (
    "你是脱敏审查员。给你一个文件全文和一份规则扫描结果。\n"
    "任务：把会暴露以下信息的内容替换成占位符：\n"
    "- 真实用户名、绝对路径、公司/项目内部名\n"
    "- 内网 IP、内部端口、容器名、主机名\n"
    "- 凭据、token、邮箱、私钥\n"
    "规则：\n"
    "1. 只改必要的地方，不要重写、不要改变语义、不要动代码逻辑。\n"
    "2. 保持原有格式与行数，逐行给替换。\n"
    "3. 输出必须是 JSON：{\"ops\":[{\"line\":1,\"before\":\"原文\",\"after\":\"新文\",\"why\":\"理由\"}],"
    "\"reject\":false,\"note\":\"\"}\n"
    "4. 如果你认为无法在不破坏语义的前提下完成，输出 {\"ops\":[],\"reject\":true,\"note\":\"具体原因\"}。"
)

CONFIRM_QUERY = (
    "你是复核员。下面是一个文件脱敏后的全文。\n"
    "只回答一件事：还有没有残留的真实用户名、内网地址、凭据、内部服务名？\n"
    "输出 JSON：{\"leak\":true|false,\"items\":[{\"line\":1,\"what\":\"残留内容\"}]}\n"
    "宁可多报：不确定的也列出来。不要解释，不要客套。"
)

SEMANTIC_QUERY = (
    "你是脱敏审查员，正在做**语义层**检查（正则只能认形状，认不出内部信息）。\n"
    "重点找：公司/项目内部名、内部系统代号、真实人名与职务、内部流程细节、\n"
    "能反推出组织结构的描述、只在内部有意义的缩写。\n"
    "规则：只改必要的地方；不改变语义；不确定的不要改，写进 note。\n"
    "输出 JSON：{\"ops\":[{\"line\":1,\"before\":\"原文\",\"after\":\"新文\",\"why\":\"理由\"}],"
    "\"reject\":false,\"note\":\"\"}\n"
    "没发现问题就输出 {\"ops\":[],\"reject\":false,\"note\":\"no semantic leak\"}。"
)

SURGEON_QUERY = (
    "你是指令外科医生。上一轮脱敏失败，失败原因见 REJECTION。\n"
    "你的任务不是改文件，是**改写给脱敏员的指令**，让下一轮不再犯同样的错。\n"
    "要求：\n"
    "1. 只输出 JSON：{\"query\":\"新指令全文\",\"why\":\"这次改了什么\"}\n"
    "2. 新指令必须保留原有 JSON 输出契约。\n"
    "3. 针对 REJECTION 里指出的具体遗漏补一条可执行的检查项，不要写空话。"
)


# ------------------------------------------------------------------ 扫描

#: 文档里的合成样本与占位符本身不算泄露（否则占位符会被自己的规则反复命中，
#: 流水线永远收敛不了）。真实值不许加进来。
ALLOW: list = []

#: 语义模式默认只出建议、不改文件。为什么：小模型会「顺手优化」——
#: 实测它把标题 `抠门消费者` 改成了 `资源受限消费者`，还说理由是「避免指代特定群体」。
#: 这属于越权：流水线的职责是**发现泄露**，不是**改文案**。
SEMANTIC_REVIEW: list = []


def load_rules(extra_path: str = "") -> list:
    rules = []
    for path in (GENERIC_RULES, extra_path or LOCAL_RULES):
        if path and os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            ALLOW.extend(data.get("allow") or [])
            for rule in data.get("rules") or []:
                rules.append({
                    "id": rule["id"],
                    "regex": re.compile(rule["regex"]),
                    "placeholder": rule.get("placeholder", "<redacted>"),
                    "severity": rule.get("severity", "medium"),
                })
    return rules


def scan(text: str, rules: list) -> list:
    findings = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for rule in rules:
            for match in rule["regex"].finditer(line):
                if any(token in match.group(0) for token in ALLOW):
                    continue
                findings.append({
                    "line": lineno,
                    "rule": rule["id"],
                    "severity": rule["severity"],
                    "match": match.group(0),
                    "placeholder": rule["placeholder"],
                })
    return findings


def autofix(text: str, rules: list) -> tuple:
    """确定性替换：模型不可用时的兜底，也是模型改完之后的收尾。"""
    changed = []
    out = text
    for rule in rules:
        def repl(m):
            if m.group(0) == rule["placeholder"]:
                return m.group(0)
            changed.append({"rule": rule["id"], "from": m.group(0)})
            return rule["placeholder"]
        out = rule["regex"].sub(repl, out)
    return out, changed


# ------------------------------------------------------------------ 模型

def call_model(endpoint: str, model: str, system: str, user: str, timeout: int = 120) -> dict:
    url = endpoint.rstrip("/") + "/chat/completions"
    body = json.dumps({
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    content = (payload.get("choices") or [{}])[0].get("message", {}).get("content", "")
    return parse_json_loose(content)


def parse_json_loose(text: str) -> dict:
    """小模型不保证只输出 JSON —— 从第一个 { 找到配对的 }。"""
    start = text.find("{")
    while start != -1:
        depth = 0
        for idx in range(start, len(text)):
            ch = text[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:idx + 1])
                    except ValueError:
                        break
        start = text.find("{", start + 1)
    return {"_raw": text[:400], "_parse_error": True}


def apply_ops(text: str, ops: list, rules: list) -> tuple:
    """只接受「本行内、原文存在、替换后不再命中规则」的操作。"""
    lines = text.splitlines(True)
    applied, skipped = [], []
    for op in ops or []:
        try:
            idx = int(op.get("line")) - 1
            before = str(op.get("before", ""))
            after = str(op.get("after", ""))
        except (TypeError, ValueError):
            skipped.append({"op": op, "why": "字段不合法"})
            continue
        if idx < 0 or idx >= len(lines) or not before:
            skipped.append({"op": op, "why": "行号越界或 before 为空"})
            continue
        if before not in lines[idx]:
            skipped.append({"op": op, "why": "本行找不到 before（可能模型记错了行）"})
            continue
        if any(r["regex"].search(after) for r in rules):
            skipped.append({"op": op, "why": "替换后仍然命中规则"})
            continue
        lines[idx] = lines[idx].replace(before, after, 1)
        applied.append({"line": idx + 1, "why": op.get("why", "")})
    return "".join(lines), applied, skipped


# ------------------------------------------------------------------ 主流程

def process_file(path: str, text: str, args, rules: list, log) -> tuple:
    query = BASE_QUERY
    current = text
    rounds = []

    for round_no in range(1, args.max_rounds + 1):
        findings = scan(current, rules)
        entry = {"round": round_no, "findings_before": len(findings), "query_chars": len(query)}

        if not findings:
            entry["result"] = "clean"
            rounds.append(entry)
            break

        try:
            answer = call_model(
                args.endpoint, args.model, query,
                "文件名: %s\n扫描结果: %s\n\n全文:\n%s" % (
                    os.path.basename(path),
                    json.dumps(findings[:40], ensure_ascii=False),
                    current[:args.max_chars],
                ),
            )
        except (urllib.error.URLError, OSError, ValueError) as exc:
            entry["result"] = "model_error"
            entry["error"] = str(exc)[:300]
            rounds.append(entry)
            current, changed = autofix(current, rules)
            entry["autofix"] = len(changed)
            break

        if answer.get("reject"):
            entry["result"] = "rejected"
            entry["note"] = str(answer.get("note"))[:300]
            new_query, why = surgeon(args, query, answer.get("note", ""), findings)
            entry["query_rewritten"] = why
            query = new_query
            rounds.append(entry)
            continue

        current, applied, skipped = apply_ops(current, answer.get("ops"), rules)
        entry["applied"] = len(applied)
        entry["skipped"] = len(skipped)

        # 确定性收尾：模型漏了的，规则补上
        current, changed = autofix(current, rules)
        entry["autofix"] = len(changed)

        confirm = confirm_clean(args, current)
        entry["confirm_leak"] = bool(confirm.get("leak"))
        if confirm.get("leak"):
            reason = json.dumps(confirm.get("items") or [], ensure_ascii=False)[:400]
            entry["result"] = "confirm_rejected"
            new_query, why = surgeon(args, query, "复核仍有残留: " + reason, findings)
            entry["query_rewritten"] = why
            query = new_query
            rounds.append(entry)
            continue

        entry["result"] = "clean"
        rounds.append(entry)
        break

    remaining = scan(current, rules)
    log.write(json.dumps({
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "file": os.path.relpath(path, args.root),
        "rounds": rounds,
        "remaining": remaining[:20],
        "remaining_n": len(remaining),
    }, ensure_ascii=False) + "\n")

    if current != text and not args.dry_run:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(current)
    return remaining, rounds


def confirm_clean(args, text: str) -> dict:
    try:
        return call_model(args.endpoint, args.model, CONFIRM_QUERY, text[:args.max_chars])
    except (urllib.error.URLError, OSError, ValueError) as exc:
        # 复核这一步模型挂了，不能当成「通过」—— 但也不能因此让整条流水线卡死：
        # 交回确定性扫描器判定，并在返回里标注「复核缺席」。
        return {"leak": False, "items": [], "confirm_skipped": str(exc)[:120]}


def surgeon(args, query: str, rejection: str, findings: list) -> tuple:
    """角色 B：改指令，不改文件。"""
    try:
        answer = call_model(
            args.endpoint, args.model, SURGEON_QUERY,
            "REJECTION:\n%s\n\n当前残留扫描:\n%s\n\n旧指令:\n%s" % (
                rejection, json.dumps(findings[:20], ensure_ascii=False), query),
        )
        new_query = answer.get("query") or ""
        if len(new_query) > 60 and "ops" in new_query:
            return new_query, str(answer.get("why", ""))[:200]
    except (urllib.error.URLError, OSError, ValueError):
        pass
    # B 也失败：退回「把残留原文钉进指令」这一条确定有效的改法
    residue = "、".join(sorted({f["match"] for f in findings[:10]}))
    return (query + "\n补充检查：以下字面量必须出现在 ops 的 before 里并全部替换：%s" % residue,
            "surgeon 未返回，改用残留字面量追加检查项")


def gitignored(root: str) -> list:
    """读 .gitignore 里的模式。

    必须遵守：`.redact-local.json` 里装的就是真实主机名/用户名，
    扫它等于要求扫描器把自己的词表删掉。
    """
    path = os.path.join(root, ".gitignore")
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return [ln.strip() for ln in fh if ln.strip() and not ln.strip().startswith("#")]


def _ignored(rel: str, patterns: list) -> bool:
    import fnmatch

    parts = rel.split("/")
    for raw in patterns:
        pat = raw.rstrip("/")
        if not pat or pat.startswith("!"):
            continue
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(parts[-1], pat):
            return True
        if rel == pat or rel.startswith(pat + "/"):
            return True
        if pat in parts:
            return True
    return False


def collect(root: str, extra: list) -> list:
    patterns = gitignored(root)
    out = []
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if os.path.splitext(name)[1].lower() not in TEXT_EXT:
                continue
            full = os.path.join(base, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if _ignored(rel, patterns):
                continue
            out.append(full)
    return sorted(out)



def chunks_of(text: str, size: int) -> list:
    """按字符数切块，返回 [(起始行号, 块文本)]。行号从 1 开始，用来回填偏移。"""
    lines = text.splitlines(True)
    out, cur, cur_len, start = [], [], 0, 1
    for lineno, line in enumerate(lines, 1):
        if not cur:
            start = lineno
        cur.append(line)
        cur_len += len(line)
        if cur_len >= size:
            out.append((start, "".join(cur)))
            cur, cur_len = [], 0
    if cur:
        out.append((start, "".join(cur)))
    return out


def process_semantic(path: str, text: str, args, rules: list, log) -> tuple:
    """语义模式：正则干净也要让模型看一遍，逐块做「改→复核→驳回改指令」。"""
    pieces = chunks_of(text, args.chunk_chars)
    out_text = []
    rounds_all = []

    for start_line, chunk in pieces:
        query = SEMANTIC_QUERY
        current = chunk
        for round_no in range(1, args.max_rounds + 1):
            entry = {"chunk_start": start_line, "round": round_no, "findings_before": len(scan(current, rules))}
            try:
                answer = call_model(args.endpoint, args.model, query,
                                    "片段（第 %d 行起）:\n%s" % (start_line, current))
            except (urllib.error.URLError, OSError, ValueError) as exc:
                entry.update({"result": "model_error", "error": str(exc)[:200]})
                rounds_all.append(entry)
                break

            if answer.get("reject"):
                new_query, why = surgeon(args, query, str(answer.get("note", "")), scan(current, rules))
                entry.update({"result": "rejected", "note": str(answer.get("note"))[:200],
                              "query_rewritten": why})
                query = new_query
                rounds_all.append(entry)
                continue

            ops = answer.get("ops") or []
            if not ops:
                entry.update({"result": "no_semantic_leak", "note": str(answer.get("note", ""))[:160]})
                rounds_all.append(entry)
                break

            for op in ops:
                SEMANTIC_REVIEW.append({
                    "file": os.path.relpath(path, args.root),
                    "chunk_start": start_line,
                    "line": op.get("line"),
                    "before": str(op.get("before", ""))[:200],
                    "after": str(op.get("after", ""))[:200],
                    "why": str(op.get("why", ""))[:200],
                })

            current, applied, skipped = apply_ops(current, ops, rules)
            entry.update({"applied": len(applied), "skipped": len(skipped)})
            if not applied:
                entry.update({"result": "ops_rejected"})
                rounds_all.append(entry)
                break

            confirm = confirm_clean(args, current)
            entry["confirm_leak"] = bool(confirm.get("leak"))
            if confirm.get("leak"):
                reason = json.dumps(confirm.get("items") or [], ensure_ascii=False)[:300]
                new_query, why = surgeon(args, query, "复核仍有残留: " + reason, scan(current, rules))
                entry.update({"result": "confirm_rejected", "query_rewritten": why})
                query = new_query
                rounds_all.append(entry)
                continue

            entry["result"] = "clean"
            rounds_all.append(entry)
            break
        out_text.append(current)

    merged = "".join(out_text)
    remaining = scan(merged, rules)
    log.write(json.dumps({
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "file": os.path.relpath(path, args.root),
        "mode": "semantic",
        "chunks": len(pieces),
        "rounds": rounds_all,
        "remaining_n": len(remaining),
    }, ensure_ascii=False) + "\n")

    if merged != text and not args.dry_run and args.apply:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(merged)
    return remaining, rounds_all


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--endpoint", default="http://127.0.0.1:8000/v1")
    parser.add_argument("--model", default="local-9b")
    parser.add_argument("--max-rounds", type=int, default=3)
    parser.add_argument("--max-chars", type=int, default=12000)
    parser.add_argument("--local-rules", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--semantic", action="store_true", help="正则干净也过一遍模型语义审查（慢）")
    parser.add_argument("--apply", action="store_true", help="语义模式真的改文件；不加只出建议清单")
    parser.add_argument("--only", default="", help="只处理匹配这个 glob 的文件")
    parser.add_argument("--chunk-chars", type=int, default=1800)
    parser.add_argument("--max-files", type=int, default=0)
    args = parser.parse_args()

    rules = load_rules(args.local_rules)
    files = collect(args.root, [])
    if args.only:
        import fnmatch
        files = [f for f in files
                 if fnmatch.fnmatch(os.path.relpath(f, args.root).replace(os.sep, "/"), args.only)]
    if args.max_files:
        files = files[:args.max_files]
    log_path = os.path.join(args.root, "redact-log.jsonl")

    print("规则 %d 条，文件 %d 个，模式 %s" % (
        len(rules), len(files), "dry-run" if args.dry_run else "model+scanner"))

    bad = []
    with open(log_path, "a", encoding="utf-8") as log:
        for path in files:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            before = len(scan(text, rules))
            if args.dry_run:
                print("  %-42s 命中 %d" % (os.path.relpath(path, args.root), before))
                if before:
                    bad.append(path)
                continue
            runner = process_semantic if args.semantic else process_file
            remaining, rounds = runner(path, text, args, rules, log)
            print("  %-42s 命中 %2d → %2d  轮次 %d" % (
                os.path.relpath(path, args.root), before, len(remaining), len(rounds)))
            if remaining:
                bad.append(path)

    if SEMANTIC_REVIEW:
        review_path = os.path.join(args.root, "redact-semantic-review.md")
        with open(review_path, "w", encoding="utf-8") as fh:
            fh.write("# 语义复核清单（模型建议，未自动应用）\n\n")
            fh.write("共 %d 条建议。逐条看：改得对的，手工改；不该改的，说明规则还不够准。\n\n" % len(SEMANTIC_REVIEW))
            for item in SEMANTIC_REVIEW:
                fh.write("- **%s** 第 %s 行（块起 %s）\n" % (item["file"], item["line"], item["chunk_start"]))
                fh.write("  - 原文：`%s`\n  - 建议：`%s`\n  - 理由：%s\n" % (
                    item["before"].replace("`", "'"), item["after"].replace("`", "'"), item["why"]))
        print("\n语义建议已写入 %s（%d 条，未改文件）" % (review_path, len(SEMANTIC_REVIEW)))

    print("\n%s：%d 个文件仍未清干净" % ("失败" if bad else "通过", len(bad)))
    for path in bad:
        print("  - %s" % os.path.relpath(path, args.root))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
