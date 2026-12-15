# formal：正式环境部署

本目录对应 `opencode-sv-formal`，Gateway 对外端口 **30080**。Gateway 与 CU 共用一个单副本 Pod；bucket 由 CU 按请求自动创建；asset-sync 是必需的同步组件。

| 参数 | 值 |
| --- | --- |
| NFS 服务端 | 192.168.199.166（zcaj-166） |
| NFS 客户端 | 192.168.199.168（anquanzhouqi-168） |
| 两节点目录 | `/data/mnt/opencode-sv-formal` |
| 节点标签 | `opencode-sv-formal=true` |
| PV | hostPath，无 nodeAffinity；168 需预先将 NFS 挂到同名目录 |
| state | 当前也共享到 NFS；SQLite WAL 跨节点风险见环境文档 |

| 操作 | 文档 |
| --- | --- |
| NFS、节点、目录、配置与凭据 | [环境准备：正式环境](../../../docs/DEPLOYMENT_ENVIRONMENT.md#3-正式-nfs-环境) |
| 构建、两节点镜像导入、文件安装 | [镜像与文件准备](../../../docs/DEPLOYMENT_IMAGES.md) |
| 启动、端口、状态与日志 | [服务部署与运维](../../../docs/DEPLOYMENT_OPERATIONS.md) |
| 手动同步、定时开关、同步日志 | [同步操作](../../../docs/DEPLOYMENT_OPERATIONS.md#6-手动与定时同步) |
| 业务 MCP、自建 MinIO | [可选服务部署与运维](../../../docs/DEPLOYMENT_OPTIONAL_SERVICES.md) |
| 更新、验收、卸载 | [部署文档导航](../../../docs/DEPLOYMENT_MANUAL.md) |

| 文件 | 用途 |
| --- | --- |
| `k8s/storage.yaml` | namespace、四个 hostPath PV、四个静态绑定 PVC |
| `k8s/backend.yaml` | RBAC、Gateway/CU Deployment、内部 CU Service 和外部 Gateway Service |
| `common/frontends.json.sample` | 总表样板，填写实际凭据后放到 `common/frontends.json` |
| `k8s/asset-sync.yaml` | 必需的 Skill/MCP 同步 CronJob；首次验证后启用，每天 03:00 Asia/Shanghai |
| `k8s/publication-cleanup.yaml` | 每 5 分钟扫描一次异常残留的附件快照，覆盖已缩容的桶 |

单节点示例使用 [reference](../reference/README.md)，不要混用两套清单。
