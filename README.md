# 抠门消费者

> 给「一次对话吃掉 30 万 token」的编码 Agent 装一个抠门的管家。

同一个任务，两个 Agent 的差别往往不在模型，在**谁先把没用的东西塞进上下文**：
一次 `ls -R`、一段 4000 行日志、第 5 次读同一个文件 —— 每一笔都记在账单上，
而账单到期那天，你看到的报错是 `429`，不是「你刚才读了太多垃圾」。

这个仓库是一套**可运行**的做法，不是文章：

- 一层注册表，把同一批工具同时喂给 Claude Code、Codex、DSH 三个客户端；
- 一个能力层（`chief`），管定时任务、判断-执行-验证、指标与上下文；
- 一条脱敏流水线，让本地小模型先动手，确定性规则做最后一道闸。

## 它解决什么

| 症状 | 真实原因 | 这里的对策 |
|---|---|---|
| 一轮跑到一半被截断 | 工具输出把上下文撑到越线 | 单次结果超 8000 字符先落盘，只回读首尾 |
| 同一个文件读了 5 次 | 没有「已经读过」的记忆 | 读同一段第 3 次直接拒 |
| 占位符参数被真跑 | 模型把 `path: "xxx"` 当真路径 | 参数形状检查，命中即拦 |
| 做完就说「已完成」 | 没有验证环节 | `verify` 判据不通过就算没做完 |
| 需求一大就崩 | 一次想吃完所有交付物 | >4000 字符先拆 3–7 条，只认领第 1 条 |
| 三个客户端各配一遍 | 工具定义分散在三个配置文件 | 一份注册表，三端读同一份 |
| 换模型后行为变差 | 上下文是按老模型调的 | 用指标和错误记录反推规则，版本化 |

## 三层结构

```
        Claude Code            Codex CLI             DSH
             │                     │                  │
             └──────────┬──────────┴──────────────────┘
                        │  MCP (stdio)
                 ┌──────▼───────┐
                 │  registry    │  一份 JSON：谁能看到哪些工具
                 │  hub.json    │  按 runtime 切 host / container 路径
                 └──────┬───────┘
                        │  argv 子进程
                 ┌──────▼───────────────────────────┐
                 │  chief 能力层（纯标准库）          │
                 │  sched   定时任务队列（共享状态）   │
                 │  jev     判断 → 执行 → 验证        │
                 │  plan    规划错误七分类            │
                 │  metrics 每个工具的上下文成本       │
                 │  ctx     反推规则 + 版本化          │
                 └──────┬───────────────────────────┘
                        │
                 state/chief/*.json(l)   一份状态，三端共见
```

关键点：**能力层是 CLI，不是常驻服务**。MCP 每次调用起一个子进程，跑完就退。
好处是没有守护进程要维护、没有端口要占、崩了不影响客户端；
代价是每次调用有几十毫秒进程启动开销 —— 用它换掉一整天的端口冲突和单点故障，值。

## 快速开始

```bash
git clone <this-repo> koumen && cd koumen

# 1. 能力层直接可用（纯标准库，Windows / Linux / macOS 都行）
python scripts/chief.py --json status
python scripts/chief.py --json sched add --title "每日体检" --in 1h --every 1d
python scripts/chief.py --json sched due

# 2. 自测：39 项断言，跑在临时目录里，不碰你的真实状态
python scripts/chief_selftest.py

# 3. 接进客户端（三选一或全上）
python mcp/install.py --client claude-code
python mcp/install.py --client codex
python mcp/install.py --client dsh

# 4. 脱敏流水线（可选，需要任意 OpenAI 兼容端点）
python redact/pipeline.py --root . --endpoint http://127.0.0.1:8000/v1 --model local-9b
```

## 工具表（17 个，刻意不更多）

工具越多，模型选错的概率越高，而选错一次的代价远大于省下的那点描述字符。
所以这里先合并再暴露：`claim/done/fail/cancel` 合并成一个 `sched_update`。

| 工具 | 什么时候用 |
|---|---|
| `chief__status` | 每轮开头看一眼：有几个到点、拒了几次、上下文第几版 |
| `chief__sched_add` / `sched_list` / `sched_due` / `sched_next` / `sched_update` | 定时任务登记、查询、认领、收尾 |
| `chief__jev_judge` | 执行**前**问一句「这步能不能做」 |
| `chief__jev_run` | 判断通过后再跑，跑完自动记账 |
| `chief__jev_verify` | 对结果下判定，判据写死，不靠感觉 |
| `chief__jev_audit` | 监管视角：拒绝率、验证通过率、被拒最多的工具 |
| `chief__plan_record` / `plan_analyze` | 把踩过的坑按七类记下来，找反复出现的那个 |
| `chief__metrics_report` / `metrics_specialize` | 每个工具「每次成功要花多少字符」，超线就特化 |
| `chief__ctx_brief` / `ctx_tune` / `ctx_apply` | 上下文规则的读取、反推、转正 |

## 三条抠门硬规矩

写在 `ctx` 的默认规则里，也是整套设计的前提：

1. **先判断再执行**。风险分 ≥ 80 的动作不做，换成可回滚的等价动作。
2. **没验证等于没做**。`verify` 不给过，就不许说完成。
3. **大输出先落盘**。超过 8000 字符只回读首尾各 1600，中间给路径让人自己去看。

这三条不是提示词技巧，是**机械约束** —— 判断和执行是两个分开的工具调用，
模型想跳过判断，就得显式地跳过一次工具调用，而不是在生成时悄悄忘掉。

## 目录

```
docs/ARCHITECTURE.md     分层、数据流、为什么这样切
docs/PITFALLS.md         踩过的坑（含「退出码 0 但整行被跳过」这类静默失败）
docs/REDACTION.md        脱敏流水线：双角色模型 + 确定性硬闸
mcp/server.py            最小 MCP stdio 服务端（无第三方依赖）
mcp/install.py           把服务端写进三家客户端的配置（幂等，先备份）
mcp/registry/hub.example.json  注册表样例
scripts/chief.py         能力层
scripts/chief_selftest.py 39 项自测
redact/pipeline.py       脱敏流水线
examples/demo.py         合成数据跑一遍 [项目代号] / [上下文参数] tune
```

## 已知边界

- `chief` 用文件锁 + 原子替换，适合单机三客户端；多机共享需要换成真正的存储。
- `jev` 的规则是正则清单，能拦住「明显要命」的动作，拦不住「看起来无害但语义错误」的动作 —— 那要靠 `verify`。
- 指标是**代理指标**：输出字符数不等于 token 数，但在同一套工具里排序足够用。
- 脱敏流水线里的本地小模型只做建议，**一票否决权在确定性扫描器**。理由见 `docs/REDACTION.md`。

## License

MIT
