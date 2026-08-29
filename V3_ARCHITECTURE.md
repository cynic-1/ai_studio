# H3 Studio 3.0 架构与运行手册

## 产品结构

3.0 以作品项目为入口，不再要求创作者先理解 T2V、I2V、FL2V 或 Ref2V：

- 从文字创作镜头；
- 用参考素材保持角色与风格一致；
- 从故事完成剧本、资产、分镜、逐镜生成与合成；
- 从已有成片继续创作。

项目工作区统一包含创作、素材、时间线和成片。参考素材的角色由 `kind` 标识，提交时由前端推导实际模型模式。

## 服务拓扑

```text
Vue 3 / TypeScript SPA
        │ REST + SSE
        ▼
FastAPI API ── SQLite（WAL）
        │           ├─ 项目 / 素材 / 时间线
        │           ├─ 配置档案 / 配置快照
        │           └─ 持久任务 / 任务事件 / 租约
        ▼
Durable Worker
   ├─ 现有 H3 / 短剧领域逻辑
   ├─ ComfyUI :8188
   ├─ LLM / Image Provider
   └─ FFmpeg 代理预览与最终导出
```

API 和 Worker 分离。Worker 默认开 2 个并发线程领取任务（可用 `H3_WORKER_CONCURRENCY` 调整），适合并行生成不同素材图片；ComfyUI 视频推理本身仍按引擎队列串行执行。任务通过 SQLite 租约领取，服务中断后过期租约会重新排队。前端通过 SSE 接收事件，并每 8 秒轮询兜底。

API 默认只监听 `127.0.0.1:8190`。如需局域网访问，安装服务时显式传入本机局域网地址，
例如 `H3_FRONT_HOST=192.168.1.104 H3_ACCESS_HOST=192.168.1.104 ./scripts/install_v3_systemd.sh`。
建议只绑定需要访问的网卡地址，并配合防火墙；不要直接暴露到公网。

## 任务状态语义

| 状态 | 用户含义 |
|---|---|
| `queued` | 已安全保存，等待 Worker |
| `preparing` | 正在检查输入、素材与配置 |
| `needs_input` | 必须由用户确认后才能继续 |
| `waiting_engine` | 已提交 ComfyUI，正在等待 GPU |
| `running` | 视频引擎或 AI 正在处理 |
| `postprocessing` | 正在保存、代理渲染、字幕或合成 |
| `cancel_requested` | 已停止后续步骤，当前推理结束后停止 |
| `succeeded / failed / cancelled` | 终态 |

只有具有真实分子、分母的阶段才显示百分比。正在运行的 ComfyUI 任务不会被误报为“立即取消”。

## 配置优先级

```text
内置安全值 < 系统 < 用户 < 预设 < 项目 < 单次任务
```

配置中心由 `/api/v2/config/schema` 驱动。普通创作者使用中文表单；高级运行参数仍受类型与范围校验。

- **保存的是补丁，不是整棵树**：设置页只提交真正改过的叶子，并用 `PUT /api/v2/config/profiles` 的
  `merge: true` 做深合并；`GET /api/v2/config/effective` 返回的 `overrides`（叶子路径列表）精确告诉界面哪些键真的被个人覆盖——`sources.user` 只表示存在 profile 行，清空后它依然为真，不能用来判断「这个字段能不能恢复默认」。
- **单个字段可撤销**：`null` 在这套配置里是合法值（例如 `provider_id: null` = 用当前启用的
  Provider），因此撤销走显式通道 `ConfigProfilePut.unset: ["export.crf", ...]`，后端删除该路径并
  折叠空父节点；界面只在存在个人覆盖时显示"恢复默认"。
- **快照语义**：项目与任务的配置在创建时冻结，修改系统/用户默认值不会改变已有项目或历史任务
  （可复现性优先）。要老项目重新采用当前全局默认，必须显式调用
  `POST /api/v2/projects/{id}/config/revert-defaults`；该端点故意在写事务外解析 `effective(user)`
  且不带 `project_id`，否则项目会把自己的过期快照喂回去。

认证、所有权、路径限制、任务状态机以及 H3 硬性训练范围不是可配置项。Provider 密钥不会经列表接口返回。

## 迁移与数据安全

`backend.migration` 的流程是：

1. 只读盘点账户、生成记录、短剧、续写与媒体；
2. 用 SQLite Online Backup 创建 `studio.before-v3.<时间>.sqlite3`；
3. 建立 3.0 表；
4. 将短剧和续写映射为项目，将独立生成记录映射到用户“历史素材库”；
5. 记录 `studio_legacy_imports`，保证重复执行不重复导入；
6. 媒体只保存原路径引用，不复制、不移动、不重新编码。

迁移前可运行：

```bash
.venv-v3/bin/python -m backend.migration --dry-run
```

带 SHA-256 的完整媒体清单可通过 `--manifest <path> --hashes` 生成；默认安装只生成快速的路径与大小清单。

## 回退

旧代码、旧表和旧媒体不会被删除。若需回退：

```bash
systemctl --user disable --now h3-studio-v3-api.service h3-studio-v3-worker.service
systemctl --user start h3-studio-legacy.service
```

`h3-studio.service` 是 3.0 API 的兼容别名，执行旧的重启命令也不会回到旧页面。
也可以运行 `./start_legacy.sh` 明确进入旧版；旧版单元名为 `h3-studio-legacy.service`，且永不自启。

若需要回退数据库，将安装脚本创建的 `studio.before-v3.*.sqlite3` 复制为维护窗口中的 `data/studio.sqlite3`。3.0 表均使用 `studio_` 前缀，旧版不会读取它们。

## API 摘要

- `GET/POST/PATCH /api/v2/projects`：项目工作区；
- `POST /api/v2/projects/{id}/assets`：素材上传并尝试同步到 ComfyUI；
- `GET/PATCH /api/v2/projects/{id}/timeline`：带版本号的单轨时间线；
- `POST /api/v2/projects/{id}/tasks`：提交类型化 AI/渲染操作；
- `GET /api/v2/events`：可恢复的任务 SSE；
- `POST /api/v2/tasks/{id}/cancel|retry`：明确取消与重试；
- `GET /api/v2/config/schema|effective`：表单定义与实际配置；
- `/docs`：FastAPI 自动生成的完整 OpenAPI 文档。

`GET /api/v2/projects/{id}` 对 `kind === 'story'` 的项目有第三态：读不到 legacy 工作区时返回
`story_error` 而不是空 `story`——坏掉的 `bible.json` 与"项目还没有内容"在界面上绝不混同，
`drama.get_project()` 会区分"文件不存在"与"文件读不出"。素材与导出地址带
`?v=<文件 mtime_ns>` 作为缓存版本，镜头被重新生成后浏览器不会继续播旧片。

写接口使用 HttpOnly 会话 Cookie 与 double-submit CSRF。旧 Bearer Token 客户端在迁移期仍可使用 v2 API。
