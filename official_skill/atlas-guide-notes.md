# AtlasCloud《MiniMax H3 提示词指南》提炼笔记

来源：https://www.atlascloud.ai/zh/blog/tips/minimax-h3-prompt-guide
（官方 h3-prompt-writing skill 之外的实战补充，已并入 prompt_enhancer 的 system prompt）

1. **提示词 = 执行排期表**：动作与声音必须绑定时间轴；多动作请求必须用镜头/时间戳硬切分，
   否则单镜头"无限拉伸"、节奏塌掉。
2. **否定列表免费且有效**：结尾追加排他清单（no text / no logos / no watermarks / no dissolves /
   no handheld shake）；需要静止机位时直接下禁令（locked static shot, no push-in, no cuts）。
3. **可见文字绝对字面匹配**：需要可读的字符必须双引号打印完整词组，并附 "spelled exactly as written"，
   未明示的词会退化为伪字母乱码。
4. **声音排期到秒**：关键 diegetic 音在其可见成因发生的时刻触发；空白音频区 → 引擎随机白噪。
5. **参考资产单一任务制**：每个 <Picture i>/<Video k>/<Audio j> 在正文中只分配一个明确功能边界；
   参考图已承载的外观/肌理不要再用文字复述，把笔墨花在运动、镜头、光效变化与声音上。
6. 时长：t2v/i2v 稳定窗口 5-10s，ref2va 可到 15s；先短版跑通再锁首尾帧防结尾漂移。
