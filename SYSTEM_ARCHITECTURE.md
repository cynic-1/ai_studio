# H3 Studio 系统架构文档

本文档描述 `h3_frontend` 的多用户视频工作站的系统结构、数据流、配置模型和实际请求链路。

适用范围：`/home/cynic/local_minimax/h3_frontend`

---

## 1. 系统定位

H3 Studio 是一个部署在本地工作站上的多用户 Web 前端，负责：

1. 把用户的自然语言创意改写成 MiniMax H3 的官方 H3 提示词。
2. 调用本地 ComfyUI + MiniMax H3 模型生成视频。
3. 管理文生视频、参考生视频、漫剧工坊、续写、随机抽卡等任务。
4. 持久化用户、账户、任务记录和 AI 配置。

它不是模型推理服务本身，而是 ComfyUI 之上的控制面、持久化层和多用户入口。

---

## 2. 总体拓扑

```text
Browser
  │  HTTP :8190
  ▼
h3_frontend/server.py
  ├── 静态页面：static/index.html + auth.js + app.js + drama.js + admin.js
  ├── HTTP API / 权限 / 记录 / 配置
  ├── SQLite：studio_store.py -> data/studio.sqlite3
  ├── 漫剧项目文件：projects/drama_*/
  ├── 续写项目文件：extensions/extend_*/
  │
  ├── LLM Provider（Anthropic Messages 兼容）
  │     POST {base_url}/v1/messages
  │
  ├── Image Provider（OpenAI Images 兼容）
  │     POST {base_url}/v1/images/generations
  │
  └── ComfyUI :8188
        POST /prompt
        GET  /history/{id}
        GET  /view
        WS   /ws
```

### 2.1 依赖关系

```text
server.py
  ├── ai_config.py           AI 操作清单 / 参数解析
  ├── studio_store.py        系统库与配置解析
  ├── comfyui_client.py      ComfyUI 图构建、队列、历史、WS
  ├── prompt_enhancer.py     H3 提示词改写
  ├── image_gen.py           图像生成 Provider
  ├── drama.py               漫剧流水线
  ├── drama_llm.py           漫剧两阶段 LLM
  └── extensions.py          成片续写
```

---

## 3. 目录结构

```text
h3_frontend/
├── server.py                 HTTP 服务、路由、鉴权、任务编排
├── ai_config.py              AI 操作清单与运行参数解析（统一所有 AI 调用点）
├── studio_store.py           SQLite、账户、会话、生成记录、AI配置、随机卡池
├── comfyui_client.py         ComfyUI 图构建 / 上传 / 队列 / WebSocket
├── prompt_enhancer.py        T2VA/I2VA/L2VA/FL2VA/Ref2VA 提示词改写
├── h3_capabilities.py        官方能力契约、输入预检与提示词结构校验
├── image_gen.py              图像 Provider 调用
├── drama.py                  漫剧：Bible/资产/分镜/生成/合成
├── drama_llm.py              漫剧 LLM：小说->Bible+剧本->分镜方向
├── extensions.py             成片续写
├── official_skill/           MiniMax 官方 h3-prompt-writing skill 参考文档
├── projects/                 漫剧项目落盘
├── extensions/               续写项目落盘
├── static/
│   ├── index.html
│   ├── auth.js               登录、token、Cookie、fetch 包装
│   ├── app.js                文生/参考生/历史/随机抽卡/续写
│   ├── drama.js              漫剧前端
│   ├── admin.js              用户级/管理员配置界面
│   └── style.css
├── data/
│   └── studio.sqlite3        系统数据库，自动创建
└── generation_history.json   旧版历史，首次启动自动迁移，不删除
```

---

## 4. 核心模块职责

| 模块 | 职责 |
|---|---|
| `server.py` | HTTP 路由、鉴权、文件代理、ComfyUI 队列、漫剧/续写 API |
| `ai_config.py` | 统一 AI 操作清单、运行参数默认值、全局/用户覆盖解析 |
| `studio_store.py` | SQLite schema、用户、会话、生成记录、Provider、Skill 覆盖、随机市场 |
| `comfyui_client.py` | 构建 H3 API 图、上传文件、查询任务、WebSocket 进度 |
| `prompt_enhancer.py` | 用 LLM 将用户创意扩展成 H3 提示词；无 LLM 时用模板兜底 |
| `h3_capabilities.py` | H3 模式、时长、参考上限、互斥规则与提示词校验的单一事实源 |
| `drama.py` | 漫剧项目全生命周期，包含大量确定性的提示词构建逻辑 |
| `drama_llm.py` | 小说转 Bible/剧本，再转分镜导演信息 |
| `image_gen.py` | 调用图像 Provider 生成人设/场景/道具图 |
| `extensions.py` | 用已完成视频作为创作种子，生成后续 T2V 章节并拼接 |

---

## 5. 数据模型

### 5.1 SQLite 表

| 表 | 作用 |
|---|---|
| `users` | 用户名、密码哈希、角色、禁用状态 |
| `sessions` | Bearer Token 的哈希、过期时间 |
| `generation_records` | 文生/参考生/随机抽卡记录，含参数、提示词、状态、输出视频 |
| `ai_providers` | LLM / Image Provider，`user_id IS NULL` 表示全局默认 |
| `ai_skill_configs` | 全局 Prompt/Skill 配置 |
| `ai_skill_overrides` | 用户级 Prompt/Skill 覆盖 |
| `ai_operation_configs` | AI 操作运行参数，`user_id IS NULL` 表示全局默认 |
| `random_markets` | 随机抽卡市场，`user_id IS NULL` 表示全局市场 |
| `settings` | 通用键值设置 |

### 5.2 文件持久化

#### 漫剧项目

```text
projects/drama_<id>/
├── meta.json       标题、风格、分辨率、语速、阶段、user_id
├── bible.json      角色 / 场景 / 道具 / 风格 / 站位
├── script.json     规范化剧本
├── shots.json      分镜、状态、提示词、输出视频
├── assets/         人物/场景/道具图
├── shots/          每个镜头的视频和尾帧
└── final.mp4       合成成片
```

`shots.json` 中每个镜头的 `keyframes` 存的是**项目内相对路径字符串**（由
`drama.upload_shot_keyframe()` 追加，例如 `assets/keyframe_shot_003_1.png`）。浏览器无法
从 `/projects/<id>` 解析这种相对路径，取图必须走
`GET /api/v2/projects/{id}/shots/{sid}/keyframes/{index}/file`；写回时 `story_shot_edit`
会把非路径条目挡成 400，而不是让 `safe_project_path()` 抛 500。

读侧同理：`bible.json` / `shots.json` **不存在** 与 **读不出来** 是两回事。后者由
`drama.get_project()` 抛 `StoryDataError`，`GET /api/v2/projects/{id}` 返回 `story_error`
而不返回空 `story`，前端据此显示"读取失败"而不是"还没有内容"（详见 `V3_ARCHITECTURE.md`）。

#### 续写项目

```text
extensions/extend_<id>/
├── meta.json       父记录、续写偏好、分段计划、user_id
├── chapter_*.mp4   各章节视频
└── final.mp4       拼接成片
```

---

## 6. 账户与鉴权

### 6.1 认证流程

1. 用户提交用户名密码到 `POST /api/auth/login`。
2. 服务端用 PBKDF2-HMAC-SHA256 校验。
3. 生成随机 Bearer Token，Token 哈希写入 `sessions`。
4. 前端把 Token 存入 `localStorage`，同时写入 `h3_token` Cookie。
5. 普通 API 请求使用 `Authorization: Bearer <token>`。
6. `<video>` / `<img>` 等资源请求不会带自定义 Header，因此通过 Cookie 鉴权。

### 6.2 权限模型

| 操作 | 普通用户 | 管理员 |
|---|---|---|
| 查看/管理自己的生成记录、漫剧项目、续写记录 | ✅ | ✅ |
| 查看其他用户记录 | ❌ | ✅ |
| 配置自己的 AI Provider | ✅ | ✅ |
| 配置自己的 Prompt/Skill 覆盖 | ✅ | ✅ |
| 配置自己的随机卡池 | ✅ | ✅ |
| 维护全局 Provider / Skill / 卡池 | ❌ | ✅ |
| 管理账户 | ❌ | ✅ |

---

## 7. AI 配置系统

### 7.1 Provider 配置

Provider 有两种作用域：

```text
user_id IS NULL  -> 全局默认
user_id = <id>   -> 用户个人配置
```

解析优先级：

```text
当前用户启用的 Provider
    ↓ 没有则
全局启用 Provider
    ↓ 没有则
旧 .env / 环境变量兜底
```

LLM 请求格式为 Anthropic Messages 兼容：

```json
{
  "model": "<model>",
  "system": "<system prompt>",
  "messages": [
    {"role": "user", "content": "<user message>"}
  ]
}
```

图像请求格式为 OpenAI Images 兼容：

```json
{
  "model": "<model>",
  "prompt": "<prompt>",
  "n": 1,
  "size": "<size>",
  "response_format": "b64_json"
}
```

### 7.2 Prompt / Skill 配置字段

配置页面每个 Skill 有这些字段：

| 字段 | 作用 |
|---|---|
| `name` | 配置项显示名称，不参与请求 |
| `mode` | 配置所属模式，仅用于分类，不参与请求 |
| `system_prompt` | 作为 LLM 请求的 `system` 字段 |
| `user_template` | 作为 LLM 请求的 `messages[0].content` 模板，或作为资产生成/融合提示词模板 |
| `guide_text` | T2V/R2V 场景中的官方 Skill 规则文档，会嵌入 system prompt |
| `shared_guide` | R2V 场景中的共享格式参考段落，会嵌入 system prompt |
| `is_active` | 是否启用；关闭时回退到代码内置逻辑 |
| `source` | 标记 `builtin` 或 `custom` |

留空表示“沿用代码内置内容”，不是“请求为空”。

### 7.3 配置作用域

| Skill Key | 用途 | 主要使用阶段 |
|---|---|---|
| `t2v` | 文生 / 图生 / 首尾帧提示词优化 | `prompt_enhancer.py` |
| `r2v` | 参考生视频 Ref2VA 提示词优化 | `prompt_enhancer.py` |
| `drama_bible` | 小说转 Bible + 剧本 | `drama_llm.generate_bible()` |
| `drama_shots` | 剧本转分镜导演 | `drama_llm.generate_shots()` |
| `extension_direction` | 续写 AI 导演方向 | `extensions._creative_direction()` |
| `zh_shot_improve` | 漫剧单镜中文导演稿调整 | `drama.generate_shot_prompt_zh()` |
| `asset_char` | 角色整图 / 视频抽帧提示词 | `drama._bootstrap_prompt()` / `generate_asset_image()` |
| `asset_face` | 角色脸部资产生成提示词 | `drama.generate_asset_image()` |
| `asset_outfit` | 角色服装资产生成提示词 | `drama.generate_asset_image()` |
| `asset_location` | 场景资产生成提示词 | `drama.generate_asset_image()` |
| `asset_prop` | 道具资产生成提示词 | `drama.generate_asset_image()` |
| `asset_fusion` | 脸 + 服装融合定妆 H3 提示词 | `drama.fusion_start()` |

### 7.4 AI 操作运行参数

`ai_config.py` 负责把所有 AI 功能的运行参数收口到一个清单里，避免模型文件、超时、
采样器、镜头时长等散落在各模块常量中。每个操作都是“代码内置默认值 <- 全局覆盖 <- 用户覆盖”。

| Operation Key | 作用 |
|---|---|
| `llm_client` | 通用 LLM 请求超时、可选 `max_tokens`、额外 header |
| `prompt_rewrite` | H3 提示词改写是否使用 LLM、失败是否降级 |
| `drama_bible` | 漫剧剧本阶段是否使用 LLM、JSON 修复重试次数 |
| `drama_shots` | 漫剧分镜阶段是否使用 LLM、JSON 修复重试次数 |
| `extension_director` | 续写自动导演方向是否使用 LLM |
| `zh_shot_improve` | 单镜中文导演稿 AI 调整开关 |
| `image_client` | 图像生成超时、重试、默认尺寸 |
| `drama_asset_generation` | 人物候选短片 / 融合定妆 / 资产图尺寸 |
| `h3_generation` | H3 模型文件、采样器 / 调度器、帧率、默认步数、参考上限 |
| `drama_pipeline` | 漫剧镜头时长、语速、安全余量、动作耗时 |
| `extension_pipeline` | 续写章节时长与可选成片总时长 |
| `random_market` | 随机抽卡提示词模板 |

运行时模块通过 `ai_config.get(key, user)` 读取生效配置；HTTP 管理页面对应
`/api/admin/operations` / `/api/admin/operations/save` / `/api/admin/operations/reset`。

---

## 8. 实际请求时用的提示词

### 8.1 文生视频 / 图生视频 / 首尾帧

以 T2V 为例：

**System Prompt 组成**

```text
You are the MiniMax H3 official prompt-writing skill...
TASK MODE: T2VA...
_COMMON_RULES
=== OFFICIAL GUIDE (base modes) ===
guide_text（默认读取 official_skill/base-en.txt）
_EXTRA_TECHNIQUES
_ZEPHYR_CINEMA_RULES
```

如果 `t2v` 配置了非空 `system_prompt`，则直接使用它。

**User Message 组成**

```text
Requested video duration: ${duration} seconds.
${ref_assets}

User's raw request:
"""
${user_prompt}
"""

This raw request is intentionally sparse...
Additional user constraints: ${extra}
```

如果 `t2v` 配置了非空 `user_template`，则用该模板替换默认 User Message。

实际 HTTP 请求：

```json
{
  "model": "当前用户启用的 LLM model",
  "system": "<上面拼出的 system prompt>",
  "messages": [
    {"role": "user", "content": "<上面拼出的 user message>"}
  ]
}
```

LLM 返回的内容就是提交给 ComfyUI H3 节点的 `prompt`。

### 8.2 参考生视频 Ref2VA

System Prompt 组成：

```text
You are the MiniMax H3 official prompt-writing skill...
TASK MODE: Ref2VA full-reference generation...
_COMMON_RULES
_REF_FIDELITY_RULES
=== OFFICIAL GUIDE (full-reference mode) ===
guide_text（默认 official_skill/ref-en.txt）
=== SHARED FORMAT REFERENCE ===
shared_guide（默认 base-en.txt 中共享格式段落）
_EXTRA_TECHNIQUES
_ZEPHYR_CINEMA_RULES
```

User Message 中包含固定参考标签：

```text
<Picture 1>: image file "xxx"
<Video 1>: reference video "yyy"
<Audio 1>: reference audio "zzz"
```

LLM 输出为六段式 Ref2VA 提示词：

```text
subject_definitions
summary
retention_analysis
detailed_description
overall_soundscape
non_diegetic_music
```

### 8.3 漫剧剧本

`drama_bible.system_prompt` 作为 LLM system，`drama_bible.user_template` 作为 user message 模板。

默认 User Message：

```text
STYLE_PRESET=${style_preset}
USER_STYLE_NOTES=${style_string}
CANONICAL_PRESET_LOOK=${preset_header}

NOVEL:
${novel}
```

LLM 输出被强制解析为：

```json
{"bible": {...}, "script": {...}}
```

### 8.4 漫剧分镜

`drama_shots.system_prompt` 作为 LLM system，`drama_shots.user_template` 作为 user message 模板。

默认 User Message：

```text
PROJECT_BIBLE:
${bible_json}

EPISODE_SCRIPT:
${script_json}
```

LLM 输出为：

```json
{"directed_beats": [...]}
```

之后 `drama.py` 会基于这些结构化结果确定性地构建每个镜头的 H3 Ref2VA 提示词，而不是逐镜自由生成，保证角色/场景/站位一致性。

### 8.5 成片续写

`extension_direction.system_prompt` 作为 LLM system。

默认 System Prompt：

```text
You are an imaginative short-film director...
```

User Message：

```text
Source prompt / source context:
${source}

Optional user preference: ${constraint}
Write chapter ${chapter} of ${total}.
```

LLM 返回一段英文导演方向，随后再进入 `pe.enhance("t2v", ...)`，把导演方向扩展成可执行的 T2V H3 提示词。

### 8.6 资产生成

`asset_*` 配置项通常不使用 `system_prompt`，而是使用 `user_template` 作为最终提示词模板。

例如 `asset_location` 默认模板：

```text
${style_header}. ${description} ${grade} No people, no text, no signage, no logos.${extra}
```

`asset_face`、`asset_outfit`、`asset_prop` 等会通过图像 Provider 生成。

`asset_char` 同时可能用于：

1. 图像 Provider 生成角色整图。
2. H3 T2V 生成角色动态短片，再抽帧。

`asset_fusion` 是 H3 Ref2VA 融合提示词，输入是脸部参考图和服装参考图。

---

## 9. 任务与执行流

### 9.1 文生视频 / 参考生视频

```text
浏览器填写创意
  → POST /api/enhance（可选，LLM 改写）
  → POST /api/generate
  → server._queue_generation()
  → comfyui_client.build_t2v_graph() / build_r2v_graph()
  → ComfyUI POST /prompt
  → WebSocket 进度更新
  → 轮询 /api/job
  → 完成后从 ComfyUI history 获取视频
```

### 9.2 随机抽卡

```text
浏览器选择市场 / 分辨率
  → POST /api/random-batch
  → studio_store.get_market(user)
  → studio_store.draw_market_cards()
  → 逐条提交 T2V
  → generation_records 落库
```

### 9.3 漫剧工坊

```text
小说原文
  → drama.create_project
  → drama.run_bible（LLM）
  → 资产上传 / AI 出图 / 视频抽帧
  → drama.plan_shots（LLM + 确定性分镜）
  → drama.RUNNER 逐镜调用 H3 Ref2VA
  → 逐镜下载视频、提取尾帧
  → drama.compose_project 用 ffmpeg 拼接并烧录字幕
```

### 9.4 成片续写

```text
选择已完成记录
  → POST /api/extension/create
  → extensions.create 创建 extend_<id>
  → 后台 _drive
  → 每 15 秒章节：AI 导演方向 → T2V 提示词 → ComfyUI → 下载
  → ffmpeg concat 成片
```

---

## 10. ComfyUI 图构建

### 10.1 T2V / I2V / FL2V

使用 `UNET_FL2VA`：

```text
UNETLoader + CLIPLoader + VAELoader(video) + VAELoader(audio)
  → MiniMaxH3ImageToVideo
  → RandomNoise + KSamplerSelect + BasicScheduler + BasicGuider
  → SamplerCustomAdvanced
  → VAEDecode + VAEDecodeAudio
  → CreateVideo(24fps)
  → SaveVideo
```

### 10.2 Ref2VA

使用 `UNET_REF2VA`：

```text
UNETLoader + CLIPLoader + VAELoader(video) + VAELoader(audio)
  → LoadImage * N
  → LoadVideo + GetVideoComponents
  → MiniMaxH3ReferenceToVideo
  → sampler / decode / mux / save
```

---

## 11. 记录删除与 Fork

### 11.1 生成记录

- 删除：软删除 `generation_records.deleted_at`，历史列表不再展示。
- Fork：复制原记录的 prompt/params/request，重新生成随机种子，重新提交 ComfyUI，创建新记录并写入 `forked_from`。

### 11.2 漫剧项目

- 删除：删除 `projects/drama_<id>/`。
- Fork：复制项目目录，更新 `meta.id`、`meta.user_id`、标题，成为新的可编辑工作副本。

### 11.3 续写记录

- 删除：删除 `extensions/extend_<id>/`。
- Fork：复制续写目录，更新归属和状态。

---

## 12. 关键 API 分类

### 12.1 认证

| Method | Path | 说明 |
|---|---|---|
| POST | `/api/auth/login` | 登录 |
| POST | `/api/auth/logout` | 退出 |
| GET | `/api/auth/status` | 当前会话状态 |
| GET | `/api/auth/me` | 当前用户 |

### 12.2 账户管理

仅管理员：

```text
GET    /api/admin/users
POST   /api/admin/users/create
POST   /api/admin/users/update
POST   /api/admin/users/password
POST   /api/admin/users/delete
```

### 12.3 生成任务

```text
POST /api/enhance
POST /api/generate
POST /api/random-batch
GET  /api/job
GET  /api/recent
POST /api/job/delete
POST /api/job/fork
```

### 12.4 漫剧

```text
GET/POST /api/drama/*
```

### 12.5 续写

```text
GET  /api/extension/status
GET  /api/extension/file
POST /api/extension/create
POST /api/extension/delete
POST /api/extension/fork
```

### 12.6 配置

```text
GET/POST /api/admin/providers*
GET/POST /api/admin/skills*
GET/POST /api/admin/markets*
```

虽然路径前缀为 `admin`，但 Provider、Skill、随机卡池对普通用户也开放，只是写入用户自己的作用域。

---

## 13. 启动与运维

```bash
cd /home/cynic/local_minimax/h3_frontend
./start.sh
```

环境变量：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `H3_FRONT_PORT` | `8190` | 前端端口 |
| `H3_FRONT_HOST` | `0.0.0.0` | 监听地址 |
| `COMFY_HOST` | `127.0.0.1` | ComfyUI 地址 |
| `COMFY_PORT` | `8188` | ComfyUI 端口 |
| `H3_SESSION_DAYS` | `7` | 会话有效期 |

数据库：

```text
h3_frontend/data/studio.sqlite3
```

---

## 14. 设计取舍

1. **标准库 HTTP 服务**：不引入 Flask/FastAPI，减少部署依赖。
2. **SQLite 作为系统库**：单机工作站场景足够，事务简单，备份只需复制文件。
3. **漫剧和续写仍用文件落盘**：视频和资产是大文件，适合文件系统；SQLite 只保存索引和元数据。
4. **Prompt 双轨**：代码内置默认模板 + 用户可覆盖模板。留空即回退内置，降低配置门槛。
5. **确定性优先**：漫剧逐镜提示词尽量由 Bible + 结构化导演数据确定性生成，LLM 只在剧本和分镜方向阶段介入，避免单镜自由发挥破坏一致性。
6. **双鉴权**：API 用 Bearer Token，媒体资源用 Cookie，解决 `<video>` / `<img>` 不能带自定义 Header 的问题。

---

## 15. 常见故障

| 现象 | 可能原因 | 排查 |
|---|---|---|
| 视频不加载 | 未登录、Cookie 缺失、ComfyUI 输出不存在 | 检查 `/health`、浏览器 Cookie、ComfyUI `output/video` |
| 提示词优化返回模板 | LLM Provider 未启用或不可达 | 检查“AI API”当前启用 Provider |
| 漫剧生成卡住 | ComfyUI 任务超时、资产图缺失 | 检查 `/api/drama/status`、ComfyUI 队列 |
| 配置不生效 | 当前用户或全局配置作用域不符合预期 | 确认配置项 `is_active` 和 Provider 作用域 |
