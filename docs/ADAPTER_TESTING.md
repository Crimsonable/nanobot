# Adapter 测试体系与新 Agent 验收

本体系以 `AgentDriver` 与 Protocol 1.0 为边界。新增后端时，共用 HTTP、持久化和业务断言，只在 Harness 中适配原生输入和输出。测试不访问外部模型、不需要 API key；live 测试也使用本地确定性的模型 HTTP 服务。

## 分层与运行入口

先安装 Python 3.12+ 和 Node 22+ 依赖。旧的事件兼容测试、报告和发布测试也需要 Node，因此全量 Python 回归前应完成插件安装与构建。

```bash
python -m pip install -e '.[test]'
npm ci --prefix opencode_plugin
npm run build --prefix opencode_plugin
npm run typecheck --prefix opencode_plugin

# 默认离线回归；不会启动真实 Agent，也不访问 Kubernetes / 对象存储
python -m pytest tests -m 'not live' -q -rs
npm test --prefix opencode_plugin

# 按层定位问题
python -m pytest tests -m architecture -q
python -m pytest tests -m protocol -q
python -m pytest tests -m recovery -q
python -m pytest tests -m business -q
python -m pytest tests -m driver -q

# 同一套验收断言，默认运行全部 Harness
python -m pytest tests -m conformance -q
python -m pytest tests -m conformance --agent-backend=opencode -q
python -m pytest tests -m conformance --agent-backend=reference -q
```

`--agent-backend` 可重复；未知名称会报错，不会静默回退。该选项只选择 `driver_harness` 参数，不会替换其他 OpenCode 专项测试的后端。marker 在 `tests/conftest.py` 中统一归类，新增文件可显式声明 `pytestmark`；严格 marker 检查防止拼写错误导致漏跑。

Windows 可执行跨后端契约、恢复和多数业务测试；工作区安全操作、POSIX 文件行为与 live 用例需要 Linux。`-rs` 会显示跳过原因，跳过不能视为通过。

## 覆盖矩阵

下列路径均相对 `tests/`。每行是稳定的验收域，新增功能应在对应域补充场景与反例。

| 验收域 | 功能与故障场景 | 主要测试位置 |
| --- | --- | --- |
| A01 依赖边界 | 共享包不依赖业务/Driver；Gateway 与 CU 不互相引用；Adapter 核心不引用具体引擎；阻断所有具体 Driver 后服务仍可导入 | `architecture/test_boundaries.py` |
| A02 Driver 注册 | 工厂与延迟加载、重复注册、未知后端、六项必需能力必须为布尔真值 | `backend/test_driver_registry.py` |
| A03 部署边界 | 单 Pod 入口、通用健康探针、源码挂载隔离、已安装共享包、配置归属与权限挂载 | `backend/test_adapter_packaging.py`, `test_entrypoints.py`, `test_k8s_storage.py`, `test_individual_mounts.py`, `test_frontend_*.py` |
| P01 公开协议 | 冻结 Schema 与模型同步、嵌套 message/part Schema、未知事件/缺字段/控制帧错配、MCP transport、快照 checksum 与不透明 payload | `protocol/test_wire_schema.py`, `backend/test_removed_contracts.py` |
| P02 HTTP 边界 | 16 类路由鉴权前置、frontend/user/identity/chat/workspace 隔离、individual owner、缺失请求、游标非法值、后端错误映射与脱敏 | `backend/test_adapter_http_contract.py` |
| P03 模型与资源 | 单请求模型加密存储与幂等冲突、密钥不出现在记录/响应/事件、拒绝沿用 CU 本地引用、配置覆盖与重启恢复 | `backend/test_adapter_http_contract.py`, `test_request_model.py` |
| C01 通用 Driver 契约 | 健康/能力、会话幂等、12 路并发重试、内容冲突、用量与标题、终态不可逆、单个 step 不代表完成、内部工作 busy | `backend/test_driver_conformance.py` |
| C02 取消与迁移 | 入队前/后取消与超时、下一请求仍可执行、不透明历史导入读回、重复导入/删除、目标保留历史、忙会话/异构格式拒绝 | `backend/test_driver_conformance.py` |
| C03 事件消费 | 稳定连续游标、终态事件唯一、嵌套公开 Schema 校验、SSE 字节内容、Last-Event-ID 优先、终态后空续传 | `backend/test_driver_conformance.py` |
| R01 执行恢复 | 后端已接受但响应丢失、相同 checkpoint 重试；已确认入队不重执行；取消意图落盘后失败重启；未入队过期不调用引擎 | `backend/test_adapter_recovery.py` |
| R02 事件原子性 | 事件/终态写入后故障回滚 checkpoint、标题、去重和结果；重启只回放一次；去重按请求隔离；600 事件分页无丢失 | `backend/test_adapter_recovery.py` |
| R03 Worker 生命周期 | 并发 poll/cancel 唯一终态、启动只恢复未终态、configure 先于 start、关闭取消 task 并释放 writer、暂时不可用自动重试 | `backend/test_adapter_recovery.py` |
| B01 跨后端业务 | Gateway→CU→Adapter 完成/失败/取消、入站幂等、可信路由覆盖伪造 metadata、CU 释放容量、Gateway 不保存请求、跨 frontend 查询拒绝 | `backend/test_adapter_business.py` |
| B02 调度与会话 | pool/individual、容量与并发、原桶亲和、失桶、Kubernetes 冲突、休眠恢复、模式切换、迁移失败恢复/源变更不删除 | `backend/test_bucket_*.py`, `test_control.py`, `test_session_migration.py` |
| B03 附件 | Adapter 流式转发与凭据、幂等合并、纯附件结果、取消不交付、root/终态/超时/大小/ID 校验、callback token 权限 | `backend/test_adapter_artifacts.py` |
| B04 渠道与流 | Gateway 原样代理 SSE、断开释放 upstream、Web/QXT上传投递、异步结果、标题延迟、订阅失败日志与取消传播 | `backend/test_gateway*.py`, `test_channel_delivery.py`, `test_session_title.py`, 顶层 `test_gateway*.py` |
| B05 工作区与资产 | 工作区鉴权、隔离、软/硬链接、原子提交、上传恢复、ZIP、权限；asset-sync 校验、回滚与多 frontend 配置 | `backend/test_workspace_api.py`, `asset_sync/test_asset_sync.py` |
| B06 挂载文件并发 | 慢工作区不阻塞其他用户、登记冲突复查、重复取消时的写入顺序、模型密钥并发创建、资源刷新互斥 | `backend/test_file_io.py` |
| D01 OpenCode 执行 | 子 agent 输出作为事件且不计入根回复/用量、下一输入边界、后台任务延迟完成、断线以完整 part 补齐而不伪造 delta | `backend/test_opencode_driver_contract.py` |
| D02 原生进程与资源 | 仅监听回环、隔离 bucket token 与 callback token、启动前插件/权限检查、MCP 配置转换与删除、私有配置不被改写、SSE 多行解析 | `backend/test_opencode_driver_contract.py` |
| D03 兼容投影/权限 | 文本/推理/tool/permission/question/compaction 投影、工具身份、分步用量、原生入队冲突与取消范围、模型上下文继承和 shell 文件权限 | `backend/test_legacy_events.py`, `test_native_reply.py`, `test_native_http.py`, `opencode_plugin/test.mjs` |
| D04 增量处理 | 根会话与子会话增量和完整投影一致、提交失败重试、事件溢出、重连、定期核对、原生历史读取次数 | `backend/test_incremental_observation.py`, `test_opencode_upgrade_live.py` |
| D05 子任务恢复 | 按请求隔离复用的子会话、25 条残留并存、静默长任务、探测失败与重新活跃、重启后唯一终态及同会话继续执行 | `backend/test_subagent_jobs.py`, `test_subagent_restart_live.py` |
| L01 真实进程 | Adapter 子进程启停、真实 HTTP/SSE、附件插件、持久化重放、原生队列/权限/子 agent、四种模型协议与请求覆盖 | `backend/test_adapter_live.py`, `test_native_buckets_live.py`, `test_request_model_live.py` |

## 增加一个 Agent 后端

1. 实现 `agent_adapter/drivers/base.py::AgentDriver`，在生产 `DRIVERS` 中注册；必需能力不得伪报。backend 私有凭据、ID、会话树内容不能上移到 CU/Gateway。
2. 在 `tests/backend/adapter_harness.py` 的 `FACTORIES` 注册独立 Harness 工厂。参照 `Harness`，把真实 Driver 接到 `create_app(..., driver=driver)`，仅替换 Driver 的原生 transport。不要替换 AdapterService、HTTP 路由或 SQLite。
3. Harness 需提供统一接口：`config/kind/driver/service/http`、AdapterClient 方法、`spec()`、`enqueue()`、`answer(rid, text, idle, error)`、`set_busy()`、`close()`。`answer` 应向模拟的原生存储/事件源输入测试轨迹，由真实 Driver 自己完成投影，不能在 Harness 中直接生成 Adapter 结果。`kind` 必须与 `FACTORIES` 键一致，迁移测试据此创建目标桶。
4. 默认完成轨迹包含标题 `Contract title`、根输入 12 / 输出 4 tokens、调用方指定的文本；`idle=False` 表示尚未结束；错误使用调用方给定信息映射成后端原生格式。相同原生入队身份重试不得重复执行。这些是可控 fixture 数据，不是生产输出约束。
5. 执行 `python -m pytest tests -m conformance --agent-backend=<name> -q`，共同契约会覆盖 Adapter HTTP 及 CU/Gateway 链路。再执行架构与完整离线回归，确保新依赖不破坏已有后端。
6. 增加引擎专项轨迹：真正的完成边界、多个工具步骤、并行子 agent、权限拒绝、取消范围、断线快照补偿、配置翻译，以及不兼容历史拒绝。可选能力支持与不支持都应有明确断言。
7. 增加 `*_live.py`，使用本地模型/原生服务验证实际进程、重启后的历史与取消清理；缺少二进制时显式 skip。不能用 ReferenceDriver 通过来声称某个新后端已通过验收。

`ReferenceDriver` 仅用于证明公共层不依赖 OpenCode，也供恢复测试注入故障；它不是可部署引擎。离线重启用例重新打开 Adapter SQLite，模拟后端仍保留已接收输入；真正的后端进程重启由 live 覆盖。已有调度和迁移故障回归仍有 OpenCode 专项假数据，跨后端通用套件不能替代它们。

## 覆盖率与 CI

```bash
python -m pytest tests -m 'not live' -q --cov --cov-branch --cov-report=term-missing --cov-report=html --cov-report=xml
python -m coverage report --include='agent_adapter/service.py,agent_adapter/journal.py,agent_adapter/server.py,agent_backend/protocol.py,agent_backend/adapter_client.py' --fail-under=90
```

完整报告覆盖 Adapter、共享协议、Gateway、CU，HTML 位于 `htmlcov/index.html`。CI 对 Adapter 服务、事件存储、HTTP、协议与客户端设置 **90%（含分支）** 总体门槛。Linux 是完整回归基准，Windows 跳过工作区用例会明显拉低全局覆盖率。

`.github/workflows/ci.yml` 自动执行离线 Python 回归、静态检查、插件构建/typecheck/Node 测试并上传 JUnit、XML、HTML 报告。手动启用 `run_live` 后，CI 校验并下载 2.5.1，验证重启后的历史恢复、会话归档跨桶导入、冷启动模型覆盖及桶进程中断后的 SSE 回放。

本地 Linux 验证：

```bash
# 先准备固定版本 OpenCode、可用的 bwrap 和已构建插件
OPENCODE_TEST_BINARY=/absolute/path/to/2.5.1/opencode python -m pytest tests -m live -q -rs
```

仍需部署验收的边界：真实 Kubernetes/NFS/对象存储故障、各渠道远端 API、真实模型行为、长时间压力与多进程崩溃，不由内存 transport 或本地模型测试替代。另两个可选 MCP 项目保留各自测试入口，不混入主 Adapter 的契约计数。

## CU 性能对比

从仓库根目录运行 `python -m scripts.benchmark_control --scheduler-only`。脚本用临时 SQLite 库分别构造 100 和 1,000 个已绑定会话，每个会话有一条 2 KiB 的未完成请求。每组判断空桶 200 次，随后对已有会话和新会话各执行 100 次预留与释放。已有会话须保留绑定，新会话未提交请求，退出后须归还容量。此项测量不含 Kubernetes、网络、模型推理或启动建索引时间。

对比版本时使用同一份脚本、Python 和 SQLite 版本。在 Linux 上分别运行以下命令，区分磁盘同步和调度本身的开销。比较各组 P50 和 P95，保留 SQLite 的 WAL 和 FULL 同步设置。

```bash
TMPDIR=/tmp python -m scripts.benchmark_control --scheduler-only
TMPDIR=/dev/shm python -m scripts.benchmark_control --scheduler-only
```

去掉 `--scheduler-only` 会用 OpenSSL 创建临时证书，向本机 HTTPS 服务连续请求 100 次，记录连接数及包含首次握手的耗时。线上用 `scripts/request_latency.py` 按冷桶、热桶分别汇总调度、首段文字和最终回复耗时。

## 调度与回放的回归约束

- `test_bucket_pool.py` 检查稳定热桶每次提交只探测一次 Deployment、Pod 端点和 Adapter 就绪状态。准备会话期间 Pod 代次变化要重新检查。提交确认丢失后须刷新原桶端点，并沿用同一输入 ID。
- CU 只在启动恢复时检查全部绑定。运行中在分配退出、请求完成或桶丢失时检查相应会话。只要存在预留、迁移或同一 frontend、用户、chat 下的未完成请求，绑定就必须保留。新增加的请求终止路径也要在同一事务内释放容量。
- CU 的 `pending_by_session` 和 `bindings_by_bucket` 索引首次打开状态库时自动创建。测试覆盖旧记录、事务回滚、查询计划和跨会话隔离。大库升级前应测量首次打开耗时和磁盘余量。
- Adapter 在同一事务内写入结果和唯一的 `adapter.result`。SSE 续传按事件序号读取，游标已到达或越过终态时返回空流。初始流仍按 `first_text_sequence` 记录首段文字。运行 `python -m pytest tests/backend/test_adapter_recovery.py tests/backend/test_control_journal.py tests/backend/test_bucket_pool.py -q` 可快速检查这些约束。

## OpenCode 流式读取对比

在具备上述 Linux 真实进程测试环境的机器上运行以下用例。本地模型每次等客户端收到上一段才输出下一段，共 12 段。用例核对公开事件顺序、最终正文，并记录每段送达时根会话消息历史接口的累计请求数。

```bash
OPENCODE_TEST_BINARY=/absolute/path/to/2.5.1/opencode python -m pytest tests/backend/test_opencode_upgrade_live.py -k streaming_native -q --log-cli-level=INFO
```

取日志中 `Native history reads at each delivered chunk` 最后一项减第一项，排除首次建会话和收尾的读取。生命周期事件及定期核对仍可能产生请求。该值用于比较原生 HTTP 调用量，端到端延迟需另行测量。
