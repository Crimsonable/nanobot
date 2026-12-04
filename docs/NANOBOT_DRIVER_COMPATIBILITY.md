# HKUDS/nanobot 后端兼容性评估

日期：2026-12-03。基线：本地 `codex/opencode-backend-adapter@e3ecbf5f`（检查时工作树干净），对照 `codex/opencode-backend`；上游 [HKUDS/nanobot@7e0e494](https://github.com/HKUDS/nanobot/tree/7e0e49414e95dd74659acb5201ed17fe1e4d3da3)。以下为源码评估，不是运行验收。

## 结论

可以接入为第二个 Agent 引擎，基础链路不用改前端、Gateway 或 CU 的协议。但不能仅转发上游聊天接口，也不能用 SDK 的内存执行句柄冒充当前驱动具备的恢复、隔离和迁移语义。保留 `AgentDriver`、Adapter /v1、opencode-v1 与现有工作区和桶调度；新增 Nanobot Driver。优先做隔离的 individual 试点；同一账号多聊天可并发，仍需验证不会串上下文。暂不纳入共享 pool，不接管存量 OpenCode 会话。

## 功能矩阵

| 当前实现 | 上游能力与适配工作 |
| --- | --- |
| Gateway 内存提交队列、原样代理 SSE；CU 管 K8s、pool/individual 路由、工作区和回收；Adapter 管鉴权、请求日记和分页/续传 | 这些层应复用，不另建 Gateway、SSE 日记或桶调度器。驱动需报告正确的 ready/busy；不能只看 HTTP 进程存在或 UI idle。文件 API 仍归现有工作区层。 |
| 标准会话、owner/workspace/title、消息与附件 | SDK 支持 session_key、持久化、标题读取和本地 media。Driver 管业务 ID 到 session key 的映射和可信 owner/workspace；入站附件沿现有安全链路下载/暂存后传本地路径；不要直接接收前端工作目录。验证空会话 ensure、标题生命周期和各附件类型，不承诺原生 OpenCode 历史可读。 |
| 根请求结果，文本/思考增量、工具 part、子会话事件、用量和 SSE 回放 | SDK 有 text/reasoning/tool 及结果/usage。投影为冻结的 opencode-v1 类型，给 message/part/tool 稳定 ID；由 Adapter 负责游标与回放。子代理要用运行事件和父子关联补映射，不是 SDK stream 直接等价。完整 part 覆盖而非再 append；根结果不得混入子代理输出。SDK 的 run.completed 是调用返回，要同时判断结果里的 error/stop_reason 并确认业务终态，不据此盲报成功。provider 不提供的用量字段不得臆造。 |
| 稳定 inbox ID，重试幂等、崩溃恢复 | SDK 有同会话串行化；run_streamed 用内存队列/Task，未提供调用方指定的持久去重请求 ID。Adapter 幂等不等于引擎幂等。明确引擎侧接受、执行、结果确认和历史回读契约；单纯写一条 running 记录也不能解决外部副作用的提交窗口。未知是否执行过时应核对/显式失败，不自动重跑非幂等工具；有副作用的工具另需自己的幂等键。 |
| 精确取消待执行/运行中的指定输入，保留部分输出，子执行停止，下一条不受影响 | SDK RunStream.cancel() 取消 asyncio Task；上游另外有子任务/会话取消。Driver 要落实指定请求的排队剔除、子任务归属、shell 清理、取消/完成竞态和 busy 回收屏障，不能拿整会话取消替代单请求取消。 |
| 父子会话树 export/import/verify/delete；同引擎跨桶；异引擎不混 | SDK 有单会话 export/restore/delete、会话存储有父子索引。实现版本化 Nanobot archive，覆盖继续对话必要的状态、父子引用和回读校验，恢复冲突不删源；按协议拒绝 opencode-2.3.2 快照。存量若要切换可另立“只迁移可显示历史”的项目，不把原生 tool/continuation 状态转成假可恢复。 |
| frontend 资源、MCP/Skills 更新、逐请求指定模型 | 上游具备 MCP/Skills、MCP reload 和 per-run model/model_preset。现协议还带 provider/baseURL/API key 等，须映射请求级 runtime，不修改共享配置或对其他请求串用密钥；四类 provider 逐一跑契约测试。Skills 根目录、资源热更与休眠启动需验证一致。 |
| 受信身份、用户工具开关、pool 文件范围与 shell 隔离、子代理继承 | 上游有 workspace scope、执行沙箱、工具策略；不能直接等价当前策略文件、公共目录与每次工具调用的权限检查。SDK 的 attributes 是调用附加数据，不是可信授权。individual 仍需保持 Pod 挂载、工作区读写/只读/无权、私有配置不泄露；pool 另测跨用户根目录、符号/硬链接、文件读写、shell 网络和子代理继承。不能靠 restrict_to_workspace 一项放行共享桶。 |
| publish_attachment 快照、授权、网关/渠道交付 | 上游带附件/媒体能力不是本地业务协议。保留 artifacts API，Nanobot 注册发布工具并复用等价快照、配额和授权，route 从可信请求上下文取得；不让模型传收件人、路径授权或存储凭据。 |
| permission/question | 本地 profile 定义了通知，但没有业务交互回复 API。上游 SDK 公开流类型不含这些事件；如果业务依赖通知，要加真实映射或明确标不支持，不新增假审批事件。 |
| Cron / Heartbeat | 上游有 Cron、session delivery；本分支 Driver 合同没有定时调度或主动发送端点。默认不要让两个引擎或每个桶重复启动调度；如要保留其能力，单独定义唤醒、归属、离线投递和重复交付规则。 |

## 设计与验收顺序

1. **接入草案**：注册 `nanobot`，固定依赖上游 SHA，与本仓同名 Python 包分开安装。保留一个 Adapter Pod。若维持现有子进程边界，给 Nanobot SDK 用独立 venv/进程，通过回环传递请求和事件；不暴露上游 WebUI 作为兼容层。状态目录和凭据隔离，检查空闲回收与持久卷恢复。用确定性假模型打通 individual 的两轮对话、并发、附件和 SSE。
2. **上线门槛**：同请求同内容重试、冲突 409、写入/执行/确认各边界杀进程，验证无静默重复、无串会话；取消排队请求和运行中的父子执行，下一条正常完成；断线用 Last-Event-ID 恢复，保证无重复增量和终态不反转；验证模型配置不串请求。
3. **完整对齐**：同引擎父子树跨桶迁移，导入回读通过后才删源；测试回包丢失、源变化与格式不匹配。再开 pool，验收权限和附件后才能纳入正式流量。用相同测试参数化跑两种 Driver。注册器要求 sessions/requests/cancel/snapshots/events/recovery；试验可使用独立 harness，不能把未实现能力报为 true 或拿空实现上线。

## 证据索引

本地：`agent_adapter/drivers/base.py`、`agent_adapter/drivers/__init__.py`、`agent_adapter/service.py:81-182`、`agent_adapter/drivers/opencode/driver.py:37-41,196-339`、`docs/AGENT_PROTOCOL.md`、`docs/OPENCODE_BACKEND_IMPLEMENTATION.md`；既有契约测试在 `tests/backend/test_adapter.py`、`test_gateway_stream.py`、`test_session_migration.py`、`test_native_buckets_live.py` 与 `test_request_model_live.py`。

上游：[SDK run/stream](https://github.com/HKUDS/nanobot/blob/7e0e49414e95dd74659acb5201ed17fe1e4d3da3/nanobot/nanobot.py#L167-L300)、[流类型与结果](https://github.com/HKUDS/nanobot/blob/7e0e49414e95dd74659acb5201ed17fe1e4d3da3/nanobot/sdk/types.py#L9-L78)、[取消](https://github.com/HKUDS/nanobot/blob/7e0e49414e95dd74659acb5201ed17fe1e4d3da3/nanobot/sdk/streaming.py#L68-L98)、[会话快照](https://github.com/HKUDS/nanobot/blob/7e0e49414e95dd74659acb5201ed17fe1e4d3da3/nanobot/sdk/clients.py#L48-L91)、[工作区权限](https://github.com/HKUDS/nanobot/blob/7e0e49414e95dd74659acb5201ed17fe1e4d3da3/nanobot/security/workspace_access.py)、[子代理](https://github.com/HKUDS/nanobot/blob/7e0e49414e95dd74659acb5201ed17fe1e4d3da3/nanobot/agent/subagent.py)、[Cron](https://github.com/HKUDS/nanobot/tree/7e0e49414e95dd74659acb5201ed17fe1e4d3da3/nanobot/cron)。

本轮只做源码和已有测试用例审查，未创建会话、修改代码、实现 Driver、运行兼容测试或部署。项目未提交此评估文件。
