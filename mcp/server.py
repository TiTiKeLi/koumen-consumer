#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""server.py —— 最小 MCP stdio 服务端（零第三方依赖）。

    python mcp/server.py --client claude-code
    python mcp/server.py --client codex --registry mcp/registry/hub.example.json

只做三件事：握手、列工具、调工具。工具定义来自注册表 JSON，
执行方式是「起一个子进程，把 argv 模板里的占位符换成实参」。

不做的：资源(resources)、提示词(prompts)、采样(sampling)、通知推送。
这些用不上，加上去只会多一个需要维护的协议分支。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional

for _s in (sys.stdout, sys.stderr, sys.stdin):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_REGISTRY = os.path.join(HERE, "registry", "hub.example.json")
SUPPORTED_PROTOCOL = "2024-11-05"
PLACEHOLDER = re.compile(r"\{(\w+)\}")


# ------------------------------------------------------------------ 注册表

class Registry:
    def __init__(self, data: Dict[str, Any]) -> None:
        self.data = data
        self.hub = data.get("hub") or {}
        self.runtimes = data.get("runtimes") or {}
        self.clients = data.get("clients") or {}
        self.projects = data.get("projects") or []

    @classmethod
    def load(cls, path: str) -> "Registry":
        with open(path, "r", encoding="utf-8") as fh:
            return cls(json.load(fh))

    @property
    def name(self) -> str:
        return self.hub.get("id") or "koumen"

    def runtime_of(self, client: str) -> Optional[str]:
        cfg = self.clients.get(client) or {}
        return cfg.get("runtime") if cfg.get("enabled", True) else None

    def visible(self, project: Dict[str, Any], client: str) -> bool:
        if not (project.get("clients") or {}).get(client):
            return False
        return self.runtime_of(client) in (project.get("roots") or {})

    def tools(self, client: str) -> List[Dict[str, Any]]:
        out = []
        for project in self.projects:
            if not self.visible(project, client):
                continue
            for tool in project.get("tools") or []:
                out.append({
                    "name": "%s__%s" % (project["id"], tool["name"]),
                    "description": "%s —— %s" % (project.get("title", project["id"]),
                                                 tool.get("description", "")),
                    "inputSchema": tool.get("input_schema") or {"type": "object", "properties": {}},
                })
        return out

    def find(self, client: str, name: str):
        for project in self.projects:
            if not self.visible(project, client):
                continue
            for tool in project.get("tools") or []:
                if "%s__%s" % (project["id"], tool["name"]) == name:
                    return project, tool
        return None, None

    def script(self, project: Dict[str, Any], runtime: str) -> str:
        root = (project.get("roots") or {}).get(runtime) or {}
        base = root.get("base", "")
        if base == "@repo":
            # 仓库根 = mcp/ 的上一级。样例注册表用它，装到别处也不用改路径。
            base = os.path.dirname(HERE)
        elif base.startswith("@"):
            base = ((self.runtimes.get(base[1:]) or {}).get("roots") or {}).get("projects", "")
        return os.path.join(base, root.get("rel", ""))


# ------------------------------------------------------------------ 执行

def fill(template: List[Any], arguments: Dict[str, Any]) -> List[str]:
    """占位符拿不到实参就整项丢掉（整组丢），不留字面量 {x} 给命令。"""
    out: List[str] = []
    for entry in template or []:
        if isinstance(entry, list):
            group, ok = [], True
            for part in entry:
                names = PLACEHOLDER.findall(str(part))
                if any(n not in arguments or arguments[n] is None for n in names):
                    ok = False
                    break
                group.append(PLACEHOLDER.sub(lambda m: str(arguments[m.group(1)]), str(part)))
            if ok:
                out.extend(group)
            continue
        names = PLACEHOLDER.findall(str(entry))
        if any(n not in arguments or arguments[n] is None for n in names):
            continue
        out.append(PLACEHOLDER.sub(lambda m: str(arguments[m.group(1)]), str(entry)))
    return out


def call(registry: Registry, client: str, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    project, tool = registry.find(client, name)
    if project is None:
        return {"text": "工具不存在: %s" % name, "is_error": True}

    runtime = registry.runtime_of(client) or "host"
    cfg = registry.runtimes.get(runtime) or {}
    script = registry.script(project, runtime)
    surface = tool.get("surface") or {}
    argv = [cfg.get("python") or sys.executable, script] + fill(surface.get("argv") or [], arguments)
    env = dict(os.environ)
    env.update(cfg.get("env") or {})
    env["PYTHONIOENCODING"] = "utf-8"

    try:
        proc = subprocess.run(argv, capture_output=True, cwd=os.path.dirname(script) or None,
                              env=env, timeout=int(tool.get("timeout_s") or 60))
    except subprocess.TimeoutExpired:
        return {"text": "超时（%ss）" % tool.get("timeout_s"), "is_error": True}
    except OSError as exc:
        return {"text": "启动失败: %s" % exc, "is_error": True}

    stdout = proc.stdout.decode("utf-8", "replace").strip()
    stderr = proc.stderr.decode("utf-8", "replace").strip()
    try:
        payload = json.loads(stdout) if stdout else None
    except ValueError:
        payload = None

    # 成败判据：payload 里有 ok 就听它的，没有才看退出码
    if isinstance(payload, dict) and "ok" in payload:
        is_error = payload.get("ok") is False
    else:
        is_error = proc.returncode != 0

    if payload is not None:
        return {"text": stdout, "is_error": is_error}
    text = stdout or ""
    if stderr:
        text += ("\n[stderr]\n" + stderr)
    if proc.returncode != 0:
        text += "\n[exit_code] %s" % proc.returncode
    return {"text": text.strip() or "(无输出)", "is_error": is_error}


# ------------------------------------------------------------------ 协议

def respond(req_id, result=None, error=None) -> str:
    msg: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    return json.dumps(msg, ensure_ascii=False)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--client", default="claude-code")
    parser.add_argument("--registry", default=DEFAULT_REGISTRY)
    args = parser.parse_args()

    try:
        registry = Registry.load(args.registry)
    except (OSError, ValueError) as exc:
        sys.stderr.write("注册表加载失败: %s\n" % exc)
        return 2

    initialized = False
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            sys.stdout.write(respond(None, error={"code": -32700, "message": "parse error"}) + "\n")
            sys.stdout.flush()
            continue

        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}

        if method and method.startswith("notifications/"):
            continue

        if method == "initialize":
            initialized = True
            out = respond(req_id, {
                "protocolVersion": SUPPORTED_PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": registry.name, "version": "0.1.0"},
            })
        elif not initialized:
            out = respond(req_id, error={"code": -32002, "message": "必须先 initialize"})
        elif method == "ping":
            out = respond(req_id, {})
        elif method == "tools/list":
            out = respond(req_id, {"tools": registry.tools(args.client)})
        elif method == "tools/call":
            result = call(registry, args.client, params.get("name", ""),
                          params.get("arguments") or {})
            out = respond(req_id, {"content": [{"type": "text", "text": result["text"]}],
                                   "isError": result["is_error"]})
        else:
            out = respond(req_id, error={"code": -32601, "message": "未知方法: %s" % method})

        sys.stdout.write(out + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
