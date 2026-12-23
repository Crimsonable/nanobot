# Adapter 桶与 OpenCode Driver

构建脚本按 SHA-256 校验 [OpenCode 2.5.1](https://github.com/anomalyco/opencode/releases/tag/v2.5.1)。Driver 只接受 2.5.1，启动时检查原生数据库迁移状态。前端继续使用冻结的 opencode-v1 事件结构和请求级 SSE 游标。

## 进程与职责

CU 以 Pod 为单位调度桶，Pod 入口是 `python -m agent_adapter`。Adapter 启动 `opencode serve --hostname 127.0.0.1 --port 4097` 子进程，并在退出时关闭整个进程组。只有 Adapter 的 4096 端口对 Pod 网络提供服务。

CU/Gateway 使用带桶 Bearer token 的 `/v1` API；探针为 `/v1/health`。OpenCode Basic auth、版本检查及原生数据库升级探针由 Driver 管理，不暴露原生凭据给上层。详见 [Agent 协议](AGENT_PROTOCOL.md)。

## 请求、会话和排队

CU 以 frontend_id + user_id + chat_id 维护会话目录，保存原生 session ID 与当前 bucket ID。相同用户不同聊天有独立 session ID；pool 下独立占用容量，individual 下共用固定用户桶且不计算容量。文件目录仍共享该用户的 workspace。不同 frontend 不共享桶。工作目录继续是 `/mnt/env/workspaces/<frontend>/<清理后的 user_id>`，CU 检测清理后路径碰撞并拒绝不同身份共用目录。

pool 路由优先使用符合当前模式的活动绑定、未完成迁移的目标、历史会话所在共享桶。原桶有容量时继续使用，休眠时原地唤醒，正在停机时等待停机完成再唤醒。

新会话和需要另选桶的会话只考虑同 frontend 有容量的共享桶。CU 观测到原生引擎没有执行、inbox 输入和后台任务时，桶开始按该 frontend 的空闲 TTL 倒计时。Adapter 遗留请求数量不单独阻止计时。调度优先选择没有进入倒计时的桶，其中运行中的桶优先于创建中的桶，同状态下选占用会话数较少的桶。如果候选桶都在倒计时，先选剩余时间最长的桶，让更接近回收的桶继续空闲。TTL 为 0 时所有候选桶都按运行状态和占用排序。没有可用候选桶时创建新桶。

individual 固定路由到用户桶。两种模式都在源桶与目标桶不同时先迁移父子会话历史并验证，再提交新输入。

CU 通过 Adapter 创建标准 owner/workspace 会话并提交 request_id。Adapter 先持久化请求，再由 Driver 映射为原生 session 和稳定 inbox ID；未确认的提交使用相同 ID 重试。原生字段、原生队列与调用细节仅存在 Driver 中。业务 metadata 不参与身份判断。

CU 在一次分配期间保留桶的使用权，复用这次就绪检查确认的端点。跨桶迁移也复用本次已检查的源桶和目标桶端点，导入、回读及删除前的历史核对照常执行。若记录中的桶状态、端点或 Pod 代次发生变化，CU 重新检查就绪状态。提交未收到确认时，恢复流程重新检查原桶，再核对请求状态。不同提交各自检查就绪状态。

工作区创建、挂载权限读取、迁移归档读写、模型配置保存及引擎配置刷新在工作线程执行。SQLite 操作保留在服务事件循环中。工作区登记在文件操作后复查身份冲突。持锁写文件时，即使请求被取消，也会等写入结束再释放锁。

Adapter 持久化原生投影 checkpoint、标准事件和最终快照，重启后继续未完成请求。会话锁覆盖创建、迁移和提交，不覆盖整个执行期。asset-sync 写入中立资源文件，Driver 合并原生配置并原子更新其有效配置文件。

### 子任务归属与重启后的请求收尾

Adapter 重启后会继续观察历史请求。OpenCode 2.5.1 的普通 `serve` 启动路径没有注册托管服务的[重启恢复流程](https://github.com/anomalyco/opencode/blob/v2.5.1/packages/server/src/process.ts#L132-L137)。进程停机时原生执行可以[保留恢复标记和后台任务](https://github.com/anomalyco/opencode/blob/v2.5.1/packages/core/src/session/execution.ts#L174-L185)。[任务列表](https://github.com/anomalyco/opencode/blob/v2.5.1/packages/core/src/job/list.ts)同时读取持久化记录和当前进程内的任务。列表中的 `running` 需要结合当前进程的活跃会话、队列和最后进展时间核实。

Driver 按子输入的 `metadata.managed.request_id` 过滤本轮事件、日志和执行状态。复用子会话时，按每次输入划分消息，结合任务开始时间区分同一子会话的旧任务。显式取消只中断能确认属于本次请求的子会话，处理完子会话后再次检查根输入。桶回收、会话迁移和队首唤醒仍检查整个相关范围，其他请求的活动仍然有效。

Adapter 在自己启动的普通 `serve` 就绪后、恢复请求前，记下当时的 `running` 子任务。识别同一次执行使用任务 ID、父子会话 ID 和原生开始时间。只有启动时就存在的任务，或本次执行已写入 `idle` 的子任务，才进入残留检查。

1. 确认相关会话没有活跃执行，核对父子关系、子输入队列、待答表单和最近消息。重启遗留的子会话若持续返回 404，也需要走同一观察流程。
2. 至少两次检查相隔 60 秒以上，任务信息、子会话时间和最近消息持续不变，才忽略残留标记。相关执行重新活跃、产生新事件或检查失败时重新计时。提交前再次读取任务和活跃会话，发现变化就重新检查。
3. 根据持久化历史恢复结果。子任务已成功结束时保留主会话结果。若子任务中断且主会话原可判成功，返回 `failed / NATIVE_SUBAGENT_INTERRUPTED` 并保留已有正文。根输入缺失或未完成仍按原有规则返回 `NATIVE_INPUT_MISSING` 或 `NATIVE_EXECUTION_INTERRUPTED`。前端以持久化的 `adapter.result` 为终态。

60 秒只用于复核残留，不限制正常执行时长。本进程中尚未结束的子任务即使长时间没有输出也会继续等待。已有请求截止时间、用户取消和工具自身超时仍然生效。探测不会重发提示、取消原生任务或直接读写原生数据库。原生列表可能仍显示旧记录，排查时可用 Adapter 日志中的 `Ignoring inactive subagent job` 对照子会话 ID 和开始时间，并复核请求状态、SSE 终态及桶的 `busy`。升级引擎或改变启动模式时需重新验证重启恢复语义。

## 权限与 shell

插件读取 `MANAGED_BUCKET` 中的启动参数，从原生会话取身份，从当前原生输入取请求和截止时间。两种模式都在使用权限时直接读取挂载的权限文件，支持 JSON 和 YAML，defaults 与匹配 frontend/user 的 overrides 合并。individual 的 CU 也在每次生成 Deployment 时读取该文件并生成挂载；权限内容不写入桶记录或环境变量，不保留 `individual_policy` 快照。

子会话沿 parentID 继承根身份。原生 subagent 的 prompt hook 将调用者的 request_id/deadline 写入子输入 metadata；已有子会话的后续工作也获得对应新请求的上下文。

pool 文件工具检查 workspace/public_roots、符号链接、硬链接和私有配置范围；config 仅供服务加载。individual 不进行逐工具文件范围检查，config 可读且以只读挂载防止修改。两种模式仍隐藏原生会话管理工具，读取本用户的 AGENTS.md，并保留工具开关与业务上下文校验。

shell 由原生工具执行及取消。pool 插件把命令包装为 `timeout → flock → bwrap → shell`，设置私有 PID/挂载空间、清空环境、限定挂载、按策略开放网络。显式传入 `background: true` 时由原生引擎管理后台任务，命令仍受硬超时和请求截止时间限制。同会话 shell 持共享锁，可在后台任务运行时继续执行其他命令。发布文件快照持独占锁，等待 shell 退出后再复制。individual 不包装命令，原样保留原生 shell 的 command、workdir、timeout 和 background 参数。CU 负责请求截止取消。individual 附件快照不依赖 shell 锁，复制时校验文件元数据，发现并发修改即拒绝该次发布。

pool 模式下，启用智诚 Office MCP 且具备读取和上传权限的会话可在 Code Mode 中调用 `tools["zhicheng-office-mcp.office_upload_file"]({workspace_path:"相对路径"})`。插件按当前工作目录解析路径，复用工作区快照的文件类型、链接、大小和配额检查，在调用原工具时才编码文件。无需启动临时 HTTP 服务。原有文件名和 Base64 参数仍可使用。

Office 上传工具收到完整文件参数。执行完成后，插件从 Code Mode 结果的 `metadata.toolCalls[].input` 中移除 `content_base64`。Driver 在缓存实时工具事件、读取消息历史及恢复旧检查点时也剔除此字段，保留文件名、工具状态和回执。已落库的历史事件不做批量改写。

## 桶模式与按需切换

在 `frontends.json` 对应条目中配置：

```json
"bucket": {
  "behavior": "individual",
  "permissions_file": "/mnt/common/{frontend_id}/config/user-permissions.yaml"
}
```

`behavior` 只接受 `pool` / `individual`，省略时为 `pool`。individual ID 为 `opencode-user-` 加现有 `Identity.identity_id` 的前 32 个十六进制字符；摘要使用规范 JSON 编码的 frontend_id + user_id，不包含 chat_id，不依赖配置的共享池名称前缀。桶记录保存完整 owner 并校验，不用额外的用户到随机桶映射表。

修改总表后重启 CU 加载配置。切换只改变后续新请求的目标选择，已提交请求仍在原桶完成。源会话有活动工作时，CU 返回可重试的 503，Gateway 将错误交给调用方，不回退到旧模式执行。只等待该会话，不排空整个 frontend。未访问的会话保留原桶记录和历史；不能因为 frontend 改了模式就删除旧桶数据。

源桶等于目标桶则恢复原 session；不等则共用 `SessionManager.prepare/transfer` 导出、导入和验证。原生 session ID、子会话、消息及用户工作区路径保持不变。迁移中断时先恢复已经记录的目标，再按当前模式判断是否还需迁移；新输入最终只提交给当前模式的目标。

每桶只保存实际 `behavior`、owner、身份和生命周期状态，不保存 `settings` / `runtime` 配置副本。创建或恢复桶时，用当前已加载的 frontend 配置、桶自身模式和 owner 生成启动参数，并现读权限文件。frontend 总表变更仍需重启 CU 加载；已创建的桶保留自身模式。桶记录、Deployment 和插件统一使用当前结构，不补旧字段或转换旧元数据。仅切换模式时保持 workspace/state 路径不变，已有数据路径的调整仍需单独迁移。运行中端点端口直接取自实际 Pod。`render_bucket_updates` 从已有 Deployment 提取桶身份、实际模式和 owner，其他配置来自当前 frontend，挂载权限现读文件，因此运行该工具的环境必须能访问对应权限文件。

individual 不使用 `max_sessions_per_bucket`；同用户不同聊天仍可以并发。空闲 TTL 与安全停机条件共用，`instance_idle_ttl_seconds: 0` 禁止自动缩容。休眠和 Deployment 丢失后恢复同一个固定 ID 与状态目录，先确认旧实例退出。状态卷丢失导致历史找不到时显式报错，不静默创建空会话。

individual 挂载仅包括用户工作区、当前 frontend 的 app/config、当前桶状态、插件/程序以及显式公共目录。config 固定只读，不挂全局 frontends.json，不挂整个 frontend 工作区或状态卷。执行 UID/GID 为 0，取消 privileged、禁止提权、移除全部 capabilities、使用只读根文件系统；写入限定在配置为可写的卷中。

用户权限默认在 `user-permissions.yaml`，也可将 permissions_file 指向 config 目录中的 JSON 文件：`filesystem.workspace` 支持 read_write/read_only/none。none 不挂真实用户数据，仅提供只读空工作目录。permissions_file 可设 null，individual 使用默认读写个人目录。插件的工具开关每次读取文件，对后续调用生效；文件读写仍由挂载执行，更新权限文件不会自动改变运行中 Pod 的挂载。桶下次由 CU 创建/从休眠唤醒时重新生成挂载；若需立即应用挂载变更，先排空该桶再由 CU 重建 Pod。

额外公共目录可以声明为：

```json
"mounts": [
  {
    "name": "shared-docs",
    "volume": "common",
    "sub_path": "shared/docs",
    "mount_path": "/mnt/shared/docs",
    "access": "read_only"
  }
]
```

额外挂载用于 individual，来源限制在 common PVC 的 shared/ 或当前 frontend 的 app/ 子树，挂载位置限制在 /mnt/shared/ 下，不能覆盖 config、状态或其他用户目录。管理员预先准备公共目录。权限文件可用 `filesystem.mounts: {shared-docs: read_write}` 或 none 覆盖指定挂载。pool 继续使用原有 public_roots 策略；individual 不接受旧 filesystem.public_roots，须改为显式 mounts。

individual 保留 session.tools 开关，但不使用 sandbox.enabled 隔离。旧 sandbox.network=false 的 shell 级断网语义无法由原生 shell 实现，individual 拒绝该配置，不会静默忽略。请求取消、子会话上下文、附件发布和 Gateway SSE 在两种模式下共用。

## 回复与附件

OpenCode Driver 每桶共用一条原生 `/api/event` SSE，保留最近 4096 个事件。首次读取当轮历史和会话树后，Driver 记录根会话及子会话正在生成的 assistant 消息。后续连续的文本或推理增量通过消息、轮次和未结束的 part 校验后，直接生成公开事件。每个请求的内部读取位置与公开事件在同一事务提交，前端仍按原有请求级 SSE 游标续传。

连续增量处理期间，距上次核对达到 2 秒后，下次观察会重新读取原生状态。遇到相关生命周期事件、取消、事件缺口、重连、重启或无法确认归属的片段时，也会回到原生历史与会话树核对流程。终态、最终正文和用量由此确认。断线期间逐 token 增量可能丢失，Driver 从 `/api/session/{id}/message` 分页恢复已持久化的完整内容，不补造增量。

单条请求优先使用原生 idle 或明确中断结果，并核对会话树执行和后台任务。缺少结束标记时以稳定的原生静止状态补齐终态，详见 [实例空闲与请求收尾](AGENT_PROTOCOL.md#实例空闲与请求收尾)。后续尚未消费的 inbox 输入不阻止上一条请求收尾，但会阻止整个实例回收。连续排队输入可能共用一个执行结束标记，此时下一条已消费的原生 user 消息构成上一条回复的边界。OpenCode Driver 只用当前请求根会话的最终 assistant 步骤作为正文，子会话不覆盖正文。

Gateway 使用内存提交队列并逐连接转发上游 SSE，Adapter 提供重放。Adapter 经 `bucket.control_url`（默认 `http://container-up:8000`）通知 CU 执行终态。CU 依据原生状态开始空闲 TTL 倒计时，回收前再次核对并补收终态。

附件链路见 [附件 API](ATTACHMENT_UPLOAD_API.md)。`publish_attachment` 直接注册在原生工具目录，插件创建文件快照后调用 Adapter artifacts API，由 Adapter 鉴权并转发 Gateway。模型不能选择渠道、用户或存储凭据。

## 取消、截止时间与迁移

取消尚未消费的输入使用原生 inbox delete。已执行的当前输入通过原生 `interrupt → wait` 清理会话树；下一条已消费输入不被上一条请求的取消误伤。截止时间由 CU 路由同一套取消操作，pool shell 另有包装器硬超时，individual 使用原生 shell 超时语义。

会话迁移由 CU 调用原生 export/import API：确认源无活动/待消费工作，持久化导出，父会话先导入，逐个回读验证 ID、身份、目录和完整消息；再次确认源未变化后才删除源会话。HTTP 回复丢失可以重试，迁移步骤持久化在 CU。工作区保留在共享卷，不拷贝；不读写原生内部数据库表。

## 配置与验证

`frontends.json` 的条目使用 `bucket` 配置，包含原生二进制/端口/配置路径、workspace/common/state 路径、权限文件、bwrap 参数和附件限制。`gateway_url` 是 HTTP 地址。旧 runtime 配置块、RPC/health 端口、控制 WS 和 event_forwarding 配置已经移除。

```bash
python -m container_up --check-config --config deploy/environments/reference/common/frontends.json
npm ci --prefix opencode_plugin
npm run build --prefix opencode_plugin
npm run typecheck --prefix opencode_plugin
npm test --prefix opencode_plugin
python -m pytest tests -q
OPENCODE_TEST_BINARY=/opt/opencode/opencode python -m pytest tests/backend -q
```

真实执行测试使用本地确定性模型服务，不调用付费模型。Kubernetes 集群、真实渠道与对象存储仍需部署环境验收。部署与升级步骤见 [部署手册](DEPLOYMENT_MANUAL.md)。
