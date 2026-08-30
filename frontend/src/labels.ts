/**
 * Chinese display labels for backend enum-ish strings.
 *
 * The workspace UI is Chinese, but project status, task operation, asset kind
 * and legacy shot status all arrive as raw identifiers ("needs_assets",
 * "video.generate", "first_frame", "qa_retry"). Unknown values must render
 * verbatim: silently hiding an un-migrated status is worse than showing an
 * English word, and it keeps new server-side states debuggable.
 */

export function projectStatusLabel(status: string): string {
  const map: Record<string, string> = {
    draft: '草稿',
    needs_assets: '待生成素材',
    needs_review: '待确认',
    ready: '已就绪',
    rendering: '合成中',
  }
  return map[status] || status
}

export function taskOperationLabel(operation: string): string {
  const map: Record<string, string> = {
    'prompt.optimize': 'AI 整理镜头描述',
    'video.generate': '生成镜头视频',
    'story.analyze': '故事分析',
    'shots.plan': '分镜规划',
    'shots.anchors': '生成首帧锚点',
    'shots.generate': '批量生成镜头',
    'shot.prompt.adjust': 'AI 改稿提示词',
    'shot.regenerate': '重新生成镜头',
    'shot.keyframe.generate': '生成高清锚点',
    'asset.generate': '生成世界资产图',
    'timeline.render': '时间线合成',
    'story.consistency.audit': '一致性检查',
    'story.consistency.repair': '一致性自动修复',
    'story.qa.rescan': '质检复检',
  }
  return map[operation] || operation.replace(/\./g, ' · ')
}

export function assetKindLabel(kind: string): string {
  const map: Record<string, string> = {
    reference: 'H3 参考',
    reference_audio: '音频参考',
    first_frame: '首帧',
    last_frame: '尾帧',
    character: '角色',
    location: '场景',
    prop: '道具',
    audio: '音乐 / 声音',
    generated_video: '镜头视频',
    shot_preview: '低清预览',
    subtitle: '字幕 SRT',
  }
  return map[kind] || kind
}

export function shotStatusLabel(status: string): string {
  const map: Record<string, string> = {
    pending: '待生成',
    queued: '排队中',
    running: '生成中',
    processing: '生成中',
    preparing: '准备中',
    done: '已完成',
    succeeded: '已完成',
    error: '失败',
    failed: '失败',
    stale: '自动重建待处理',
    blocked: '一致性阻断',
    qa_retry: '质检重试中',
  }
  return map[status] || status || '待生成'
}
