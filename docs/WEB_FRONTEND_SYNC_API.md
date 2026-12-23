# Web 前端同步请求 API

Base：`http://<节点地址>:30081`。参考环境为 `http://192.168.199.168:30081`，实际以部署为准。

集群内地址：`http://channel-gateway.opencode-sv.svc.cluster.local:8000`。

调度及执行按 `frontend_id + user_id + chat_id` 隔离。同一用户的不同 chat 可在同一或不同 bucket 并行运行，不同用户同样并行。同一会话的请求按顺序执行。

前端发送消息后，在同一个 HTTP 响应中接收 AI 最终回复，无需提供回调接口。超时后可查询或取消原请求。本文使用仓库配置中的 `web-test`，接入时应使用后端已注册的 frontend 标识。

## 1. 发送消息并等待 AI 回复

`POST {Base}/inbound-sync/{frontend_id}`

请求头：`Content-Type: application/json`。当前 Gateway 不要求 API key 或 `Authorization` 请求头。

路径参数：

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `frontend_id` | `string` | 是 | 接入渠道标识，用于选择后端模型、运行环境及附件存储配置。示例为 `web-test`，必须已在后端注册 |

请求体：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `user_id` | `string` | 是 | 用户唯一标识，用于区分身份及用户工作目录。同一用户保持不变，长度 1～500 |
| `chat_id` | `string` | 否 | 会话标识，在同一 `frontend_id + user_id` 下区分会话。相同值继续原会话，新值开启另一会话。省略、`null` 或纯空白时使用 `default`，建议显式填写 |
| `project_path` | `string / null` | 否 | 新会话的工作目录。支持当前用户工作区内已存在目录的相对路径或服务端绝对路径，使用 `/` 分隔。省略或传 `null` 时，新会话使用用户根目录，已有会话沿用绑定目录 |
| `request_id` | `string` | 否 | 单条消息的唯一编号，用于执行关联、查询及取消；Gateway 不进行请求去重。建议前端生成全局唯一 UUID，非空时最长 100 字符；省略、`null` 或空字符串时后端生成。每条新消息使用新编号 |
| `content` | `string` | 是 | 用户文本或附件处理要求，最长 200000 字符。仅传附件时也须提供，可填空字符串 |
| `attachments` | `array` | 否 | 附件引用列表，默认 `[]`，最多 32 个。支持 URL 字符串或附件对象，详见第 4 节；不传文件二进制或 Base64 |
| `metadata` | `object` | 否 | 业务扩展信息，例如流水号、页面来源。默认 `{}`，随请求记录并在响应中返回，不用于选择会话；provider/frontend_id 为 Gateway 按注册配置填入的保留字段 |
| `model_config` | `object / null` | 否 | 只为本次请求指定模型。省略或传 `null` 时使用 frontend 的公共模型配置。详见[请求级模型配置](#请求级模型配置) |
| `stream` | `boolean` | 否 | 默认 `false`，等待完成后返回 JSON；设为 `true` 时在同一响应中接收原生事件 SSE，见第 7 节。仅接受 JSON 布尔值 |

请求体顶层的未知字段会被忽略。`model_config` 内的未知字段会导致 HTTP 422。需要保留的业务信息放入 `metadata`。

在工作区目录列表中选中“项目/巡检”后，可直接提交该目录的 `relative_path`。假设该用户工作区为 `/mnt/env/workspaces/web-test/alice`，以下两种写法等价。

```json
{"user_id":"alice","chat_id":"inspection-1","project_path":"项目/巡检","content":"列出项目文件"}
```

```json
{"user_id":"alice","chat_id":"inspection-1","project_path":"/mnt/env/workspaces/web-test/alice/项目/巡检","content":"继续分析"}
```

首次请求绑定工作目录。后续消息可省略路径，同一目录可用多个 `chat_id`。显式选择根目录可传 `""` 或 `"."`。路径由服务端按 `frontend_id + user_id` 校验，业务接入方应从登录身份确定 `user_id`。只读工作区可创建项目会话，写入权限沿用工作区配置。绑定目录改名或删除后，原会话按旧路径访问会返回 404。

| 状态码 | 项目目录相关原因 |
| --- | --- |
| 400 | 路径格式无效，或在异步入站入口指定了项目路径 |
| 403 | 路径超出本人工作区、包含 `..`、经过符号链接、指向普通文件，或工作区禁止访问 |
| 404 | 指定目录不存在 |
| 409 | 已有 `chat_id` 绑定了其他目录，换用新的 `chat_id` 可在所选目录开始对话 |

项目会话中的相对工具路径和生成文件以项目目录为基准。通过工作区文件接口选取的入站附件，其 `attachments[].path` 仍填写相对于用户工作区根的路径。

请求示例：

```json
{
  "user_id": "web-demo-1",
  "chat_id": "web-chat-1",
  "request_id": "web-msg-20261028-001",
  "content": "分析附件并生成报告",
  "attachments": [
    {
      "url": "http://192.168.199.167:9000/attachments-test/uploads/report.pdf",
      "filename": "report.pdf",
      "content_type": "application/pdf"
    }
  ],
  "metadata": {"trace_id": "trace-001", "source": "frontend"}
}
```

示例附件地址仅展示格式，请替换成上传后可访问的 URL；私有对象使用完整预签名下载 URL。

成功响应（HTTP 200，示意）：

```json
{
  "request_id": "web-msg-20261028-001",
  "status": "completed",
  "frontend_id": "web-test",
  "user_id": "web-demo-1",
  "chat_id": "web-chat-1",
  "bucket_id": "opencode-bucket-012345abcdef",
  "session_title": "分析附件并生成报告",
  "identity_id": "<后端生成的身份哈希>",
  "content": "附件分析完成。",
  "attachments": [],
  "metadata": {"trace_id": "trace-001", "source": "frontend"},
  "error": null,
  "partial": false,
  "usage": null
}
```

响应字段（查询、取消接口也使用此结构）：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `request_id` | `string` | 本次请求编号，保存它以便查询或取消 |
| `status` | `string` | 执行状态：`completed` 完成、`failed` 失败、`cancelled` 已取消；查询时还可能出现 `queued` 等非终态 |
| `frontend_id` | `string` | 本次请求所属的渠道标识 |
| `user_id` | `string` | 本次请求所属的用户标识 |
| `chat_id` | `string` | 本次请求所属的会话标识，缺省时为 `default` |
| `session_title` | `string / null` | OpenCode 生成的主会话标题；尚未生成或暂时无法读取时为 `null`。不使用子会话标题 |
| `bucket_id` | `string` | 后端运行容器分组 ID，供排查使用，尚未分配时可能为空；不是 MinIO 存储桶名称 |
| `identity_id` | `string` | 后端根据 `frontend_id + user_id` 生成的身份哈希，前端无需生成 |
| `content` | `string` | AI 最终回复文本，纯附件回复时可能为空；结果尚未到达时没有此字段 |
| `attachments` | `array<object>` | 回复附件列表，默认 `[]`，使用对象中的 `url` 下载；结果尚未到达时没有此字段 |
| `metadata` | `object` | 提交时的业务扩展信息，加上 Gateway 确定的 provider/frontend_id；对其他业务字段保持兼容 |
| `error` | `string / null` | 错误说明，无错误时为 `null`；结果到达前可能没有此字段 |
| `partial` | `boolean` | 是否为不完整结果，默认 `false`；为 `true` 时不能把正文当作完整成果。结果到达前可能没有此字段 |
| `usage` | `object / null` | 模型 token 用量，无统计时为 `null`；结果到达前可能没有此字段 |

`usage` 非空时的字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `input_tokens` | `integer` | 输入 token 数，默认 0 |
| `output_tokens` | `integer` | 输出 token 数，默认 0 |
| `reasoning_tokens` | `integer` | 推理 token 数，默认 0 |
| `cache_read_tokens` | `integer` | 从缓存读取的 token 数，默认 0 |
| `cache_write_tokens` | `integer` | 写入缓存的 token 数，默认 0 |

HTTP 200 只表示接口正常返回，前端仍须检查 `status`。例如 `status` 为 `failed` 时展示 `error`，不能按执行成功处理。

创建新会话时不指定标题，由 OpenCode 根据用户消息异步生成。Driver 将原生会话变化和恢复得到的完整会话信息统一转换为 `session.updated` 等标准事件，Adapter 将已发事件按序记录和重放。主会话事件包含标题时，同时发出兼容通知 `adapter.session`；不另存标题状态，不为标题增加等待时间。查询响应的 `session_title` 从已记录的通知读取；未发出标题事件时为 `null`，查询不会访问引擎补取标题或修改事件记录。请求完成后不补造事件，Gateway 不缓存回复。

### 请求级模型配置

同步 JSON 和 SSE 请求使用相同的 `model_config`。所有模型字段直接放在该对象内。以下示例中的地址、密钥、模型 ID 和能力参数需要按实际供应商填写。

```json
{
  "user_id": "alice",
  "content": "分析这份报告",
  "model_config": {
    "provider": "openai-compatible",
    "baseURL": "https://model.example.com/v1",
    "apiKey": "YOUR_REQUEST_API_KEY",
    "model": "DeepSeek-V4.1-Flash-1017",
    "name": "DeepSeek Flash",
    "contextWindow": 1048576,
    "maxOutputTokens": 327680,
    "reasoningEffort": "high",
    "inputModalities": ["text", "image"],
    "outputModalities": ["text"]
  }
}
```

| 字段 | 必填 | 取值及默认行为 |
| --- | --- | --- |
| `provider` | 是 | 协议名，支持 `openai-compatible`、`openai`、`anthropic`、`google` |
| `baseURL` | 是 | 上游 HTTP(S) 基地址，包含所需的版本前缀 |
| `apiKey` | 是 | 上游密钥，由可信服务端注入 |
| `model` | 是 | 上游模型 ID |
| `name` | 否 | 模型显示名，默认与 `model` 相同，不改变上游模型 ID |
| `contextWindow` | 否 | 上下文窗口大小，正整数，默认 32768 |
| `maxOutputTokens` | 否 | 最大输出 token 数，正整数，默认 8192，不能超过 `contextWindow` |
| `reasoningEffort` | 否 | `none`、`minimal`、`low`、`medium`、`high`、`xhigh` 或 `max`。省略时不指定推理强度 |
| `inputModalities` | 否 | 模型支持的输入类型，默认 `["text", "image"]` |
| `outputModalities` | 否 | 模型支持的输出类型，默认 `["text"]` |

两个模态字段各自接受非空、无重复项的数组，元素可选 `text`、`image`、`audio`、`video`、`pdf`。模态声明用于引擎选择可用能力，实际支持情况取决于上游模型和协议，响应格式保持不变。推理强度同样受上游支持范围限制。上述显示名、推理强度和模态字段传 `null` 等同于省略。

提供 `model_config` 时，窗口和输出上限使用本表默认值或请求中的显式值。使用大窗口模型时请显式传入实际限额，避免误用 32768 的默认窗口。嵌套的 `limit`、`settings`、`modalities` 对象会被拒绝。使用相同 `request_id` 重试时需保持模型配置一致，否则返回 HTTP 409。

## 2. 超时与查询请求

Gateway 使用 `control.limits.request_seconds`（默认 600 秒）限制等待新事件的时间。每条连接独立计时。SSE 收到完整的新事件时重新计时，心跳、重复游标和未结束的帧不续时。Gateway 转发完整的 `adapter.result` 后结束连接。同步 JSON 同样订阅该请求的事件，并在收到结束事件时读取最终结果。连续 600 秒没有新事件时，SSE 结束连接，等待 JSON 的调用返回 504。已接收的任务继续执行，前端可按请求 ID 查询或续传。

等待超时响应（HTTP 504）：

```json
{
  "detail": {
    "request_id": "web-msg-20261028-001",
    "error": "reply timeout"
  }
}
```

超时不代表任务已经停止，使用原编号查询：

`GET {Base}/requests/{frontend_id}/{request_id}`

| 路径参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `frontend_id` | `string` | 是 | 与发送消息时一致的渠道标识 |
| `request_id` | `string` | 是 | 发送时指定或后端返回的请求编号 |

无请求体、无查询参数。

请求示例：

```http
GET /requests/web-test/web-msg-20261028-001
```

成功响应为 HTTP 200，字段见第 1 节。未收到最终结果时，不含 `content`、`attachments`、`error`、`partial`、`usage`；继续查询，直到状态为 `completed`、`failed` 或 `cancelled`。请求不存在或不属于该 frontend 时返回 HTTP 404。

前端负责业务请求去重。Gateway 每次入站均进入内存队列并转发；CU/执行端仍使用 request_id 保护执行提交，因此不同内容复用执行编号可能被上游拒绝。Gateway 不做自动补交或重启恢复。

## 3. 取消请求

`POST {Base}/requests/{frontend_id}/{request_id}/cancel`

| 路径参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `frontend_id` | `string` | 是 | 与发送消息时一致的渠道标识 |
| `request_id` | `string` | 是 | 要取消的请求编号 |

无请求体、无查询参数。

请求示例：

```http
POST /requests/web-test/web-msg-20261028-001/cancel
```

成功响应为 HTTP 200，返回当前请求状态，字段见第 1 节。成功代表取消请求已记录，不保证此刻已经停止，应继续查询确认最终状态。已经完成的请求不会因取消而撤销其结果。

## 4. 附件字段约定

### 4.1 发送附件

入站文件由业务服务先上传至 MinIO，再把下载 URL 放入 `attachments`；Gateway 的入站接口只接收引用，不下载文件。AI 生成的出站文件则由 OpenCode 插件直接调用 Gateway 内部统一上传接口处理，详见 [附件链路](ATTACHMENT_UPLOAD_API.md)。

简单格式：

```json
[
  "http://192.168.199.167:9000/attachments-test/uploads/demo.png"
]
```

指定文件名或类型时使用对象，示例见第 1 节：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `url` | `string` | 是（Web 接入） | 后端可访问的下载地址。私有对象使用预签名 GET 链接，完整保留签名查询参数 |
| `filename` | `string` | 否 | 文件名，例如 `report.pdf`。省略时从 URL 路径推断，无法推断时为 `attachment.bin`；不能包含目录分隔符 |
| `content_type` | `string` | 否 | MIME 类型，例如 `application/pdf`、`image/png`。省略时从文件名推断，无法推断时为 `application/octet-stream` |
| `requires_auth` | `boolean` | 否 | 是否需要额外鉴权的标记，默认 `false`；不会代为登录或附加凭据。预签名链接通常填 `false` |
| `path` | `string` | 否 | 兼容内部调用的文件路径引用，与 `url` 同时提供时优先使用 `url`。浏览器本地路径不能供后端访问，Web 接入请上传后传 URL |

### 4.2 接收附件

AI 生成文件通过 `publish_attachment` 调用 Adapter 转发 Gateway，Gateway 将 Web 附件上传到该 frontend 配置的 MinIO。URL 直接作为工具结果返回 Agent，Adapter 同时保存成功回执并汇总到最终 attachments。前端继续使用 filename 展示、url 下载，SSE 的 adapter.result 和异步回调也提供同一附件列表。Gateway 不保存附件回执。

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `attachment_id` | `string` | 后端生成的附件唯一编号 |
| `url` | `string` | HTTP/HTTPS 下载地址；签名链接需在过期前使用 |
| `filename` | `string` | 文件名，例如 `report.pdf` |
| `content_type` | `string` | 文件 MIME 类型 |
| `size` | `integer` | 文件大小，单位字节，默认 0 |
| `sha256` | `string` | 文件内容的 SHA-256 校验值，未提供时为空字符串 |
| `storage` | `string` | 存储类型，发布至 MinIO 时为 `minio` |
| `object_key` | `string` | 文件在 MinIO bucket 内的对象路径，供排查使用 |
| `path` | `string` | 后端文件路径信息，可能为空；前端下载使用 `url` |
| `requires_auth` | `boolean` | 附件鉴权标记，默认 `false`，不是访问凭据 |

## 5. 文件上传与 MinIO 配置

### 5.1 前端业务服务上传配置

以下为参考文档中的内网测试配置，凭据与仓库 MinIO 部署清单一致；实际可达性及存储桶是否已创建以部署环境为准。

```json
{
  "endpoint": "http://192.168.199.167:9000",
  "access_key": "minio_admin_jfhtkw8kds",
  "secret_key": "minio_password_asdfjhur8k2kd",
  "bucket": "attachments-test"
}
```

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `endpoint` | `string` | 是 | MinIO S3 API 地址，上传及生成签名使用 9000 端口；9001 是管理控制台端口 |
| `access_key` | `string` | 是 | 上传服务使用的 MinIO 账号/访问密钥 ID |
| `secret_key` | `string` | 是 | 配套签名密钥，用于认证上传及生成预签名 URL |
| `bucket` | `string` | 是 | 附件存储桶名称，此处为 `attachments-test`，上传前须创建并授予访问权限 |

凭据放在业务服务端配置中，不写入浏览器前端代码。浏览器可通过业务服务上传，或由业务服务签发临时上传 URL 后直传；浏览器直传时需配置 MinIO CORS。

上传步骤：

1. 业务服务通过 MinIO/S3 SDK 上传到 `attachments-test`，使用唯一对象路径，例如 `uploads/<唯一编号>/report.pdf`，避免同名覆盖。
2. 获取下载 URL。对象允许匿名读取时可使用 `http://192.168.199.167:9000/attachments-test/<对象路径>`；私有对象由业务服务生成预签名 GET URL。
3. 将下载 URL 放入 `attachments`。上传用的预签名 PUT URL 不能作为下载 URL 使用。
4. 确保后端可访问 URL，签名有效期覆盖排队及处理时间。回复附件的下载地址还须对用户浏览器可达。

### 5.2 后端发布 AI 附件的配置

在 `deploy/environments/reference/common/frontends.json` 对应 frontend 的 `attachment_storage` 中配置。以下是该字段示例，不是整个配置文件：

```json
{
  "attachment_storage": {
    "provider": "minio",
    "endpoint": "http://192.168.199.167:9000",
    "access_key": "minio_admin_jfhtkw8kds",
    "secret_key": "minio_password_asdfjhur8k2kd",
    "bucket": "attachments-test",
    "region": "us-east-1",
    "public_base_url": "",
    "key_prefix": "web-outbound",
    "presign_expiry_seconds": 3600
  }
}
```

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `provider` | `string` | 否 | 存储类型，固定为 `minio`，默认 `minio` |
| `endpoint` | `string` | 是 | 后端访问 MinIO 的 S3 API 地址。签名下载链接也基于此地址生成，因此签名模式下浏览器也须可访问 |
| `bucket` | `string` | 是 | AI 文件上传到的存储桶。示例为 `attachments-test`；仓库原始模板为 `attachments`，接入时明确选择已创建的桶 |
| `access_key` | `string` | 二选一 | 直接提供访问密钥 ID，与 `access_key_file` 必须且只能配置一个 |
| `access_key_file` | `string` | 二选一 | 保存访问密钥 ID 的后端文件路径，替代 `access_key`，例如 `/mnt/common/web-test/config/minio-access-key` |
| `secret_key` | `string` | 二选一 | 直接提供签名密钥，与 `secret_key_file` 必须且只能配置一个 |
| `secret_key_file` | `string` | 二选一 | 保存签名密钥的后端文件路径，替代 `secret_key`，例如 `/mnt/common/web-test/config/minio-secret-key`。凭据文件须位于该 frontend 的配置目录内 |
| `region` | `string` | 否 | S3 签名区域，默认 `us-east-1` |
| `public_base_url` | `string` | 否 | 公开下载地址前缀，默认空字符串。非空时后端拼接此前缀和对象路径，不生成签名。例如 `http://192.168.199.167:9000/attachments-test`，须包含 bucket 且已有公开读取权限；配置此值不会自动开放桶权限 |
| `key_prefix` | `string` | 否 | 上传对象路径前缀，默认 `attachments`，示例为 `web-outbound`；后端还会追加身份哈希和文件标识等路径 |
| `presign_expiry_seconds` | `integer` | 否 | 签名下载链接有效期，单位秒，默认 86400，配置校验最小 60；示例 3600 表示 1 小时。仅 `public_base_url` 为空时生效 |

集群内部可用 `http://minio.minio.svc.cluster.local:9000` 作为 endpoint，但浏览器通常无法解析此域名。用该地址上传时，应配合可访问且已有读取权限的 `public_base_url`；签名模式使用内外都可达的 endpoint，不要生成签名后自行替换 URL 主机名。

## 6. 常见失败响应与对接注意事项

一般失败响应：

```json
{
  "detail": "request_id already used for different input"
}
```

| HTTP 状态码 | 含义 | 前端处理 |
| --- | --- | --- |
| `400` | 业务参数校验失败，例如附件缺少 URL 或路径 | 根据 `detail` 修正参数 |
| `404` | frontend 未注册，或请求不存在、不属于该 frontend | 核对渠道标识和请求编号 |
| `409` | 编号用于不同内容，或请求被后端明确拒绝 | 查看 `detail`；新消息用新编号，原请求重试保持内容一致 |
| `422` | 请求格式、必填字段、类型或数量限制不满足要求 | `detail` 通常是校验错误数组，按字段修正 |
| `503` | 后端控制服务暂时不可用 | 已接收请求可能仍在队列，保留原编号查询或重试 |
| `504` | 等待回复超时 | 使用 `detail.request_id` 查询或取消 |

`user_id` 是用户标识，`chat_id` 是业务会话标识，`request_id` 是单条消息编号。OpenCode 内部 `session_id` 由后端维护，前端不需要填写；详见 [日志与 ID 约定](SESSION_LOGGING.md)。

异步接口 `POST /inbound/{frontend_id}` 在 CU 接收请求后返回 JSON 请求状态，后台通过请求事件流等待最终结果，再通过渠道回调发送回复。同步与异步调用不能共用同一 `request_id`。同步与异步请求均直接调用 Gateway。同步模式无需业务回调；异步接入的 `send_msg_url` 用于指定回复回调地址。

附件链路说明见 [附件协议](ATTACHMENT_UPLOAD_API.md)。

## 7. 上游 SSE 原样转发

Web 调用 `POST /inbound-sync/{frontend_id}` 并设置 `stream: true`，提交后连接 Adapter 的 `/v1/requests/{request_id}/events/stream`。省略 `stream` 时仍返回最终 JSON。异步入口不接受 `stream: true`。

已有请求使用 `GET /requests/{frontend_id}/{request_id}/events` 订阅，不再次提交请求。POST 携带 `Last-Event-ID` 时要求指定已有 request_id，同样只连接上游。请求归属由 CU 校验。

原桶休眠后，查询历史请求或续传事件会自动唤醒原桶，首个读取可能需要等待 Pod 就绪。使用原来的请求编号和游标即可。返回内容来自已持久化的请求结果和事件，终态帧之后的游标返回空流。

Gateway 逐字节转发上游响应体，包括事件名、id、data、注释心跳、retry 和未知扩展字段；不转换 JSON、不增加 gateway.start/session/result/error，不重编号、不存储事件、不自动重连或合成补偿事件。查询参数和 Last-Event-ID 直接传给上游，语义和错误由上游决定。

SSE 外层事件名统一为 `adapter.event`（消息、工具等事件）、`adapter.session`（标题）、`adapter.result`（最终结果）。`adapter.event` 的 data 保留 `{id,type,properties}`，内层 `message.*`、`session.*`、permission/question 类型不变，所有现有事件和 delta 继续输出。前端监听 `adapter.event`，历史重放也使用该名称。

收到 `question.asked` 后，前端可在同一会话使用新的 `request_id` 发送普通消息。新消息入队后，后端关闭等待中的提问，原请求被中断时返回 `cancelled`，新消息的回复归新请求。若 60 秒内没有新消息，后端会通知模型用户未回答，由原请求继续处理。前端应根据 `question.rejected` 或原请求终态收起旧选项。

使用 `Last-Event-ID` 或 `after`，游标由 Adapter 校验和解释。收到 `adapter.result` 后，上游结束本请求的流。

上游连接建立前的错误返回对应 HTTP 状态及响应体。建立后的网络错误结束连接。客户端断开会关闭对应上游连接。Adapter 持久化终态后通知 CU 释放占用，桶按空闲策略回收。

浏览器应自行保存需要的历史和游标。Gateway 重启丢失内存队列和未完成回调上下文；已交给执行端的任务仍由 CU/执行端管理。恢复结果和重放取决于上游仍可用的请求/会话数据，Gateway 不承诺本地历史查询。
