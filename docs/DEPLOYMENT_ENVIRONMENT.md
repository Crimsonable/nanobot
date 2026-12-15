# 环境准备

本文准备节点、存储和业务配置；镜像见[镜像与文件准备](DEPLOYMENT_IMAGES.md)，启动与检查见[服务部署与运维](DEPLOYMENT_OPERATIONS.md)。命令适用于 **Linux x86_64 + Bash**；已有 Kubernetes 集群，不包含集群安装。

## 1. 机器与依赖

| 角色 | 需要准备 | 用途 |
| --- | --- | --- |
| 联网构建机 | Python 3.12/pip、Node.js/npm、curl、tar、Docker BuildKit | 下载依赖、构建插件和镜像 |
| kubectl 操作机 | kubectl、kubeconfig、curl、同版本仓库清单 | 管理 namespace、PV、RBAC、服务 |
| 运行节点 | Linux x86_64、容器运行时、sudo、tar、util-linux、足够磁盘 | 运行 Pod、导入镜像 |
| 文件存储机 | 本地盘或 NFS 服务端 | 保存 source、common、data；正式环境还共享 state、opencode |

角色可以合并。CU 和 pool bucket 当前使用 **root + privileged**，集群需允许；individual bucket 仍用 root，但关闭 privileged 并移除 capabilities。Gateway 随 Pod 使用 root，同步任务使用 UID/GID 10001。单 bucket 请求 1 CPU / 1Gi，上限 4 CPU / 4Gi，另留入口服务和系统余量。

| 连通方向 | 用途 |
| --- | --- |
| 操作机 / 业务方 → 节点 | Gateway 正式 30080、示例 30081；扩展服务端口见[可选服务组件表](DEPLOYMENT_OPTIONAL_SERVICES.md#1-组件与端口) |
| CU → Kubernetes API | 动态创建、调度 bucket |
| CU / Gateway → bucket Pod IP | Agent Adapter HTTP/SSE，默认 4096 |
| bucket → CU / Gateway、模型、附件 URL、MCP | 内部控制、模型执行、工具与文件访问 |
| Gateway → 渠道 API、回调、MinIO | 消息与附件投递 |
| 同步 Job → 智诚平台 | 下载 Skill、读取 MCP 配置 |
| NFS 客户端 → 存储机 | NFSv4 通常 TCP 2049；若使用 v3，另配置 rpcbind/mountd 端口 |

## 2. 两套配置不要混用

| 项目 | 正式 NFS 环境 | 单节点示例环境 |
| --- | --- | --- |
| 清单 | `deploy/environments/formal/k8s` | `deploy/environments/reference/k8s` |
| namespace | `opencode-sv-formal` | `opencode-sv` |
| 根目录 `DEPLOY_ROOT` | `/data/mnt/opencode-sv-formal` | `/data/opencode_backend_k8s` |
| 节点标签 | `opencode-sv-formal=true`，166、168 | `opencode-runtime=true`，唯一节点 |
| source / common / data | 166 本地目录，168 NFS 挂到同名路径 | 本地盘，或 Kubernetes NFS PV |
| state / opencode | 共享到两节点 | 始终放唯一运行节点本地 |
| PV | hostPath，无 nodeAffinity，依赖宿主机已挂载 NFS | local / NFS 二选一，state 固定 local |
| 总表模板 | `deploy/environments/formal/common/frontends.json.sample` | `deploy/environments/reference/common/frontends.json` |

以下 166=`192.168.199.166 / zcaj-166`，168=`192.168.199.168 / anquanzhouqi-168`，按现场替换。

## 3. 正式 NFS 环境

在 **166 存储机**执行（Ubuntu/Debian；RHEL 系使用 `nfs-utils` / `nfs-server`）：

```bash
export DEPLOY_ROOT=/data/mnt/opencode-sv-formal
sudo apt-get update
sudo apt-get install -y nfs-kernel-server nfs-common
sudo mkdir -p "$DEPLOY_ROOT"/{source,common,data,state,opencode}
sudo chown 10001:10001 "$DEPLOY_ROOT"/{source,common,opencode}
sudo chown root:root "$DEPLOY_ROOT"/{data,state}
sudo chmod 0755 "$DEPLOY_ROOT" "$DEPLOY_ROOT/source" "$DEPLOY_ROOT/opencode"
sudo chmod 0711 "$DEPLOY_ROOT/common"
sudo chmod 0700 "$DEPLOY_ROOT"/{data,state}
sudo install -d /etc/exports.d
sudo tee /etc/exports.d/opencode-formal.exports >/dev/null <<EOF
$DEPLOY_ROOT 192.168.199.168(rw,sync,no_subtree_check,no_root_squash)
EOF
sudo systemctl enable --now nfs-kernel-server
sudo exportfs -rav
sudo exportfs -v
```

在 **168 运行节点**执行：

```bash
sudo apt-get update
sudo apt-get install -y nfs-common
sudo mkdir -p /data/mnt/opencode-sv-formal
sudoedit /etc/fstab
```

在 fstab 中添加一次：

```text
192.168.199.166:/data/mnt/opencode-sv-formal /data/mnt/opencode-sv-formal nfs4 defaults,_netdev,hard,timeo=600,retrans=2,actimeo=1 0 0
```

| 执行位置 | 检查 / 配置 | 命令 |
| --- | --- | --- |
| 168 | 挂载 | `sudo mount /data/mnt/opencode-sv-formal` |
| 168 | 核对远端来源 | `findmnt -T /data/mnt/opencode-sv-formal` |
| 两节点 | 架构、内核、磁盘 | `uname -m`；`uname -r`；`df -h /data/mnt/opencode-sv-formal` |
| kubectl 操作机 | 节点标签 | `kubectl label node zcaj-166 anquanzhouqi-168 opencode-sv-formal=true --overwrite` |
| kubectl 操作机 | 调度条件 | `kubectl get nodes -l opencode-sv-formal=true -o wide`；`kubectl describe node zcaj-166`；`kubectl describe node anquanzhouqi-168` |

部署前确认 168 看到的是 NFS 数据，避免写入未挂载时的本地空目录。该布局保留 `no_root_squash`，仅授权实际客户端。**state 内 SQLite WAL 跨节点 NFS 使用有风险**；出现 I/O 错误时需改用本地 state 并固定节点，不能只改标签。

## 4. 单节点示例环境

在 kubectl 操作机选择唯一节点：

```bash
kubectl get nodes -o wide
export NODE=REPLACE_WITH_NODE_NAME
kubectl label node "$NODE" opencode-runtime=true --overwrite
kubectl get nodes -l opencode-runtime=true -o wide
kubectl describe node "$NODE"
```

只应匹配一个 Ready 节点；处理阻碍调度的污点，当前清单未配置 control-plane tolerations。多节点打同一标签不能把本地 state 变成共享存储。

在运行节点创建本地目录；本地模式下文件存储机就是该节点：

```bash
export DEPLOY_ROOT=/data/opencode_backend_k8s
sudo mkdir -p "$DEPLOY_ROOT"/{source,common,data,state,opencode}
sudo chown 10001:10001 "$DEPLOY_ROOT"/{source,common,opencode}
sudo chown root:root "$DEPLOY_ROOT"/{data,state}
sudo chmod 0755 "$DEPLOY_ROOT" "$DEPLOY_ROOT/source" "$DEPLOY_ROOT/opencode"
sudo chmod 0711 "$DEPLOY_ROOT/common"
sudo chmod 0700 "$DEPLOY_ROOT"/{data,state}
```

| 存储选择 | `deploy/environments/reference/k8s/storage.yaml` 修改 |
| --- | --- |
| 本地盘 | 保留 `&storage_backend local`；核对四个 local PV 的 hostPath |
| NFS | 改为 `&storage_backend nfs`；三个 NFS PV 的 `server/path` 填实际 source、common、data 导出；state 保持 local |

两套环境的 data/state 权限约定相同：由 root 运行的 CU / bucket 使用，归 `root:root`；已有 data 子目录和文件也要修复所有权，不能只改顶层。pool 的 `bwrap --unshare-all` 只映射调用者 UID 0，在本地文件系统上无法绕过属于 UID 10001 的 `0700` 目录；NFS 还受服务端鉴权和 UID 映射影响，不能仅凭一次可读测试推断所有权正确。保留工作区私有权限，修复命令及真实 NFS 验证记录见[工作区权限修复与验收](DEPLOYMENT_OPERATIONS.md#工作区权限修复与验收)。

两套环境的公共目录也使用同一约定：`common` 与 `common/<frontend>` 保持 UID 10001 所有，权限设为 `0711`，仅给 group/other 穿越位；公共 `app` 子树另设 `a+rX`。`config` 目录仍保持 `10001:10001 0700`。安装 frontend 文件后按[镜像与文件准备](DEPLOYMENT_IMAGES.md#4-安装源码程序和配置)完整设置，不能只放开 app 而遗漏实际访问路径上的父目录。

使用 NFS 时，在存储机创建 source/common/data；source/common 归 `10001:10001`，data 及其内容归 `root:root`。**data 导出必须保留 UID 0**，不能沿用旧版 `root_squash,anonuid=10001,anongid=10001`；否则 CU 创建的新工作区又会归 10001。Ubuntu/Debian 服务端安装 `nfs-kernel-server`，节点安装 `nfs-common`；导出文件示例：

```text
/data/opencode_backend_k8s/source NODE_IP(ro,sync,no_subtree_check,root_squash,anonuid=10001,anongid=10001)
/data/opencode_backend_k8s/common NODE_IP(ro,sync,no_subtree_check,root_squash,anonuid=10001,anongid=10001)
/data/opencode_backend_k8s/data NODE_IP(rw,sync,no_subtree_check,no_root_squash)
```

用实际运行节点 IP 替换 `NODE_IP`，仅授权实际客户端，保存到 `/etc/exports.d/opencode.exports`；在服务端执行 `sudo systemctl enable --now nfs-kernel-server`、`sudo exportfs -rav`。客户端验证：

```bash
export NFS_SERVER=REPLACE_WITH_NFS_SERVER_IP
sudo mkdir -p /mnt/opencode-nfs-check/{source,common,data}
sudo mount -t nfs -o ro "$NFS_SERVER:/data/opencode_backend_k8s/source" /mnt/opencode-nfs-check/source
sudo mount -t nfs -o ro "$NFS_SERVER:/data/opencode_backend_k8s/common" /mnt/opencode-nfs-check/common
sudo mount -t nfs "$NFS_SERVER:/data/opencode_backend_k8s/data" /mnt/opencode-nfs-check/data
sudo sh -eu -c 'f=$(mktemp /mnt/opencode-nfs-check/data/.write-test.XXXXXX); trap '\''rm -f "$f"'\'' EXIT; test "$(stat -c %u:%g "$f")" = 0:0; echo nfs-ok > "$f"; cat "$f"'
sudo umount /mnt/opencode-nfs-check/{source,common,data}
```

写入检查必须同时通过 `0:0` 所有权断言，单纯能写文件不能验证 bwrap 可用；服务启动后还需执行实际 bucket 内的[沙箱验收](DEPLOYMENT_OPERATIONS.md#工作区权限修复与验收)。必须在首次 PVC 绑定前选定存储；修改 selector 不会迁移已有数据。未选用的三个 PV 为 Available 正常。与正式环境不同，这套 NFS 由 Kubernetes 挂载，不需要宿主机 fstab。

### 单节点同步清单

asset-sync 同样必须部署。参考环境已有独立清单，本地盘模式可直接使用；NFS 模式按下表调整：

```bash
export ASSET_SYNC_MANIFEST=deploy/environments/reference/k8s/asset-sync.yaml
```

| 字段 | 单节点环境填写 |
| --- | --- |
| `metadata.namespace` | `opencode-sv` |
| Pod 的 `nodeSelector` | `opencode-runtime: "true"` |
| source 卷的 `persistentVolumeClaim.claimName` | `opencode-source-pvc`，保持只读 |
| common 卷：本地模式 | hostPath.path 改为 `/data/opencode_backend_k8s/common` |
| common 卷：NFS 模式 | 用 `nfs: {server: 实际NFS地址, path: /data/opencode_backend_k8s/common, readOnly: false}` 替换 hostPath；服务端 common 导出改为 rw，保留 UID 10001 写权限 |
| `suspend` | 首次验证保持 true；验证成功后改 false |

同步任务需写 common，不复用只读 common PVC；服务本身仍按只读方式挂载。后续部署使用 `deploy/environments/reference/k8s/asset-sync.yaml`，并将现场清单妥善保存。

## 5. 文件与配置

| 宿主机位置（相对 DEPLOY_ROOT） | 容器位置 | 内容 |
| --- | --- | --- |
| `source/` | `/mnt/source` | 全部业务源码（含 asset_sync）、插件 dist/package.json/snapshot.py |
| `common/frontends.json` | `/mnt/common/frontends.json` | frontend 总表、渠道、回调、MinIO、桶调度参数 |
| `common/<frontend>/config/` | `/mnt/common/<frontend>/config/` | 模型、权限、会话日志配置 |
| `common/<frontend>/app/` | `/mnt/common/<frontend>/app/` | skills、docs、templates/AGENTS.md |
| `data/workspaces/<frontend>/` | `/mnt/env/workspaces/<frontend>/` | 用户工作区，由服务继续创建用户子目录 |
| `state/` | `/data` | control/gateway 数据库、runtime、请求模型加密文件 |
| `opencode/opencode` | `/opt/agent/opencode` | 独立可执行文件，按目标环境固定版本 |

初始化文件命令见[文件安装](DEPLOYMENT_IMAGES.md#4-安装源码程序和配置)。每个注册 frontend 都需准备上述 config/app/workspace；业务配置填写**容器路径**。

| 文件 | 必填 / 核对项 |
| --- | --- |
| `frontends.json` | `frontend_id` 与目录/API 路径一致；删除不使用的示例 frontend |
| `control.bucket_pool` | namespace、image、各 PVC、node_selector、engine_host_path 与所选环境一致 |
| `frontends[].channel` | QXT 渠道凭据 |
| `frontends[].asset_sync` | 接收同步的 frontend 设为布尔值 `true`，首次部署至少启用一个；样板默认 false，必须调整 |
| `frontends[].send_msg_url` | 业务方实际提供的异步回调地址 |
| `frontends[].attachment_storage` | MinIO endpoint、access_key、secret_key、bucket、public_base_url |
| `opencode-server.json` | `providers.intranet.settings.baseURL/apiKey`、`providers.intranet.models`、`model=intranet/实际模型ID` |
| `opencode-server.json` | `instructions`、`skills` 指向当前 frontend；保留 `.agents/skills` 以加载用户技能 |
| `user-permissions.yaml` | `sandbox.enabled`、`session.enabled` 均为 true；下载附件需允许 sandbox.network |
| `session-logging.json` | 按[日志说明](SESSION_LOGGING.md)开启需要的会话日志 |

沿用代码默认端口即可；旧总表中的 `gateway` 块、显式 `control.port` 应移除。旧 nanobot 配置与数据库不能直接复用。

## 6. 外部依赖与凭据

| 依赖 | 准备事项 |
| --- | --- |
| 模型 | 地址与凭据可用，bucket 能访问；接口协议和模型名称匹配配置 |
| MinIO | 可复用已有服务；自建步骤见[可选服务部署与运维](DEPLOYMENT_OPTIONAL_SERVICES.md) |
| 附件 bucket | 预先创建 `attachments` 并授权；非空 `public_base_url` 返回未签名地址，需直接可下载；为空时 endpoint 必须对下载方可达 |
| 智诚平台 | 必需，供 asset-sync 使用；准备下方凭据，确保同步 Job 可访问 |

### 同步凭据

资产平台地址为 `http://192.168.199.174:30011`。部署配置中的 `ZHICHENG_TOKEN` 只列变量名，kubectl 从部署进程的环境读取令牌。[部署配置](../deploy/shared/asset-sync.env)

首次部署或轮换令牌时，在目标 namespace 写入 Secret `zhicheng-asset-sync`。手动和定时同步均从该 Secret 加载平台地址和令牌。[同步操作](DEPLOYMENT_OPERATIONS.md#6-手动与定时同步)
