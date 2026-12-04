# Agent 协议能力清单

本次以基线提交 `454ba1b1` 的实际调用为准。CU 以 Pod 为单位调度桶，Pod 入口启动 Adapter，Adapter 启动并管理 Agent 子进程。CU 保留全部桶调度与 Kubernetes 生命周期职责。

| 现有调用/依赖 | 标准能力 | 实现位置 |
| --- | --- | --- |
| `OpenCode.ready`，原生版本/数据库迁移检查 | health、capabilities | Adapter / driver |
| `session/create_session`、managed owner、location | sessions ensure/get，统一 owner/workspace/title | driver |
| `prompt`、inbox ID、409 回读 | requests submit；稳定请求 ID 和幂等重试 | Adapter / driver |
| inbox 删除、interrupt/wait、子会话 | requests cancel；请求及其子执行停止 | driver |
| 全局 SSE、message 分页、快照补偿 | 请求事件分页/SSE；稳定游标和完整输出 | driver 投影、Adapter 持久化 |
| `legacy_events.py` | 固定 OpenCode 1.x 兼容事件 profile | Adapter 协议、OpenCode driver |
| idle、下一条输入边界、后台 jobs | 请求终态及 runtime busy | driver |
| 原生标题、正文、token usage | request snapshot / session snapshot | driver |
| session tree export/import/readback/delete | 不透明会话快照；导入验证后清理源 | CU 编排、driver 执行 |
| frontend 配置、请求模型引用、skills/MCP | 通用资源配置与请求模型；引擎配置私有 | Adapter / driver |
| 插件权限、工作区、子代理上下文继承 | 受信执行上下文与能力声明 | driver/plugin |
| 插件直接上传 Gateway | artifacts API；转换执行上下文后上传 Gateway | Adapter |
| `opencode serve`、OPENCODE_*、原生探针 | Pod 的 Adapter 入口、通用探针、内部子进程 | Adapter / driver |
| asset-sync 写原生 mcp.servers | 发布通用 resources 文件，Adapter 应用 | asset-sync / Adapter |

Gateway 不解释原生消息或原生完成条件。CU 不解析后端历史载荷。两者只依赖 `agent_backend.protocol` 和 `agent_backend.adapter_client`。具体驱动只在 Adapter 的注册入口加载。

跨引擎历史恢复必须检查快照格式能力；统一协议不承诺不同引擎原生历史可以互相导入。新驱动必须实现必需能力；不支持的可选能力返回 `CAPABILITY_UNSUPPORTED`，不得静默丢弃。

跨驱动协议一致性测试、分层回归矩阵和新后端接入步骤见 [Adapter 测试体系](ADAPTER_TESTING.md)。同一契约套件同时运行于独立参考 Driver 和 OpenCode Driver 的模拟传输，真实引擎另由 Linux live 测试验证。
