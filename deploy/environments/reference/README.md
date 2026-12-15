# reference：参考环境部署

本目录对应 `opencode-sv`，Gateway 对外端口 **30081**；Gateway 与 CU 共用一个单副本 Pod。source/common/data 可选本地盘或 NFS，state 和 OpenCode 程序固定放在唯一运行节点本地。

| 操作 | 文档 |
| --- | --- |
| 节点、目录、存储与配置 | [环境准备：单节点示例](../../../docs/DEPLOYMENT_ENVIRONMENT.md#4-单节点示例环境) |
| 构建、打包、导入、安装文件 | [镜像与文件准备](../../../docs/DEPLOYMENT_IMAGES.md) |
| 组件端口、启动、状态、日志 | [服务部署与运维](../../../docs/DEPLOYMENT_OPERATIONS.md)（选择单节点参数） |
| 必需的 asset-sync 清单适配 | [单节点同步清单](../../../docs/DEPLOYMENT_ENVIRONMENT.md#单节点同步清单) |
| 业务 MCP、自建 MinIO | [可选服务部署与运维](../../../docs/DEPLOYMENT_OPTIONAL_SERVICES.md) |
| 更新、验收、卸载 | [部署文档导航](../../../docs/DEPLOYMENT_MANUAL.md) |

| 清单 | 用途 |
| --- | --- |
| `k8s/storage.yaml` | namespace、local/NFS PV、四个 PVC；首次绑定前选存储 |
| `k8s/backend.yaml` | RBAC、Gateway/CU Deployment、两个 Service |
| `k8s/publication-cleanup.yaml` | 每 5 分钟扫描一次异常残留的附件快照，覆盖已缩容的桶 |
| `k8s/engineering-scene-mcp.yaml` | 可选工程场景 MCP，NodePort 30087 |
| `k8s/hazard-expert-mcp.yaml` | 可选隐患分析入口，NodePort 30088 |

正式双节点 NFS 环境使用 [formal](../formal/README.md)，namespace、存储和端口不同。

配置模板位于 [common/](common/)，其中 `frontends.json` 与 `web-test/` 共同组成初始化样例。必需的同步任务清单见 [asset-sync.yaml](k8s/asset-sync.yaml)。
