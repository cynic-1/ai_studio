# Oneiric 案例学习笔记：20 分钟写实 AI 短片的稳定性方法论 → 本地 H3 管线增强

> 来源：Higgsfield 社区开源项目 [ONEIRIC](https://higgsfield.ai/@higgsfield.studio/projects/oneiric)
> （2026-08 发布，全流程提示词/资产/技能公开）。与 ZEPHYR 案例互补：
> ZEPHYR 解决“动作与卡司”，Oneiric 解决“**多角色长对话场景跨镜稳定**”和“**表演可信度**”。

## 1. 案例概述

Oneiric 是约 20 分钟的写实 AI 短片：四个朋友在宿舍公共休息室聊一个能把人送入任意世界的
神经网络，途中三次硬切进想象世界（特洛伊战场、星际巡洋舰、狮鹫飞越童话山谷），结尾拉远
重新框定全局。没有实拍、没有场景、没有摄影组；角色只存在于参考资产里，每个镜头都由
“参考图 + 文本”生成。

真正的难点不是梦境世界（短暂、华丽，只拼设计与规模），而是**主线那间公共休息室**：
四个人、一个空间、几十个镜头，要同脸、同声、同座位、同视线线。视频模型没有记忆，
会在镜头间忘脸、在机位移动时重画房间、给同一个角色换声音。让这间房间稳定，就是
Oneiric 大部分管线存在的理由——这和我们迈巴赫车内那场戏是同一个问题。

## 2. 关键方法提炼

### 2.1 资产 = 文本 + 图像，先于一切

- **资产是成对的**：文本描述逐字进入每个提示词，图像是模型锚定的参考。二者一起把角色
  从镜头到镜头锁成同一个人。
- **Assets first**：每个角色/位置/道具被命名、版本化、锁定之前，不生成任何镜头。
- **统一标签系统（one element, one name）**，全团队、资产表、提示词里用同一套：
  ```
  @loc_ON_dorm_commonroom_front_s2   location + project + name + scene
  @char_ON_Rudy_s2_v1                character + project + scene + version
  @prop_ON_pizza                     prop + project + name
  ```
  - 场景后缀把资产绑定到它所在场景；状态一变就**新建一个带版本后缀的资产**，绝不覆盖旧资产。
  - 一个角色有多少个状态就有多少张资产：Alfie 在公共休息室、Alfred 躺在实验室床上，
    是同一个人、两个资产。
- **角色表两步两模型**：
  1. Soul Cinema 出**脸部特写**——永远特写，让模型以最大细节抓住身份，这张脸是后续所有
     资产的对照锚点；
  2. Soul 2.0 出**全身造型**（服装/材质/剪影）匹配锁定好的脸；
  3. 在 Seedream / Nano Banana / ChatGPT 里组装角色表，**硬条件：原始特写人像保持原像素，
     绝不再过一遍模型**；伤疤、发型、服装、尘土、伤口等状态差异用蒙版逐点叠加，不碰基底。
     → 基底像素不变，身份和皮肤纹理就活过每个新版本。
- **变形宽银幕是“烘”进位置资产的**：Seedance 在视频提示词里守不住 anamorphic，于是
  在**生成位置图时就把镜头特性写进去**，模型从资产直接读出光学并保持。
  ```
  STRONG anamorphic lens character: horizontal squeeze and compression, oval elliptical bokeh,
  horizontally stretched highlights, curved barrel edge distortion, chromatic aberration toward
  the edges. NO lens flares, NO light streaks, NO floating bokeh circles. 2.39:1.
  ```
  剂量用 subtle / gentle / moderate / strong / maximum 控制；**视频提示词里这些词一个都不出现**
  （连 ban 都不写——见 2.6 正锁定法则）。

### 2.2 声音是“写死的条件”，不是描述

Seedance 生成语音，但声音会在片段间漂移。解决办法：**Voice Bible**——每句声音的
register / timbre / tempo / manner 定一次，每次生成逐字粘贴，**连一个同义词都不换**：

```
AUDIO LOCK (Bob): BOB — voice: warm boisterous baritone, big dynamic range, theatrical comedic
enthusiasm, a gravelly edge; bursts loud then drops to a mock-confidential murmur, punches key
words, laughs mid-line. American.
```

### 2.3 CINEDANCE：视频提示词是固定块结构的“孤岛”

每个镜头由 CINEDANCE 技能按相同块、相同顺序写出：

```
SCENE CONTEXT · ACTIVE REFERENCES · LOCATION MAP · GAZE / EYELINES ·
FIRST FRAME AND BLOCKING · SEGMENTS (timed beats) · DIALOGUE · AUDIO ·
PHYSICS · LIGHTING · STYLE / FORMAT · POSITIVE LOCKS
```

- 模型只看到眼前的文本，所以**每个提示词都是一座孤岛**：位置、姿势、服装、道具、光学、
  灯光每次都从零写全。“和上一镜一样”是对没有“之前”的模型说话，无效。
- 真实片段要点：
  - `ACTIVE REFERENCES`：每个角色/位置/道具完整描述 + `100% matches the reference`；
  - `LOCATION MAP (exact positions)`：谁在画面哪一侧、什么座位、手里拿什么；
  - `GAZE / EYELINES`：Sam 看向 screen-left 的 Rudy，Bob 看向 screen-right 的 Sam；
  - `FORMAT MODE`：几段序列、硬切、实时动作、对白作为语音交付；
  - `SEGMENTS`：按秒分段的节拍（0.0–0.5 静默全景、0.5–5.5 中景 Sam、5.5–11 中景 Bob），
    每段写构图、前景遮挡、LENS；
  - `DIALOGUE`：verbatim，谁在说话、谁闭嘴，跨段只属于对应角色；
  - `AUDIO`：只写声音身份（与 DIALOGUE 的词分离）；
  - `PHYSICS`：披萨的油脂、汽水罐的真实重量、椅子承重、衣料沉降；
  - `LIGHTING`：窗口日光方向 + 柔和暗部 + “光源只在自己的光源内呈现为柔和圆形光斑”；
  - `STYLE`：写实 35mm、宽银幕水平挤压、柔和椭圆散景、洁净玻璃、颗粒、暖调；
  - `POSITIVE LOCKS`：把整镜所有硬性要求再正向复述一遍收尾。

### 2.4 Diagram Skill：多角色站位 = 空间数据，不是图片

多角色镜头里“谁在哪、什么姿势、面朝哪”，文字不够。Diagram Skill 直接把站位**控制进生成**。
核心思想：让 AI 把参考图当作**空间数据系统**（线、颜色、坐标、方向、功能），而不是要复制的
图片——所以刻意回避 “image / reference” 这两个词。

步骤：
1. 附上想复现的帧，让 Claude 写 diagram-generation prompt：**纯构图指南**——精确取景、
   角度、裁切、位置、姿势，不带任何摄影外观；被裁切的身体保持裁切，画面里没有的东西不许加。
2. 用 Seedream / Nano Banana / ChatGPT 生成示意图：**白底平面线稿**，每个人物用自己颜色的
   细轮廓，家具用简单轮廓，极淡网格；图上**没有任何文字或标签**。
3. 把示意图加进 Seedance 提示词。**在同一个 Claude 会话里**要视频提示词——Claude 看不到
   示意图本身，只基于帧的文字描述工作。它写 connector block，把颜色绑定到真实角色标签：
   `@A = the BLUE figure = @char_ON_Rudy_s2_v1 → on the couch, facing frame-right`，
   并声明：**地图只定义位置**；风格、光、脸、服装完全来自位置/角色参考。

编辑示意图的两条铁律：
- **永远用颜色命名元素**，绝不用物体或人名：“move the BLUE figure to the couch's left edge”，
  不是 “move Rudy”——颜色是示意图的语言，角色名属于视频提示词；
- 生成修正版时给图像模型的**永远是同一张原始帧**，绝不喂上一张示意图——示意图必须从真实
  镜头画起，喂图只会复制图的缺陷。

三个安全细节：
- 字母 A/B/C 只活在提示词文本里，通过颜色绑定到图形——渲染出来的字母会漏进镜头；
- connector 只用**肯定形式**，绝不提示意图的图形风格，连 ban 都不写（“no flat illustration”
  仍然会召唤 flat）；
- 示意图永远是**相机侧的正面视角**，不是俯视平面图——视频模型想的是画面，不是蓝图。

日常魔法：一个场景有了示意图后，coverage 变成对话——“给我 BLUE 的 MCU”“给我 GREEN 的
POV”就能重新摆一版新景别/新角度的示意图。同一约定延伸到**轨迹**（虚线彩色路径：起点、
路径、终点、触发节拍）和**机位运动**（箭头在图例中声明为仅机位路径）。

### 2.5 Acting Skill：任务，不是情绪

提示词里写 “sad” 只会得到漫画脸或死脸。Acting Skill 用**表演任务**替代情绪标签：角色投入
于一个达成目标的策略，情绪从这场角力中长出来——长在画面上，不长在形容词里。

每个角色要写：场景共享方向、个人动机与目标、压在台词上的障碍、策略（写成他**对搭档做什么**），
眼功写成动作：检查对方双眼、判断话有没有落地、偷瞄一眼再弹回去。

```
ACTING TASK — [NAME] (invested in his tactic; the work happens in his eyes):
SCENE DIRECTION (shared, unspoken): [one line]
MOTIVE / GOAL / OBSTACLE: [his fuel, his fight, what presses on it]
TACTIC, moment to moment:
— "[dialogue words]" — [verb at the partner + what the eyes check]
  (Safety: gaze always engaged in the task; natural blink cadence.)
```

眼睛是全部：**Aliveness = 思维在任务上可见地工作**。死气沉沉的玻璃眼永远修不好灯光，
只能给眼睛一份工作。Alfie 的坦白之所以成立，是因为身边三个人演的是“维持午后光线”，
而不是“震惊”。

### 2.6 正锁定法则（Say what you want, not what you avoid）

你写下的词就是你召唤的词——包括 “no” 里面的词。所以：
- 视频提示词里绝不出现 anamorphic 相关词汇，即使作为 ban；
- 示意图 connector 绝不提图形风格，即使作为 ban；
- 收尾用 `POSITIVE LOCKS` 正向复述所有硬性要求。

### 2.7 剧本压力测试（Script Stress Test）

AI 电影的弱戏是真实成本——只有生成完才知道不成立。所以生成前每场戏过一遍五元素引擎：
**Goal / Obstacle / Tactic / Reversal / Value Shift**，对每元素给判定、给出整场最弱点，
再给“what if”修复（从最小改动到彻底重写）。同时产出 director's read：每场戏所有角色共同
经历的那一个事件 + 每个角色自己的物理通道（例：实验室这场戏是“自我宽恕”；
医生藏在完美流程里，年轻军医用越界照顾，Alfie 在梦境里重演）。

### 2.8 后期五阶段到 Picture Lock

Assembly（按剧本顺序、无节奏，找 sag 与 coverage 缺口）→ Rough cut（节奏/修剪/重排）→
**Generation supervision**（QC：重生成坏镜头、清 AI slop、在精剪前抓问题）→ Fine cut
（冷观众试映）→ Picture lock（锁死后不再新生成，紧急修复要通知调色与声音）。锁后统一调色：
每个生成自带一套 grade，调色师的工作是**统一相邻镜头到一个 look**。

## 3. 映射到本地 MiniMax H3 管线

| Oneiric 方法 | 本地已有 | 本次可增强 |
| --- | --- | --- |
| 资产 = 文本 + 图像，Assets first | 角色/场景/道具资产库 + gpt-image-2 出图 | 显式 `@char_ON_*` 标签进入提示词；状态变化 = 新资产名 |
| 脸部特写为锚 + 蒙版叠加状态 | 脸/服装/融合定妆（Ref2VA fusion） | 融合时保持脸部参考原像素；状态差异走独立资产 |
| anamorphic 烘进位置资产 | location.grade 逐镜复用 | 镜头特性写进场景图生成提示词，视频提示词不再重复 |
| Voice Bible 逐字锁定 | bible 角色 voice 字段 | 提示词中 voice 用“AUDIO LOCK”固定块，同义词都不换 |
| CINEDANCE 固定块 | 确定性 Ref2VA 六段式构建器 | detailed_description 内按 SCENE CONTEXT → LOCATION MAP → EYELINES → SEGMENTS → DIALOGUE → AUDIO → PHYSICS → LIGHTING → STYLE → POSITIVE LOCKS 组织 |
| Diagram Skill 站位控制 | 关键帧锚点上传（drop 0 永不丢弃） | 新增“站位示意图”工具：帧→LLM 写构图提示词→gpt-image-2 出线稿→作为 anchor 进镜头 + connector block 入文 |
| Acting Task 代替情绪 | director_notes（Zephyr 技法） | 导演注记改 ACTING TASK 格式：SCENE DIRECTION / MOTIVE / GOAL / OBSTACLE / TACTIC + 眼功 |
| 正锁定法则 | 结尾 `No text, no logos...` | 收尾改 `POSITIVE LOCKS` 正向复述；不必要的负面词删掉 |
| Script Stress Test | 无 | 剧本阶段增加五元素压力测试（Goal/Obstacle/Tactic/Reversal/Value Shift）+ director's read |
| 后期五阶段 | compose 一键合成 | 前端可加粗剪/QC 流程提示；合成前统一相邻镜头 grade |

## 4. 落地清单（按性价比排序）

1. **提示词构建器改 CINEDANCE 组织**：Ref2VA 六段式不能动，但 `detailed_description` 内部
   按 Oneiric 块序重排并补 LOCATION MAP / EYELINES / POSITIVE LOCKS——直接解决迈巴赫车内
   “位置飘”与“视线对不上”。
2. **ACTING TASK 导演注记**：分镜 LLM 的 director_notes 从“物理/情绪词”升级为
   “任务 + 眼功”块，台词表演不再靠形容词。
3. **Voice Bible 固定块**：把 bible 的 voice 字段输出为 AUDIO LOCK 块，逐字复用。
4. **正锁定收尾**：把 `No text, no logos, no watermarks, no subtitles.` 改成正向表达 +
   必要排除（H3 官方 skill 仍建议保留 text/logo 排除，避免乱码文字）。
5. **站位示意图工具**：帧 → LLM 写 diagram prompt → gpt-image-2 出白底线稿 → 挂到该镜
   keyframes（anchor），提示词写 connector block（@A = BLUE figure = @char tag → 位置）。
6. **剧本压力测试**：bible 后可选跑五元素引擎，输出最弱点与 what-if 修复，供重写剧本用。
