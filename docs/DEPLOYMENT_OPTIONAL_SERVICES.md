# 可选服务部署与运维

主服务（Gateway、CU、OpenCode bucket、**必需的 asset-sync**）见[主服务部署与运维](DEPLOYMENT_OPERATIONS.md)。本文只部署实际需要的扩展服务，命令适用于 Linux Bash，执行位置为仓库根目录。

## 1. 组件与端口

| 组件 | 用途 | 清单 namespace | 集群内端口 | 对外端口 |
| --- | --- | --- | --- | --- |
| engineering-scene-mcp | 工程场景工具 | `opencode-sv` | 8090 | NodePort **30087** |
| hazard-expert-mcp | 隐患分析业务入口 | `opencode-sv` | 8082 | NodePort **30088** |
| 自建 MinIO | 附件对象存储；已有服务可复用 | `minio` | API 9000、控制台 9001 | hostNetwork，所在节点 **9000 / 9001** |

两项 MCP 清单位于 `deploy/environments/reference/k8s/`。部署到正式环境前，复制并调整 namespace、source PVC、节点标签、Gateway 地址及 frontend ID；确认 NodePort 未被占用。以下命令按仓库原清单执行。

## 2. 准备镜像与配置

镜像在联网 Linux x86_64 构建机生成。

| 组件 | 镜像命令 | 配置重点 |
| --- | --- | --- |
| engineering-scene-mcp | `docker build -f engineering_scene_mcp/Dockerfile -t opencode-sv-engineering-scene-mcp:v0.1.0 .` | source PVC、源码目录、8090 端口 |
| hazard-expert-mcp | `docker build -f hazard_expert_mcp/Dockerfile -t hazard-expert-mcp:1.0.0 hazard_expert_mcp` | MCP 凭据、Gateway、frontend、MinIO，见[专用说明](../hazard_expert_mcp/README.md) |
| MinIO | `docker pull minio/minio:latest` | 修改 `deploy/shared/minio/minio.yaml` 中凭据、数据路径、节点；固定镜像版本时同步修改清单 |

每个启用的镜像单独导出一个包：

```bash
docker save -o ../opencode-delivery/engineering-scene-mcp.tar opencode-sv-engineering-scene-mcp:v0.1.0
docker save -o ../opencode-delivery/hazard-expert-mcp.tar hazard-expert-mcp:1.0.0
docker save -o ../opencode-delivery/minio.tar minio/minio:latest
```

仅执行已启用服务对应的导出命令。导入命令见[镜像导入](DEPLOYMENT_IMAGES.md#3-导入镜像)，所有可调度节点都需具备对应镜像；可用 `sha256sum 包名.tar > 包名.tar.sha256` 生成校验文件。两项 MCP 源码使用主服务交付的 source 目录。

| 前置条件 | 操作 |
| --- | --- |
| 隐患专家 | 不要将其注册为同一后端的模型工具，以免递归调用 |
| MinIO 调度 | `kubectl label node 实际节点名 opencode-sv.io/minio-node=true --overwrite`；只选一个存储节点 |
| MinIO 存储 | 确认数据目录和 9000/9001 未冲突；创建并授权 `attachments` bucket |
| 附件下载 | 非空 public_base_url 返回未签名地址，需可直接下载；为空时 endpoint 必须对下载方可达 |

## 3. 启动与状态检查

部署 MCP 前，主服务 namespace 和 source PVC 应已就绪；MinIO 清单自行创建独立 namespace 和存储。

| 组件 | 启动命令 | 就绪检查 |
| --- | --- | --- |
| engineering-scene-mcp | `kubectl apply -f deploy/environments/reference/k8s/engineering-scene-mcp.yaml` | `kubectl -n opencode-sv rollout status deployment/engineering-scene-mcp --timeout=180s` |
| hazard-expert-mcp | `kubectl apply -f deploy/environments/reference/k8s/hazard-expert-mcp.yaml` | `kubectl -n opencode-sv rollout status deployment/hazard-expert-mcp --timeout=180s` |
| MinIO | `kubectl apply -f deploy/shared/minio/minio.yaml` | `kubectl -n minio rollout status deployment/minio --timeout=180s` |

| 检查项 | 命令 |
| --- | --- |
| MCP Pod 和端口 | `kubectl -n opencode-sv get pods,svc -o wide` |
| MinIO Pod、端口和存储 | `kubectl -n minio get pods,svc,pvc -o wide` |
| 工程场景健康检查 | `curl -fsS "http://$NODE_IP:30087/health/ready"` |
| 隐患专家健康检查 | `curl -fsS "http://$NODE_IP:30088/healthz"` |

`NODE_IP` 填实际节点地址；Pod Ready、PVC Bound，健康接口返回 HTTP 200。附件验收见[业务验收](DEPLOYMENT_MANUAL.md#业务验收)。

## 4. 日志查看

| 组件 | 命令 |
| --- | --- |
| engineering-scene-mcp | `kubectl -n opencode-sv logs -f deployment/engineering-scene-mcp --tail=100 --timestamps` |
| hazard-expert-mcp | `kubectl -n opencode-sv logs -f deployment/hazard-expert-mcp --tail=100 --timestamps` |
| MinIO | `kubectl -n minio logs -f deployment/minio --tail=100 --timestamps` |

## 5. 更新、停服与恢复

设置目标服务，例如工程场景 MCP；操作 MinIO 时改为 `OPTIONAL_NS=minio`、`OPTIONAL_DEPLOYMENT=minio`。

```bash
export OPTIONAL_NS=opencode-sv
export OPTIONAL_DEPLOYMENT=engineering-scene-mcp
```

| 操作 | 命令 |
| --- | --- |
| 重启 | `kubectl -n "$OPTIONAL_NS" rollout restart "deployment/$OPTIONAL_DEPLOYMENT"` |
| 停服，保留数据 | `kubectl -n "$OPTIONAL_NS" scale "deployment/$OPTIONAL_DEPLOYMENT" --replicas=0` |
| 恢复 | `kubectl -n "$OPTIONAL_NS" scale "deployment/$OPTIONAL_DEPLOYMENT" --replicas=1` |
| 等待就绪 | `kubectl -n "$OPTIONAL_NS" rollout status "deployment/$OPTIONAL_DEPLOYMENT" --timeout=180s` |
| 排查调度 / 挂载 | `kubectl -n "$OPTIONAL_NS" get events --sort-by=.metadata.creationTimestamp` |

源码更新后重启对应服务；镜像或环境变量变化需修改并 apply 对应清单。停服前停止相关业务请求；停 MinIO 会影响附件上传和下载。附件下载失败时检查 bucket 授权、下载地址和签名有效期。
