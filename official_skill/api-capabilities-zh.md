# MiniMax H3 官方能力与 API 约束

## 来源与适用范围

- 主要来源：MiniMax H3 官方飞书文档，页面标注“8月11日修改”：<https://vrfi1sk8a0.feishu.cn/wiki/Z3lnwuGkhiwsiEkcQiYccP8nnKe>
- 开源约束补充：MiniMax H3 官方仓库及官方 ComfyUI 节点：<https://github.com/MiniMax-AI/MiniMax-H3>
- 本页只记录可执行约束。提示词正文格式分别见 `base-en.txt` 与 `ref-en.txt`。

## 输出规格

- 模型名固定为 `MiniMax-H3`。
- 输出时长：4–15 秒。
- 云 API 分辨率参数：`768P` 或 `2K`；页面把 `2K` 展示为短边 1440px，并标为推荐。
- T2VA / Ref2VA 比例：`adaptive`、`21:9`、`16:9`、`4:3`、`1:1`、`3:4`、`9:16`。
- 首帧、尾帧和首尾帧模式遵循输入图片原始宽高比。
- H3 开源推理输出为 24 FPS、32kHz 立体声音频。

## 输入模式判定

| 模式 | content 组合 |
| --- | --- |
| T2VA | 一个非空 `text` |
| I2VA | `text` + 一张 `image_url`，`role=first_frame` 或省略 role |
| L2VA | `text` + 一张 `image_url`，`role=last_frame` |
| FL2VA | `text` + 两张 `image_url`，分别为 `first_frame`、`last_frame` |
| Ref2VA | `text` + `reference_image` / `reference_video` / `reference_audio` |

硬规则：

- 每次请求必须包含一个非空 `text`；prompt 缺失会返回参数错误。
- 只要出现任意 `reference_*` role，就不能再出现 `first_frame` 或 `last_frame`，反之亦然。
- Ref2VA 不可仅输入音频，至少包含一张参考图片或一个参考视频。
- 官方开源节点上限：参考图 9 张、参考视频 3 个、独立参考音频 3 个；混合输入最多 12 个文件。
- 参考视频和音频各为 2–15 秒；同类素材总时长不超过 15 秒。
- `<Picture N>`、`<Video N>`、`<Audio N>` 在各自类别内独立编号。启用参考视频声轨时，也要给该声轨独立的 `<Audio N>` 角色。

## 云 API

创建任务：

```text
POST /v2/video_generation
```

顶层字段：`model`、`content`、`resolution`、`duration`、`ratio`。成功返回 `task_id`。

查询单任务：

```text
GET /v2/query/video_generation/{task_id}
```

只能查询最近 7 天内的任务，窗口为 `[T-7天, T)`。

文档还提供任务列表以及取消/删除接口。删除任务记录不影响已经下载到本地的视频。

## 云 API 刊例价（页面标注 8 月 11 日，使用前应重新核价）

- 输出：2K 为 0.80 元/秒，768P 为 0.50 元/秒。
- 输入音频免费；输入图片前 5 张免费，超出 0.20 元/张。
- 输入视频按素材时长与目标分辨率计费：2K 为 0.80 元/秒，768P 为 0.50 元/秒。
- H3-Context-IR：输入 5.80 元/百万 tokens，输出 23.00 元/百万 tokens。
- 768P 再生成至 2K：输出 0.30 元/秒；原输入素材会按再生成规则重新计费。

这些是云 API 价格，不适用于本地 ComfyUI 推理成本。
