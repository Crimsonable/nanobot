# Adapter 升级与接入

## 部署结构

CU 调度桶 Pod。Pod 入口运行 `python -m agent_adapter`，Adapter 启动并管理 Agent 子进程。无需新增 Service、sidecar 或第二套桶调度器。默认 Adapter 监听 4096，OpenCode 子进程仅监听 127.0.0.1:4097。探针和 CU/Gateway 访问 `/v1`，使用 `ADAPTER_TOKEN`。

`Dockerfile.opencode` 同时安装 backend/toolchain 依赖及共享 `agent_backend` 包，必须重新构建镜像并使用新标签，不能只更新挂载源码。pool 和 individual 桶均只读挂载 `/mnt/source/agent_adapter`、`/mnt/source/opencode_plugin` 两个源码子目录，不挂载整个仓库。共享包更新也须重建桶镜像，保持它与 Adapter 源码版本一致。原引擎目录挂到 `/opt/agent`。现有 PVC、Kubernetes 标签、桶 ID 和 `state_root/opencode-home` 保持兼容。

`adapter.source_dirs` 声明相对 source PVC 的源码目录，默认 `["agent_adapter", "opencode_plugin"]`；必须包含 `agent_adapter`，禁止根目录、绝对路径、上级路径及重叠目录。使用其他 Driver 或自定义插件路径时同步配置插件子目录；CU 只按该通用配置生成 `subPath` 挂载，不解析 Driver 私有选项。

## 从直连版本升级

1. 暂停入站，在旧版本等待所有请求完成并被 Gateway 收集，完成未结束的会话迁移；然后停止 CU/Gateway 和桶 Pod。备份 state/common。切勿让旧服务与新 Adapter 同时写同一桶状态。
2. 在能访问状态卷的离线环境运行：

   ```bash
   python -m scripts.migrate_agent_adapter --config /mnt/common/frontends.json \
     --output /mnt/common/frontends.adapter.json \
     --control-db /data/control/control.sqlite --apply
   ```

   不带 `--apply` 只检查状态并生成配置。工具拒绝活动 writer、未完成请求和未完成迁移；不修改 Kubernetes。应用时先创建 SQLite 完整备份 `control.sqlite.before-adapter`，再移除旧路由字段，保留会话目录和原生历史。输出文件不覆盖既有文件。CU 启动也拒绝旧协议的在途请求。
3. 检查新配置，把 `bucket.opencode` 改为 `bucket.adapter`，原生参数移到 `adapter.driver_options`；`opencode_host_path` 改为 `engine_host_path`。迁移工具自动完成这些转换。若原配置未写 opencode 参数，新默认配置即可工作。自定义二进制路径需确认挂载内实际位置。
4. 将生成的总表替换为正式配置；部署新镜像、源码和插件。用 `scripts.render_bucket_updates` 生成已有桶的新 Pod 模板，检查后应用；该工具保留副本数。启动 CU/Gateway 并恢复入站。CU 唤醒历史桶时通过 Adapter 复用既有会话目录。

已有 `opencode-server.json` 继续由 OpenCode Driver 私有读取，不需要搬迁模型密钥。asset-sync 改为原子写 `agent-resources.json`；其通用 MCP 条目覆盖 Driver 私有配置的同名条目。文件不存在时使用空资源覆盖，保留私有默认值。`PUT /v1/configuration` 会持久化桶级完整覆盖，优先于资源文件，供需要直接 API 配置的调用方使用。

## 增加 Agent

实现 `agent_adapter.drivers.base.AgentDriver` 并在 `drivers` 注册表注册；配置 `adapter.backend` 选择实现。Driver 负责子进程、私有配置、原生会话/请求 ID、入队幂等、取消、完成判定、事件转换、历史读回验证和权限上下文。Adapter 统一负责 HTTP、鉴权、持久化、请求恢复、事件回放和附件转交。

所有 Driver 输出相同 `opencode-v1` 事件 profile；不能将另一 Agent 的私有对象直接传给 Gateway。具体字段及 JSON Schema 见 [协议](AGENT_PROTOCOL.md)。请求历史恢复由 `archive_formats` 声明支持的格式；跨引擎快照不兼容时明确拒绝，不能丢弃历史后继续。permission/question 目前仅保留既有事件输出，当前业务接口没有交互回复能力，本版不新增该能力。

新增 Driver 后，按 [Adapter 测试体系](ADAPTER_TESTING.md) 注册测试 Harness，运行共享一致性、架构、业务及故障恢复测试，再补齐该后端的真实进程验证。
