# 镜像与文件准备

先完成[环境准备](DEPLOYMENT_ENVIRONMENT.md)，再按本文构建和放置文件，最后执行[服务部署](DEPLOYMENT_OPERATIONS.md)。以下构建命令在 **联网 Linux x86_64 构建机的仓库根目录**执行。

## 1. 构建镜像

先放置智诚 SDK 文件 `vendor/zhicheng_sdk-0.14.5-py3-none-any.whl`，再准备依赖：

```bash
export DOCKER_BUILDKIT=1
bash scripts/vendor_opencode_backend.sh
```

脚本下载并校验 OpenCode 2.5.1、bwrap 包和 Python wheels，并构建插件。OpenCode 可执行文件由宿主目录挂载，镜像标签描述工具链。Docker 构建仍需访问基础镜像、apt 和 Chromium 下载源。

| 用途 | 是否必需 | 构建命令 |
| --- | --- | --- |
| Gateway + CU + asset-sync 共用镜像 | 必需 | `docker build -f Dockerfile.container_up -t agent-container-up:opencode-2.5.1 .` |
| Adapter + OpenCode bucket 工具链 | 必需 | `docker build -f Dockerfile.opencode -t agent-opencode:adapter-v1-opencode-2.5.1-bwrap011 .` |

只需以上两个镜像。asset-sync 复用 `agent-container-up`；先放置 `vendor/zhicheng_sdk-0.14.5-py3-none-any.whl`，再运行 vendor 脚本准备共享运行环境的全部依赖。当前合并部署不需要单独构建 `Dockerfile.channel_gateway`。扩展服务镜像见[可选服务准备](DEPLOYMENT_OPTIONAL_SERVICES.md#2-准备镜像与配置)。

| 核对项 | 命令 / 预期 |
| --- | --- |
| OpenCode 版本 | `vendor/opencode --version`，本次构建预期 2.5.1 |
| bwrap 版本 | `docker run --rm --entrypoint sh agent-opencode:adapter-v1-opencode-2.5.1-bwrap011 -c 'bwrap --version; dpkg-query -W bubblewrap; apt-mark showhold'` |
| 固定 bwrap 包 | `bubblewrap=0.11.0-2+deb13u1`；目标节点仍需验证隔离和命令取消 |
| Adapter 源码 | 桶仅挂载 `agent_adapter/` 与插件目录；`agent_backend/` 在构建桶镜像时安装，共享包更新须重建镜像；CU/Gateway 仍从交付源码加载共享包 |
| 插件产物 | `opencode_plugin/dist/`、`opencode_plugin/package.json`、`opencode_plugin/snapshot.py` 必须随源码交付 |

## 2. 生成交付包

```bash
mkdir -p ../opencode-delivery
bash scripts/package_backend_images.sh
tar -czf ../opencode-delivery/agent-source.tar.gz \
  --exclude=.git --exclude='.venv*' --exclude=node_modules --exclude=.opencode-reference \
  --exclude=vendor --exclude='*.tar' --exclude='*.tar.gz' --exclude='*.tar.xz' \
  --exclude=__pycache__ --exclude='*.pyc' --exclude='*.egg-info' \
  --exclude=.pytest_cache --exclude=.ruff_cache --exclude=.mypy_cache --exclude=.cache \
  --exclude=host_test_env --exclude=container_up_runtime --exclude='.env*' \
  --exclude=.worktree --exclude=.worktrees --exclude='./dist' \
  --exclude='./tmp' --exclude='./temp' --exclude='./htmlcov' --exclude=coverage.xml --exclude='./deploy/local' .
cp vendor/opencode ../opencode-delivery/opencode
tar -tzf ../opencode-delivery/agent-source.tar.gz | grep -E 'opencode_plugin/(dist/|package.json|snapshot.py)'
```

每个镜像单独一个 tar，脚本会检查两个必需镜像都存在，并校验每个 tar 仅含对应镜像，生成独立 `.sha256` 文件。

| 镜像包 | 包内唯一镜像 | 等价的单独导出命令 |
| --- | --- | --- |
| `agent-container-up.tar` | `agent-container-up:opencode-2.5.1` | `docker save -o ../opencode-delivery/agent-container-up.tar agent-container-up:opencode-2.5.1` |
| `agent-opencode.tar` | `agent-opencode:adapter-v1-opencode-2.5.1-bwrap011` | `docker save -o ../opencode-delivery/agent-opencode.tar agent-opencode:adapter-v1-opencode-2.5.1-bwrap011` |

| 交付文件 | 放到哪里 | 说明 |
| --- | --- | --- |
| `agent-container-up.tar`、`agent-opencode.tar` 及各自 `.sha256` | 每个可调度节点的 `/tmp/opencode-delivery/` | 正式环境 166、168 均导入这两个独立包 |
| `agent-source.tar.gz` | 文件存储机的 `/tmp/opencode-delivery/` | 正式环境是 166；单节点 NFS 是其存储机 |
| `opencode` | 安装目标的 `/tmp/opencode-delivery/` | 正式环境在 166 安装到共享目录；单节点环境安装到运行节点本地 |
| 同版本 `deploy/environments/<环境>/k8s/` 清单 | kubectl 操作机 | 保留现场修改的 namespace、路径、地址 |

传输示例：先 `ssh USER@HOST 'mkdir -p /tmp/opencode-delivery'`，再 `scp ../opencode-delivery/文件名 USER@HOST:/tmp/opencode-delivery/`。

## 3. 导入镜像

先在操作机执行 `kubectl get nodes -o wide` 确认实际容器运行时。两个包逐一导入：每次将 `IMAGE_TAR` 设为上一节表中的包名，再选择对应运行时命令。

```bash
export IMAGE_TAR=agent-container-up.tar
# 第二次设置为 agent-opencode.tar
cd /tmp/opencode-delivery
sha256sum -c "$IMAGE_TAR.sha256"
```

| 运行时 | 导入命令 | 检查命令 |
| --- | --- | --- |
| containerd | `sudo ctr -n k8s.io images import "/tmp/opencode-delivery/$IMAGE_TAR"` | `sudo ctr -n k8s.io images list` |
| K3s | `sudo k3s ctr images import "/tmp/opencode-delivery/$IMAGE_TAR"` | `sudo k3s ctr images list` |
| Docker 运行时 | `docker load -i "/tmp/opencode-delivery/$IMAGE_TAR"` | `docker images` |

两个包都校验和导入完成后再启动服务。仅向 Docker load 不能供使用 containerd 的集群使用。

使用内网镜像仓库时，同步修改 `backend.yaml` 两个容器的 image、实际总表 `control.bucket_pool.image` 和同步清单的 image；私有仓库认证也须覆盖动态 bucket 和同步 Job。

## 4. 安装源码、程序和配置

以下初始化命令仅用于首次部署。在**文件存储机**选择参数；正式环境默认使用样板中的全部 frontend，可删去不用的条目，并同步调整 `FRONTENDS`。

```bash
export DEPLOY_ROOT=/data/mnt/opencode-sv-formal
export REGISTRY_TEMPLATE=deploy/environments/formal/common/frontends.json.sample
export FRONTENDS='qxt-main qxt-zb web-main web-wd web-stream web-yk'
```

| 单节点示例改用 | 值 |
| --- | --- |
| `DEPLOY_ROOT` | `/data/opencode_backend_k8s` |
| `REGISTRY_TEMPLATE` | `deploy/environments/reference/common/frontends.json` |
| `FRONTENDS` | `web-test` |

```bash
sudo tar -xzf /tmp/opencode-delivery/agent-source.tar.gz -C "$DEPLOY_ROOT/source"
sudo cp -n "$DEPLOY_ROOT/source/$REGISTRY_TEMPLATE" "$DEPLOY_ROOT/common/frontends.json"
for FE in $FRONTENDS; do
  sudo mkdir -p "$DEPLOY_ROOT/common/$FE"/{config,app} "$DEPLOY_ROOT/data/workspaces/$FE"
  sudo cp -rn "$DEPLOY_ROOT/source/deploy/environments/reference/common/web-test/config/." "$DEPLOY_ROOT/common/$FE/config/"
  sudo cp -rn "$DEPLOY_ROOT/source/deploy/environments/reference/common/web-test/app/." "$DEPLOY_ROOT/common/$FE/app/"
  sudo mkdir -p "$DEPLOY_ROOT/common/$FE/app"/{docs,skills,templates}
  sudo sed -i "s@/mnt/common/web-test/@/mnt/common/$FE/@g" "$DEPLOY_ROOT/common/$FE/config/opencode-server.json"
  if ! sudo test -f "$DEPLOY_ROOT/common/$FE/app/templates/AGENTS.md"; then
    printf '%s\n' '使用中文回复。文件保存在当前用户工作目录，交付时调用 publish_attachment。' \
      | sudo tee "$DEPLOY_ROOT/common/$FE/app/templates/AGENTS.md" >/dev/null
  fi
done
sudoedit "$DEPLOY_ROOT/common/frontends.json"
```

逐个编辑 `common/<frontend>/config/opencode-server.json` 和 `user-permissions.yaml`；必填字段见[配置表](DEPLOYMENT_ENVIRONMENT.md#5-文件与配置)，不能保留模板凭据和模型占位值。

在**存储机本地**设置权限（NFS 不从客户端 chown）：

```bash
sudo chown -R 10001:10001 "$DEPLOY_ROOT/source" "$DEPLOY_ROOT/common"
sudo chmod -R a+rX "$DEPLOY_ROOT/source"
sudo chmod -R u+rwX,go-rwx "$DEPLOY_ROOT/common"
sudo chmod 0711 "$DEPLOY_ROOT/common"
for FE in $FRONTENDS; do
  sudo chmod 0711 "$DEPLOY_ROOT/common/$FE"
  sudo chmod -R a+rX "$DEPLOY_ROOT/common/$FE/app"
done
sudo chown -hR root:root "$DEPLOY_ROOT/data"
sudo chmod 0700 "$DEPLOY_ROOT/data"
```

另在 **state 所在节点**设置 `DEPLOY_ROOT` 后执行：正式环境为 166，单节点为唯一运行节点，即使 data 使用独立 NFS 存储机也是如此。

```bash
sudo chown -hR root:root "$DEPLOY_ROOT/state"
sudo chmod 0700 "$DEPLOY_ROOT/state"
```

| 目录 | 两套环境共用的权限约定 |
| --- | --- |
| data / state 及其内容 | `root:root`；顶层 `0700`，不放宽已有工作区的私有权限；单节点 state 在运行节点本地执行 |
| common 与 `common/<frontend>/` 两级目录 | `10001:10001 0711`，group/other 仅能穿越，不能列目录；这一步在递归收紧 common 权限之后执行 |
| common 内公共 `app/` 子树 | 保持 UID 10001 可写，同时 `a+rX`，且实际路径上的 common/frontend 父目录对 other 可穿越后，供 bwrap 内 UID 0 按绝对路径读取；目录通常 `0755`，普通文件 `0644` |
| common 内配置等非公开内容 | config 目录保持 `10001:10001 0700`，私有文件不增加 group/other 读权限；不对整个 common 执行 `a+rX` |

NFS 的 data 导出使用 `no_root_squash`，见[环境准备](DEPLOYMENT_ENVIRONMENT.md#4-单节点示例环境)。仅修改顶层 data 所有者不会修复已有 `workspaces/<frontend>/<user>`；在本地文件系统上，公共 app 或实际路径上的 common/frontend 父目录若仍为 `10001:10001 0700`，即使 workspace 已修好，沙箱仍无法访问公共文件。NFS 的访问结果还取决于服务端鉴权和 UID 映射；两种存储统一按上表设置，并通过[权限修复与验收](DEPLOYMENT_OPERATIONS.md#工作区权限修复与验收)中的所有权及实际 bwrap 检查。

安装二进制：正式环境在 **166**；单节点环境在**运行节点**设置对应 `DEPLOY_ROOT` 后执行。

```bash
sudo install -m 0555 /tmp/opencode-delivery/opencode "$DEPLOY_ROOT/opencode/opencode.new"
sudo mv -f "$DEPLOY_ROOT/opencode/opencode.new" "$DEPLOY_ROOT/opencode/opencode"
"$DEPLOY_ROOT/opencode/opencode" --version
```

| 最后核对 | 预期 |
| --- | --- |
| `source/opencode_plugin/dist/index.mjs`、`permissions.mjs`、`policy.mjs` | 存在且可读 |
| `source/opencode_plugin/package.json`、`snapshot.py` | 存在且可读 |
| 各 frontend 的 `config/`、`app/templates/AGENTS.md`、`data/workspaces/<frontend>/` | 与总表条目一致 |
| 每个可调度节点的 `opencode/opencode --version` | 与目标环境的发布版本一致 |
| 镜像标签、PVC、节点标签、总表路径 | 与所用清单一致 |

主服务、asset-sync 和 MCP 的源码都通过 source 挂载提供；修改同步代码后，下一次 Job 加载新源码。SDK 或 Python 依赖变化时重建共享的 `agent-container-up` 镜像。已有环境的更新方法见[更新服务](DEPLOYMENT_MANUAL.md#更新服务)，不要用示例覆盖实际 common。
