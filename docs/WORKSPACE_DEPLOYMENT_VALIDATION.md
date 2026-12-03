# 工作区接口实机部署验收

验收日期：2026-12-03。发布标识：`20261203-a4f7`。仅更新 `opencode-sv`，全部工作区后端能力已部署，并通过真实 Agent 读写验证。

## 部署范围

| 项目 | 实际配置 |
| --- | --- |
| 控制节点 | `192.168.199.166`，SSH 经 `192.168.137.144:22166` |
| 运行节点 | `192.168.199.168`，SSH 经 `192.168.137.144:22168` |
| Namespace / Deployment | `opencode-sv` / `container-up` |
| Gateway 内网地址 | `http://192.168.199.168:30081`，166 节点同端口亦验收通过 |
| 健康检查 | `/health/ready` |
| 在线接口说明 | `/docs`、`/openapi.json` |
| 源码 | 168 节点 `/data/opencode_backend_k8s/source` |
| 实际配置 | 168 节点 `/data/opencode_backend_k8s/common/frontends.json` |
| 工作区存储 | 168 节点本地 XFS，`/data/opencode_backend_k8s/data/workspaces` |
| 控制端镜像 | `agent-container-up:opencode-2.3.2` |
| Agent 镜像 | `agent-opencode:opencode-2.3.2-bwrap011` |

本服务的 CU、Gateway 和 Agent 在 168 节点共享工作区卷；此次新增 Gateway 的 `/mnt/env` 挂载。实机使用本地 XFS，不是 NFS。本次结果不代替未来 NFS 部署的跨节点存储验收。

上传更新包前已核对现有镜像、Python 依赖、OpenCode 2.3.2 和插件文件；运行环境依赖与项目锁定版本一致，没有缺失项。更新包包含运行源码、接口文档和测试；未安装远端系统包、拉取额外镜像或替换插件。

发布前隔离入口、确认无在途请求、停止单副本服务、备份并更新源码与配置，再恢复服务。保留现有 frontend 注册项、模型和回调配置。清理测试记录时再次短暂隔离入口，停止 SQLite 写者后仅删除本次测试记录，随后恢复服务。

## 鉴权与前端接入

14 个业务接口统一使用 `X-API-Key` 固定 Key，URL 必须包含 `frontend_id` 和 `user_id`：

```text
/api/v1/frontends/{frontend_id}/users/{user_id}/workspace
```

实际 Key 存在 `control.workspace.api_key`；不将其写入仓库或验收日志。本机交接文件：`C:/Users/54217/.codex/backups/opencode-sv-20261203-a4f7/workspace-access.json`。

此次配置的 CORS 来源沿用已有 Web 回调来源：`http://192.168.199.168:48080`、`http://192.168.48.104:48080`。Portal 如使用其他域名或端口，需要同步修改 `control.workspace.cors_origins` 并重启 CU/Gateway。

已有 frontend 为 `web-test` 和 `web-stream`。完整请求、响应、状态机与错误处理见 [工作区 API](WORKSPACE_API.md)。

## 实机验证

在 Gateway 容器内经控制节点 NodePort 请求实际服务，39 项断言全部通过：

| 能力 | 验证内容 |
| --- | --- |
| 身份和鉴权 | 错误 Key 拒绝；未知 frontend 拒绝；frontend/user 隔离；CORS 预检 |
| 对话前工作区 | 未创建聊天即可 ensure 和列目录；初始化三个独立测试身份 |
| 文件夹上传 | 中文原名、多层目录、空目录、零字节文件、文本、图片、PDF |
| 上传状态和重试 | 幂等批次、部分成功、单项重试、发送中可观察进度、提交后成功、重复成功请求不覆盖 |
| 存储可见性 | 上传字节进入 Agent 共享目录；上传中不出现最终文件；目录大小为实际递归字节总数 |
| 下载与预览 | 原始文本、PNG、PDF、UTF-8 文件名、Range、HEAD、无效 Range |
| 文件操作 | 新建目录、文件和目录重命名、旧路径失效、版本冲突、单文件删除、根目录保护 |
| 搜索和分页 | 未展开目录的名称搜索、目录分页、搜索分页、删除后搜索不再返回 |
| 边界与限制 | 路径越界、同名不合并、失效目标不回退根目录、上传大小限制 |
| ZIP | 后台打包、原目录名、多层结构、空目录、任务身份隔离、实际文件大小超限 |
| Agent 双向连通 | 读取上传文件，生成新文件，工作区接口列出并下载，内容逐字节一致 |
| 删除与清理 | 递归删除完整目录，测试根目录内容归零 |

真实 Agent 请求通过现有 `/inbound-sync/web-test` 提交，使用测试专属用户和聊天。提示中未提供文件内随机内容；Agent 必须读取已上传文件并写出 `agent-confirm.txt`，随后 API 下载结果与原文件逐字节比较一致。该验收覆盖“前端上传 → Agent 读取 → Agent 写回 → 前端下载”完整链路。

清理后重新验证：两个节点的 `/health/ready` 均返回 200；测试工作区返回 404；错误 Key 返回 401；OpenAPI 中 14 个操作均声明身份路径参数和 API Key 鉴权。

## 回归测试

工作区测试覆盖真实 Linux 文件操作、CU/Gateway 路由、权限、隔离、重试、重启恢复、竞态、限制、流式读取、ZIP，以及配置和 OpenAPI。

```bash
python -m pytest tests -q --tb=short
```

最终完整回归：**355 passed，5 skipped，3 warnings**，耗时 175.70 秒。警告来自已有第三方依赖的弃用提示。工作区新增用例在 Linux 环境实际执行；原始实机断言结果保存在本机备份目录的 `smoke-result.jsonl`。

## 环境清理与未变范围

- 通过 OpenCode API 删除测试会话，并确认会话不存在。
- 删除三个测试工作区、上传和 ZIP 暂存，以及仅属于测试的工作区、上传项、ZIP、请求和会话记录。
- 清理后 CU 为 68 条业务记录、Gateway 为 59 条，与验收前一致；SQLite 完整性检查通过。
- 验收复用已有 Agent bucket；10 个 bucket Deployment 名称与验收前一致，没有新增测试 bucket。
- `opencode-sv-formal` 的 15 个 Deployment UID/版本、3 个 Pod UID、配置哈希和 35 个 Python 源文件哈希全部与部署前一致。
- 最终删除两个节点的部署暂存目录、预检源码副本、上传压缩包和测试脚本；备份与验收记录只保留在本机。

原源码、配置、部署快照、数据库离线备份及验收记录保存在本机 `C:/Users/54217/.codex/backups/opencode-sv-20261203-a4f7`。如需回滚，应先隔离并排空请求，恢复原源码和配置及对应挂载；数据库备份仅供恢复评估，不能直接覆盖上线后新增的业务记录。
