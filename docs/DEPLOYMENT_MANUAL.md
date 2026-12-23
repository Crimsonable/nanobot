# 部署文档导航

> 从直连 OpenCode 版本升级时，先按 [Adapter 升级说明](AGENT_ADAPTER_UPGRADE.md) 排空请求、迁移配置和检查状态。

命令适用于 **Linux x86_64 + Bash**。按需阅读下表，不必顺着执行维护或卸载操作。

| 要做什么 | 文档 |
| --- | --- |
| 主服务与必需的 asset-sync：组件、端口、启动、状态与日志、手动同步 | [主服务部署与运维](DEPLOYMENT_OPERATIONS.md) |
| 业务 MCP、自建 MinIO：镜像、配置、部署与运维 | [可选服务部署与运维](DEPLOYMENT_OPTIONAL_SERVICES.md) |
| 机器依赖、节点标签、本地盘 / NFS、目录、配置与凭据 | [环境准备](DEPLOYMENT_ENVIRONMENT.md) |
| 构建 / 导入镜像、交付源码、安装 OpenCode 与配置文件 | [镜像与文件准备](DEPLOYMENT_IMAGES.md) |
| 更新服务、配置细节、同步规则、业务验收、卸载 | 本文下方专题 |
| 请求字段、流式响应、查询与取消 | [Web API](WEB_FRONTEND_SYNC_API.md) |
| 日志字段与会话记录 | [会话日志说明](SESSION_LOGGING.md) |

**首次部署：环境准备 → 镜像与文件准备 → 服务部署与运维 → 业务验收。**

| 环境 | 清单 | namespace | Gateway 对外端口 |
| --- | --- | --- | --- |
| 正式 NFS 双节点 | `deploy/environments/formal/k8s` | `opencode-sv-formal` | **30080** |
| 单节点示例（本地盘 / NFS） | `deploy/environments/reference/k8s` | `opencode-sv` | **30081** |

## 更新服务

先按[运维文档](DEPLOYMENT_OPERATIONS.md#1-选择环境)设置 `NS`、`MANIFEST_DIR`。需重启时先停止提交并等待任务结束；备份 state 必须停止全部写入者，复制整个目录，保留其中 request-models 的密钥与加密文件。

| 改动 | 操作 |
| --- | --- |
| Python 业务源码 | 重新打源码包，解包到 source，恢复权限并重启受影响服务；旧文件按版本差异清理 |
| 插件 | `npm ci --prefix opencode_plugin`、`npm run build --prefix opencode_plugin`；同步 dist、package.json、snapshot.py，重启桶 |
| `frontends.json` | 修改实际 common，总表更新后重启 Gateway/CU；影响桶模板的字段另按下方命令更新 |
| 公共 skills / 模板 | 更新 `common/<frontend>/app`；涉及启动配置时重启相关桶 |
| `opencode-server.json` | 原子替换配置文件，由 OpenCode 热加载；跨节点 NFS 需现场验证 |
| `user-permissions.yaml` | 更新对应 config，处理已有任务后重启该 frontend 的桶；individual 挂载变更需更新桶模板 |
| Python / 系统依赖 | 重建镜像，使用新标签，导入所有目标节点，更新清单与实际总表 |
| bucket 镜像 / 挂载 / 启动参数 | 重新生成已有 Deployment；单纯 rollout restart 不更新 Pod 模板 |
| OpenCode 二进制 | 按[安装命令](DEPLOYMENT_IMAGES.md#4-安装源码程序和配置)使用 `.new` + rename 替换，再重启桶 |
| asset-sync 代码 | 更新 source/asset_sync，下一次 Job 加载；SDK/依赖变化时重建 Gateway/CU 共用镜像 |

更新或回滚单节点 `opencode-sv` 的 `common/frontends.json` 时，在存储机上将同目录的待发布文件设为 `10001:10001`、`0600`，以同步任务的身份执行 `setpriv --reuid=10001 --regid=10001 --clear-groups python3 -m json.tool "$staged" >/dev/null`，成功后再原子替换。root 创建的临时文件即使复制了原文件的权限位，也可能仍归 root，导致下一次资产同步无法读取。

更新已有 bucket：在装有项目 Python 依赖和 kubectl 的管理环境，从新版源码根目录执行。`ACTUAL_CONFIG` 使用实际总表，存放在受限位置。

```bash
export ACTUAL_CONFIG=/absolute/path/to/current/frontends.json
umask 077
python3 -m scripts.render_bucket_updates --config "$ACTUAL_CONFIG" > /tmp/opencode-bucket-updates.yaml
kubectl diff -f /tmp/opencode-bucket-updates.yaml
# 生成成功且确认差异后才应用；diff 返回 1 表示存在差异
kubectl apply -f /tmp/opencode-bucket-updates.yaml
kubectl apply -f "$MANIFEST_DIR/backend.yaml"
```

工具保留副本数和桶的 Adapter 认证信息。修改 pool / individual 的路由、迁移与恢复规则见[桶模式说明](OPENCODE_BACKEND_IMPLEMENTATION.md#桶模式与按需切换)。

## 配置热加载与请求模型

直接更新实际 `common/<frontend_id>/config/opencode-server.json`，建议先写临时文件再原子 rename。Adapter 检测该文件并原子更新 Driver 的有效配置，OpenCode 监听有效配置，现有进程和会话继续运行，下一轮提交读取更新后的默认模型。无需调用 CU 或重启 bucket。

后端通过 `OPENCODE_CONFIG` 传递真实路径，不把配置全文固定在环境变量。旧 reset API 和回退机制已删除。配置语法和字段采用 2.x；排查失败时检查 OpenCode 自身日志和当前有效配置。

该 frontend 配置提供公共默认值。bucket 保留 `OPENCODE_CONFIG_PROJECT_DISABLE=true`，不自动加载用户目录中的 `opencode.json(c)` 或 `.opencode` 配置。模型覆盖通过 Gateway 请求的 `model_config` 提供，避免修改进程公共配置或会话默认模型。

要加载用户工作区的技能，在每个 frontend 的 `opencode-server.json` 的 `skills` 中显式加入相对路径 `.agents/skills`，保留公共 skills 路径。相对路径按会话的 `location.directory` 解析，例如 `/mnt/env/workspaces/<frontend_id>/<user_id>/.agents/skills/<name>/SKILL.md`。仓库示例已加入该项；现有部署也需要同步更新对应配置文件。

此热加载只覆盖 OpenCode 管理的配置/插件/技能注册表。修改 frontend 总表、用户权限、日志配置、Python 代码或升级二进制时，仍需按相应服务的部署流程处理。

OpenCode、原生配置和插件使用仓库固定的同一版本。CU 等待 Adapter 和其 Agent 就绪后才接单，后端不访问原生内部表。

### 请求级模型配置

前端先确认供应商配置，然后把完整模型配置随 Gateway 入站请求发送：

```json
{
  "request_id": "request-001",
  "user_id": "alice",
  "chat_id": "chat-001",
  "content": "分析当前项目",
  "model_config": {
    "provider": "openai-compatible",
    "baseURL": "https://model.example.com/v1",
    "apiKey": "YOUR_REQUEST_API_KEY",
    "model": "your-model",
    "name": "Example model",
    "contextWindow": 32768,
    "maxOutputTokens": 8192,
    "reasoningEffort": "high",
    "inputModalities": ["text", "image"],
    "outputModalities": ["text"]
  }
}
```

`model_config` 可省略或为 `null`，此时沿用 frontend 的公共模型/provider 配置。提供时必须包含 `provider`、`baseURL`、`apiKey`、`model`，不把不完整配置与公共凭证混用。`contextWindow` 和 `maxOutputTokens` 可省略，默认分别为 32768、8192；输出上限不能大于上下文窗口。应由前端按实际模型能力填写。

`name`、`reasoningEffort`、`inputModalities`、`outputModalities` 都是可选的平铺字段。省略时使用模型 ID 作为显示名，不指定推理强度，并声明支持文本和图片输入、文本输出。完整取值见[同步接口的请求级模型配置](WEB_FRONTEND_SYNC_API.md#请求级模型配置)。

`provider` 表示接口协议，支持 `openai-compatible`（Chat Completions）、`openai`（Responses）、`anthropic`（Messages）、`google`（Gemini）。它不是公共配置里的 provider ID，也不是可任意指定的 npm 包名。`baseURL` 为包含所需版本前缀的 HTTP(S) 基地址，不包含具体生成端点、鉴权查询参数或用户名密码。前端无需提前在 OpenCode 公共配置中登记请求模型名；公共默认模型仍需正确配置。

Gateway → CU → bucket 传递请求配置。插件按原生已投递输入选择模型，并在最终 HTTP 请求中应用该条请求的地址和凭证；同一会话的排队输入不会提前修改正在执行的模型。子代理继承父请求配置，标题、压缩及生成请求也使用其当前请求配置。不带覆盖的下一条输入恢复公共默认值。相同 `request_id` 的重试必须携带相同模型配置（包括 key），否则返回 409。

Gateway 仅在内存中转交模型配置；为支持执行恢复，CU 和目标 bucket 将模型配置加密保存在各自 `state_root/request-models/`，原生消息与业务记录只保存引用，不写入明文 key。此目录包含 `.key` 和加密文件，需要一并持久化和备份；丢失时请求失败，不回退到其他用户的配置。目录/文件在 Linux 下分别使用 0700/0600 权限；该加密不替代对运行时存储的访问控制。

参考环境使用 2.5.1 引擎和对应的 `opencode_plugin`。升级前在桶停写时备份 runtime，保留旧引擎与插件，以便需要时恢复同一版本的数据库。已有 bucket 若曾移除 `OPENCODE_CONFIG_PROJECT_DISABLE`，需按[更新服务](#更新服务)中的命令更新 Deployment 模板并重建 Pod，以恢复该启动环境项。

## 应用同步规则

手动触发、定时开关、日志命令统一见[同步操作](DEPLOYMENT_OPERATIONS.md#6-手动与定时同步)。

| 项目 | 当前行为 |
| --- | --- |
| 接收方 | `asset_sync` 必须为布尔值，缺省 false；所有开启的 frontend 接收同一资产列表 |
| Skill 发现 | `ZhichengPublicClient.list_skills()`；按 repository_id 查询版本，取 published 中 created_at 最新版本 |
| Skill 下载 | 以 version_name 读取完整文件清单；按原始字节 SHA-256 比较，只下载变化文件并校验 |
| 文件范围 | 不按文件名 / 后缀过滤，包括 .pyc、__pycache__、.DS_Store、.git；删除该 Skill 目录中远端清单已不存在的文件 |
| MCP 发现 | `list_apps(kind="mcp")` + GET `/asset/api/v1/catalog/apps/{id}`；不是 SDK get_app 的 admin 路由 |
| MCP 转换 | HTTP/SSE → `{"type":"remote","url":endpoint,"oauth":false}`；忽略 mcp_config.auth，不写鉴权头，覆盖同名管理节点的旧鉴权 |
| MCP 保留项 | 未知传输报错并保留原配置；保留其他配置节点，相同内容不改 mtime；平台 API 仍使用 ZHICHENG_TOKEN |
| 写入位置 | 按 bucket.common_root 与 bucket.adapter.resources_file 定位；缺省 `common/<frontend>/{app/skills,config/agent-resources.json}` |
| 并发与恢复 | 每个 frontend 文件锁；独立临时下载目录；发布中断可恢复临时旧目录 |
| 平台异常 | 请求失败、超时、返回数据或下载内容无效时记录 warning，保留旧资产；发现列表失败跳过本轮，单项失败继续其他资产和 frontend，下一次任务重试 |
| 退出码 | 只有平台异常时返回 0（Job Complete）；本地文件、配置、依赖或程序错误仍返回非零；Complete 不代表所有资产均已更新，需结合 warning 日志验收 |
| 关闭 / 下架 | 关闭开关只影响后续任务；资产从平台列表移除后，已安装资产保留 |
| 离线检查 | `python -m asset_sync --check-config --frontends /mnt/common/frontends.json` |
| 预览 / 限定 | 运行环境具备 SDK、凭据和挂载时，添加 `--dry-run` 仅比较；`--frontend <id>` 仅同步一个已开启的 frontend |

不要在受同步管理的 Skill 目录保留本地编辑。平台真实鉴权和跨节点热加载需在部署环境验证。

## 业务验收

先在[运维文档](DEPLOYMENT_OPERATIONS.md#1-选择环境)设置 `GATEWAY_URL`；`FRONTEND` 填实际注册的 Web frontend（正式样板可用 web-main，单节点示例用 web-test）。

```bash
export FRONTEND=web-main
export REQUEST_ID="deploy-smoke-$(date +%Y%m%d%H%M%S)"
curl -i -sS --max-time 660 -X POST "$GATEWAY_URL/inbound-sync/$FRONTEND" \
  -H 'Content-Type: application/json' \
  -d "{\"user_id\":\"deploy-smoke\",\"chat_id\":\"$REQUEST_ID\",\"request_id\":\"$REQUEST_ID\",\"content\":\"请记住测试代号蓝鲸472，并只回复已记住。\"}"
curl -i -sS "$GATEWAY_URL/requests/$FRONTEND/$REQUEST_ID"
```

| 验收项 | 操作 / 通过标准 |
| --- | --- |
| 必需的 asset-sync | 首次同步 Job 为 Complete、目标 frontend 获得资产、CronJob 为 SUSPEND=False |
| 同步请求 | HTTP 200 且 status=completed；首次请求自动建桶，有模型回复 |
| 会话 | 保持 user_id/chat_id，换 request_id 询问代号，应回答蓝鲸472；换 chat_id 开始新会话 |
| 请求转发 | Gateway 每次调用均入内存队列；执行编号冲突由 CU/执行端拒绝，业务去重由前端负责 |
| 异步回调 | 配置 send_msg_url 后调用 `/inbound/<frontend>`；检查回调方收到回复，无 Gateway 投递状态库 |
| 取消 | 先提交耗时请求，再 POST `/requests/<frontend>/<request_id>/cancel`，查询终态 cancelled |
| 出站附件 | 让模型生成文件并调用 publish_attachment；attachments.url 可下载且内容正确 |
| 入站附件 | 使用可访问 URL 构造 attachments，再让模型读取；桶需能访问该地址 |
| pool 隔离 | 使用真实 shell 验证用户目录权限、bwrap 与命令取消 |

完整请求示例见 [Web API](WEB_FRONTEND_SYNC_API.md)。同步不发回调；异步回调仅在当前进程发送一次，不持久化、不恢复。Gateway 重启丢失内存队列；已提交执行的状态仍由 CU 管理。

开发回归在独立环境运行：`python -m pytest tests -q`、`npm test --prefix opencode_plugin`。Linux 可追加 `OPENCODE_TEST_BINARY="$PWD/vendor/opencode" python -m pytest tests -q`；真实渠道、模型和 MinIO 另做现场验收。

## 卸载与保留数据重装

仅在明确卸载时执行；先[停服](DEPLOYMENT_OPERATIONS.md#7-更新停服与恢复)、暂停同步并完成备份。删除 namespace 会删除其全部服务和 PVC；Retain PV 不删除磁盘文件，独立 MinIO 不受影响。

| 步骤 | 命令 |
| --- | --- |
| 删除所选 namespace | `kubectl delete namespace "$NS" --ignore-not-found --wait=true --timeout=180s` |
| 正式环境：namespace 删除后清理本项目 PV 对象 | `kubectl delete pv opencode-formal-source-pv opencode-formal-common-pv opencode-formal-data-pv opencode-formal-state-pv --ignore-not-found` |
| 单节点示例：namespace 删除后清理本项目 PV 对象 | `kubectl delete pv opencode-data-pv-local opencode-source-pv-local opencode-common-pv-local opencode-state-pv-local opencode-data-pv-nfs opencode-source-pv-nfs opencode-common-pv-nfs --ignore-not-found` |
| 重装 | 按[启动步骤](DEPLOYMENT_OPERATIONS.md#3-启动命令)恢复 storage/backend、同步 Secret 和 asset-sync，并验证同步与定时；扩展服务按[独立文档](DEPLOYMENT_OPTIONAL_SERVICES.md)恢复 |

仅执行对应环境的 PV 清理行。删除超时先检查 Pod/PVC 和事件，不直接强删 finalizer。旧 Retain PV 的 claimRef 可能使重建 PVC 无法绑定，因此重装需重建本项目 PV 对象。保留 state 即保留请求与会话；切换存储还需迁移 source/common/data 并验证权限。
