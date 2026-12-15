# 附件发布链路

Gateway 根据入口确定请求渠道，将可信投递上下文随 CU 请求记录保存。附件接口按该请求的渠道选择解析器，不能由上传参数更改渠道或收件人。

模型调用 `publish_attachment({files: [{path, filename?}]})`。插件通过原生会话/消息 metadata 确定用户、请求与截止时间，验证目录范围，并使用 `snapshot.py` 创建受控文件快照、校验大小和 SHA-256。

每批文件使用独立的快照目录。插件核对完全部回执后立即删除整个目录，上传出错或取消时也执行清理。Office 直传在读取并编码文件后即删除目录。清理失败只记录告警，已投递的附件不会因清理失败而重新发送。工作区原文件保留。

进程中断遗留的快照由 `publication-cleanup` 每 5 分钟扫描一次。扫描与创建快照共用桶内配额锁，遇到正在复制的桶会跳过。未提交清单的副本可直接回收，已提交的副本保留至请求截止时间，未指定截止时间时默认保留 10 分钟。过期标记损坏时按目录修改时间保留 10 分钟。

插件调用同 Pod 的 Adapter。

```http
POST /v1/requests/{request_id}/artifacts/{attachment_id}?filename=report.pdf&content_type=application/pdf&sha256=...
Authorization: Bearer <Adapter callback token>
x-root-session-id: <native root session>
Content-Type: application/octet-stream

<文件字节>
```

Adapter 校验请求、根会话和状态，并携带桶 token 转交 Gateway。Gateway 再校验归属、文件大小和摘要，通过统一 `ChannelParser.publish_attachment` 接口处理。

| 渠道 | 发布操作 | 回执 |
| --- | --- | --- |
| Web | 上传 frontend 的 MinIO attachment_storage | 通用附件信息及 url、object_key、storage |
| QXT | 调用媒体上传 API，随后调用消息 API 向原收件人发送附件 | 通用附件信息及 delivered=true |

QXT 上传和消息发送都成功才返回成功回执。media_id 只在本次调用内使用，不返回 Adapter，不保存在 Gateway。文件可能先于最终正文到达。最终回复阶段只发送正文，不重复发送附件。

Gateway 不保存附件文件、媒体回执或发布记录，只在本次请求内处理文件字节。Adapter 在请求记录的 artifacts 中保存成功回执，并将相同结果直接返回发布工具。回执只含附件描述和渠道返回值，不保存文件内容或存储凭据。

工具核对附件 ID、文件名、大小和摘要后，将结果返回 Agent。全部附件 delivered=true 时工具返回 delivered，Web 上传返回 queued_for_reply 及 URL。插件不另写 result.json 回执缓存。

请求完成时，Adapter 将登记的回执汇总到 Result.attachments，同时写入最终快照和 adapter.result 事件。Web 同步 JSON、查询、SSE 终态和异步回调均保留原有附件列表。纯附件且正文为空的 EMPTY_RESULT 按成功处理。取消结果不携带附件，失败结果存在附件时标记 partial。

上传前后均检查请求状态。已经发送的 QXT 文件无法因随后发生的取消而撤回。QXT 最终正文发送时忽略附件列表，避免重复发送已交付的文件。

同一 attachment_id 在结果列表中只登记一次。再次调用上传接口仍会执行渠道发布，保存回执仅用于最终结果汇总，不提供跨服务严格一次投递或重启补发。

Web MinIO 配置位于 frontend.attachment_storage。public_base_url 生成公开地址，否则返回签名地址。只有 Gateway 读取存储凭据。

入站附件使用 URL 或文件引用。Gateway/CU 不预下载。插件只发布当前用户 workspace 中允许访问的文件。
