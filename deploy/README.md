# 部署目录

按环境选择目录，再读取该环境的说明。仓库保存可审阅的初始化模板，服务器 `common/` 中的文件才是实际运行配置；不要用仓库模板直接覆盖现有环境。

| 环境 | namespace | 配置所在节点及目录 | Gateway |
| --- | --- | --- | --- |
| [formal：正式环境](environments/formal/README.md) | `opencode-sv-formal` | 166：`/data/mnt/opencode-sv-formal/common` | 30080 |
| [reference：参考环境](environments/reference/README.md) | `opencode-sv` | 168：`/data/opencode_backend_k8s/common` | 30081 |

```text
deploy/
  environments/
    formal/
      common/frontends.json.sample   # 正式环境总表模板
      k8s/                          # 正式环境 Kubernetes 清单
    reference/
      common/frontends.json         # 参考环境总表模板
      common/web-test/config/       # frontend 配置样例
      common/web-test/app/skills/    # frontend 技能样例
      k8s/                          # 参考环境 Kubernetes 清单
  shared/
    asset-sync.env                  # 同步服务环境变量模板（不保存令牌值）
    minio/                          # 可选共享基础设施
    prompts/                        # 业务提示词原稿
  local/                            # 本机私有配置，Git 与交付包忽略
```

formal 初始化 frontend 时可复用 reference 的 `web-test/config`、`web-test/app` 样例，并按[安装说明](../docs/DEPLOYMENT_IMAGES.md#4-安装源码程序和配置)替换 frontend 路径、模型和权限。公共 MinIO 清单并非两个环境必须共用的线上实例。

## 现场配置核对

2026-12-15 通过 SSH 只读核对了两个环境的配置目录，未导出凭据或修改服务器。

| 项目 | formal | reference |
| --- | --- | --- |
| 实际 frontend | `qxt-main`、`qxt-zb`、`web-main`、`web-wd`、`web-stream`、`web-yk`、`web-mh` | `web-test`、`web-stream` |
| 仓库总表模板 | 前六个 frontend；不包含 `web-mh` | 仅 `web-test` |
| 每个 frontend 的配置 | `opencode-server.json`、`session-logging.json`、`user-permissions.yaml` | 同左 |
| 独立 `agent-resources.json` | 本次仅在 `web-mh/config/` 发现 | 本次仅在 `web-test/config/` 发现 |
| 总表属主、权限 | `10001:10001`、`0600` | `10001:10001`、`0600` |

formal 部分 frontend 仍有历史 `.bak-*` 文件，本次未清理远端备份。配置格式差异需要结合现场版本判断，不能通过复制模板补齐。SSH 映射及安全更新总表的方法见仓库根目录 `AGENTS.md`。

## 本地目录维护

`tmp/`、缓存、覆盖率报告和根目录旧镜像 tar 是可再生成产物。镜像交付使用 `scripts/package_backend_images.sh`，默认输出到仓库外的 `../opencode-delivery/`。开发虚拟环境、`vendor/` 和 `host_test_env/workspaces/` 不属于部署配置；不要因目录整理删除开发依赖或用户工作区。
