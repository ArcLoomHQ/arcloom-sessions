# arcloom-sessions

通过 SQLite 为多轮对话保存消息、用户偏好、待办任务和产物引用。

**Python 3.9+** · [版本 0.1.5](pyproject.toml) · [源码](src/) · [ArcLoom 内核](https://github.com/ArcLoomHQ/arcloom) · [Apache-2.0](LICENSE)

## 安装

在 [ArcLoomHQ](https://github.com/ArcLoomHQ) 下检出以下依赖仓库，与本仓库放在同一级目录。安装命令包含下方示例和测试所需的本地组件。

[arcloom](https://github.com/ArcLoomHQ/arcloom)、[arcloom-durable](https://github.com/ArcLoomHQ/arcloom-durable)、[arcloom-artifacts](https://github.com/ArcLoomHQ/arcloom-artifacts)

激活虚拟环境，在本仓库根目录执行。

```shell
python -m pip install ../arcloom ../arcloom-durable ../arcloom-artifacts .
```

## 快速开始

显式选择允许带入会话的偏好。将以下代码保存到临时目录下的 `demo.py`，用当前环境执行 `python demo.py`。

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from arcloom_sessions import SessionStore

with TemporaryDirectory() as folder:
    store = SessionStore(Path(folder) / "chat.sqlite", tenant_id="lab", user_id="alice")
    store.remember("pickup", "east")
    _, refs = store.open("desk").context(memory_keys=("pickup",))
    print(refs["memory"]["pickup"])
```

预期输出

```text
east
```

## 使用说明

### 带版本和授权的记忆

原有 remember 与 forget 保持不变。新模块 `arcloom_sessions.memory.MemoryBook` 需要显式 consent=True 才存储，支持 expected 版本检查、临时 withhold、有效期、撤销和无原文操作记录。`MemoryBook(store, project="lab")` 可授权同租户用户读取项目资料，个人资料不能直接共享。`book.provider(keys)` 需安装上下文包，在每次读取时校验权限。删除当前值不会清理独立的旧消息、备份、摘要和第三方索引。

用 SQLite 保存多轮对话、任务与交付版本。

`SessionStore` 绑定应用确认的租户和用户。`open(name)` 打开或创建会话，`history(after=0, limit=100)` 分页回看，`pending()` 返回当前会话未处理完的请求或等待中的任务。

### 重新打开会话

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from arcloom import Profile
from arcloom.contracts import Decision, Reply
from arcloom_sessions import SessionStore, Window

class Echo:
    name = "offline@1"

    def decide(self, context):
        if context.messages:
            return Decision(Reply(context.messages[-2].content))
        return Decision(Reply("已记下"))

with TemporaryDirectory() as directory:
    path = Path(directory) / "sessions.sqlite"
    profile = Profile("echo", model=Echo())
    store = SessionStore(path, tenant_id="team", user_id="alice")
    chat = store.open("report")
    first = chat.bind(profile).send("标题用春季报告", request_id="q1")

    reopened = SessionStore(path, tenant_id="team", user_id="alice").open("report")
    agent = reopened.bind(profile, window=Window(max_turns=6, max_chars=3000))
    second = agent.send("上一轮说了什么？", request_id="q2", expected_turn=1)
    assert second.answer == "标题用春季报告"
    assert first.run_id != second.run_id
    assert agent.send("上一轮说了什么？", request_id="q2") == second
    assert reopened.fork("alternative", through=1).history() == [first]
```

默认发送最近 8 对完整的用户和助手消息，正文累计最多 6000 个字符。`Window` 另给辅助资料分配 3000 个 JSON 字符。上限按字符计，当前请求、续办输入、工具说明和任务内观察单独处理。完整历史按需分页或通过 `history(contains="标题")` 检索。

- 会话摘要由应用调用 `chat.summarize(through=12, text=...)` 明确写入，只覆盖已提交的轮次。摘要装得下时，只选取覆盖点之后的原始消息。写摘要不会删除原始记录。
- `store.remember("pickup", "东馆")` 保存本用户明确给出的偏好。只向绑定了 `memory_keys=("pickup",)` 的会话提供。`store.forget("pickup")` 让后续新轮次停止读取该键。历史发言和已保留的请求快照有各自的生命周期。
- `SessionStore(..., artifacts=...)` 接收同一身份的 ArtifactStore。`send(..., attachments=(ref,))` 可传入固定版本。写入工具的观察和等待阶段里的引用会随轮次保存。`chat.artifacts()` 检查当前读取权限并按文档返回最新关联的版本，模型只收到引用。实际读取由产物库完成。
- `chat.bind(profile, signals=("approve",))` 允许策略等待 `approve`。`send(..., task_id="draft")` 开始任务后，可用 `resume("draft", "approve", "同意", request_id="q3")` 继续。策略通过 `session.event["payload"]["text"]` 读到本次确认。模型从 `context.references["session"]["continuation"]` 读取本次输入，原始任务继续保留。恢复沿用任务及预算，每次执行有独立运行 ID。`agent.replay("draft", callback)` 可读回所有尝试的 Trace。
- `chat.fork("alternative", through=5)` 复制指定轮次之前及该轮的记录和版本引用。运行中的任务、待确认任务和检查点归原会话所有。偏好属于用户，可由不同分支各自选择。
- 同一会话串行接收新的消息，可同时保留多个已暂停的任务。`expected_turn` 保护过期客户端。请求 ID 在会话内唯一，同一 ID 配不同输入抛出 `Conflict`。同一请求在工作进程中断后可用 `agent.retry(request_id)` 恢复。`Busy` 表示已有保留、租约或重试等待，修复死信原因后调用 `retry(request_id, redrive=True)`。修改工作流语义时更新 `version`。

### 命令行

`Window` 先选择会话快照。若 Profile 指定 `context_policy`，宿主在模型调用前再检查全部输入。策略可提供 `validate_session(session)` 校验检索源、产物库和当前身份是否匹配。策略名称参与重试校验，改变配置的语义时同步调整版本。

安装对应的 `arcloom-cli` 和所需的领域包后，在同一目录运行以下命令。不同进程通过 SQLite 恢复消息。演示模型只在明确追问时取回历史单号。

```shell
python -m arcloom_cli "Where is ORD-1001?" --session desk --user-id alice --request-id q1
python -m arcloom_cli "What about that order?" --session desk --user-id alice --request-id q2
python -m arcloom_sessions --user-id alice list
python -m arcloom_sessions --user-id alice history desk --after 0 --limit 10
python -m arcloom_sessions --user-id alice pending desk
python -m arcloom_sessions --user-id alice fork desk draft --through 1
```

默认路径为 `results/sessions.sqlite`。请由应用根据认证身份绑定租户和用户。SQLite 文件包含原始请求、回复、任务进度与用户选择的偏好，直接文件访问由宿主控制。运行事件单独保存，可按任务与运行编号定位。

### 跨任务偏好

[馆藏示例](examples/reading_room.py)使用明确保存的取书偏好来选择实际检索的分馆。甲的另一场对话沿用东馆，乙需要补充分馆。改为西馆后能查到另一条证据，删除偏好后会再次追问。

```shell
python examples/reading_room.py alice first --remember 东馆
python examples/reading_room.py alice next
python examples/reading_room.py bob first
python examples/reading_room.py alice next --remember 西馆
python examples/reading_room.py alice next --forget
```

### 并发摘要与删除范围

`session.summarize(through, text, expected=0)` 从第一个修订开始。以后用 `summaries()` 中最新的 `accepted` 或 `cleared` 编号作为 `expected`，并发落后的草稿标成 `conflict`，保留来源轮次供人工合并。没有删除历史时，旧调用仍可省略 `expected`。

`book.erase(key, expected=version)` 删除一个记忆值并返回保留原因。仅在用户明确选择后传 `clear_summaries=True`，这会在同一事务中清除该用户所有会话和分支的摘要及冲突草稿。清除后必须刷新修订号，旧稿不能重新保存。对话原文、单独维护的偏好表、其他用户的副本和外部备份仍各自保留，删除摘要不会删除原始轮次。

## 测试与验证

在仓库根目录运行[测试用例](tests/)。

```shell
python -m unittest discover -s tests -v
```

上面的快速示例和回归测试不需要远程模型凭据。提交问题时请附上 Python 版本、最小输入和预期结果，并删去本地凭据与用户数据。

## 许可证

本项目采用 [Apache License 2.0](LICENSE)，SPDX 标识为 `Apache-2.0`。
