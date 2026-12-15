# Gateway 请求队列与 SSE 转发

入站：渠道 → Gateway 内存队列 → CU → Adapter。CU 统一调度桶和维护执行状态。

Gateway 使用有界 FIFO 内存提交队列，默认最多等待 128 项、4 个提交 worker；由 GatewaySettings.queue_capacity / queue_workers 配置。队满返回 503。提交失败返回调用方，不自动重提。每次入站都入队，Gateway 不按 request_id、正文或渠道 message_id 去重。

请求、模型配置、结果、事件、游标和投递状态均不在 Gateway 持久化。不扫描历史请求、不补交、不重建回调队列；进程退出丢弃内存上下文。异步渠道回复在当前进程等待结果并发送一次，失败只记录日志。工作区文件 API 的上传/打包任务继续使用 gateway.sqlite。Agent 附件不在 Gateway 保存文件、媒体回执或发布记录。

SSE 代理 `/v1/requests/{request_id}/events/stream`，上游事件名为 `adapter.event`、`adapter.session`、`adapter.result`。Gateway 保留帧内容，通过事件边界和游标刷新当前连接的空闲计时，转发完 `adapter.result` 即关闭该连接。心跳仅保活。使用 `Last-Event-ID` 或 `after` 可向 Adapter 续传。对于 JSON 和渠道回调，Gateway 先读取一次快照。如果仍在执行，就从快照游标订阅事件，收到终态时读取最终结果。

非流式 JSON 和渠道回调从执行端读取最终结果，查询接口也直接读取上游。显式取消交给 CU。Adapter 持久化结果后通知 CU 释放桶占用。SSE 读取空闲超时由 Gateway 执行，连接结束后可以按请求 ID 续传。

两个入口分别为 `/inbound/{frontend_id}`、`/inbound-sync/{frontend_id}`，事件订阅为 `/requests/{frontend_id}/{request_id}/events`。协议详情见 [Web API](WEB_FRONTEND_SYNC_API.md)。升级前完成旧版在途任务；旧 Gateway 请求库不再导入或回放。

## 渠道适配

渠道由入口确定。`/subscribe/{frontend_id}` 使用 QXT，`/inbound`、`/inbound-sync` 和 `/requests` 使用 Web。frontend_id 选择业务运行环境。同一 frontend 可以配置 channels.web 和 channels.qxt。

```json
{
  "frontend_id": "business",
  "bucket": {},
  "channels": {
    "web": {"send_msg_url": "https://business.example/callback"},
    "qxt": {
      "app_id": "REPLACE", "app_secret": "REPLACE", "corp_id": "REPLACE",
      "access_url": "https://qxt.example/token", "send_msg_url": "https://qxt.example/send"
    }
  }
}
```

旧 provider/channel/send_msg_url 配置仍可读取。显式 channels 存在时，以该配置为准。旧 QXT frontend 同时支持 Web 同步查询和请求，Web 异步回调需要单独配置。

ChannelParser 提供 parse_inbound、parse_outbound、publish_attachment 三个抽象接口。Web 出站支持 JSON、异步回调和 SSE Response，QXT 等待最终结果后发送正文。QXT 验证回调不创建执行请求。

GatewayContext 由服务端生成，包含 channel、mode、reply_target。CU 在请求记录中原样保存，不将其传给 Adapter。执行协议继续使用 Submit、EventFrame 和 Result。Web stream 参数仅控制返回方式，新执行请求不携带 stream。业务 metadata 中的 provider/frontend_id/reply_target 不控制路由，对外响应中的保留字段由 Gateway 填写。

SSE 经 Web 解析器输出，保留 Adapter 帧内容与游标。查询和续传不会修改原请求的投递渠道，也不会重复触发渠道回复。历史请求从原 metadata 读取投递上下文。

附件由渠道解析器直接发布。Web 返回对象 URL，QXT 在发布接口中上传并立即发送，返回 delivered=true。Gateway 不保存附件回执。Adapter 保存成功回执并直接返回工具，在最终 Result.attachments 中汇总，以保持 Web 响应兼容。QXT 最终回复只发送正文。详见 ATTACHMENT_UPLOAD_API.md。
