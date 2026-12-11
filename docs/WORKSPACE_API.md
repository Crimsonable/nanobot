# 用户工作区文件 API

工作区与 Agent 使用同一份共享存储。所有文档内能力均由本次接口实现；访问文件不需要聊天、request_id、session_id 或运行中的 bucket。网页新建文件、在线编辑保存、正文搜索、回收站不在本接口范围内，Agent 仍可生成和修改文件。

## 配置与部署

在统一 `frontends.json` 的 `control` 中配置，Gateway 和 CU 加载同一份配置：

```json
{
  "workspace": {
    "api_key": "替换为双方约定的固定key",
    "cors_origins": ["https://portal.example.com"],
    "file_bytes": 52428800,
    "batch_bytes": 1073741824,
    "batch_files": 5000,
    "batch_entries": 10000,
    "archive_bytes": 1073741824,
    "archive_files": 5000,
    "archive_entries": 10000,
    "spool_bytes": 4294967296,
    "workers": 4,
    "archive_workers": 2,
    "operation_seconds": 300,
    "task_ttl_seconds": 86400
  }
}
```

Key 未配置或为空时工作区接口拒绝访问。示例配置中的占位 Key 必须在部署时替换。此处不引入 JWT、登录服务或独立用户令牌：共享 Key 是接口准入凭据，服务信任调用方声明的 user_id。它不能阻止持有共享 Key 的调用方冒用另一个 user_id。

每个 frontend 使用自身 bucket.workspace_root 和 permissions_file。工作区权限沿用 `filesystem.workspace: read_write / read_only / none`，合并 defaults 与匹配 frontend/user 的覆盖项，每次操作读取。individual 模式的 Agent 挂载权限仍须通过桶重建应用变更，见运行文档。

生产文件操作要求 Linux，使用逐层目录句柄和 O_NOFOLLOW，拒绝符号链接、硬链接和特殊文件。重命名优先使用 renameat2(RENAME_NOREPLACE)；NFS 等文件系统不支持时，使用排他创建目录／硬链接逐项移动，仍不覆盖已有内容，但整个目录移动不具备原子性。回退中途失败返回 PARTIAL_RENAME、moved_entries 和 new_name，前端刷新新旧位置，不假设自动回滚。已有不受支持条目会使包含它的扫描失败，不会悄悄漏项或报告大小为零。

Gateway 新增 `/mnt/env` 共享卷挂载，两个 Kubernetes 清单已更新。用户内容在 `workspace_root/frontend/user`；暂存和 ZIP 在同卷 `workspace_root.parent/.workspace-transfer/<identity_id>/`，不在用户工作区内。不要将暂存目录挂进 Agent 用户目录。预留实际磁盘空间，spool_bytes 是 Gateway 实例的逻辑暂存配额，不代替文件系统剩余空间检查／存储告警。

仍采用当前单副本 Gateway / CU 和 SQLite 单写者模型。Gateway 管文件与传输任务，CU 是工作区归属登记的唯一写者。重启后读取既有任务记录恢复，不需要 Redis、额外队列或 MinIO 同步。

## 公共协议

本文 `B` 始终表示完整前缀：

```text
/api/v1/frontends/{frontend_id}/users/{user_id}/workspace
```

frontend_id 和 user_id 都是必填 URL 路径段，前端应编码各段，不要在 JSON 中重复传入身份。frontend 必须已注册。所有请求，包括状态查询、预览、HEAD、ZIP 下载，携带：

```http
X-API-Key: <固定key>
```

条目、分页游标和任务与工作区绑定，其他 frontend/user 路由不能复用。`root` 指当前路由用户的根目录。服务端不接收绝对文件路径。

除文件流外，成功响应是 JSON；确定的元数据不返回 null。目录大小是全部后代普通文件的字节总数，空目录为 0，统计失败返回错误。大小不是磁盘块占用量，mtime 是该条目自己的修改时间；结果反映扫描时观察到的文件状态，不是与 Agent 互斥的存储快照。

统一条目示例：

```json
{
  "entry_id": "由后端生成的定位标识",
  "parent_id": "root",
  "name": "项目资料",
  "type": "directory",
  "relative_path": "项目资料",
  "size_bytes": 1024,
  "modified_at": "2026-12-03T02:30:00+00:00",
  "version": "后端生成的版本"
}
```

type 为 file 或 directory。entry_id 按身份和相对路径定位，不是访问凭据或永久文件 ID。重命名返回新 ID，旧路径不自动重定向；若原路径被重新使用，必须凭最新 version 执行修改／删除。

## 接口一览

| 方法与路径 | 成功状态 | 作用 |
| --- | --- | --- |
| POST B/ensure | 200 | 创建／获取工作区 |
| GET B/entries | 200 | 按层列目录并分页 |
| POST B/directories | 201 | 新建空目录 |
| PATCH B/entries/{entry_id} | 200 | 文件／目录重命名 |
| DELETE B/entries/{entry_id} | 200 | 删除文件／整个目录 |
| GET B/search | 200 | 全工作区名称搜索 |
| POST B/uploads | 201 | 创建幂等上传批次 |
| PUT B/uploads/{upload_id}/items/{item_id}/content | 200 | 上传或重传单文件 |
| POST B/uploads/{upload_id}/items/{item_id}/retry | 200 | 重试目录项，或重新准备文件项 |
| GET B/uploads/{upload_id} | 200 | 每项状态与批次进度 |
| GET / HEAD B/entries/{entry_id}/content | 200 / 206 | 单文件下载或预览 |
| POST B/archives | 202 | 创建 ZIP 任务 |
| GET B/archives/{archive_id} | 200 | 查询 ZIP 状态 |
| GET / HEAD B/archives/{archive_id}/content | 200 / 206 | 下载完成的 ZIP |

## 获取工作区和目录

`POST B/ensure` 无请求体。CU 幂等登记 frontend+user，检查用户名目录清洗碰撞后创建根目录，不创建会话或 bucket。返回 workspace_id、frontend_id、user_id、root（完整条目）、access 和 limits。用户第一次打开网页必须先调用；其他操作不会自行重建丢失目录。

`GET B/entries?parent_id=root&page_size=100`：parent_id 必填；page_size 为 1–200，默认 100；后续页传 cursor。按目录优先、名称大小写折叠、相对路径排序，只返回直接子项，目录大小递归统计。

```json
{"parent_id":"root","items":[],"total":0,"has_more":false,"next_cursor":""}
```

cursor 有效期 5 分钟，绑定身份、查询条件和枚举内容。每页重新扫描真实文件系统，包括 Agent 的直接修改；结果变化返回 409 CURSOR_STALE，前端重新请求第一页。不会用旧目录缓存继续展示已删除条目。扫描并发由 workers 限制，超时返回 SCAN_TIMEOUT。

## 上传文件、文件夹、进度与重试

`POST B/uploads` 请求：

```json
{
  "client_batch_id": "客户端生成并保留的批次编号",
  "target_directory_id": "root",
  "entries": [
    {"client_item_id":"d1","type":"directory","relative_path":"项目资料"},
    {"client_item_id":"d2","type":"directory","relative_path":"项目资料/空目录"},
    {"client_item_id":"f1","type":"file","relative_path":"项目资料/说明.txt","size_bytes":5}
  ]
}
```

target_directory_id 必填。Portal 默认填写当前打开目录，用户另选时改为所选目录；目标失效／无权限直接报错，不回退根目录。目录清单必须显式包含所有中间目录及空目录，包含所选文件夹原名。浏览器不能只依靠 FileList 推导空目录，应枚举目录项；目录选择 API 的浏览器兼容范围由 Portal 明确支持。

每个文件必须提供实际 size_bytes（零字节文件为 0）；sha256 可选，传入时为小写 64 位十六进制。目录 size_bytes 只能为 0，不传摘要。client_item_id 和 relative_path 在批次内分别唯一；路径禁止绝对路径、空组件、`.`、`..`、反斜杠和控制字符，最多 128 层。

同一身份的 client_batch_id + 完全相同清单返回原批次；改清单复用编号返回 BATCH_CONFLICT。部分路径冲突记录为对应项失败，独立项可继续。顶层同名目录不自动合并、不自动改名，失败目录的后代不会落到其他位置。

响应包含 upload_id、frontend_id、user_id、status、items、total_items、total_files、completed_items、failed_items、completed_files、total_bytes、received_bytes、expires_at。每项包含 item_id、client_item_id、type、relative_path、size_bytes、sha256、status、received_bytes；成功后包含 entry，失败后包含 error。

目录在创建批次时按父子顺序创建。文件逐项调用 PUT，Content-Type 使用 application/octet-stream，请求体是原始字节。每文件状态：

```text
pending → receiving → committing → succeeded
任一失败 → failed
```

批次状态是 pending、uploading、succeeded、partial_success、failed。目录不计入 total_bytes，但计入 total_items / completed_items。

Portal 用上传事件显示每文件／整体发送字节进度；发送达到 100% 后显示“等待远端写入”。后端写完、fsync、校验大小和摘要、无覆盖提交到共享盘并验证目标后才标记 succeeded。成功表示内容已进入 Agent 使用的目录且符合当前读取策略，不表示 Agent 已执行读取动作。上传中间数据不出现在用户目录。

`GET B/uploads/{upload_id}` 可轮询，无需进度推送。失败文件可用原 PUT 地址重传；响应丢失先查询，已成功项重复 PUT 必须内容一致，不会覆盖。错误路径／同名问题未解决时重试仍失败。

`POST B/uploads/{upload_id}/items/{item_id}/retry` 无请求体：目录项重新尝试创建，文件项重新准备后再 PUT。祖先目录失败时先重试祖先；如果目录已被替换则拒绝，不能把原批次转移到新目录。成功项保持成功。需要更名或更换目标时创建新批次。

重启恢复保留成功项，接收中断项变为可重试失败；提交临界阶段核对目标文件与暂存记录。过期任务不再接受重试，后台每 30 秒清理临时内容和任务记录，已经提交到工作区的用户文件不受影响。

上传成功后，Portal 可将返回的 entry.relative_path 作为聊天入站接口附件的 path，例如 `attachments: [{"path":"项目资料/说明.txt"}]`，并使用同一个 frontend_id 和 user_id。同步聊天可以通过 `project_path` 选定工作目录。附件 path 始终相对于用户工作区根，Agent 的相对输出路径则从该会话的工作目录开始。聊天成果向外发布仍使用原附件发布链路。

## 下载和预览

`GET B/entries/{entry_id}/content?disposition=attachment` 下载；`disposition=inline` 预览。默认 attachment。返回原始文件流、Content-Type、Content-Length、Content-Disposition（UTF-8 原文件名）、ETag、Accept-Ranges、X-Content-Type-Options。

支持单段 Range（包括后缀范围），成功 206；无效／多段范围返回 416 和 Content-Range。HEAD 返回元数据不返回文件体；If-None-Match 命中返回 304，If-Range 不匹配返回完整内容。

inline 支持文本、PNG/JPEG/GIF/WebP/BMP 和 PDF；文本统一用 text/plain 防止作为活动网页执行，其他类型降为 attachment。Portal 负责文本、图片、PDF 渲染，无后端转换服务。图片可先带 Key 获取 Blob；PDF 阅读器请求同样带 Key，不要将 Key 放在 URL 查询串。大文件下载不应由前端一次性加载为大 Blob。

配置的 CORS origins 可发送 X-API-Key、Range 等请求头，并读取文件名、长度、Content-Range、ETag。

## 文件夹 ZIP

`POST B/archives` 请求 `{"directory_id":"条目标识或root"}`。先实际扫描并检查总源字节数、文件数、包含根目录的总条目数，超限立即返回 413 ARCHIVE_LIMIT；正常返回 202 和 archive_id、identity、status、filename、source_size_bytes、file_count、entry_count、expires_at。

`GET B/archives/{archive_id}` 查询 queued → running → succeeded / failed。成功时增加真实 size_bytes、sha256，失败时增加 error。完成前请求 content 返回 409 ARCHIVE_NOT_READY。

ZIP 保留所选目录原名及多层结构，显式写入所有目录条目，包含空目录和空的根目录。后台有并发、源字节数、条目数、时间及暂存配额检查。读取前后校验文件版本、完成前重扫目录；发现变化返回 SOURCE_CHANGED，需要创建新任务。该检测不等同于文件系统原子快照。

成功 ZIP 可使用 GET/HEAD content 下载，文件名为原目录名.zip，支持同样的 Range 协议。重启后 queued/running 任务重做，succeeded 文件保留至过期；失败和过期临时包会清理。

## 新建、重命名、删除

`POST B/directories`：`{"parent_id":"root","name":"空目录"}`，返回完整目录条目。name 是单层名称，成功 size_bytes=0，同名返回 409。

`PATCH B/entries/{entry_id}`：`{"new_name":"新名称","version":"当前版本"}`。只在原父目录内改名，不移动到其他目录。版本不匹配返回 VERSION_CONFLICT；同名返回 NAME_CONFLICT，不覆盖。成功返回新条目，文件夹更名后前端刷新整个子树的定位标识。根目录不能改名。

`DELETE B/entries/{entry_id}?version=当前版本`：Portal 必须先显示“删除后不可恢复”，用户确认后调用。后端校验边界、权限、版本，删除文件或递归删除子项，完成后返回 `{"deleted":true,"deleted_entries":数量}`。根目录禁止删除。没有回收站或撤销接口。

递归删除中途出错返回失败，error.deleted_entries 表示已经删除的数量；前端必须刷新目录，不假设事务回滚。列目录和搜索每次读取实际文件系统，删除完成后不再返回旧条目。指向已删除目录的未完成上传会失败，不会重建它。

Gateway 的工作区锁只协调网页操作。Agent 的文件操作并不加入这把锁；版本检查发现变化时报错，已打开文件的并发编辑也可能中断下载。Agent 后续主动创建同名内容是新的文件操作。

## 名称搜索

`GET B/search?q=报告&page_size=100&cursor=...`。q 必填（1–255 字符），对整个个人工作区的文件名／目录名进行大小写不敏感的部分匹配，包含未展开目录，不搜索正文。

返回与目录分页相同的结构；每项含 relative_path、parent_id、entry_id，Portal 可用相对路径和逐层目录接口定位。目录大小同样实际计算。分页变化／过期返回 CURSOR_STALE，扫描失败返回错误，不把失败当成空结果。

## 错误及前端处理

```json
{"error":{"code":"NAME_CONFLICT","message":"an entry with this name already exists","retryable":false}}
```

| HTTP | 示例 code | 处理 |
| --- | --- | --- |
| 400 / 422 | INVALID_PATH、INVALID_NAME、MISSING_DIRECTORY、请求模型校验错误 | 修正请求；422 使用 FastAPI detail 格式 |
| 401 | INVALID_API_KEY | 检查固定 Key |
| 403 | WORKSPACE_FORBIDDEN、ROOT_PROTECTED、PATH_FORBIDDEN、UNSUPPORTED_ENTRY | 不盲目重试 |
| 404 | FRONTEND_NOT_FOUND、WORKSPACE_NOT_FOUND、ENTRY_NOT_FOUND、TASK_NOT_FOUND | 校验身份／目标；工作区先 ensure |
| 409 | NAME_CONFLICT、TARGET_CHANGED、VERSION_CONFLICT、CURSOR_STALE、CONTENT_MISMATCH、ITEM_BUSY、ARCHIVE_NOT_READY、PARTIAL_RENAME | 按错误刷新、等待或修正内容；部分重命名刷新新旧位置 |
| 410 | TASK_EXPIRED | 创建新批次／任务；清理后该 ID 返回 404 |
| 413 | UPLOAD_LIMIT、FILE_TOO_LARGE、ARCHIVE_LIMIT | 拆小批次或调整配置 |
| 416 | INVALID_RANGE | 使用有效单段 Range |
| 503 | STORAGE_ERROR、POLICY_UNAVAILABLE、SPOOL_FULL、SCAN_TIMEOUT、UPLOAD_INTERRUPTED、ARCHIVE_TIMEOUT | 查看 retryable 和服务状态 |

CU 调用错误沿用现有 Gateway 的 detail 响应；工作区目录归属碰撞会拒绝创建，不能通过改写路径占用别人的目录。

## 验证

在 Linux、Python 3.12+ 环境安装项目测试依赖后运行：

```bash
python -m pytest tests/backend/test_workspace_api.py -q
python -m pytest tests -q
```

测试使用真实 CU/Gateway ASGI 路由与本地 Linux 文件系统，不需要模型、Kubernetes 或 MinIO。部署验收应按实际存储拓扑检查上传后 Agent 新打开文件可见、权限挂载一致、无覆盖提交／重命名支持，以及磁盘空间和反向代理上传／请求超时配置。使用 NFS 时，还需在实际 NFS 两节点验证这些行为。本次 opencode-sv 的本地 XFS 共享卷实机结果见 [部署验收记录](WORKSPACE_DEPLOYMENT_VALIDATION.md)。
