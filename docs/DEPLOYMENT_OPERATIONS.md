# 主服务部署与运维

命令在持有仓库清单和 kubeconfig 的 **Linux Bash** 终端执行。首次部署先完成[环境准备](DEPLOYMENT_ENVIRONMENT.md)和[镜像与文件准备](DEPLOYMENT_IMAGES.md)。扩展服务统一见[可选服务部署与运维](DEPLOYMENT_OPTIONAL_SERVICES.md)。

## 1. 选择环境

| 参数 | 正式 NFS 环境 | 单节点示例环境 |
| --- | --- | --- |
| 清单目录 | `deploy/environments/formal/k8s` | `deploy/environments/reference/k8s` |
| namespace | `opencode-sv-formal` | `opencode-sv` |
| Gateway 对外端口 | **30080** | **30081** |
| 节点标签 | `opencode-sv-formal=true` | `opencode-runtime=true`，仅一个节点 |
| 宿主机根目录 | `/data/mnt/opencode-sv-formal` | `/data/opencode_backend_k8s` |

以下默认正式环境；`NODE_IP` 改为实际节点地址。新终端重新设置变量。

```bash
export NS=opencode-sv-formal
export MANIFEST_DIR=deploy/environments/formal/k8s
export ASSET_SYNC_MANIFEST=deploy/environments/formal/k8s/asset-sync.yaml
export NODE_IP=192.168.199.166
export GATEWAY_URL="http://${NODE_IP}:30080"
```

使用单节点示例时，改用下面这一组：

```bash
export NS=opencode-sv
export MANIFEST_DIR=deploy/environments/reference/k8s
export ASSET_SYNC_MANIFEST=deploy/environments/reference/k8s/asset-sync.yaml
export NODE_IP=REPLACE_WITH_NODE_IP
export GATEWAY_URL="http://${NODE_IP}:30081"
```

清单内已经写定 namespace、PVC 和节点标签，不能只靠 `kubectl -n` 将另一套清单切换到当前环境。单节点示例先按[环境准备](DEPLOYMENT_ENVIRONMENT.md#单节点同步清单)核对对应同步清单。

## 2. 需要启动哪些组件

| 组件 | 是否需要 | 部署方式 / 进程入口 | 集群内端口 | 对外端口 |
| --- | --- | --- | --- | --- |
| Channel Gateway | 必需 | `container-up` Pod 的 `gateway` 容器；`python -m channel_gateway` | `channel-gateway:8000` → 容器 8000 | 正式 **30080** / 示例 **30081** |
| CU 调度服务 | 必需 | 同一 Pod 的 `control` 容器；`python -m container_up` | `container-up:8000` → 容器 8001；Gateway 走 `127.0.0.1:8001` | 无 |
| OpenCode bucket | 必需，自动创建 | CU 收到请求后创建 `opencode-bucket-*`；入口运行 Adapter，Adapter 启动 Agent 子进程 | Pod IP 的 **4096** | 无 |
| 模型服务 | 必需，外部提供 | 在 frontend 的 `opencode-server.json` 配置地址与凭据 | 按模型地址 | 本项目不部署 |
| asset-sync | **必需，Skill / MCP 同步** | 复用 `agent-container-up` 镜像，CronJob / Job 执行 `python -m asset_sync` | 无 | 无 |
| publication-cleanup | 附件快照残留清理 | 每 5 分钟运行一次，包含已缩容的桶 | 无 | 无 |

Gateway 与 CU 共用一个 Pod，固定 **1 副本**；asset-sync 在独立 Job 中复用相同镜像，并只读挂载 source。首次启动没有 bucket 正常；`agent_backend` 是共享库，`opencode_plugin` 在桶内加载，都不用单独启动。

业务 bucket 的自动回收以原生 OpenCode 状态为准。`pending_requests > 0` 不等于正在执行；应同时核对 Adapter `busy`、原生 active/inbox/job 与 CU 桶记录的 `native_idle_since`。有待消费 inbox 的实例仍保持运行；回收只将 Deployment 缩到 0，保留状态卷和工作区。`instance_idle_ttl_seconds: 0` 禁用自动回收。日志 `bucket retired after native idle` 表示完成一次原生空闲回收。

### 按 frontend 设置桶的健康检查

在 `common/frontends.json` 的 `control.bucket_pool.frontend_probes` 中按 frontend ID 配置。下面的示例只调整 `web-mh`，保留 `bucket_pool` 里的其他字段。

```json
{
  "frontend_probes": {
    "web-mh": {"timeout_seconds": 5, "liveness_failure_threshold": 6}
  }
}
```

`timeout_seconds` 是启动、就绪和存活探针每次请求的超时秒数。`liveness_failure_threshold` 只调整触发容器重启所需的连续失败次数。两个值均为正整数，默认分别为 1 和 3。示例保留就绪探针连续 3 次失败的阈值，启动探针仍按桶的启动预算计算。没有配置的 frontend 沿用原探针策略。

先校验总表，再在没有在途请求时重启 `container-up`。CU 会在创建或重新唤醒桶时生成探针。运行中的桶需要单独更新 Deployment 的 Pod 模板才会立即生效，此操作会重建 Pod。验收时只查看超时、失败阈值和重启次数，探针的 HTTP 请求头含有凭据。

## 3. 启动命令

按顺序执行，每步检查通过再继续：

| 顺序 | 操作 | 命令 | 通过标准 |
| --- | --- | --- | --- |
| 1 | 创建 namespace、PV、PVC | `kubectl apply -f "$MANIFEST_DIR/storage.yaml"` | 应用成功 |
| 2 | 检查存储 | `kubectl -n "$NS" get pvc` | 四个 PVC 全部 Bound |
| 3 | 启动 Gateway + CU | `kubectl apply -f "$MANIFEST_DIR/backend.yaml"` | Deployment 创建成功 |
| 4 | 等待就绪 | `kubectl -n "$NS" rollout status deployment/container-up --timeout=180s` | rollout 成功 |
| 5 | 检查配置 | `kubectl -n "$NS" exec deployment/container-up -c control -- python -m container_up --check-config --config /mnt/common/frontends.json` | 返回成功 |
| 6 | 检查入口 | `curl -fsS "$GATEWAY_URL/health/ready"` | HTTP 200 |
| 7 | 部署并验证 asset-sync | 执行[第 6 节](#6-手动与定时同步)的 Secret、CronJob 和首次手动同步命令 | 首次同步 Job 为 Complete |
| 8 | 开启定时同步 | `kubectl -n "$NS" patch cronjob asset-sync --type=merge -p '{"spec":{"suspend":false}}'` | `kubectl -n "$NS" get cronjob asset-sync` 显示 SUSPEND=False |
| 9 | 部署附件快照清理 | `kubectl -n "$NS" apply -f "$MANIFEST_DIR/publication-cleanup.yaml"` | `kubectl -n "$NS" get cronjob publication-cleanup` 显示 SUSPEND=False |

清理任务使用与 `container-up` 相同的镜像版本，发布时同步更新标签。先安装支持 `--sweep` 的快照脚本，再部署任务。任务只挂载只读插件目录和本环境状态卷的 `runtime` 子目录，无需运行中的桶。通过 `kubectl -n "$NS" logs -l app=publication-cleanup --tail=5` 查看扫描桶数、跳过的繁忙桶、删除目录数和错误数。回退至不支持清理的旧脚本前先暂停该 CronJob。

asset-sync 是部署验收的必需项。清单初始暂停仅用于先验证同步，验证成功后开启每天定时运行。

## 4. 状态检查

| 检查对象 | 命令 | 正常状态 |
| --- | --- | --- |
| 全部资源与端口 | `kubectl -n "$NS" get pods,deployments,svc,pvc -o wide` | `container-up` 为 Running、Ready 2/2；PVC Bound；NodePort 与环境一致 |
| Gateway 存活 | `curl -fsS "$GATEWAY_URL/health/live"` | HTTP 200 |
| Gateway 就绪 | `curl -fsS "$GATEWAY_URL/health/ready"` | HTTP 200 |
| CU 就绪 | `kubectl -n "$NS" exec deployment/container-up -c control -- python -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8001/health/ready").status)'` | 200 |
| 动态 bucket | `kubectl -n "$NS" get pods -l app=opencode-bucket -o wide` | 请求后出现 Ready Pod；无请求时可为空 |
| 同步计划与任务 | `kubectl -n "$NS" get cronjob asset-sync`；`kubectl -n "$NS" get jobs` | SUSPEND=False；首次及后续同步 Job 为 Complete |
| 同步 Pod | `kubectl -n "$NS" get pods -l app=asset-sync` | 执行后 Completed |

Pod Ready 只验证服务就绪；模型调用、会话和附件需做[业务验收](DEPLOYMENT_MANUAL.md#业务验收)。

## 5. 日志查看

| 对象 | 命令 |
| --- | --- |
| Gateway（渠道、回复、会话过程） | `kubectl -n "$NS" logs -f deployment/container-up -c gateway --tail=100 --timestamps` |
| CU（调度、建桶、请求状态） | `kubectl -n "$NS" logs -f deployment/container-up -c control --tail=100 --timestamps` |
| 全部 bucket（Adapter / Agent 日志） | `kubectl -n "$NS" logs -f -l app=opencode-bucket -c adapter --prefix=true --timestamps --tail=100 --max-log-requests=20` |
| 同步 Job | `kubectl -n "$NS" logs -f "job/$JOB"`（`JOB` 由下一节创建） |
| 上次崩溃 | `kubectl -n "$NS" logs "$POD" --all-containers=true --previous --tail=200`（先设置实际 Pod 名） |
| 调度与挂载事件 | `kubectl -n "$NS" get events --sort-by=.metadata.creationTimestamp` |

`Ctrl+C` 只结束日志跟踪；`--previous` 不能读取已删除的 Pod。会话日志开关见 [SESSION_LOGGING.md](SESSION_LOGGING.md)。

## 6. 手动与定时同步

前提：已导入包含智诚 SDK 的共享主服务镜像、source 中包含 asset_sync，目标 frontend 设置 `"asset_sync": true`，至少启用一个接收同步的 frontend。首次部署必须完成以下步骤；日常手动触发从 `JOB=` 开始执行即可。凭据文件内容见[环境准备](DEPLOYMENT_ENVIRONMENT.md#同步凭据)。

```bash
(
  set -e -o pipefail
  if [[ -z ${ZHICHENG_TOKEN:-} ]]; then
    read -rsp '请输入智诚平台访问令牌 ' ZHICHENG_TOKEN
    printf '\n'
  fi
  : "${ZHICHENG_TOKEN:?需要智诚平台访问令牌}"
  export ZHICHENG_TOKEN
  kubectl -n "$NS" create secret generic zhicheng-asset-sync \
    --from-env-file=deploy/shared/asset-sync.env --dry-run=client -o yaml | kubectl apply -f -
) || exit 1
kubectl apply -f "$ASSET_SYNC_MANIFEST"
JOB="asset-sync-manual-$(date +%Y%m%d%H%M%S)"
kubectl -n "$NS" create job --from=cronjob/asset-sync "$JOB"
kubectl -n "$NS" logs -f "job/$JOB"
kubectl -n "$NS" wait --for=condition=complete "job/$JOB" --timeout=1800s
```

Pod 尚未启动时稍后重试日志命令；Job 失败查看日志及事件。

资产平台请求失败、超时或返回无效资产时，日志记录 `warning`，保留已有资产并在下一次任务重试；单项异常不影响其他资产和 frontend。只有平台异常时进程返回 0，Job 为 Complete；本地配置、文件权限、磁盘、依赖或程序错误仍返回非零。因此首次验收还需确认日志没有跳过目标资产，并检查目标文件，不能只看 Job 状态。

| 操作 | 命令 / 行为 |
| --- | --- |
| 查看 Job 状态 | `kubectl -n "$NS" get job "$JOB"` |
| 开启定时 | `kubectl -n "$NS" patch cronjob asset-sync --type=merge -p '{"spec":{"suspend":false}}'` |
| 暂停定时 | `kubectl -n "$NS" patch cronjob asset-sync --type=merge -p '{"spec":{"suspend":true}}'` |
| 定时规则 | 每天 **03:00 Asia/Shanghai**；仓库清单默认暂停 |
| 手动运行 | 暂停定时后仍可创建 Job；不会修改定时计划 |
| 同步范围 | 所有 `asset_sync: true` 的 frontend；相同内容不写文件 |

首次验证通过后，将部署使用的 `$ASSET_SYNC_MANIFEST` 中 `suspend` 改为 `false`，否则再次 apply 会恢复暂停。暂停定时不会终止已有 Job；备份 common 前确认同步 Job 已结束。每个 frontend 有文件锁，并发手动任务可能因锁冲突失败。

## 7. 更新、停服与恢复

重启或停服前停止上游提交并等待任务结束。配置更新和桶模板更新命令见[维护说明](DEPLOYMENT_MANUAL.md#更新服务)。

| 操作 | 命令 |
| --- | --- |
| 重启 Gateway + CU | `kubectl -n "$NS" rollout restart deployment/container-up` |
| 等待恢复 | `kubectl -n "$NS" rollout status deployment/container-up --timeout=180s` |
| 重启某个 bucket | `kubectl -n "$NS" rollout restart deployment/实际桶名` |
| 恢复 Gateway + CU | `kubectl -n "$NS" scale deployment/container-up --replicas=1` |
| 恢复定时同步 | `kubectl -n "$NS" patch cronjob asset-sync --type=merge -p '{"spec":{"suspend":false}}'` |
| 恢复快照清理 | `kubectl -n "$NS" patch cronjob publication-cleanup --type=merge -p '{"spec":{"suspend":false}}'` |

保留数据停服：先暂停 CronJob 并确认已有 Job 结束，再停 CU，最后停 bucket。

```bash
kubectl -n "$NS" patch cronjob asset-sync --type=merge -p '{"spec":{"suspend":true}}'
kubectl -n "$NS" patch cronjob publication-cleanup --type=merge -p '{"spec":{"suspend":true}}'
kubectl -n "$NS" get jobs
# 确认同步和清理 Job 均已结束后继续
kubectl -n "$NS" scale deployment/container-up --replicas=0
kubectl -n "$NS" wait --for=delete pod -l app=container-up --timeout=180s
for d in $(kubectl -n "$NS" get deployment -l app=opencode-bucket -o name); do
  kubectl -n "$NS" scale "$d" --replicas=0
done
kubectl -n "$NS" get pods
```

所有写入者停止后再备份整个 state；恢复 Gateway/CU 与定时同步，bucket 由 CU 按请求恢复。

## 8. 常见问题

| 现象 | 检查重点 |
| --- | --- |
| PVC Pending | `kubectl -n "$NS" describe pvc`；PV selector、volumeName、Released/claimRef |
| Pod Pending / FailedMount | `kubectl -n "$NS" describe pod "$POD"`；节点标签、污点、资源、目录和 NFS 挂载 |
| ImagePullBackOff / ErrImageNeverPull | 镜像是否导入所有可调度节点的实际运行时；标签和拉取策略 |
| Permission denied | state 权限、二进制执行位、NFS UID 映射；正式同步还需 common 可由 10001 写入 |
| bwrap Can't find source path / Permission denied | 检查 bucket 中工作区及父目录的 UID/权限；旧文档的 `10001:10001 0700` 与 root 沙箱不兼容，按下方修复；公共 app 也须可读 |
| NFS 上 disk I/O error | 正式环境 state 使用 SQLite WAL；改为节点本地 state 并固定调度需同时调整存储和配置 |
| bwrap Function not implemented | 检查固定的 bwrap 0.11.0 镜像及目标内核；privileged 不能补齐内核调用 |
| 404 / 422 / 409 | frontend 未注册 / 必填字段或类型错误 / 同 request_id 输入冲突 |
| 504 / 客户端超时 | 按原 request_id 查询；超时不表示任务已取消 |
| EXECUTION_INTERRUPTED | 请求被重启中断，检查已执行的副作用后再决定是否重提 |

### 工作区权限修复与验收

旧单节点文档将 data 归 10001，与 root bucket 的本地文件系统权限要求不兼容。本机 bwrap 0.11.0 在本地文件系统上实测：`10001:10001 0700` 父目录报 `Can't find source path ...: Permission denied`；递归改为 `root:root`、保留 `0700` 后可读写，沙箱 `/proc/self/uid_map` 为 `0 0 1`。公共 app 若属于 10001 且为 `0700`，绑定后读取内容仍报 Permission denied；本地访问需要 **app 子树 `a+rX`，且实际路径上的 common 及 frontend 父目录对 other 可穿越**。下方为本地与 NFS 统一将这两级父目录设为 `0711`；真实 NFS 修复及验收结果见本节末尾，目标集群仍须执行同样验收。

先停止提交并等待任务结束，按第 7 节暂停同步、停止 CU 和 bucket，记录原同步开关。以下在**文件存储机本地**执行；`FRONTENDS` 填实际 frontend 列表。正式环境改用 `/data/mnt/opencode-sv-formal`。

```bash
export DEPLOY_ROOT=/data/opencode_backend_k8s
export FRONTENDS='web-test'
sudo test -d "$DEPLOY_ROOT/data/workspaces"
sudo chown -hR root:root "$DEPLOY_ROOT/data"
sudo chmod 0700 "$DEPLOY_ROOT/data"
sudo chmod 0711 "$DEPLOY_ROOT/common"
for FE in $FRONTENDS; do
  sudo chmod 0711 "$DEPLOY_ROOT/common/$FE"
  sudo chmod -R a+rX "$DEPLOY_ROOT/common/$FE/app"
  sudo stat -c '%u:%g %a %n' "$DEPLOY_ROOT/data" \
    "$DEPLOY_ROOT/data/workspaces" "$DEPLOY_ROOT/data/workspaces/$FE" \
    "$DEPLOY_ROOT/common" "$DEPLOY_ROOT/common/$FE" \
    "$DEPLOY_ROOT/common/$FE/app" "$DEPLOY_ROOT/common/$FE/config"
done
```

此处不递归 chmod 工作区文件，保留原有文件读写和执行位；必须修复整棵 data 的所有权，不能只修顶层或给所有用户放开 `0777`。app 保留 UID 10001 所有，以便同步任务更新。common/frontend 的 `0711` 只增加穿越能力，不允许 group/other 列目录；config 保持 `10001:10001 0700`，私有文件不增加读权限。不要对整个 common 执行 `a+rX`。

单节点 NFS 还须将 **data** 的导出改为[环境准备](DEPLOYMENT_ENVIRONMENT.md#4-单节点示例环境)中的 `no_root_squash` 并执行 `sudo exportfs -rav`；在客户端重新执行该节带 `0:0` 断言的写入检查。仅 chown 而保留旧 root_squash，会让后续新文件再次归 10001。state 在实际运行节点另行检查为 root 所有。

恢复 CU，等待就绪并发起一次请求创建/恢复 pool bucket，再选择实际 Pod、frontend 和已有用户目录：

```bash
kubectl -n "$NS" get pods -l app=opencode-bucket -o wide
export BUCKET_POD=REPLACE_WITH_POOL_BUCKET_POD
export FE=web-test
export USER_DIR=REPLACE_WITH_EXISTING_USER_DIRECTORY
kubectl -n "$NS" exec -i "$BUCKET_POD" -c adapter -- sh -eu -s -- "$FE" "$USER_DIR" <<'SH'
workspace="/mnt/env/workspaces/$1/$2"
public="/mnt/common/$1/app"
id
stat -c '%u:%g %a %n' /mnt/env/workspaces "/mnt/env/workspaces/$1" "$workspace" \
  /mnt /mnt/common "/mnt/common/$1" "$public"
bwrap --unshare-all --die-with-parent --new-session --cap-drop ALL --clearenv \
  --ro-bind /usr /usr --ro-bind /bin /bin --ro-bind /lib /lib --ro-bind /lib64 /lib64 \
  --proc /proc --dev /dev --tmpfs /tmp \
  --ro-bind "$public" "$public" --bind "$workspace" "$workspace" \
  --chdir "$workspace" --setenv PATH /usr/local/bin:/usr/bin:/bin \
  -- /bin/sh -eu -c '
    cat /proc/self/uid_map
    f=$(mktemp .bwrap-check.XXXXXX)
    trap '\''rm -f "$f"'\'' EXIT
    printf "bwrap-workspace-ok\n" > "$f"
    cat "$f"
    public="$1"
    ls "$public"
    cat "$public/templates/AGENTS.md" >/dev/null
    printf "bwrap-public-ok\n"
  ' sh "$public"
SH
```

必须退出 0 并输出 `bwrap-workspace-ok`、`bwrap-public-ok`，再恢复上游请求及原先启用的定时同步。验收仅在目标 workspace 创建并删除一个临时文件；`public` 始终是绝对路径 `/mnt/common/<frontend>/app`，从 workspace 执行 `ls "$public"` 和 `cat "$public/templates/AGENTS.md"`，覆盖沙箱内的完整路径穿越与文件读取，不通过切换到 app 后读相对路径验收。

当前生成的 pool Pod 使用 `subPath` 分别挂载 frontend 的 app/config，Pod 中 `/mnt/common` 和 frontend 父目录可能是容器创建的目录，而非宿主机同名目录；若现场挂载整个 common，则会保留其父目录的 UID 和权限，bwrap 解析绑定源时就可能失败。因此宿主机、Pod 的实际路径都要检查，不能由一种挂载方式的测试推断另一种。`id` 显示 root、Pod Ready 或普通 root 能读文件均不能替代这项 bwrap 验收；individual 模式不调用 bwrap，另需实际会话读写验收。

#### 本机真实 NFS 验证记录（2026-12-03）

在 WSL2 Linux 内核 `6.18.58.1-microsoft-standard-WSL2` 上，使用两个独立网络命名空间的容器运行内核 NFS 服务端和 bucket 客户端。服务端数据位于 ext4，客户端通过 TCP 挂载，`findmnt` / `nfsstat -m` 确认 `nfs4`、`vers=4.2`、`sec=sys`；bwrap 为镜像中的 0.11.0。客户端没有直接挂载服务端的本地数据卷。

| 验证项 | 实测结果 |
| --- | --- |
| 旧 data 导出 `root_squash,anonuid=10001,anongid=10001` | root 客户端新建工作区为 `10001:10001 0700`，新文件为 `10001:10001 0600` |
| data 改为 `no_root_squash` | 同一客户端新建工作区为 `0:0 0700`，新文件为 `0:0 0600`；服务端独立 stat 结果一致 |
| 环境准备中的 NFS 挂载、写入、`0:0` 断言、卸载命令 | 原样执行（仅替换服务端 IP），退出 0，输出 `nfs-ok` |
| 本节服务端修复命令 | 原样执行；data 旧文件所有者修为 root 且保留 `0600`，common/frontend 为 `10001:10001 0711`，app 为 `0755`，config 仍为 `10001:10001 0700` |
| 单节点分目录导出：data 保留 root、common 映射至 10001 | 整棵 common 经 NFS 挂入客户端，旧工作区及新建工作区均通过本节 bwrap 验收 |
| 正式布局：共享根目录使用 `no_root_squash` | NFS 挂载后将 data/common 绑定至容器约定路径，同一 bwrap 验收通过 |
| bwrap 内绝对路径与隔离 | 从 workspace 执行 `ls /mnt/common/web-test/app`、读取其 `templates/AGENTS.md` 成功；app 写入被只读挂载拒绝，config 未进入沙箱 |

共 11 项检查通过。测试直接提取本文的修复脚本和验收 heredoc，不另写等价的验收逻辑；以 `docker exec` 替代 `kubectl exec` 运行相同脚本体。容器服务端为 NFSv4 另设 ext4 伪根、fsid 和挂载点，文档的导出读写及 UID 映射策略保持一致。此验证覆盖存储与 bwrap 命令，不代表 Kubernetes 调度、systemd 服务管理或现场 NFS 实现已验收。测试容器、网络和数据卷在结束后移除。

本次还有一个与本地文件系统不同的对照结果：在 data 使用 `no_root_squash`、common 使用 `root_squash,anonuid=10001` 时，修复前的 `10001:10001 0700` 路径也通过了 NFS 上的 bwrap 读取。NFS 访问受服务端鉴权与 UID 映射影响，不能声称所有 NFS 环境都会复现本地的 EACCES，也不能把“能读”当作所有权正确。仍须同时验证新建目录的 `0:0` 断言和修复后的绝对路径读写；不要仅依赖 config 的 `0700` 隔离 NFS root，pool 沙箱继续只绑定 app，不绑定 config。
