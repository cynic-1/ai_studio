import { describe, expect, it } from 'vitest'
import {
  assetKindLabel, projectStatusLabel, shotStatusLabel, taskOperationLabel,
} from '../../src/labels'

/**
 * The Chinese UI must not leak raw backend identifiers, but an unknown value
 * must stay visible verbatim: hiding a not-yet-mapped status is worse for
 * debugging than showing the English word.
 */
describe('labels', () => {
  it('translates known project statuses and passes unknown ones through', () => {
    expect(projectStatusLabel('draft')).toBe('草稿')
    expect(projectStatusLabel('needs_assets')).toBe('待生成素材')
    expect(projectStatusLabel('ready')).toBe('已就绪')
    expect(projectStatusLabel('something_new')).toBe('something_new')
  })

  it('translates every operation the v3 worker can execute', () => {
    const operations = [
      'prompt.optimize', 'video.generate', 'story.analyze', 'shots.plan',
      'shots.anchors', 'shots.generate', 'shot.prompt.adjust', 'shot.regenerate',
      'shot.keyframe.generate', 'asset.generate', 'timeline.render',
      'story.consistency.audit', 'story.consistency.repair', 'story.qa.rescan',
    ]
    for (const operation of operations) {
      expect(taskOperationLabel(operation)).not.toBe(operation)
      // Chinese labels contain no dots: a dotted result means the map missed.
      expect(taskOperationLabel(operation)).not.toContain('.')
    }
    expect(taskOperationLabel('brand.new')).toBe('brand · new')
  })

  it('translates asset kinds including the timeline subtitle upload', () => {
    expect(assetKindLabel('subtitle')).toBe('字幕 SRT')
    expect(assetKindLabel('first_frame')).toBe('首帧')
    expect(assetKindLabel('generated_video')).toBe('镜头视频')
    expect(assetKindLabel('shot_preview')).toBe('低清预览')
    expect(assetKindLabel('weird_kind')).toBe('weird_kind')
  })

  it('translates legacy shot statuses and keeps empty readable', () => {
    expect(shotStatusLabel('done')).toBe('已完成')
    expect(shotStatusLabel('qa_retry')).toBe('质检重试中')
    expect(shotStatusLabel('blocked')).toBe('一致性阻断')
    expect(shotStatusLabel('stale')).toBe('自动重建待处理')
    expect(shotStatusLabel('')).toBe('待生成')
    expect(shotStatusLabel('futuristic')).toBe('futuristic')
  })
})
