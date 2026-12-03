# 日志、身份与原生会话

Gateway 仅记录请求转发和传输错误，不再解析 SSE 来生成会话内容日志。`bucket.logging_file` 保留配置兼容性，Gateway 不读取它。执行记录由 OpenCode Server 管理。

## ID 与存储

业务请求使用 request_id；CU 持久化其原生 session_id、input message_id、directory 和 bucket_id。聊天归属键是 frontend_id + user_id + chat_id；工作区键是 frontend_id + user_id。

根会话 `metadata.managed` 保存可信 frontend_id、user_id、identity_id、chat_id。每条原生 user 输入 `metadata.managed` 保存 request_id 与 deadline_at，不把业务身份混入模型提示。子会话沿 parentID 取根身份，其 prompt hook 继承当前调用输入的请求上下文。

Gateway 直接代理原生会话 `/api/experimental/session/{sessionID}/log`，`after` 与 `follow` 由 OpenCode 处理；不订阅桶级全局事件流，不做事件格式转换或本地回放。非流式 JSON/渠道回调从原生消息读取正文与用量。

回复以当前输入到下一条已消费原生 user 输入之间的消息为范围。无后续输入时，还需原生 idle、整棵会话树和后台任务清空。根会话的 JSON 回复不使用子会话正文。原生 SSE 的范围遵循会话 log 接口。工具完成不代表请求完成。

## 迁移

CU 持久化迁移步骤，通过原生 export/import API 迁移根与子会话，保留原生 ID、完整消息及工具调用。目标逐个回读验证成功、源历史未变后，才按子到父顺序删除源。迁移暂存放在 CU 的 session-transfers 下，完成后清理。代码不访问原生 SQLite 表。

CU 自行观察执行终态，空闲回收不等待 Gateway 或客户端确认。Gateway 的请求队列只在内存中，重启不恢复提交或回调。
