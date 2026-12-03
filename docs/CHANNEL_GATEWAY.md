# Gateway 请求队列与 SSE 转发

入站：渠道 → Gateway 内存队列 → CU → OpenCode Server。CU 统一调度桶和维护执行状态。

Gateway 使用有界 FIFO 内存提交队列，默认最多等待 128 项、4 个提交 worker；由 GatewaySettings.queue_capacity / queue_workers 配置。队满返回 503。提交失败返回调用方，不自动重提。每次入站都入队，Gateway 不按 request_id、正文或渠道 message_id 去重。

请求、模型配置、结果、事件、游标和投递状态均不在 Gateway 持久化。不扫描历史请求、不补交、不重建回调队列；进程退出丢弃内存上下文。异步渠道回复在当前进程等待结果并发送一次，失败只记录日志。文件 API 的上传/打包任务及附件上传凭据记录继续使用 gateway.sqlite，与 Agent 请求队列无关。

SSE 直接代理 `/api/experimental/session/{sessionID}/log`。Gateway 不解析或修改任何 SSE 帧，不添加 gateway.* 事件，不保存重放日志。使用 `after`（会话 aggregate sequence）和 `follow=true/false`，由 OpenCode 回放并续接实时事件。`Last-Event-ID` 头会原样转交，但本版本原生 log 接口以 `after` 为续传参数。流按会话组织，可含此前请求的历史；`follow=true` 时持续打开，前端按原生完成事件关闭连接。

非流式 JSON 和渠道回调从执行端读取最终结果；查询接口也直接读取上游。取消交给 CU。CU 自行观察终态，桶占用只取决于执行、迁移和内部任务，不再等待 Gateway collected 确认。外部客户端是否在线不影响执行完成后的空闲回收。

两个入口分别为 `/inbound/{frontend_id}`、`/inbound-sync/{frontend_id}`，事件订阅为 `/requests/{frontend_id}/{request_id}/events`。协议详情见 [Web API](WEB_FRONTEND_SYNC_API.md)。升级前完成旧版在途任务；旧 Gateway 请求库不再导入或回放。
