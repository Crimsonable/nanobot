# opencode_sv


以 Agent Adapter Protocol 1.0 为执行边界的多用户渠道服务。OpenCode Driver 固定使用 2.5.1。CU 统一调度 Pod；Pod 入口运行 Adapter，Adapter 启动、监控并关闭自己的 Agent 子进程。

```text
入站：渠道 → Gateway → CU → Adapter API → Agent Driver → Agent 子进程
回复：Agent → Driver（标准事件）→ Adapter（持久化/回放）→ Gateway → 渠道
附件：Agent 插件 → Adapter API → Gateway → 渠道上传接口 / MinIO
```

- `channel_gateway`：渠道接入、消费标准请求事件、Web SSE、附件上传和投递状态。
- `container_up`：调度桶 Pod，维护业务会话归属，通过标准 API 提交、取消和编排不透明会话快照迁移。
- `agent_backend`：共享业务模型、协议类型和 Adapter HTTP 客户端。
- `agent_adapter`：桶内 HTTP 服务、请求与事件持久化、恢复、Driver 接口及 OpenCode 实现。原生 HTTP、SSE、ID、完成判定均封装于 Driver。
- `asset_sync`：必需组件，按 frontend 的 `asset_sync` 开关，定时从智诚平台同步 skill 包与 MCP 配置；内容一致时不写文件。
- `opencode_plugin`：pool 下读取用户权限、校验文件范围并包装 bwrap；individual 下不改写 shell 命令，文件权限由挂载执行。两种模式共用请求上下文和附件发布。会话执行、排队、取消、历史存储与模型配置加载由 OpenCode 负责。
- `deploy/environments/reference/common/<frontend_id>/app/skills`：frontend 的技能与报告脚本。
- `engineering_scene_mcp`：可选的工程场景分析服务。
- `hazard_expert_mcp`：供业务客户端上传附件、调用 OpenCode 隐患分析的入口。

协议、能力和升级方式见 [Agent 协议](docs/AGENT_PROTOCOL.md)、[能力清单](docs/AGENT_CAPABILITIES.md)、[升级说明](docs/AGENT_ADAPTER_UPGRADE.md)。后续 Agent 实现相同 Driver 接口及事件 profile，CU/Gateway 无需增加原生适配代码。

## 配置

部署文件统一放在 [deploy/](deploy/README.md)，按 `formal`（正式）和 `reference`（参考）环境分类；各环境包含 `k8s/` 清单和 `common/` 配置模板。

- [CU 与 Adapter 配置](deploy/environments/reference/common/frontends.json)
- [OpenCode server](deploy/environments/reference/common/web-test/config/opencode-server.json)
- [用户权限与目录范围](deploy/environments/reference/common/web-test/config/user-permissions.yaml)
- [会话日志配置](deploy/environments/reference/common/web-test/config/session-logging.json)：按 frontend 控制思考、回复和工具日志，详见 [日志与 ID 约定](docs/SESSION_LOGGING.md)。
- [工作区文件 API](docs/WORKSPACE_API.md)：未对话用户也可访问工作区，支持目录、批量／文件夹上传、进度与重试、下载／ZIP、预览、重命名、搜索和删除；所有路由包含 frontend_id、user_id，统一使用固定 X-API-Key。

`common/frontends.json` 是统一入口总表，Gateway/CU 可同时服务多个 frontend。每个条目的渠道、回调、MinIO、bucket 配置 和闲置 TTL 仅作用于该 frontend；基础设施参数放在总表的 control 中。每个 frontend 的配置统一放在 `common/<frontend_id>/config/`：`agent-resources.json` 配置通用 MCP/skills，Driver 私有的 `opencode-server.json` 配置默认模型/provider，`user-permissions.yaml` 配置用户权限。业务资料、skills 和模板分别放在同级 `app/` 下。权限 defaults 只影响该 frontend 的用户。

Adapter 合并 frontend 的资源和 Driver 私有配置后，通过 `OPENCODE_CONFIG` 向子进程提供公共默认配置。Gateway 的 `/inbound/{frontend_id}` 和 `/inbound-sync/{frontend_id}` 支持可选的 `model_config`，由前端传入 `provider`、`baseURL`、`apiKey`、`model`，仅覆盖本条请求（包括其子代理）；未传或传 `null` 时使用公共默认配置，不继承上一条请求的模型覆盖。用户工作区的 `opencode.json(c)` / `.opencode` 配置保持禁用。公共配置通过 `skills` 显式加入 `.agents/skills`，仍会加载当前用户工作目录下的技能，见[配置说明](docs/DEPLOYMENT_MANUAL.md#配置热加载与请求模型)。

初始启动一个 Pod，包含 CU（8001）与 Gateway（8000）两个容器，固定单副本；请求到达后创建/复用所属 frontend 的 bucket，不同 frontend 不共享一个 OpenCode 进程。Gateway 入站、查询和取消不需要 API key；仍校验 frontend 已注册、请求归属和 bucket 身份映射。

每个 frontend 的 `bucket.behavior` 可设为 `pool`（默认）或 `individual`。individual 根据 frontend ID + user ID 计算固定桶 ID，同用户不同 chat 共用桶但保留独立 session。修改模式并重启 CU 后，后续请求按新模式选择目标桶；会话记录中的桶与目标不同时，复用原生迁移链路按需迁移，不批量搬迁整个 frontend。详细配置与恢复规则见 [运行说明](docs/OPENCODE_BACKEND_IMPLEMENTATION.md#桶模式与按需切换)。

安装 Python 依赖：`python -m pip install -e '.[test]'`。本地开发时修改配置中的路径与服务地址，运行需要 Linux、OpenCode 二进制和编译后的插件；pool shell 还需要 bwrap。

```bash
python -m channel_gateway --config deploy/environments/reference/common/frontends.json
python -m container_up --config deploy/environments/reference/common/frontends.json

# Kubernetes 部署下 bucket 由 CU 自动创建，不手动启动。
```

发布镜像、离线资源、权限开关、附件链路、HTTP 接口与部署细节见 [运行说明](docs/OPENCODE_BACKEND_IMPLEMENTATION.md)。

正式 NFS 环境清单在 `deploy/environments/formal/k8s/`（入口 30080），单节点示例在 `deploy/environments/reference/k8s/`（入口 30081），MinIO 在 `deploy/shared/minio/`。

| 要做的事 | 文档 |
| --- | --- |
| 主服务与必需的 asset-sync：端口、启动、日志、状态与手动同步 | [主服务部署与运维](docs/DEPLOYMENT_OPERATIONS.md) |
| 业务 MCP、自建 MinIO：镜像、配置、部署与运维 | [可选服务部署与运维](docs/DEPLOYMENT_OPTIONAL_SERVICES.md) |
| 节点、存储、网络、配置与凭据 | [环境准备](docs/DEPLOYMENT_ENVIRONMENT.md) |
| 构建 / 导入镜像、安装源码和程序 | [镜像与文件准备](docs/DEPLOYMENT_IMAGES.md) |
| 更新、配置细节、验收与卸载 | [部署文档导航](docs/DEPLOYMENT_MANUAL.md) |

主服务与 MCP 源码、opencode_plugin 放入服务器 source 目录。主服务只读挂载 /mnt/source；pool 和 individual 桶只读挂载其中的 agent_adapter 与 opencode_plugin 两个子目录，共享 agent_backend 包安装在桶镜像中。OpenCode 二进制单独放入服务器 opencode/opencode，所有桶只读使用同一份文件。更新挂载源码、插件或二进制后重启受影响服务；共享包 agent_backend 或 Python/系统依赖变化需重建桶镜像。asset-sync 同样挂载 source，复用 Gateway/CU 的 `agent-container-up` 镜像；镜像只需主服务与 bucket 两种，分别导出为独立 tar。

## 验证

分层覆盖矩阵、按后端选择测试、覆盖率门槛和新 Agent 接入步骤见 [Adapter 测试体系](docs/ADAPTER_TESTING.md)。

```bash
python -m pytest tests -q
npm ci --prefix opencode_plugin
npm run build --prefix opencode_plugin
npm test --prefix opencode_plugin
# Linux 上加入真实 OpenCode 集成测试：
OPENCODE_TEST_BINARY=/path/to/opencode python -m pytest tests -q
```

OpenCode 集成测试使用本地模拟模型服务。真实渠道和对象存储需在部署环境验证。

业务公共资料按 `common/<frontend_id>/app/` 分区。pool 用插件和 Bash 沙箱限制用户访问自己的工作区与公共 app，config 仅供服务读取。individual 通过挂载限制范围，允许读取只读 config，不包装 shell 命令。两种模式都从原 JSON/YAML 权限文件按需读取，不为每桶保存 settings/runtime 配置快照；individual 的挂载变更需重建 Pod 生效。source 只部署服务源码和插件；资料、脚本、skills 和模板统一部署到各 frontend 的 app。

用户工作空间同样按 frontend 分区，路径为 `data/workspaces/<frontend_id>/<user_id>/`；相同 user_id 在不同 frontend 下各有一份文件。bucket 仅挂载本 frontend 的工作区子树，受控文件工具和 Bash 进一步限定为当前用户自己的目录。
