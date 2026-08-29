# MiniMax H3 Studio

> **H3 Studio 3.0 已实现**：项目制创作工作台、Vue 3 前端、FastAPI API、持久任务 Worker、
> Schema 驱动配置、素材库、单轨时间线与安全旧数据迁移。旧版仍保留用于回退。

创作审阅能力包括：作品可恢复删除；故事与剧本、角色与场景、分镜片段、最终成片四阶段独立查看与确认；
单镜头可通过 AI 对话修改中文导演稿并重新生成；镜头详情可查看完整模型提示词、全部参考图片、生成参数和
ComfyUI 请求 JSON。新生成镜头保存原始请求快照，迁移前历史镜头会明确标注为按已保存字段重建。

## 3.0 快速开始

首次升级先执行安装与迁移脚本。脚本会在修改数据库前创建时间戳备份，不移动任何视频或图片：

```bash
cd /home/cynic/local_minimax/h3_frontend
./scripts/install_v3.sh
./start.sh
```

本机浏览器打开 `http://localhost:8190`。局域网发布时执行：

```bash
H3_FRONT_HOST=192.168.1.104 H3_ACCESS_HOST=192.168.1.104 ./scripts/install_v3_systemd.sh
```

然后从局域网浏览器打开 `http://192.168.1.104:8190`。`start.sh` 是 3.0 的正式入口；
只有需要明确回退时才使用 `start_legacy.sh`。

常用维护命令：

```bash
.venv-v3/bin/python -m backend.migration --dry-run
.venv-v3/bin/python -m unittest discover -s tests -v
npm --prefix frontend run build
```

3.0 的架构、状态语义、配置优先级、迁移和回退说明见
[V3_ARCHITECTURE.md](V3_ARCHITECTURE.md)。下文保留旧版能力与运行说明，便于对照和回退。

本地 ComfyUI + MiniMax H3 的轻量 Web 前端，核心特性：

- **多用户账户系统**：SQLite 持久化账户、PBKDF2 密码哈希、Bearer Token 会话、管理员 / 普通用户权限隔离；
  普通用户只能看到和操作自己的生成记录、续写记录与漫剧项目。
- **系统级持久化**：文生视频 / 参考生视频 / 随机抽卡统一写入 `data/studio.sqlite3`；
  漫剧项目仍落盘 `projects/<id>/`，并带 `user_id` 归属；旧 `generation_history.json` 首次启动自动迁移。
- **AI 全链路可配置**：LLM / 图像生成 Provider、各阶段 System Prompt / User Template / Skill 参考文本均可通过
  “⚙ 系统配置”修改；所有 AI 操作还统一在“🧭 AI 操作”页展示运行参数（超时、重试、模型文件、
  采样器 / 调度器、帧率、镜头时长区间、资产生成尺寸等），不再散落在各模块常量里。
- **记录可删除、可 Fork**：历史卡片、漫剧项目、续写记录均可删除；生成记录 Fork 会复用参数重新入队，
  漫剧项目 Fork 会复制成新的工作副本。
- **随机抽卡可配置**：支持多个“市场”，每个市场可配置场景/事件/运镜/声音/音乐五类卡池和默认分辨率。

- **官方 Skill 提示词优化**：调用 LLM（Anthropic 兼容接口），按 [MiniMax-AI/MiniMax-H3](https://github.com/MiniMax-AI/MiniMax-H3) 仓库中官方 `h3-prompt-writing` skill 的规范，把中文口语化描述改写为专业的 H3 提示词，解决台词、连续性、画质问题：
  - T2VA / I2VA / FL2VA（文生/图生/首尾帧）：`integrated_multimodal_description` + `overall_soundscape` + `non_diegetic_music` 三段式，`[Shot N]` 镜头时间轴、`(S1)` 说话人编号、`<d>[Chinese] 台词</d>` 对白标签、官方运镜词汇表（push in / arc shot / …）
  - Ref2VA（参考生视频）：`subject_definitions` / `summary` / `retention_analysis` / `detailed_description` / `overall_soundscape` / `non_diegetic_music` 六段式，`<Picture i>` / `<Video k>` / `<Audio j>` 引用标签
- **文生 / 图生视频**：可选首帧 / 尾帧图，自动切换 I2VA / FL2VA 模式；新增 `I2VA+Ref` / `FL2VA+Ref` 混合模式，首帧或首尾帧负责构图，额外参考图负责身份与场景一致性，并继续使用 FL2VA Turbo LoRA + Sol-Attn。
- **参考生视频**：最多 9 张参考图 + 3 段参考视频（可选音轨），提示词输入框上方提供 `<Picture i>` / `<Video k>` 引用标签，点击即插入光标处——锁定角色身份，人物不乱（ref2va int8 权重）
- **🎭 漫剧工坊**：小说 → 剧本 → 人物资产 → 分镜 → 逐镜头生成 → 合成（含中文字幕烧录）的完整流水线，全剧保持人物 / 环境 / 台词一致：
  - 剧本先拆成有序原子剧情节拍；分镜按对白语速、标点停顿、动作复杂度和安全余量确定性估时
  - 单镜使用 H3 已训练的约 5–15 秒范围，超载对白在标点处无损拆镜，不再受“全剧最多 8 镜”限制，也不会把漏句塞进末镜
  - 分镜页显示每镜所需/分配时长、对白/动作耗时及整集预计时长；默认语速 3.2 字/秒，可按项目调整
  - 人物参考图可上传，也可一键「自动生成」（文生视频出人设短片 → 16 帧候选 → 点选）
  - 自动生成支持同提示词多候选（默认 3，多 seed 出多个短片合并选帧，挑“气质对了”的帧）
  - 支持 gpt-image-2 中转站直接出图建资产（`.env` 配 `GPT_IMAGE_BASE_URL` / `GPT_IMAGE_API_KEY` /
    `GPT_IMAGE_MODEL`）：人设整图 / 脸部 / 服装设计稿 / 场景图 / 道具图，出图后自动上传 ComfyUI 并写入 bible；
    脸 + 服装可再走 Ref2VA 融合定妆
  - 「脸 + 服装」融合主资产：分别上传脸的参考图和服装图，用 Ref2VA 生成完整定妆图（复刻 Zephyr 角色三步管线）
  - bible 支持 `props` 世界资产库（机甲/车辆等反复出现的物件）与场景 `grade`（色彩分级 + 镜头语言），
    镜头按 id 引用道具，调色逐镜复用
  - 每个镜头走 r2v：人物锚图按 bible 稳定序 + 场景图 + 同场景上一镜头尾帧（连续性参考）
  - 六段式 Ref2VA 提示词由构建器确定性生成：风格头逐字复用、台词 `<d>[Chinese]` 逐字、保真规则禁止外观脑补
  - 分镜注入 Zephyr 导演技法：物理透过身体写（recoil/mass/consequence）、个性语言驱动动作调性、
    高难动作只给锚点；分镜卡支持导演注记与「关键帧锚点」上传（把难姿势烘进参考图，提示词保持轻量）
  - 合成保留 H3 原生对白音频，字幕默认烧录（Noto Sans CJK，可关）
  - 合成按 `ffprobe` 读取的实际镜头片长排字幕，避免长项目逐镜累积漂移
  - 项目存 `projects/<id>/`，服务重启自动恢复在途镜头；单镜头可重试
- 实时进度（采样 x/20）、结果播放 / 下载、会话历史记录

## 连续剧一致性（剧集制作流程）

漫剧工坊按“前期—拍摄—剪辑”的剧集流程锁住三类连续性，避免人物、位置、时间线混乱：

1. **世界观 Bible 定稿**：角色 / 场景 / 道具先定案再开机；场景必须为每个出场角色填写
   `cast_positions`（车内明确 driver / front / rear 座位，站戏明确屏幕左右与朝向）。缺失时系统会自动补上确定性默认值，不再让站位变成每镜随机。
2. **选角 / 定妆**：人物、道具参考图在生成前是硬闸门；缺少人物图 / 道具图会阻止生成并给出明确提示，不会静默丢参考。
3. **分镜单源事实**：台词按语速确定性拆镜；座位状态由剧本逐镜推导（`_seat_states`），驾驶位/副驾/后排不会靠单镜 LLM 脑补。
4. **逐镜拍摄锁**：每镜 Ref2VA 提示词加入 `CHARACTER IDENTITY LOCK`（角色名 ↔ `<Subject N>`）、
   `LOCATION MAP`（站位）、`GAZE / EYELINES`、`SEGMENTS` 时间轴和 `SPOKEN LINES` 对白锁；
   时间锚只在 `SEGMENTS` 一处出现，不再重复两套时钟；`subject_definitions` 不再混入 `(Sx)` 造成身份歧义。
5. **生成前 preflight**：运行前先做容量 / 站位 / 资产 / 台词守恒校验，有问题直接阻止并说明，而不是生成出一堆废片。
6. **剪辑合成**：按 ffprobe 实际片长对齐字幕与连续性尾帧，避免长项目逐镜漂移。

案例方法论笔记见 [ZEPHYR_CASE_NOTES.md](ZEPHYR_CASE_NOTES.md)。

完整的系统结构、数据模型、配置字段和实际提示词请求链路见
[SYSTEM_ARCHITECTURE.md](SYSTEM_ARCHITECTURE.md)。

## 使用

```bash
cd /home/cynic/local_minimax/h3_frontend
./start.sh          # 启动 H3 Studio 3.0，默认端口 8190
```

首次启动若 `data/studio.sqlite3` 中没有用户，会自动创建默认管理员：

```text
用户名：admin
密码：admin
```

可通过环境变量覆盖默认管理员：

```bash
H3_ADMIN_USERNAME=yourname
H3_ADMIN_PASSWORD='your-strong-password'
H3_ADMIN_DISPLAY_NAME='你的名字'
```

登录后建议立刻在“系统配置 → 账户”中修改密码并创建其他普通用户。普通用户只能看到自己的记录；
管理员可管理所有记录。

### 系统服务常驻（已安装）

已配置 systemd 用户服务 `h3-studio.service`（3.0 API 的兼容别名，开机自启 + linger，不登录也运行）：

```bash
systemctl --user status h3-studio     # 查看状态
systemctl --user restart h3-studio    # 重启（改完 .env 后）
./start.sh                            # 等价于上面的 restart
journalctl --user -u h3-studio -f     # 看日志（server.log 也有）
```

`h3-studio.service` 与 `h3-studio-v3-api.service` 指向同一个 3.0 服务；执行历史重启命令不会回到旧页面。
旧版仅保留为禁用自启的 `h3-studio-legacy.service`，需要明确回退时使用 `./start_legacy.sh`。

### 局域网访问

服务绑定 `0.0.0.0:8190`，局域网设备直接打开 `http://<本机IP>:8190`（如 `http://192.168.1.104:8190`）。
所有请求（含视频流）都经本站代理，局域网机器无需能访问 ComfyUI 的 8188。
若连不上且本机启用了 ufw：`sudo ufw allow 8190/tcp`。

注意：生成依赖 ComfyUI（8188）。若 ComfyUI 目前是手动用 `run_h3.sh` 起的，重启机器后需另行启动它；
如需要也可以把它做成同样的 systemd 服务。

前提：ComfyUI 已在 `127.0.0.1:8188` 运行（`../run_h3.sh`），模型已就位：

| 文件 | 位置 |
|---|---|
| minimax_h3_fl2va_pruned_int8_convrot.safetensors | models/diffusion_models/ |
| minimax_h3_ref2va_pruned_int8_convrot.safetensors | models/diffusion_models/ |
| qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors | models/text_encoders/ |
| minimax_h3_video_vae_fp16.safetensors / minimax_h3_audio_vae_fp32.safetensors | models/vae/ |
| minimax_h3_fl2v_lightx2v_turbo_4step_v1.0_768p_resized_avg_rank_31_bf16.safetensors | models/loras/ |

当前默认的本地 Turbo 配置是 `1152×640 / 24 fps / 7.3 s / 12 steps / CFG 1 / Euler + bong_tangent`。
带首帧上传时走 I2VA，并自动挂载 LightX2V LoRA 与 `SolAttnH3(tau=1.3)`；随机批量接口传入同一个
`seed` 即可锁定整批 seed。首次使用需重启 ComfyUI，让 `h3_bong_tangent_scheduler` 和
`ComfyUI-SolAttn-H3` 注册节点。

## 配置

纯 Python 标准库实现，无第三方依赖。

### 多用户 / 会话

- 账户、会话、生成记录、AI 配置和随机卡池都保存在 `data/studio.sqlite3`。
- 会话有效期默认 7 天，可通过 `H3_SESSION_DAYS` 覆盖。
- 服务监听地址默认 `0.0.0.0`，可用 `H3_FRONT_HOST` 覆盖（例如 `127.0.0.1`）。

**LLM 提示词改写** 配置存在项目根目录的 `.env` 中（Anthropic 兼容接口）：

```bash
H3_LLM_BASE_URL=https://api.deepseek.com/anthropic
H3_LLM_MODEL=deepseek-v4-flash
H3_LLM_API_KEY=你的key
```

解析优先级（base_url + key 齐全才算完整，整组生效，避免 key 与地址错配）：
进程环境变量 `H3_LLM_*` → `.env` → 环境变量 / `~/.claude/settings.json` 的 `ANTHROPIC_*`（兜底）。
`.env` 的 key 留空时自动用兜底端点，改完 `.env` 需重启服务。

完全无 LLM 配置时自动降级为规则模板改写（结构正确但细节较弱）。

### 系统配置界面

所有登录用户点击右上角“⚙ 系统配置”都可以：

- **AI API**：配置 LLM 和图像生成 Provider。普通用户配置的是自己的 Provider，不会影响别人；
  管理员配置的是全局默认 Provider。
- **AI 操作**：以“功能清单 + 字段说明 + 可编辑 JSON”的方式展示每个会触发 AI 的功能及其运行参数。
  全局管理员可保存全局默认，普通用户可保存个人覆盖；不保存表示沿用内置默认值。
  提示词正文仍在“提示词 / Skill”页维护。
- **提示词 / Skill**：覆盖文生视频、参考生视频、漫剧剧本、分镜、续写、中文导演稿、资产出图等阶段的
  System Prompt / User Template / Guide 文本。留空表示沿用内置模板；支持 `${guide}`、`${user_prompt}` 等占位符。
  界面会直接展示当前实际生效的内置 Prompt 和官方 Skill 内容，不需要先翻代码才知道系统在用什么。
  普通用户保存的是自己的覆盖；管理员保存的是全局默认。
- **随机卡池**：配置市场名称、默认分辨率、启用状态，以及包含 `scenes / events / cameras / sounds / music`
  五类内容的 JSON 卡池。普通用户可创建自己的卡池；管理员可维护全局卡池。

“账户”管理仍然只有管理员可见。

其他环境变量：`H3_FRONT_PORT`（默认 8190）、`COMFY_HOST` / `COMFY_PORT`（默认 127.0.0.1:8188）。

## 工作流原理

前端提交 → `server.py` 按官方 ComfyUI 模板组 API 图 → ComfyUI `/prompt`：

```
UNETLoader(fl2va/ref2va) + CLIPLoader(qwen3vl-32b, minimax) + VAELoader×2
   → [FL2VA] LoraLoaderModelOnly(LightX2V) → SolAttnH3(tau=1.3)
   → MiniMaxH3ImageToVideo / MiniMaxH3ReferenceToVideo（prompt + 参考）
   → SamplerCustomAdvanced(euler, bong_tangent, 12 steps, CFG 1)
   → VAEDecode(视频) + VAEDecodeAudio(音频) → CreateVideo(24fps) → SaveVideo
```

输出在 ComfyUI 的 `output/video/` 下，文件名前缀 `MiniMax_H3_t2v` / `MiniMax_H3_r2v`。

故事制片链路：

```
小说文本 → 故事 Bible / 场景剧本 → 人物、场景、道具资产
       → 原子分镜与对白时间轴 → 首帧锚点（连续尾帧 / 合成关键帧）
       → H3 I2VA（首帧 + Bible/姿态参考，FL2VA Turbo + Sol-Attn）
       → 下一镜继承上一镜无损尾帧 → 分镜检查 → 时间线合成最终视频
```

故事模式采用 I2V-first：有首帧锚点就走 I2V，额外参考图不会再把镜头降级为 R2V；
没有可用锚点时才使用 R2V 兜底。需要明确首尾构图的镜头可通过通用 H3 面板使用 FL2VA。

## 文件结构

```
server.py             HTTP 服务（静态页 + API 代理，零依赖）
ai_config.py          AI 操作清单与运行参数解析（统一所有 AI 调用点）
studio_store.py       SQLite 系统库：账户、会话、生成记录、AI Provider、Skill/市场配置
comfyui_client.py     ComfyUI 图构建 / 上传 / 队列 / WS 进度
prompt_enhancer.py    官方 skill 提示词优化（LLM + 规则兜底）
h3_capabilities.py    官方 H3 能力契约：模式、4–15 秒、参考上限与提示词校验
drama.py              漫剧流水线：项目/资产/分镜/Runner/合成（ffmpeg）
drama_llm.py          漫剧 LLM 阶段：小说→剧本→分镜 + JSON 修复
image_gen.py          图像 Provider 生成（SQLite 优先，.env 兜底）
official_skill/       官方 h3-prompt-writing skill 与 API 能力参考
projects/             漫剧项目落盘（meta/bible/script/shots + assets + 成片）
static/               index.html / auth.js / app.js / admin.js / drama.js / style.css
data/                 SQLite 系统库（自动创建，不提交 Git）
SYSTEM_ARCHITECTURE.md 系统架构、数据流、配置字段和提示词请求链路
```

## 提示词技巧（来自官方 skill）

1. **台词**：对白必须写成 `角色描述 (S1) says: <d>[Chinese] 原台词</d>`，台词原文保留、不翻译；旁白用 `says in an off-screen voiceover` 并注明嘴唇闭合
2. **连续性**：多镜头用 `[Shot 2] At 00:03.500, the camera cuts to ...`，跨镜头台词用 `<scenetrans>` 并注明声音延续
3. **画质**：开头声明风格（`Live-action, cinematic` 等），运镜写完整：动作 + 幅度 + 速度（`pushes in with small amplitude at slow speed`）
4. **参考生视频**：先用参考图定义 `<Subject N>`，再在镜头里引用，`retention_analysis` 声明 `fully_preserved` —— 这是人物不乱的关键
5. **模式与素材**：单尾帧使用 L2VA；Ref2VA 支持独立参考音频，但不能只有音频，也不能与首/尾帧混用
