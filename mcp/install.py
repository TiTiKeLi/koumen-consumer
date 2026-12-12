#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""install.py —— 把 server.py 写进客户端的 MCP 配置（幂等，先备份）。

    python mcp/install.py --client claude-code
    python mcp/install.py --client codex
    python mcp/install.py --client dsh --dsh-home ~/.dsh --profile web
    python mcp/install.py --client claude-code --dry-run

三条规矩：

1. **只动自己那一条**。别人的 MCP 服务一条都不碰 —— 手改配置出错最常见的原因
   就是「脚本重写了整份文件，把别人的配置挤掉了」。
2. **先备份再写**。备份文件名带时间戳，出问题能直接 diff 回来。
3. **幂等**。同一个 client 跑第二遍不应该产生任何变化（除了备份文件）。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SERVER = os.path.join(HERE, "server.py")
REGISTRY = os.path.join(HERE, "registry", "hub.example.json")
NAME = "koumen"


def stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def backup(path: str) -> str:
    if not os.path.exists(path):
        return ""
    dest = "%s.bak-%s" % (path, stamp())
    shutil.copy2(path, dest)
    return dest


def say(dry: bool, msg: str) -> None:
    print(("  [dry-run] " if dry else "  ") + msg)


# ------------------------------------------------------------------ Claude Code

def install_claude(dry: bool) -> int:
    path = os.path.join(os.path.expanduser("~"), ".claude.json")
    data = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    servers = data.setdefault("mcpServers", {})
    entry = {
        "type": "stdio",
        "command": sys.executable,
        "args": [SERVER, "--client", "claude-code", "--registry", REGISTRY],
        "env": {"PYTHONIOENCODING": "utf-8"},
    }
    if servers.get(NAME) == entry:
        print("  claude-code: 已是目标状态，无需改动")
        return 0
    say(dry, "%s ← mcpServers.%s" % (path, NAME))
    if dry:
        return 0
    said = backup(path)
    if said:
        print("  备份: %s" % said)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return 0


# ------------------------------------------------------------------ Codex

def install_codex(dry: bool) -> int:
    path = os.path.join(os.path.expanduser("~"), ".codex", "config.toml")
    block = (
        "\n[mcp_servers.%s]\n"
        "command = %s\n"
        "args = [%s]\n"
        "startup_timeout_sec = 20\n"
        "\n[mcp_servers.%s.env]\n"
        "PYTHONIOENCODING = \"utf-8\"\n"
    ) % (
        NAME,
        json.dumps(sys.executable),
        ", ".join(json.dumps(x) for x in [SERVER, "--client", "codex", "--registry", REGISTRY]),
        NAME,
    )

    text = ""
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()

    if ("[mcp_servers.%s]" % NAME) in text:
        # 已有的块整段换掉（从表头到下一个表头之前）
        start = text.index("[mcp_servers.%s]" % NAME)
        rest = text[start + 1:]
        nxt = rest.find("\n[")
        end = (start + 1 + nxt + 1) if nxt != -1 else len(text)
        new_text = text[:start].rstrip("\n") + "\n" + block.strip("\n") + "\n" + text[end:].lstrip("\n")
        new_text = new_text.rstrip("\n") + "\n"
    else:
        new_text = text.rstrip("\n") + "\n" + block

    if new_text == text:
        print("  codex: 已是目标状态，无需改动")
        return 0
    say(dry, "%s ← [mcp_servers.%s]" % (path, NAME))
    if dry:
        return 0
    said = backup(path)
    if said:
        print("  备份: %s" % said)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(new_text)
    return 0


# ------------------------------------------------------------------ DSH

DSH_ROW = """# >>> %(name)s（由 install.py 幂等合并；身份是内层 id）
- insert:
    - id: %(name)s
      name: '@modelcontextprotocol/client-stdio'
      config:
        command: %(python)s
        args:
          - %(server)s
          - --client
          - dsh
          - --registry
          - %(registry)s
        env:
          PYTHONIOENCODING: utf-8
# <<< %(name)s
"""


def install_dsh(dry: bool, dsh_home: str, profile: str) -> int:
    row = DSH_ROW % {
        "name": NAME,
        "python": sys.executable,
        "server": "/repo/mcp/server.py",
        "registry": "/repo/mcp/registry/hub.example.json",
    }
    out_dir = os.path.join(HERE, "out")
    row_path = os.path.join(out_dir, "dsh-row.yml")

    patch = os.path.join(os.path.expanduser(dsh_home), "profiles", profile, "cordis.patch.yml")
    if not os.path.exists(patch):
        say(dry, "未找到 %s，只生成待粘贴的行文件" % patch)
        if not dry:
            os.makedirs(out_dir, exist_ok=True)
            with open(row_path, "w", encoding="utf-8") as fh:
                fh.write(row)
            print("  已生成: %s" % row_path)
            print("  把这段合并进 profile 的 cordis.patch.yml，然后 dsh --profile %s --dump-config 校验" % profile)
        return 0

    with open(patch, "r", encoding="utf-8") as fh:
        text = fh.read()
    begin = "# >>> %s" % NAME
    end = "# <<< %s" % NAME
    if begin in text and end in text:
        head, rest = text.split(begin, 1)
        _, tail = rest.split(end, 1)
        new_text = head + row + tail
    else:
        new_text = text.rstrip("\n") + "\n\n" + row

    if new_text == text:
        print("  dsh: 已是目标状态，无需改动")
        return 0
    say(dry, "%s ← %s 行" % (patch, NAME))
    if dry:
        return 0
    said = backup(patch)
    if said:
        print("  备份: %s" % said)
    with open(patch, "w", encoding="utf-8") as fh:
        fh.write(new_text)
    print("  已写入。务必跑一次：dsh --profile %s --dump-config > /dev/null" % profile)
    print("  注意：`- insert:` 后面必须是列表；写成字符串会让整个 profile 起不来。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--client", required=True, choices=["claude-code", "codex", "dsh", "all"])
    parser.add_argument("--dsh-home", default=os.path.join(os.path.expanduser("~"), ".dsh"))
    parser.add_argument("--profile", default="web")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    print("server: %s" % SERVER)
    print("python: %s" % sys.executable)
    if not os.path.exists(REGISTRY):
        sys.stderr.write("注册表不存在: %s\n" % REGISTRY)
        return 2

    targets = ["claude-code", "codex", "dsh"] if args.client == "all" else [args.client]
    code = 0
    for target in targets:
        print("[%s]" % target)
        if target == "claude-code":
            code |= install_claude(args.dry_run)
        elif target == "codex":
            code |= install_codex(args.dry_run)
        else:
            code |= install_dsh(args.dry_run, args.dsh_home, args.profile)
    return code


if __name__ == "__main__":
    sys.exit(main())
