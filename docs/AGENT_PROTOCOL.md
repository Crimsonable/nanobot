# Agent Adapter Protocol 1.0

规范源为 `agent_backend/protocol.py`。随版本发布的 [请求/快照 Schema](protocol/agent-v1.schema.json) 和 [事件 Schema](protocol/opencode-v1-events.schema.json) 可直接用于其他 Agent 的实现；message/part 使用冻结的 OpenCode V1 结构，运行时不依赖 OpenCode SDK。生成命令为 `python -m scripts.export_agent_schema` 和 `node opencode_plugin/export-profile.mjs`。

## 部署与职责

CU 以 Pod 为单位调度桶；Pod 入口 `python -m agent_adapter`。Adapter 管理所选 Agent 子进程并只对外暴露自己的 HTTP 端口。引擎监听回环地址。CU 创建、唤醒、分配、回收整个桶，不管理引擎原生会话/事件。Gateway 通过 Adapter 收集输出。

## 身份和传输

路径前缀 `/v1`；内部调用使用 `Authorization: Bearer <bucket token>`。所有用户操作校验桶 frontend、individual owner 和 workspace。请求 ID 是幂等键：相同 ID/内容返回已有记录；不同内容返回 409。后端原生 ID 和凭据不出现在公开请求记录中。

## HTTP 能力

| 方法/路径 | 含义 |
| --- | --- |
| GET /v1/health | 协议版本、就绪状态；引擎未就绪返回 503 |
| GET /v1/capabilities | 后端支持的能力和固定事件 profile |
| GET /v1/status | busy、待处理请求；用于回收检查 |
| PUT /v1/sessions/{id} | 幂等创建/恢复；owner、workspace |
| GET /v1/sessions/{id} | 标准会话快照 id/owner/workspace/title |
| POST /v1/sessions/{id}/export | 会话树不透明快照，必须 idle |
| POST /v1/sessions/{id}/import | 导入并回读验证；重复导入幂等 |
| POST /v1/sessions/{id}/verify | 验证现有历史与快照一致 |
| POST /v1/sessions/{id}/delete | 验证快照后删除会话树；重复执行可恢复 |
| PUT /v1/requests/{id} | 持久化 Submit，含可选 model_config |
| GET /v1/requests/{id} | 请求状态、结果、标题、最后事件游标 |
| POST /v1/requests/{id}/cancel | 取消本请求及其子执行；不取消之后的请求 |
| GET /v1/requests/{id}/events?after=N | 持久化事件分页，最多 256 条 |
| GET /v1/requests/{id}/events/stream | SSE；Last-Event-ID 续传 |
| PUT /v1/configuration | 应用通用 MCP/skills 资源配置 |
| POST /v1/requests/{id}/artifacts/{attachment_id} | 后端发布附件；校验上下文后流式转发 Gateway |

## 执行语义

请求先持久化后入队；未确认入队重试使用相同后端幂等 ID。状态为 queued/accepted/running/completed/failed/cancelled。终态不可反转；结果正文、用量和附件在结果快照中。原生单个 step、子会话 idle 或工具结束都不等于请求完成。

取消意图先持久化，重启后继续。CU 提交的新请求使用 `deadline_at: null` 和 `notify_control: true`。已有的数值截止时间继续生效。直接调用 Adapter 时，`notify_control` 默认为 `false`。启用通知时，Adapter 在同一事务中保存结果、`adapter.result` 和待发送的终态通知，随后用 bucket token 向 CU 的 `POST /internal/buckets/{bucket_id}/result` 报告状态。通知失败可重试，Adapter 重启后继续投递。CU 按请求 ID 幂等释放占用，启动恢复时核对遗留请求。

## 实例空闲与请求收尾

`GET /v1/status` 的 `busy` 以原生引擎状态为准：任何会话执行、任何会话 inbox 待消费输入或后台任务均表示繁忙。Adapter 只在尚未确认原生入队时额外保护投递过程。`pending_requests` 是请求账本的诊断数量，允许大于 0 且 `busy=false`，不能单独阻止回收。

CU 保护分配、迁移和提交过程；随后周期性检查 Adapter 状态。从首次观测到原生空闲开始记录 `native_idle_since`，持续空闲达到 frontend TTL 才回收。再次繁忙重置计时。回收前先禁止新分配，再检查原生状态并补收已提交的终态；缩容不清理持久化历史。

请求收尾与实例空闲分开。Adapter 最多每 10 秒重查一次原生状态，弥补通知丢失。原生已中断且没有活跃执行的步骤可恢复为 cancelled。缺少整轮结束标记时，需要原生执行静止且历史连续稳定至少 5 秒，完整回复恢复成功，未完成执行记为 `NATIVE_EXECUTION_INTERRUPTED`。输入既不在历史也不在 inbox 时记为 `NATIVE_INPUT_MISSING`。

对尚未消费的输入，Driver 优先检查 inbox，避免反复下载前一轮历史。若会话树连续两次检查均无活跃执行、子会话待处理输入或后台任务，且两次检查间隔至少 15 秒，Driver 会再次核对队首、原生消息 ID、受管 request_id 和截止时间。通过检查后，只对原队首用户消息发起 `PATCH delivery=steer` 唤醒执行。此操作保留消息 ID，不重新提交 prompt。唤醒后仍未消费时，至少等待 60 秒再开始下一次空闲检查。日志关键字为 `woke queued native input`。

## 事件 profile：opencode-v1

保留当前项目对外 `{id,type,properties}` 事件对象及 `message.updated`、`message.part.updated`、`message.part.delta`、`session.status`、permission/question 等语义。具体支持事件和字段以随代码发布的事件 Schema 为准；不宣称实现全部 OpenCode API。

SSE `event: adapter.event` 的 data 直接为该对象，传输 `id` 为 Adapter 的请求内单调整数游标；对象 id 是事件去重身份，二者不能混用。Adapter 控制帧为 `adapter.session` 和 `adapter.result`。Gateway 经 Web 渠道解析器逐字节转发 Adapter SSE（包含这些控制帧），不增加 gateway.* 包装，也不保存自己的事件日志或游标。所有现有事件类型与 delta 均保留，不增加展示筛选或增量合并。升级时 Adapter 将历史事件的旧外层名称改为 `adapter.event`，事件内容、对象 ID 和续传序号保持不变。

每个请求、message、part、tool 的身份在重放中稳定。去重、投影 checkpoint、事件序号在同一事务提交。重复传输不重复追加 delta。断线丢失的原生 token delta 不伪造；通过完整 part 更新补齐。最后的 result 是快照，不能追加为另一段正文。

已发事件日志是输出快照与重放的共同来源。请求查询只读已提交记录，不访问驱动补取展示字段，也不产生事件。Driver 的 Observation 只提供 checkpoint、标准 events 和执行 result，不单独提供标题。会话资源变化（包括恢复时取得的完整会话信息）统一作为标准事件输出；`adapter.session` 是主会话事件的兼容通知，查询响应的 `session_title` 从该事件读取，不另存标题缓存或增加标题等待逻辑。

## 会话迁移

快照包含 format/version/session_id/owner/digest/payload。payload 是驱动私有数据，CU 只持久化和转交。CU 锁住业务会话并保留源/目标桶，先导出、导入验证，再验证并删除源。失败保持迁移步骤以便重试。不同格式返回 409，不进行有损隐式转换。

## 配置

通用资源为 `mcp_servers`（name -> transport/url）和 `skills` 路径。asset-sync 原子发布 frontend 的 agent-resources.json，桶启动及运行期间由 Adapter 调用同一配置应用逻辑；休眠桶启动后读取最新资源。底层原生配置由驱动私有 options 指定，CU/Gateway 不读取其内容。单请求模型通过标准 model_config 传入，Adapter 加密保存并由驱动映射给执行上下文，不进入事件。

## 错误与能力

错误体为 `{error:{code,message,retryable}}`。400 无效输入，401 桶鉴权失败，403 归属不符，404 不存在，409 幂等冲突/忙/快照不兼容，413 附件过大，503 后端未就绪或暂不可用。必需能力为 sessions、requests、cancel、snapshots、events、recovery；可选能力显式声明。驱动不能通过空结果伪装成功。

## 事件字段与消费规则

| type | properties 必需内容 | 更新方式 |
| --- | --- | --- |
| message.updated | info（id/sessionID/role/time 及对应角色字段） | 用 info 替换该 message 的快照 |
| message.part.updated | part（id/sessionID/messageID/type 及对应 part 字段） | 用 part 替换快照；text/reasoning 是完整正文 |
| message.part.delta | sessionID/messageID/partID/field/delta | 对已有 part 的 field 追加一次 delta |
| session.status | sessionID/status（idle/busy/retry） | 会话状态，不能单独判定业务请求结束 |
| session.idle / session.compacted | sessionID | 会话通知 |
| session.error | sessionID/error（name/data） | 错误通知；最终状态仍由请求快照确定 |
| session.created / updated / deleted | info | 原有会话通知格式 |
| permission.asked / replied | 原有 permission 请求/回执属性 | 保留事件；本版无业务交互回复 API |
| question.asked / replied / rejected | 原有 questions/answers/requestID 等属性 | 保留事件；本版无业务交互回复 API |

OpenCode 2.3.2 的 `question` 从工具开始运行时计时。同一会话有后续用户消息入队时，Adapter 关闭当前提问，让新消息按原有顺序执行一次。原请求被中断时返回 `cancelled`。普通消息不会作为表单答案提交。若等待满 60 秒仍无新消息，Adapter 关闭表单并告知模型用户未回答，让原请求继续，不代选答案。权限确认和其他工具不使用此计时规则。

示例（相同 part 先增量，再收到完整快照时应替换，不能把全文再次追加）：

```json
{"id":"e1","type":"message.part.delta","properties":{"sessionID":"ses_a","messageID":"msg_a","partID":"prt_a","field":"text","delta":"好"}}
```

未映射的原生事件不透传为新的事件类型。事件对象 id 在请求内稳定；SSE id 由 Adapter 管理，Gateway 原样转发，续传由 Adapter 处理。结果快照中的 `usage` 仅统计根会话本请求步骤，子会话仍作为事件输出。升级 profile 需明确版本，禁止改变现有字段含义。

新请求的渠道和返回方式保留在 Gateway/CU 投递上下文，不进入 Submit。Submit.stream 仅为历史兼容保留。Attachment.delivered=true 表示附件已由渠道发布接口发送，回执中不包含 QXT media_id。该字段为可选的向后兼容扩展。

附件发布接口校验并转发到 Gateway。Adapter 将成功回执保存到当前请求的 artifacts 中，并直接返回给工具。请求完成时将回执汇总至最终快照和 adapter.result 的 attachments。Gateway 不另存回执，QXT 的 delivered 回执不触发再次发送。
