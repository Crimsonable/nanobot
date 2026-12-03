# Gateway 与 Agent Adapter

入站：渠道 → Gateway → CU → Adapter API → Agent。出站：Agent → Driver → Adapter 持久化事件/快照 → Gateway → 渠道。附件：Agent 插件 → Adapter → Gateway → 渠道媒体服务或 MinIO。

Gateway 提供 QXT、飞书、Web 异步 `/inbound/{frontend_id}` 和 Web 同步 `/inbound-sync/{frontend_id}`；查询与取消使用 `/requests/{frontend_id}/{request_id}`。同步流格式见 [Web API](WEB_FRONTEND_SYNC_API.md)。渠道回复字段保持不变。

CU 仅保存业务身份、标准会话 ID、桶位置、请求状态和迁移步骤。Gateway 只消费 Adapter 标准事件与请求快照；CU 不接收文本、推理或工具输出。权限和文件快照都位于原生插件。

新会话不预设标题，由 OpenCode 异步起名。Gateway 的同步响应、请求查询和 SSE 最终结果增加 `session_title`；流式请求通过 `gateway.session` 提前推送标题。Web 异步回调在 `metadata.session_title` 中携带标题，尚未生成时为 `null`。具体等待及补取行为见 [Web API](WEB_FRONTEND_SYNC_API.md)。

## 可靠性

Gateway 入站先落库，CU 使用 request_id 向 Adapter 幂等提交。Adapter 持久化执行记录，Driver 映射原生输入 ID 并入队。Driver 重建正文、用量和 OpenCode 兼容事件；Adapter 按请求持久化并提供游标回放。Gateway 不解释原生完成条件，只转发已固定格式的事件。

最终回复先写 Gateway，再向 Adapter 和 CU 确认 collected；未确认前桶不回收。渠道投递独立记账，sending 在重启后变为 unknown，不能据此盲目重发。原生 idle、连续排队输入边界、子会话和后台任务的处理见 [实现说明](OPENCODE_BACKEND_IMPLEMENTATION.md)。

## 部署

`backend.yaml` 固定一个 Pod，包含 control（8001）和 gateway（8000），使用 Recreate 更新。分别写 `/data/control/control.sqlite` 与 `/data/gateway/gateway.sqlite`；仅 CU 挂 Kubernetes token。

Service `container-up:8000` 指向 CU，`channel-gateway:8000` 指向 Gateway。外部 NodePort 指向 Gateway。桶由 CU 动态创建，Pod 入口运行 Adapter，由它启动 Agent 子进程；Adapter 端口用于集群内 CU/Gateway 访问，原生端口仅监听回环地址，不创建公开 Service。

隐患专家 MCP 的 `CONTAINER_UP_BASE_URL` 指向 Gateway，保留调用端原有配置名。

桶记录和会话元数据仅使用当前结构。CU 不执行旧执行适配服务的数据升级；pool 与 individual 之间的切换使用正常的跨桶会话迁移。
