# 踩过的坑

每一条都配了「怎么发现的」，因为**这些坑的共同点是：不报错**。

## 1. 规则匹配不上，是最安静的一种失效

```python
args = {"argv": ["rm", "-rf", "/"]}
json.dumps(args)   # '{"argv": ["rm", "-rf", "/"]}'
# 正则 r"\brm\s+-rf\s+(/|~)" 匹配不到 —— 中间隔着引号、逗号、空格
```

结果：危险命令被判定为 `allow, risk 0`，日志干干净净，一切「正常运行」。

**改法**是把参数结构**摊平**成一段纯文本再匹配：

```python
def _flatten(value, parts):
    if isinstance(value, str):
        parts.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            _flatten(v, parts)
    elif isinstance(value, (list, tuple)):
        parts.append(" ".join(x for x in value if isinstance(x, str)))
```

顺带一个教训：**任何规则都要有「已知应当命中」的测试用例**。
自测里 `递归删根 deny` 这条断言，就是为了让这类失效无法静默通过。

## 2. 退出码 0 不代表生效

配置合并工具「包名不符就跳过」时通常只打一行日志、退出码仍然是 0：

```
patch: name mismatch "llm-xxx" != "llm-yyy", skipping
```

于是你以为装上了，跑了一整天，直到发现行为没变。

**判据要读到 stderr**：把「出现 skipping / mismatch / ignored」判为失败，
而不是只看 `$?`。

## 3. 配置里的列表被写成字符串，整个进程起不来

```
- insert: task-guard          # 错：这是字符串
- insert:                     # 对：这是列表
    - id: task-guard
```

前者会让读配置的代码 `patch.insert?.forEach is not a function`，
而且报错位置离真正写错的地方很远。

**改法**：部署脚本里加一条形状断言，在构建阶段就炸，而不是等运行时。

## 4. 用时间差算间隔，会少一秒

```python
interval = int((parse_time("1d") - now()).total_seconds())   # 86399
```

两次取时间之间跨了零点几秒。差一秒不算错，但「同一天」的判定会在某次运行里漂移。

**改法**：间隔直接从单位解析（`parse_duration("1d") == 86400`），不要减。

## 5. Windows 控制台默认 GBK，中文 JSON 出去就乱码

客户端的 stdio 按 UTF-8 解码，服务端按 `gbk` 编码 —— 一遇中文直接炸在解析上。

**改法**：入口第一件事把三个标准流 reconfigure 成 UTF-8：

```python
for stream in (sys.stdout, sys.stderr, sys.stdin):
    stream.reconfigure(encoding="utf-8", errors="replace")
```

## 6. 状态目录的属主和进程属主不是一个人

容器里用 root 建的 `state/` 目录，服务以普通用户跑 → 写不进去，
而报错往往被上层吞成「工具调用失败」。

**改法**：启动时先试写一次探针文件；写不进去就换到 fallback 目录，
并把实际使用的目录打进状态接口，让人一眼看到落在哪。

## 7. 验证失败却返回退出码 0

`verify` 的 payload 是 `{"ok": false}`，但进程退出码是 0。
MCP 这一层能靠 `ok` 字段纠正，但人在 shell 里跑就完全看不出失败。

**改法**：CLI 的「结论是否定」必须映射成非零退出码。两边都对齐。

## 8. 落盘和裁剪的顺序反了

先裁剪再落盘，等于把「完整的原文在哪」这条线索也裁掉了 ——
模型拿着首尾两段，不知道自己漏了什么，也不会去读那个文件。

**改法**：先写文件拿到路径，再裁剪，并**把路径写进裁剪后的内容里**。

## 9. 三个客户端各配一份，规则必然漂移

不是「可能」，是「必然」：人改了一份，忘了另外两份，而且没有任何东西会提醒。

**改法**：一份注册表 + 一个能力层。客户端配置里只留一行「怎么启动这个服务」，
规则和状态都在能力层里，改一次三端同时生效。

## 10. 自测只测函数，测不到真正的故障

`import chief` 然后调函数，测的是函数行为；
真实故障绝大多数出在**函数之外**：argv 拼错、编码错、退出码错、子进程起不来。

**改法**：自测用 `subprocess` 起真实子进程、走真实 argv、断言真实退出码。
代价是慢一点（39 项约 20 秒），换来的是「测到的是接口，不是实现」。
