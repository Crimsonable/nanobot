# 日志、身份与原生会话

会话输出日志由 Adapter 的 Driver 打印，链路为 `OpenCode /api/event + /api/session/{id}/message → Driver → Adapter`。普通请求和流式请求共用原生输出读取逻辑；Driver 负责原生关联，Adapter 负责持久化标准事件。

每行结构为：

```json
{"user_id":"alice","frontend_id":"web-test","chat_id":"chat","content":"回复或工具内容"}
```

frontend 的 `bucket.logging_file` 指向 session-logging.json，可配置 enabled、text、reasoning、tools、tool_arguments、tool_output、max_chars。配置在该 frontend 的 Adapter 日志器首次使用时加载，修改后重启桶 Pod。字段中的 token/password/authorization 等做脱敏，不打印整个原生 metadata。stdout 不能承诺跨崩溃恰好一次。

## 按请求查看首字和完成耗时

Gateway、CU 和 Adapter 通过 INFO 级别的 `request_timing` 日志关联同一个 `request_id`。每条记录包含 UTC Unix 毫秒时间 `at_ms` 和阶段名。首字日志只记录持久化事件序号，业务正文、模型配置和工具参数沿用各自的日志配置。

| 阶段 | 记录时刻 |
| --- | --- |
| `gateway_inbound`、`gateway_dispatch` | Gateway 接收入站请求，随后队列 worker 开始向 CU 转发 |
| `bucket_ready` | CU 取得可用桶。此次就绪检查调用了启动或恢复操作记为 `cold`，复用运行中的 Adapter 记为 `warm` |
| `adapter_accepted` | Adapter 首次持久化该请求 |
| `first_text_committed` | 根助手首个含非空白正文的事件已提交。支持实时 delta 和断线后恢复的完整正文 |
| `stream_first_text`、`stream_result` | Adapter 向 Gateway 的首次 Web 提交流开始输出对应帧。GET 回放、带游标的续传单独消费持久化事件 |
| `adapter_terminal`、`gateway_result`、`channel_delivered` | Adapter 终态提交、Gateway 取得最终结果、异步渠道投递调用成功返回 |

将相同时间窗口的三个服务日志导出为 UTF-8 文本。可从标准输入读取，也可直接传文件名。

```bash
python scripts/request_latency.py gateway.log cu.log adapter.log
```

输出按冷桶和热桶分别列出有效样本数、P50、P95，单位为毫秒。先看 `inbound_to_stream_text`，再看同组的 `placement`（含 CU 排队和桶就绪）、`admission`（含会话准备）和 `text_to_stream`。各分段独立取分位数。

重复提交的 ID 整体排除。进程在数据库提交后、日志输出前退出可能留下缺失阶段，每个区间只统计有完整起止记录的请求。纯附件回复可贡献终态样本。跨节点耗时依赖时钟同步，用户浏览器的网络传输和渲染时间需要在前端单独采集。

## ID 与存储

业务请求使用 request_id；CU 持久化业务 session_id 和 bucket_id；Driver 的私有 checkpoint 保存原生 input message_id。聊天归属键是 frontend_id + user_id + chat_id；工作区键是 frontend_id + user_id。

根会话 `metadata.managed` 保存可信 frontend_id、user_id、identity_id、chat_id。每条原生 user 输入 `metadata.managed` 保存 request_id 与 deadline_at，不把业务身份混入模型提示。子会话沿 parentID 取根身份，其 prompt hook 继承当前调用输入的请求上下文。

原生全局 SSE 提供实时事件，不提供可用的历史事件重放。Driver 断线后重新读持久化消息分页，恢复完整文本、工具结果、结束标记与用量；丢失的逐 token delta 不会被伪造为原始事件。Gateway 不持久化事件或回复，SSE 回放由上游提供。

回复以当前输入到下一条已消费原生 user 输入之间的消息为范围。无后续输入时，需核实本轮原生执行、子会话和后台任务均已结束。子会话按输入的 request_id 归属到对应的流和日志，根会话最终正文只取根回复。工具完成或 SSE 心跳无法判定请求终态。重启后的处理见[子任务归属与重启后的请求收尾](OPENCODE_BACKEND_IMPLEMENTATION.md#子任务归属与重启后的请求收尾)。

## 迁移

CU 持久化迁移步骤，通过 Adapter 的不透明 archive API 迁移根与子会话，保留原生 ID、完整消息及工具调用。目标逐个回读验证成功、源历史未变后，才按子到父顺序删除源。迁移暂存放在 CU 的 session-transfers 下，完成后清理。代码不访问原生 SQLite 表。

Adapter 持久化执行终态后通知 CU 释放占用。Gateway 的请求队列只在内存中，重启不恢复提交或回调。
