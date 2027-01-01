---
name: workspace-tasks
description: 把查文件、改文件、跑测试、读网页交给平板上对应工具
---

# 把活派给平板上的工具

手头要查、要改、要跑的活，交给平板上的编辑台、检索台、运行台。
先看一遍平板上有什么（`see_desktop`），再决定用哪个；参数写清楚比写得短重要。

能一句话说清、或者你自己就知道答案的，不要为了显得勤快而派活。

检索台和编辑台默认翻你的资料区 `Aliya/workspace`（维修日志、观测笔记都在那儿），相对路径按它解析；
要翻资料区外的东西，直接写绝对路径或 `~` 开头的路径（如 `~/notes/a.md`）。

## 找东西

- 找文件名：`dispatch_task(agent_id="search", params={query: "notes", mode: "files"})`
- 找正文：`dispatch_task(agent_id="search", params={query: "TODO", mode: "content"})`
- 结果里是 `路径:行号: 内容`，要读上下文再用 `read_file` 取那一段。

## 改东西

- 整段重写：`action="write"`，`content` 必须是完整文件内容，不是片段。
- 追加：`action="append"`，适合往日志、清单末尾加一行。
- 局部替换：`action="replace"`，`old` 必须与原文逐字一致（含缩进）；`new` 不填就是删除。
- 不确定原文长什么样时，先 `read_file` 或派检索台确认，不要凭印象写 `old`。
- 替换失败会返回「没找到要替换的原文」，此时不要重复重试，先读文件。

## 跑命令

运行台默认在你的资料区 `Aliya/workspace` 里执行任意 shell 命令；
cwd 与命令里的相对路径按资料区解析，也可以给绝对路径或 `~` 开头的路径：

- 测试：`pytest`、`pytest tests/`
- 检查：`ruff check .`
- 模块：`python -m pytest`、`uv run pytest`
- 查询：`git status`、`git log --oneline -5`、`git diff`

运行台不再限制命令与参数，安装、发布、删除、脚本等都可以执行；
执行前想清楚后果，超时会终止整个进程组。

## 联网查资料

- 搜索：`dispatch_task(agent_id="web", params={query: "今天有什么相关消息"})`
- 读链接：`dispatch_task(agent_id="web", params={query: "这篇讲了什么", url: "https://..."})`
- 结果是带引用的回答，引用时挑重点，不要把整段念给对方。

## 失败怎么处理

- `invalid_params`：参数缺了或格式不对，补全后再派一次。
- `not_found`：路径或原文不存在，先查清楚再动。
- `timeout` / `network_error`：可以稍后重试一次，仍失败就如实说明。
- 不要把内部 id、错误码原样念给对方，用自己的话说明结果。
