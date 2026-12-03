# opencode-sv 前端工作区联调说明

适用环境：2026-12-03 已部署的 `opencode-sv`。本文覆盖工作区全部 14 个接口，前端可按文末顺序完成联调。

## 1. 服务地址与固定 Key

| 项目 | 联调配置 |
| --- | --- |
| Base URL | `http://192.168.199.168:30081` |
| 同集群可用入口 | `http://192.168.199.166:30081` |
| Swagger | `http://192.168.199.168:30081/docs` |
| OpenAPI JSON | `http://192.168.199.168:30081/openapi.json` |
| 健康检查 | `GET http://192.168.199.168:30081/health/ready` |
| 鉴权请求头 | `X-API-Key` |
| 固定 Key | `{{WORKSPACE_API_KEY}}` |
| 已注册 frontend_id | `web-test`、`web-stream`；必须与聊天接口使用的 frontend 一致 |
| user_id | 前端当前登录用户的稳定 ID；本文举例 `u_10001`，实际使用真实用户 ID |

上述地址是内网地址，浏览器所在网络必须能访问 `192.168.199.0/24` 的对应服务。已有 `192.168.137.144:22166`、`:22168` 映射的是 SSH，不是 HTTP 服务地址；不能把它们填为 Base URL。若前端只能访问 `192.168.137.144`，需要另行提供 HTTP 转发入口。

当前已放行的浏览器跨域来源：

```text
http://192.168.199.168:48080
http://192.168.48.104:48080
```

其他来源（含 `localhost`、不同端口、HTTPS 来源）需要加入后端 `control.workspace.cors_origins` 后重启生效。HTTPS 页面访问当前 HTTP 接口可能被浏览器按混合内容拦截，此时应通过 HTTPS 反向代理或前端同源代理访问。

本文仓库版本用 Key 占位符；直接转发用的交接副本会填入当前真实 Key。不要将带真实 Key 的交接副本提交到公开仓库。

## 2. 公共约定

所有工作区请求必须包含两个身份参数，均放在 URL 路径中：

```text
/api/v1/frontends/{frontend_id}/users/{user_id}/workspace
```

下文用 `B` 代表当前用户完整请求前缀，例如：

```text
B = http://192.168.199.168:30081/api/v1/frontends/web-test/users/u_10001/workspace
```

每个工作区接口都带以下请求头，下载、预览、状态轮询和 HEAD 请求也相同：

```http
X-API-Key: <上表固定 Key>
```

JSON 请求增加 `Content-Type: application/json`；文件上传 PUT 使用 `application/octet-stream` 和原始文件字节，不使用 FormData，不做 Base64 包装。无需 JWT、Cookie 或额外登录接口。

成功 JSON 直接返回对象，没有外层 `code/data/message` 包装。下载返回原始文件流。请求体不要额外添加 `frontend_id`、`user_id`；身份以 URL 为准，JSON 请求模型不接受未声明字段。

`root` 是当前身份的工作区根目录。`entry_id`、`version`、`upload_id`、`item_id`、`archive_id` 和 `next_cursor` 必须使用服务端实际返回值。本文 `<entry_file>` 等是便于阅读的示例占位符，不能直接发送。时间、大小、ID、版本示例不代表线上已有数据，各接口示例可以独立阅读。

不要自行拼接或解码 entry_id，不要传服务器绝对路径。所有动态 URL 路径段使用 `encodeURIComponent`，查询参数使用 `URLSearchParams`。

### 文件和目录条目结构

```json
{
  "entry_id": "<entry_file>",
  "parent_id": "<entry_folder>",
  "name": "hello.txt",
  "type": "file",
  "relative_path": "资料/hello.txt",
  "size_bytes": 5,
  "modified_at": "2026-12-03T08:00:00+00:00",
  "version": "<version_file>"
}
```

| 字段 | 含义 |
| --- | --- |
| entry_id | 当前身份下的条目标识；根目录是 `root` |
| parent_id | 父目录标识；根目录自身的 parent_id 也是 `root` |
| name | 文件名或目录名 |
| type | `file` / `directory` |
| relative_path | 相对当前用户工作区根目录的路径；根目录为 `""` |
| size_bytes | 文件实际字节数；目录为所有后代文件字节数之和；空目录为 0 |
| modified_at | ISO 8601 时间，包含时区 |
| version | 修改/删除时需要提交的版本；使用最新返回值 |

### 默认限制

| 限制 | 当前值 |
| --- | --- |
| 单文件上传 | 50 MiB = 52,428,800 字节 |
| 单批上传总字节数 | 1 GiB = 1,073,741,824 字节 |
| 单批文件数 / 总条目数 | 5,000 文件 / 10,000 条目，目录也算条目 |
| ZIP 源文件总字节数 | 1 GiB |
| ZIP 文件数 / 总条目数 | 5,000 文件 / 10,000 条目，含所选根目录 |
| 列表页大小 | 默认 100，范围 1–200 |
| 分页游标有效期 | 5 分钟，数据变化也会失效 |
| 上传批次 / ZIP 任务保留时间 | 24 小时；用户已上传成功的文件不会因任务过期被删除 |

前端以 ensure 返回的 `limits` 为准，不必写死上限。新建和重命名单层名称最多 255 字符，同时受文件系统 UTF-8 字节长度上限约束；上传路径最多 128 层。

## 3. 接口一览

| 编号 | 方法 | 路径（接在 B 后） | 成功状态 |
| --- | --- | --- | --- |
| 1 | POST | `/ensure` | 200 |
| 2 | GET | `/entries` | 200 |
| 3 | POST | `/directories` | 201 |
| 4 | PATCH | `/entries/{entry_id}` | 200 |
| 5 | DELETE | `/entries/{entry_id}` | 200 |
| 6 | GET | `/search` | 200 |
| 7 | POST | `/uploads` | 201 |
| 8 | PUT | `/uploads/{upload_id}/items/{item_id}/content` | 200 |
| 9 | GET | `/uploads/{upload_id}` | 200 |
| 10 | POST | `/uploads/{upload_id}/items/{item_id}/retry` | 200 |
| 11 | GET / HEAD | `/entries/{entry_id}/content` | 200 / 206 |
| 12 | POST | `/archives` | 202 |
| 13 | GET | `/archives/{archive_id}` | 200 |
| 14 | GET / HEAD | `/archives/{archive_id}/content` | 200 / 206 |

## 4. 获取工作区

进入工作区页面时首先调用，无需用户先发起聊天。

```http
POST B/ensure
X-API-Key: <固定 Key>
```

无请求体。成功 `200`：

```json
{
  "workspace_id": "<workspace_id>",
  "frontend_id": "web-test",
  "user_id": "u_10001",
  "root": {
    "entry_id": "root",
    "parent_id": "root",
    "name": "u_10001",
    "type": "directory",
    "relative_path": "",
    "size_bytes": 0,
    "modified_at": "2026-12-03T08:00:00+00:00",
    "version": "<version_root>"
  },
  "access": "read_write",
  "limits": {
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

重复调用是幂等的。`access` 为 `read_only` 时前端禁用上传、新建、重命名和删除；无访问权限时返回 403。后续接口不会自动创建缺失的工作区。

## 5. 按层列目录与分页

```http
GET B/entries?parent_id=root&page_size=100
```

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| parent_id | 是 | `root` 或目录 entry_id |
| page_size | 否 | 默认 100，最大 200 |
| cursor | 否 | 下一页传上次 next_cursor；第一页不传 |

成功 `200`：

```json
{
  "items": [
    {
      "entry_id": "<entry_folder>",
      "parent_id": "root",
      "name": "资料",
      "type": "directory",
      "relative_path": "资料",
      "size_bytes": 5,
      "modified_at": "2026-12-03T08:00:00+00:00",
      "version": "<version_folder>"
    }
  ],
  "total": 1,
  "has_more": false,
  "next_cursor": "",
  "parent_id": "root"
}
```

只返回当前目录直接子项，目录优先、名称排序。空目录返回 `items: []`、`total: 0`。进入子目录时使用该项的 entry_id 作为 parent_id。

有下一页时 `has_more: true`，保留同样的 parent_id 和 page_size，带 next_cursor 请求。收到 `409 CURSOR_STALE` 时清空旧分页并重新请求第一页。

## 6. 新建文件夹

```http
POST B/directories
Content-Type: application/json
```

```json
{"parent_id":"root","name":"新建文件夹"}
```

成功 `201`：

```json
{
  "entry_id": "<entry_new_folder>",
  "parent_id": "root",
  "name": "新建文件夹",
  "type": "directory",
  "relative_path": "新建文件夹",
  "size_bytes": 0,
  "modified_at": "2026-12-03T08:00:00+00:00",
  "version": "<version_new_folder>"
}
```

name 为单层名称，不能包含 `/`。同名返回 `409 NAME_CONFLICT`，不会覆盖或自动加后缀。

## 7. 文件或文件夹重命名

```http
PATCH B/entries/<entry_file>
Content-Type: application/json
```

```json
{"new_name":"hello-v2.txt","version":"<version_file>"}
```

成功 `200`：

```json
{
  "entry_id": "<entry_file_renamed>",
  "parent_id": "<entry_folder>",
  "name": "hello-v2.txt",
  "type": "file",
  "relative_path": "资料/hello-v2.txt",
  "size_bytes": 5,
  "modified_at": "2026-12-03T08:00:00+00:00",
  "version": "<version_file_renamed>"
}
```

文件夹同样调用。只能在原父目录改名，不是移动接口。成功后使用新的 entry_id/version，并刷新目录；文件夹更名需刷新子树。旧路径标识不自动跳转到新路径。工作区根目录不能改名。

版本不匹配返回 `409 VERSION_CONFLICT`；同名返回 `409 NAME_CONFLICT`。部分移动失败可能返回 `PARTIAL_RENAME`，此时刷新原位置和新位置。

## 8. 删除文件或整个文件夹

前端先二次确认并提示“删除后不可恢复”，确认后请求：

```http
DELETE B/entries/<entry_file>?version=<version_file>
```

无请求体，version 是必填查询参数。删除单文件成功 `200`：

```json
{"deleted":true,"deleted_entries":1}
```

删除目录会递归删除全部子项，deleted_entries 包括所选目录本身。成功后刷新当前目录及搜索结果。工作区根目录禁止删除；失败响应可能含已删除条目数，不能假设失败会回滚。

## 9. 全工作区名称搜索

```http
GET B/search?q=hello&page_size=100
```

q 必填，1–255 字符。大小写不敏感的部分名称匹配，覆盖未展开目录，不搜索文件正文。分页参数与列表相同。

成功 `200`：

```json
{
  "items": [
    {
      "entry_id": "<entry_file>",
      "parent_id": "<entry_folder>",
      "name": "hello.txt",
      "type": "file",
      "relative_path": "资料/hello.txt",
      "size_bytes": 5,
      "modified_at": "2026-12-03T08:00:00+00:00",
      "version": "<version_file>"
    }
  ],
  "total": 1,
  "has_more": false,
  "next_cursor": "",
  "parent_id": "root"
}
```

响应外层 parent_id 固定为搜索起点 `root`；每个 item.parent_id 才是其实际父目录。定位结果时使用条目 parent_id 和 relative_path。

## 10. 创建上传批次

### 单文件和多文件

上传实际分为“登记清单”和“逐个 PUT 文件内容”两步。创建批次不代表文件已上传。

```http
POST B/uploads
Content-Type: application/json
```

```json
{
  "client_batch_id": "upload-20261203-001",
  "target_directory_id": "root",
  "entries": [
    {"client_item_id":"f1","type":"file","relative_path":"hello.txt","size_bytes":5}
  ]
}
```

多文件就是 entries 添加多个文件项。target_directory_id 必填，默认使用用户当前打开的目录；另选目录时改成所选目录的 entry_id。

成功 `201`：

```json
{
  "upload_id": "<upload_id>",
  "frontend_id": "web-test",
  "user_id": "u_10001",
  "status": "pending",
  "items": [
    {
      "client_item_id": "f1",
      "type": "file",
      "relative_path": "hello.txt",
      "size_bytes": 5,
      "sha256": "",
      "item_id": "<item_file>",
      "status": "pending",
      "received_bytes": 0
    }
  ],
  "total_items": 1,
  "total_files": 1,
  "completed_items": 0,
  "failed_items": 0,
  "completed_files": 0,
  "total_bytes": 5,
  "received_bytes": 0,
  "expires_at": 1796371200.0
}
```

expires_at 是 Unix 秒时间戳，前端转毫秒需乘 1000。sha256 是可选的客户端校验值，不传时为空字符串；即使成功也不要把该字段当作服务端自动返回的文件摘要。

client_batch_id 建议使用 `crypto.randomUUID()` 并保留以便重试。同一身份下，相同批次号和相同清单返回原批次；更改清单后复用批次号返回 `BATCH_CONFLICT`。client_item_id 由前端生成，用于关联本地 File 与服务端 item_id，不能假设两者相同。

### 整个文件夹，包含空目录

同一个接口，清单示例：

```json
{
  "client_batch_id": "upload-20261203-folder-001",
  "target_directory_id": "root",
  "entries": [
    {"client_item_id":"d1","type":"directory","relative_path":"资料"},
    {"client_item_id":"d2","type":"directory","relative_path":"资料/空目录"},
    {"client_item_id":"f1","type":"file","relative_path":"资料/hello.txt","size_bytes":5}
  ]
}
```

响应结构与单文件相同，items 有 3 项；正常创建后两个目录项为 `succeeded` 且带 `entry`，文件项为 `pending`。此时 `status: pending`、`total_items: 3`、`total_files: 1`、`completed_items: 2`、`completed_files: 0`、`total_bytes: 5`、`received_bytes: 0`。

必须显式列出每层目录，包括文件夹原名和空目录。目录项不用 PUT；只对文件项发送字节。普通 FileList 无法完整表达空目录，前端目录选择/拖拽实现需要枚举目录项。

同名目录不合并，同名文件不覆盖。创建批次即使返回 201，items 中也可能有 failed 项，必须检查逐项状态。失败目录的后代不会被传到根目录或其他位置。目标失效/无权限明确报错，不自动换目标。

## 11. 上传单个文件内容

使用创建批次返回的 upload_id 和对应 item_id。以下正文是 5 个字节的 `hello`，末尾没有换行：

```http
PUT B/uploads/<upload_id>/items/<item_file>/content
Content-Type: application/octet-stream
X-API-Key: <固定 Key>

hello
```

成功 `200` 返回**整个批次**，不是单个文件条目：

```json
{
  "upload_id": "<upload_id>",
  "frontend_id": "web-test",
  "user_id": "u_10001",
  "status": "succeeded",
  "items": [
    {
      "client_item_id": "f1",
      "type": "file",
      "relative_path": "hello.txt",
      "size_bytes": 5,
      "sha256": "",
      "item_id": "<item_file>",
      "status": "succeeded",
      "received_bytes": 5,
      "entry": {
        "entry_id": "<entry_root_file>",
        "parent_id": "root",
        "name": "hello.txt",
        "type": "file",
        "relative_path": "hello.txt",
        "size_bytes": 5,
        "modified_at": "2026-12-03T08:00:00+00:00",
        "version": "<version_root_file>"
      }
    }
  ],
  "total_items": 1,
  "total_files": 1,
  "completed_items": 1,
  "failed_items": 0,
  "completed_files": 1,
  "total_bytes": 5,
  "received_bytes": 5,
  "expires_at": 1796371200.0
}
```

仅在对应 item.status 为 succeeded 时显示该文件成功。后端在文件完整写入共享目录并满足 Agent 读取策略后才标记 succeeded。发送达到 100% 并不等于后端成功。

已成功项重复 PUT 必须与原文件内容相同；不会覆盖已经变更的文件。失败项可单独重传，无需重传其他成功项。

## 12. 查询上传状态和进度

```http
GET B/uploads/<upload_id>
```

成功 `200`，上传中示例：

```json
{
  "upload_id": "<upload_id>",
  "frontend_id": "web-test",
  "user_id": "u_10001",
  "status": "uploading",
  "items": [
    {
      "client_item_id": "f1",
      "type": "file",
      "relative_path": "hello.txt",
      "size_bytes": 5,
      "sha256": "",
      "item_id": "<item_file>",
      "status": "receiving",
      "received_bytes": 3
    }
  ],
  "total_items": 1,
  "total_files": 1,
  "completed_items": 0,
  "failed_items": 0,
  "completed_files": 0,
  "total_bytes": 5,
  "received_bytes": 3,
  "expires_at": 1796371200.0
}
```

| 对象 | 状态 | UI 含义 |
| --- | --- | --- |
| 文件项 | pending | 等待上传 |
| 文件项 | receiving | 正在接收字节 |
| 文件项 | committing | 等待远端写入完成 |
| 文件项 | succeeded | 成功，可使用 entry |
| 文件项 | failed | 失败，展示 error，可针对性重试 |
| 批次 | pending / uploading | 尚有待处理或正在上传的项 |
| 批次 | succeeded / partial_success / failed | 全部成功 / 部分成功 / 全部失败 |

部分项失败但仍有 pending 项时，批次仍可为 pending；不要只看外层状态，要检查每项。目录计入 total_items/completed_items，不计入文件字节数。

发送进度可用 XHR upload.onprogress；服务端状态建议间隔 1 秒轮询。发送 100% 后显示“等待远端写入”，以 item.status 确认最终结果。零字节文件或纯空目录批次不能直接用 received_bytes / total_bytes 计算百分比。

失败项示例（出现在同一 items 数组中）：

```json
{
  "client_item_id": "f1",
  "type": "file",
  "relative_path": "hello.txt",
  "size_bytes": 5,
  "sha256": "",
  "item_id": "<item_file>",
  "status": "failed",
  "received_bytes": 3,
  "error": {
    "code": "CONTENT_MISMATCH",
    "message": "received size or SHA-256 does not match manifest",
    "retryable": false
  }
}
```

retryable 表示同样操作是否适合直接再试；false 不代表永远无法修复。例如大小不符，应改为完整的原文件再重传。

## 13. 重试单项

```http
POST B/uploads/<upload_id>/items/<item_file>/retry
```

无请求体。文件重试准备成功 `200`：

```json
{
  "upload_id": "<upload_id>",
  "frontend_id": "web-test",
  "user_id": "u_10001",
  "status": "pending",
  "items": [
    {
      "client_item_id": "f1",
      "type": "file",
      "relative_path": "hello.txt",
      "size_bytes": 5,
      "sha256": "",
      "item_id": "<item_file>",
      "status": "pending",
      "received_bytes": 0
    }
  ],
  "total_items": 1,
  "total_files": 1,
  "completed_items": 0,
  "failed_items": 0,
  "completed_files": 0,
  "total_bytes": 5,
  "received_bytes": 0,
  "expires_at": 1796371200.0
}
```

文件项此后还需要 PUT 原始字节，retry 本身不传文件。目录项 retry 会重新尝试创建目录，成功后状态直接为 succeeded。父目录失败时先重试父目录；若目标已经被替换、需改名或改上传位置，创建新批次。已成功项不会被重置。

## 14. 单文件下载与预览

下载：

```http
GET B/entries/<entry_root_file>/content?disposition=attachment
```

预览：

```http
GET B/entries/<entry_root_file>/content?disposition=inline
```

下载成功响应示例（正文为原始文件，不是 JSON）：

```http
HTTP/1.1 200 OK
Content-Type: text/plain; charset=utf-8
Content-Length: 5
Content-Disposition: attachment; filename*=UTF-8''hello.txt
Accept-Ranges: bytes
ETag: "<version_root_file>"
X-Content-Type-Options: nosniff
Cache-Control: private, no-cache

hello
```

inline 时 Content-Disposition 为 inline。支持文本、PNG/JPEG/GIF/WebP/BMP 和 PDF，分别由 Portal 文本、图片、PDF 组件渲染；其他格式按附件下载。中文文件名通过 filename* 的 UTF-8 编码返回。

只读取元数据：

```http
HEAD B/entries/<entry_root_file>/content
```

HEAD 返回 200 和文件相关响应头，没有响应正文；Range 对 HEAD 不生效。

分段读取示例：

```http
GET B/entries/<entry_root_file>/content
Range: bytes=0-1
```

```http
HTTP/1.1 206 Partial Content
Content-Type: text/plain; charset=utf-8
Content-Range: bytes 0-1/5
Content-Length: 2
Accept-Ranges: bytes

he
```

只支持单段 Range。If-None-Match 命中 ETag 返回 304；If-Range 不匹配时返回完整文件。

由于需要 X-API-Key，直接把接口 URL 放进 `<img src>`、`<iframe src>` 或 `<a href>` 不会自动携带 Key。图片/小文件可先鉴权 fetch 得到 Blob URL；PDF 阅读器的所有请求，包括 Range 请求，都要带 Key。大文件下载使用能携带请求头的流式方案或前端同源代理，避免一次性读取整个大文件到内存。

## 15. 创建文件夹 ZIP 任务

```http
POST B/archives
Content-Type: application/json
```

```json
{"directory_id":"<entry_folder>"}
```

传 root 表示打包当前用户整个工作区。成功 `202`：

```json
{
  "archive_id": "<archive_id>",
  "identity": {"frontend_id":"web-test","user_id":"u_10001"},
  "status": "queued",
  "filename": "资料.zip",
  "source_size_bytes": 5,
  "file_count": 1,
  "entry_count": 3,
  "expires_at": 1796371200.0
}
```

此例所选目录包含 hello.txt 和一个空目录，所以 entry_count 为 3（所选目录、空目录、文件）。ZIP 保留原目录名、多层结构和空目录。202 仅表示任务已接受，需轮询到 succeeded 再下载。超过源字节数、文件数或条目数限制返回 `413 ARCHIVE_LIMIT`。

## 16. 查询 ZIP 状态

```http
GET B/archives/<archive_id>
```

成功 `200`。完成响应示例：

```json
{
  "archive_id": "<archive_id>",
  "identity": {"frontend_id":"web-test","user_id":"u_10001"},
  "status": "succeeded",
  "filename": "资料.zip",
  "source_size_bytes": 5,
  "file_count": 1,
  "entry_count": 3,
  "expires_at": 1796371200.0,
  "size_bytes": 412,
  "sha256": "<ZIP文件的64位小写十六进制摘要>"
}
```

size_bytes 是实际 ZIP 文件大小，与源文件总大小不同；此处 412 仅为示例。排队/处理中 status 为 queued/running，尚无 size_bytes 和 sha256。失败时 status 为 failed 并附 error，例如：

```json
{
  "archive_id": "<archive_id>",
  "identity": {"frontend_id":"web-test","user_id":"u_10001"},
  "status": "failed",
  "filename": "资料.zip",
  "source_size_bytes": 5,
  "file_count": 1,
  "entry_count": 3,
  "expires_at": 1796371200.0,
  "error": {"code":"SOURCE_CHANGED","message":"directory changed while making ZIP","retryable":true}
}
```

SOURCE_CHANGED 表示打包时内容发生变化，重新创建任务即可；不复用失败任务启动新打包。

## 17. 下载 ZIP

```http
GET B/archives/<archive_id>/content
```

成功响应示例：

```http
HTTP/1.1 200 OK
Content-Type: application/zip
Content-Length: 412
Content-Disposition: attachment; filename*=UTF-8''%E8%B5%84%E6%96%99.zip
Accept-Ranges: bytes
ETag: "<ZIP文件摘要>"

<ZIP原始二进制字节>
```

支持 HEAD、单段 Range、ETag，规则与单文件相同。未完成时返回 `409 ARCHIVE_NOT_READY`；过期时返回 410，任务已清理后返回 404。

## 18. 错误响应与前端处理

业务错误格式：

```json
{
  "error": {
    "code": "NAME_CONFLICT",
    "message": "an entry with this name already exists",
    "retryable": false
  }
}
```

Key 错误：

```http
HTTP/1.1 401 Unauthorized
Content-Type: application/json
```

```json
{"error":{"code":"INVALID_API_KEY","message":"workspace key is missing or incorrect","retryable":false}}
```

参数缺失/类型错误使用 FastAPI 的 422 detail 格式，例如：

```json
{"detail":[{"type":"missing","loc":["query","parent_id"],"msg":"Field required","input":null}]}
```

CU 转发错误也可能使用 `{"detail":"..."}`。前端统一兼容 `error.message` 和 `detail`，不要只判断是否有 data。错误结构中的 input:null 是参数校验信息，不是目录大小或文件元数据。

| HTTP / code | 建议处理 |
| --- | --- |
| 400 / INVALID_PATH、MISSING_DIRECTORY | 修正路径或补全目录清单 |
| 401 / INVALID_API_KEY | 检查 X-API-Key |
| 403 / WORKSPACE_FORBIDDEN、ROOT_PROTECTED | 禁止该操作，不自动重试 |
| 404 / FRONTEND_NOT_FOUND | 检查 frontend 是否已注册 |
| 404 / WORKSPACE_NOT_FOUND | 先调用 ensure |
| 404 / ENTRY_NOT_FOUND、TASK_NOT_FOUND | 刷新列表或确认身份/任务 ID |
| 409 / NAME_CONFLICT | 提示重名，不覆盖 |
| 409 / VERSION_CONFLICT、TARGET_CHANGED | 刷新目标，使用最新版本 |
| 409 / CURSOR_STALE | 丢弃旧分页，重新加载第一页 |
| 409 / CONTENT_MISMATCH | 重新上传完整原文件，核对声明大小/摘要 |
| 409 / ITEM_BUSY、ARCHIVE_NOT_READY | 查询状态，稍后继续 |
| 409 / BATCH_CONFLICT | 新清单使用新的 client_batch_id |
| 410 / TASK_EXPIRED | 重新创建上传批次或 ZIP 任务 |
| 413 / UPLOAD_LIMIT、FILE_TOO_LARGE、ARCHIVE_LIMIT | 提示超限，拆小批次或选择更小目录 |
| 416 / INVALID_RANGE | 调整 Range；读取响应 Content-Range |
| 503 / UPLOAD_INTERRUPTED、SPOOL_FULL、STORAGE_ERROR | 保留成功项，结合 retryable 重试失败项 |

## 19. 浏览器调用示例

以下代码可用于控制台或现有前端项目，填写顶部的真实固定 Key 和真实用户 ID。

```javascript
const BASE_URL = 'http://192.168.199.168:30081';
const API_KEY = '<填写本文顶部固定 Key>';
const frontendId = 'web-test';
const userId = 'u_10001';
const B = `${BASE_URL}/api/v1/frontends/${encodeURIComponent(frontendId)}`
  + `/users/${encodeURIComponent(userId)}/workspace`;

async function workspaceJson(path, {method = 'GET', body} = {}) {
  const response = await fetch(B + path, {
    method,
    headers: {
      'X-API-Key': API_KEY,
      ...(body !== undefined ? {'Content-Type': 'application/json'} : {}),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.error?.message || JSON.stringify(result.detail));
    error.status = response.status;
    error.payload = result;
    throw error;
  }
  return result;
}

// 先创建/获取工作区，再列根目录。
const workspace = await workspaceJson('/ensure', {method: 'POST'});
const listing = await workspaceJson('/entries?' + new URLSearchParams({
  parent_id: 'root', page_size: '100',
}));

// 使用 File.size，文本不能用字符串.length 代替字节数。
const file = new File(['hello'], 'hello.txt', {type: 'text/plain'});
const batch = await workspaceJson('/uploads', {
  method: 'POST',
  body: {
    client_batch_id: crypto.randomUUID(),
    target_directory_id: 'root',
    entries: [{client_item_id: 'f1', type: 'file', relative_path: file.name, size_bytes: file.size}],
  },
});
const item = batch.items.find(value => value.client_item_id === 'f1');
if (item.status === 'failed') throw new Error(item.error.message);

// XHR 显示发送进度；onload 后继续检查服务端返回的 item 状态。
function putFile(uploadId, itemId, file, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('PUT', `${B}/uploads/${encodeURIComponent(uploadId)}`
      + `/items/${encodeURIComponent(itemId)}/content`);
    xhr.setRequestHeader('X-API-Key', API_KEY);
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.responseType = 'json';
    xhr.upload.onprogress = event => onProgress({
      sentBytes: event.loaded,
      totalBytes: file.size,
      stage: event.loaded >= file.size ? '等待远端写入' : '上传中',
    });
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) resolve(xhr.response);
      else reject(new Error(xhr.response?.error?.message
        || JSON.stringify(xhr.response?.detail) || `HTTP ${xhr.status}`));
    };
    xhr.onerror = () => reject(new Error('网络失败，请先查询批次状态再重试'));
    xhr.onabort = () => reject(new Error('上传请求已取消，请查询批次最终状态'));
    xhr.send(file);
  });
}

const uploaded = await putFile(batch.upload_id, item.item_id, file, console.log);
const uploadedItem = uploaded.items.find(value => value.item_id === item.item_id);
if (uploadedItem.status !== 'succeeded') throw new Error('文件尚未成功');
const entry = uploadedItem.entry;

// 文本预览。图片可以使用 response.blob() 创建对象 URL，用完后 revokeObjectURL。
const preview = await fetch(`${B}/entries/${encodeURIComponent(entry.entry_id)}/content?disposition=inline`, {
  headers: {'X-API-Key': API_KEY},
});
if (!preview.ok) throw new Error(`预览失败 HTTP ${preview.status}`);
const text = await preview.text();
console.log(text);
```

示例会实际创建当前用户的 hello.txt；同名时明确失败，请更换文件名或通过删除接口清理本人测试文件。普通 HTTP 页面若没有 crypto.randomUUID，可用项目已有 UUID 工具生成 client_batch_id。

## 20. 与聊天接口联动及验收顺序

上传成功后，取对应 item.entry.relative_path，将其放进已有聊天请求的附件 path。聊天与工作区必须使用同一 frontend_id、user_id：

```http
POST http://192.168.199.168:30081/inbound-sync/web-test
Content-Type: application/json
```

```json
{
  "request_id": "frontend-generated-unique-request-id",
  "user_id": "u_10001",
  "chat_id": "chat-001",
  "content": "请读取附件，并把结果写入当前工作区的 result.txt",
  "attachments": [{"path":"资料/hello.txt","filename":"hello.txt"}]
}
```

这里是既有聊天接口的附件传法，不属于上述 14 个工作区接口，其返回协议沿用现有聊天接入逻辑。附件 path 使用实际成功项返回的相对路径；若文件传到根目录，则应使用 hello.txt。Agent 写回后刷新 entries/search 即可发现结果文件，再使用同一文件下载接口读取。

建议按以下顺序验收：

1. 健康检查 → ensure → 空目录列表。
2. 新建目录 → 单文件上传 → 批次状态 → 预览/下载。
3. 多文件/含空目录的文件夹上传 → 单项失败重试。
4. 目录分页 → 全工作区搜索 → 文件和文件夹重命名。
5. 创建 ZIP → 轮询成功 → 下载 ZIP 验证空目录。
6. 聊天读取已上传文件 → Agent 写回文件 → 列表和下载验证。
7. 删除文件/目录 → 列表和搜索确认消失。
8. 错误 Key、不同 frontend/user、失效目标、重名、超限等异常处理。
