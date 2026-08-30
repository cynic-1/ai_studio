import { expect, Page, test } from '@playwright/test'
import * as fs from 'fs'
import {
  api, cancelPendingTasks, e2eFile, fixtures, login, restoreFile, snapshotFile,
  TINY_PNG, watchConsole,
} from './fixtures'

/**
 * StoryWorkspace（`kind === 'story'`：8 角色 / 2 场景 / 2 道具 / 12 镜头那个种子项目）
 * 的运行时验证。01/02 覆盖了登录、时间线和设置页；这一支专门盯"模板接线"级别的修复——
 * 它们此前只有 mount 级单测保证，没有真浏览器保证：
 *
 *   · 故事数据读不到 ≠ 项目是空的（横幅 + 三个阶段各自独立的告警 + 轮询期间的 toast）
 *   · 弹窗持有的必须是 reload 之后的新对象（否则关键帧删了还在显示）
 *   · 代理预览不得冒充成片（「合成成片」按钮不得永久消失）
 *   · 等待任务时只轮询单个任务，关窗即停
 *   · 参考图上限、素材版本号一律取服务端，不写死
 *   · 「角色 · 场景 · 道具」可选生图模型：选择走任务级 config_overrides 下发
 *
 * 一切写入都发生在 `.e2e-tmp/` 这个一次性工作区内，并且每个用例自己还原。
 */

const seed = fixtures()
const STORY = seed.story_id!
const CLIP = seed.single_clip_id!
const LEGACY = seed.story_legacy_id

/** The Bible of the seeded story project, inside the throwaway workspace. */
const bibleFile = LEGACY ? e2eFile('projects', LEGACY, 'bible.json') : ''
const brokenBible = '{ "characters": [ 这不是 JSON'

async function openStoryPage(page: Page, stage: '世界' | '分镜' | '成片' | '故事') {
  await login(page)
  await page.goto(`/projects/${STORY}`, { waitUntil: 'domcontentloaded' })
  await expect(page.locator('.story-workspace')).toBeVisible({ timeout: 20_000 })
  await page.locator('.stage-nav button').filter({ hasText: stage }).click()
}

async function storyDetail(page: Page) {
  return (await api<any>(page, `/api/v2/projects/${STORY}`)).body
}

async function keyframesOf(page: Page, shotId: string) {
  const detail = await storyDetail(page)
  const shot = (detail.story.shots as any[]).find(item => item.id === shotId)
  return shot?.keyframes || []
}

/** Rewrite one field of a real server response, leaving the rest untouched. */
async function patchJson(page: Page, match: (url: URL) => boolean, edit: (body: any) => any) {
  await page.route(match, async route => {
    const fetched = await route.fetch()
    const body = await fetched.json().catch(() => null)
    await route.fulfill({
      status: fetched.status(),
      contentType: 'application/json',
      body: JSON.stringify(edit(body)),
    })
  })
}

const projectDetailOf = (id: string) => (url: URL) => url.pathname === `/api/v2/projects/${id}`

/** A succeeded `timeline.render` task, newest first, shaped like the API's. */
function renderTask(kind: 'preview' | 'final') {
  return {
    id: `task_e2e_${kind}`,
    project_id: STORY,
    operation: 'timeline.render',
    status: 'succeeded',
    stage: 'done',
    message: '',
    created_at: kind === 'preview' ? 2_000 : 1_000,
    result: kind === 'preview'
      ? { preview: true, url: '/api/v2/assets/asset_e2e_preview/file?v=1' }
      : { preview: false, url: '/api/v2/assets/asset_e2e_final/file?v=2',
          settings: { crf: 18 } },
  }
}

test.describe('故事数据读取失败：坏文件不等于空项目', () => {
  test.skip(!bibleFile, 'the seeder did not record the legacy story workspace')

  test('轮询期间文件坏掉：横幅与 toast 立刻出现，卡片消失', async ({ page }) => {
    const backup = snapshotFile(bibleFile)
    try {
      await openStoryPage(page, '世界')
      await expect(page.locator('.world-card').first()).toBeVisible()
      expect(await page.locator('.workspace-error').count()).toBe(0)

      fs.writeFileSync(bibleFile, brokenBible, 'utf8')
      // 工作区每 6s 重读一次项目：故障必须自己冒出来，不需要用户刷新。
      const banner = page.locator('.workspace-error').filter({ hasText: '故事数据读取失败' })
      await expect(banner).toBeVisible({ timeout: 25_000 })
      await expect(banner).toContainText('bible.json')          // 说清楚是哪个文件坏了
      await expect(banner).toContainText('还没有内容')           // 并承诺没有伪装成空项目
      await expect(page.locator('.error-toast')).toContainText('故事数据读取失败',
        { timeout: 25_000 })

      const alert = page.locator('.world-sections .empty[role=alert]')
      await expect(alert).toContainText('世界设定读取失败')
      await expect(page.locator('.world-sections')).not.toContainText('还没有角色和场景')
      await expect(page.locator('.world-card')).toHaveCount(0)
    } finally {
      restoreFile(bibleFile, backup)
    }
  })

  test('一开始就读不到：分镜与成片各自告警，并劝阻破坏性重跑', async ({ page }) => {
    const backup = snapshotFile(bibleFile)
    try {
      fs.writeFileSync(bibleFile, brokenBible, 'utf8')
      await openStoryPage(page, '分镜')
      const alert = page.locator('.review-stage .empty[role=alert]')
      await expect(alert).toContainText('分镜读取失败')
      await expect(alert).toContainText('请先不要点')            // 规划分镜会覆盖读不到的内容
      await expect(page.locator('.review-stage')).not.toContainText('还没有分镜')
      await expect(page.locator('.shot-review-card')).toHaveCount(0)

      await page.locator('.stage-nav button').filter({ hasText: '成片' }).click()
      await expect(page.locator('.review-stage .empty[role=alert]')).toContainText('片段数据读取失败')
      await expect(page.locator('.review-stage')).not.toContainText('还没有片段或成片')
      // 镜头视频是数据库里的 StudioAsset，但它们挂在读不出来的 shot 上，
      // 所以此时既不能列出片段，也不能给出「合成成片」。
      await expect(page.locator('.final-player, .film-shots-grid')).toHaveCount(0)
    } finally {
      restoreFile(bibleFile, backup)
    }
  })

  test('横幅上的「重新读取」真的能恢复', async ({ page }) => {
    const backup = snapshotFile(bibleFile)
    try {
      fs.writeFileSync(bibleFile, brokenBible, 'utf8')
      await login(page)
      await page.goto(`/projects/${STORY}`, { waitUntil: 'domcontentloaded' })
      const banner = page.locator('.workspace-error').filter({ hasText: '故事数据读取失败' })
      await expect(banner).toBeVisible()

      restoreFile(bibleFile, backup)
      await banner.locator('button').filter({ hasText: '重新读取' }).click()
      await expect(page.locator('.workspace-error')).toHaveCount(0)
      await page.locator('.stage-nav button').filter({ hasText: '世界' }).click()
      await expect(page.locator('.world-card').first()).toBeVisible()
      await expect(page.locator('.asset-progress')).toHaveText('图片 5/11')
    } finally {
      restoreFile(bibleFile, backup)
    }
  })
})

test.describe('世界阶段：视觉/声音角色、分页与服务端版本号', () => {
  test('7 个视觉角色分两页，1 个声音角色不占图片额度', async ({ page }) => {
    const errors = watchConsole(page)
    await openStoryPage(page, '世界')

    const characters = page.locator('.world-group').filter({ hasText: '角色 Characters' })
    await expect(characters.locator('.group-count')).toHaveText('7')
    await expect(characters.locator('.world-card')).toHaveCount(6)      // PAGE_SIZE
    // 素材地址上的版本号来自 Bible 的 asset.version，供浏览器缓存失效。
    const src = await characters.locator('.world-card img').first().getAttribute('src')
    expect(src).toMatch(/story-assets\/character\/char_1\/file\?v=1$/)

    const pagination = characters.locator('.pagination')
    await expect(pagination).toContainText('1 / 2')
    await pagination.locator('button').last().click()
    await expect(pagination).toContainText('2 / 2')
    await expect(characters.locator('.world-card')).toHaveCount(1)

    await expect(page.locator('.voice-character-note')).toContainText('声音角色 1 个')
    await expect(page.locator('.voice-character-note')).toContainText('角色8')
    // 完成度统计的是"视觉角色 + 场景 + 道具"，声音角色不算进总数。
    await expect(page.locator('.asset-progress')).toHaveText('图片 5/11')
    expect(errors).toEqual([])
  })

  test('一次普通轮询不会把用户从手动选择的阶段踢走', async ({ page }) => {
    await openStoryPage(page, '世界')
    await page.waitForTimeout(8_000)                     // 跨过至少一个 6s 轮询周期
    await expect(page.locator('.stage-nav button.active')).toContainText('世界')
    await expect(page.locator('.world-card').first()).toBeVisible()
  })
})

test.describe('可选生图模型：角色 · 场景 · 道具', () => {
  /** Injected via a route mock: the throwaway instance has no real image providers. */
  const fakeProviders = [
    { id: 2, name: '甲画师', kind: 'image', base_url: 'https://a.example', api_key: '', has_api_key: true,
      model: 'a-default', is_active: true,
      extra: { discovered_models: [{ id: 'a-default' }, { id: 'flux-krea' }], max_reference_images: 8 } },
    { id: 3, name: '乙画师', kind: 'image', base_url: 'https://b.example', api_key: '', has_api_key: true,
      model: 'b-default', is_active: false,
      extra: { discovered_models: [{ id: 'sd35-large' }], max_reference_images: 2 } },
    { id: 4, name: '没配 key 的', kind: 'image', base_url: 'https://c.example', api_key: '', has_api_key: false,
      model: '', is_active: false, extra: {} },
  ]
  const fakeTask = {
    id: 'task_e2e_modelpick', project_id: STORY, operation: 'asset.generate', status: 'succeeded',
    stage: 'done', message: '', progress: { determinate: false, current: null, total: null },
    inputs: {}, config_snapshot: {}, result: {}, error: {}, external_id: null, attempt: 1,
    created_at: 1, updated_at: 1, started_at: null, finished_at: null,
    can_cancel: false, can_retry: false, safe_to_leave: true,
  }
  let taskPayloads: any[] = []

  test.beforeEach(async ({ page }) => {
    taskPayloads = []
    await page.route((url: URL) => url.pathname === '/api/v2/providers', async route => {
      await route.fulfill({ status: 200, contentType: 'application/json',
        body: JSON.stringify({ providers: fakeProviders }) })
    })
    await page.route((url: URL) => url.pathname === `/api/v2/projects/${STORY}/tasks`, async route => {
      if (route.request().method() !== 'POST') return route.fallback()
      taskPayloads.push(JSON.parse(route.request().postData() || '{}'))
      await route.fulfill({ status: 202, contentType: 'application/json',
        body: JSON.stringify(fakeTask) })
    })
  })

  test('世界面板的选择随批量任务下发', async ({ page }) => {
    const errors = watchConsole(page)
    await openStoryPage(page, '世界')
    const picker = page.locator('.section-actions .model-picker select')
    await expect(picker).toBeVisible()
    await expect(picker).toHaveValue('')                          // 默认跟随系统配置
    // 只有真的能出图的 Provider 会进选项；缺 key 的那个不出现。
    await expect(picker.locator('optgroup')).toHaveCount(2)

    await picker.selectOption('2::flux-krea')
    await page.locator('.section-actions button').filter({ hasText: /生成剩余图片/ }).click()
    await expect.poll(() => taskPayloads.length).toBe(1)
    const payload = taskPayloads[0]
    expect(payload.operation).toBe('asset.generate')
    expect(payload.inputs).toMatchObject({ kind: 'all', force: false })
    // 显式选择同时钉住普通/成人路由——重试也必须用同一个模型。
    expect(payload.config_overrides).toEqual({ operations: { image_client: {
      provider_id: 2, model: 'flux-krea', adult_provider_id: 2, adult_model: 'flux-krea',
    } } })
    expect(errors).toEqual([])
  })

  test('不选模型时不覆盖任何配置', async ({ page }) => {
    // 「重新生成全部」是破坏性批量操作，现在会先弹确认框；这里代替用户点「确定」。
    page.once('dialog', dialog => dialog.accept())
    await openStoryPage(page, '世界')
    await page.locator('.section-actions button').filter({ hasText: /重新生成全部/ }).click()
    await expect.poll(() => taskPayloads.length).toBe(1)
    expect(taskPayloads[0].config_overrides).toEqual({})
  })

  test('资产弹窗里换 Provider 默认模型：参考图上限跟着走，提交带 config_overrides', async ({ page }) => {
    await openStoryPage(page, '世界')
    await page.locator('.world-card').first()
      .getByRole('button', { name: /查看完整生成提示词/ }).click()
    const dialog = page.locator('.asset-prompt-editor')
    await expect(dialog).toBeVisible()
    const picker = dialog.locator('select.model-select')
    await expect(picker).toBeVisible()
    await picker.selectOption('3::')                               // 乙画师 · 默认模型，上限 2
    await expect(dialog.locator('.ref-count')).toHaveText(/\d+ \/ 2$/)

    await dialog.locator('textarea').fill('测试提示词：定妆图')
    await dialog.getByRole('button', { name: /使用 .* 张参考图重新生成/ }).click()
    await expect.poll(() => taskPayloads.length).toBe(1)
    expect(taskPayloads[0].operation).toBe('asset.generate')
    expect(taskPayloads[0].inputs).toMatchObject({ kind: 'character', force: true,
      prompt_override: '测试提示词：定妆图' })
    expect(taskPayloads[0].config_overrides).toEqual({ operations: { image_client: {
      provider_id: 3, model: '', adult_provider_id: 3, adult_model: '',
    } } })
  })

  test('弹窗与世界面板共享同一选择', async ({ page }) => {
    await openStoryPage(page, '世界')
    await page.locator('.section-actions .model-picker select').selectOption('2::flux-krea')
    await page.locator('.world-card').first()
      .getByRole('button', { name: /查看完整生成提示词/ }).click()
    const dialog = page.locator('.asset-prompt-editor')
    await expect(dialog.locator('select.model-select')).toHaveValue('2::flux-krea')
    await dialog.locator('select.model-select').selectOption('3::sd35-large')
    await page.keyboard.press('Escape')
    await expect(page.locator('.section-actions .model-picker select')).toHaveValue('3::sd35-large')
  })
})

test.describe('镜头编辑器：弹窗数据新鲜度与关键帧', () => {
  test.skip(!LEGACY, 'the seeder did not record the legacy story workspace')
  const SHOT = 'shot_002'
  const keyframesUrl = (url: URL) =>
    url.pathname === `/api/v2/projects/${STORY}/shots/${SHOT}/keyframes`
  let originalKeyframes: any[] = []
  let editorOpened = false

  /** 打开镜头编辑器；`tab` 为空时焦点仍留在卡片里的「编辑分镜」按钮上。 */
  async function openShotEditor(page: Page, tab?: '参考图片') {
    await login(page)
    await page.goto(`/projects/${STORY}`, { waitUntil: 'domcontentloaded' })
    await page.locator('.stage-nav button').filter({ hasText: '分镜' }).click()
    await expect(page.locator('.shot-review-card')).toHaveCount(12)
    originalKeyframes = await keyframesOf(page, SHOT)
    await page.locator('.shot-review-card').filter({ hasText: '镜头2：' })
      .getByRole('button', { name: /编辑分镜/ }).click()
    await expect(page.locator('.shot-editor')).toBeVisible()
    if (tab) {
      await page.locator('.editor-tabs button').filter({ hasText: tab }).click()
      await expect(page.locator('.shot-refs-section')).toBeVisible()
    }
  }

  // 还原走纯 HTTP：afterEach 里再驱动一个页面（modal 还开着）会把收尾拖到超时，
  // 而这一步根本不需要浏览器。
  test.afterEach(async ({ request }) => {
    const session = await request.post('/api/v2/auth/login',
      { data: { username: 'e2e', password: 'e2e-secret' } })
    const csrf = (await session.json()).csrf_token
    const restored = await request.post(`/api/v2/projects/${STORY}/shots/${SHOT}/edit`, {
      headers: { 'X-CSRF-Token': csrf }, data: { keyframes: originalKeyframes },
    })
    expect(restored.status()).toBe(200)
  })

  test('镜头编辑器是一个可访问的模态框', async ({ page }) => {
    await openShotEditor(page, '参考图片')
    const dialog = page.locator('.shot-editor')
    await expect(dialog).toHaveAttribute('role', 'dialog')
    await expect(dialog).toHaveAttribute('aria-modal', 'true')
    await expect(dialog).toHaveAttribute('aria-label', new RegExp(SHOT))
    await expect(page.locator('.shot-refs-grid .shot-ref-thumb')).toHaveCount(originalKeyframes.length)
    // 缩略图必须真的能取到，而不是一个碎图占位。
    const thumbSrc = await page.locator('.shot-ref-thumb img').first().getAttribute('src')
    expect(thumbSrc).toContain(`/shots/${SHOT}/keyframes/0/file`)
    expect(await page.evaluate(async src => (await fetch(src as string, { credentials: 'include' })).status,
                               thumbSrc)).toBe(200)
  })

  test('Esc 在焦点仍留在卡片按钮上时也能关闭弹窗', async ({ page }) => {
    // 旧写法把 `@keydown.esc` 挂在没有焦点的 <div> 上：点完「编辑分镜」后焦点
    // 还在弹窗外面，Esc 完全没反应。
    await openShotEditor(page)
    await page.keyboard.press('Escape')
    await expect(page.locator('.shot-editor')).toHaveCount(0)
    // 关掉之后页面必须还能正常操作（没有残留遮罩）。
    await page.locator('.shot-review-card').first().getByRole('button', { name: /查看请求/ }).click()
    await expect(page.locator('.request-viewer')).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(page.locator('.request-viewer')).toHaveCount(0)
  })

  test('资产提示词弹窗可被 Esc 关闭，焦点归还给触发按钮', async ({ page }) => {
    await openStoryPage(page, '世界')
    const trigger = page.locator('.world-card').first()
      .getByRole('button', { name: /查看完整生成提示词/ })
    await trigger.click()
    const dialog = page.locator('.asset-prompt-editor')
    await expect(dialog).toBeVisible()
    await expect(dialog).toHaveAttribute('role', 'dialog')
    await expect(dialog).toHaveAttribute('aria-modal', 'true')
    await page.keyboard.press('Escape')
    await expect(dialog).toHaveCount(0)
    await expect(trigger).toBeFocused()
  })

  test('删除关键帧后，弹窗显示 reload 之后的新列表', async ({ page }) => {
    await openShotEditor(page, '参考图片')
    const thumbs = page.locator('.shot-refs-grid .shot-ref-thumb')
    await expect(thumbs).toHaveCount(originalKeyframes.length)

    await page.locator('.ref-remove').first().click()
    // 弹窗保持打开，而且必须跟着刷新后的 shot 走，不能留着已经删掉的那张。
    await expect(page.locator('.shot-editor')).toBeVisible()
    await expect.poll(() => keyframesOf(page, SHOT).then(list => list.length))
      .toBe(Math.max(0, originalKeyframes.length - 1))
    await expect(thumbs).toHaveCount(Math.max(0, originalKeyframes.length - 1))
  })

  test('上传关键帧走 multipart 通道，成功后弹窗立刻看到新帧', async ({ page }) => {
    await openShotEditor(page, '参考图片')
    let contentType = ''
    page.on('request', request => {
      if (keyframesUrl(new URL(request.url()))) contentType = request.headers()['content-type'] || ''
    })
    await page.locator('.shot-ref-upload input[type=file]')
      .setInputFiles({ name: 'pose.png', mimeType: 'image/png', buffer: TINY_PNG })

    await expect.poll(() => keyframesOf(page, SHOT).then(list => list.length))
      .toBe(originalKeyframes.length + 1)
    expect(contentType).toContain('multipart/form-data')       // 不是旧的 json() 通道
    await expect(page.locator('.shot-refs-grid .shot-ref-thumb'))
      .toHaveCount(originalKeyframes.length + 1)
    await expect(page.locator('.error-toast')).toHaveCount(0)
  })

  test('上传失败时显示服务端文案，编辑器不会被静默拆掉', async ({ page }) => {
    await openShotEditor(page, '参考图片')
    await page.route(keyframesUrl, route => route.fulfill({
      status: 500, contentType: 'application/json',
      body: JSON.stringify({ summary: '关键帧写入失败（e2e 注入）' }),
    }))
    await page.locator('.shot-ref-upload input[type=file]')
      .setInputFiles({ name: 'pose.png', mimeType: 'image/png', buffer: TINY_PNG })
    await expect(page.locator('.error-toast')).toContainText('关键帧写入失败（e2e 注入）')
    await expect(page.locator('.shot-editor')).toBeVisible()   // 失败不该顺手销毁正文
    await page.unroute(keyframesUrl)
  })

  test('上传通道没有 15 秒超时：慢引擎上的迟到成功仍然生效', async ({ page }) => {
    test.setTimeout(120_000)
    await openShotEditor(page, '参考图片')
    const arrived = page.waitForResponse(response => keyframesUrl(new URL(response.url())),
                                          { timeout: 40_000 })
    await page.route(keyframesUrl, async route => {
      await new Promise(resolve => setTimeout(resolve, 17_000))   // 旧实现在 15s 掐断
      await route.fulfill({
        status: 200, contentType: 'application/json',
        body: JSON.stringify({ keyframes: [...originalKeyframes, 'assets/keyframe_late.png'] }),
      })
    })
    await page.locator('.shot-ref-upload input[type=file]')
      .setInputFiles({ name: 'slow.png', mimeType: 'image/png', buffer: TINY_PNG })
    expect((await arrived).status()).toBe(200)
    await expect(page.locator('.error-toast')).toHaveCount(0)
    await expect(page.locator('.shot-editor')).toBeVisible()
    await page.unroute(keyframesUrl)
  })
})


test.describe('成片阶段：代理预览不得冒充成片', () => {
  test('只渲染过低清预览时，「合成成片」按钮仍然在', async ({ page }) => {
    await patchJson(page, projectDetailOf(STORY), body => {
      body.tasks = [renderTask('preview'), ...(body.tasks || [])]
      return body
    })
    await openStoryPage(page, '成片')

    await expect(page.locator('.preview-player')).toContainText('代理预览（低清）')
    await expect(page.locator('.final-player').filter({ hasText: '最终成片' })).toHaveCount(0)
    const compose = page.locator('.section-actions button').filter({ hasText: /合成成片/ })
    await expect(compose).toBeVisible()
    await expect(compose).toHaveText(/合成成片/)
    await expect(compose).not.toContainText('重新合成')
  })

  test('正式与预览并存时按钮改为「重新合成成片」，两个播放器互不覆盖', async ({ page }) => {
    await patchJson(page, projectDetailOf(STORY), body => {
      body.tasks = [renderTask('preview'), renderTask('final'), ...(body.tasks || [])]
      return body
    })
    await openStoryPage(page, '成片')

    await expect(page.locator('.preview-player')).toBeVisible()
    const finalPlayer = page.locator('.final-player').filter({ hasText: '最终成片' })
    await expect(finalPlayer).toBeVisible()
    await expect(finalPlayer.locator('video')).toHaveAttribute('src', /asset_e2e_final/)
    await expect(finalPlayer.locator('a.download-btn')).toHaveAttribute('href', /asset_e2e_final/)
    await expect(finalPlayer.locator('.status-chip').filter({ hasText: 'CRF 18' })).toHaveCount(1)
    await expect(page.locator('.section-actions button').filter({ hasText: /合成成片/ }))
      .toContainText('重新合成成片')
  })
})

test.describe('等待任务：轮询成本', () => {
  test('等待改稿只轮询单个任务，关窗即停', async ({ page, request }) => {
    test.setTimeout(150_000)
    await openStoryPage(page, '分镜')
    await page.locator('.shot-review-card').filter({ hasText: '镜头1：' })
      .getByRole('button', { name: /编辑分镜/ }).click()
    await expect(page.locator('.shot-editor')).toBeVisible()
    await page.locator('.conversation textarea').fill('让镜头更紧张，改为低机位推进')

    const perTask: number[] = []
    const listPolls: number[] = []
    page.on('request', request => {
      const url = new URL(request.url())
      if (url.pathname.startsWith('/api/v2/tasks/')) perTask.push(Date.now())
      else if (url.pathname === '/api/v2/tasks' && url.searchParams.get('limit') === '500') {
        listPolls.push(Date.now())
      }
    })
    await page.locator('.conversation button').filter({ hasText: /发送给 AI 导演/ }).click()

    // 2.5s 一次单任务；旧实现是 600ms 拉一次 500 行全量列表。
    await expect.poll(() => perTask.length, { timeout: 20_000 }).toBeGreaterThanOrEqual(3)
    expect(listPolls.length).toBeLessThanOrEqual(3)

    const before = perTask.length
    await page.keyboard.press('Escape')
    await page.waitForTimeout(4_000)                // 让在途的那一次轮询落地
    const mark = perTask.length
    await page.waitForTimeout(9_000)
    expect(before).toBeGreaterThanOrEqual(3)
    expect(perTask.length).toBe(mark)               // 关窗之后不再新增

    await cancelPendingTasks(request)                 // 别把 queued 任务留给下一个用例
  })
})

test.describe('上限与地址都听服务端的', () => {
  test('资产参考图上限来自资产请求，不是写死的数字', async ({ page }) => {
    await page.route(
      (url: URL) => /\/story-assets\/character\/char_1\/request$/.test(url.pathname),
      async route => {
        const body = await (await route.fetch()).json()
        expect(body.max_reference_images).toBeGreaterThan(0)    // 服务端本来就给了
        body.max_reference_images = 3
        await route.fulfill({
          status: 200, contentType: 'application/json', body: JSON.stringify(body),
        })
      })
    await openStoryPage(page, '世界')
    await page.locator('.world-card').first()
      .getByRole('button', { name: /查看完整生成提示词/ }).click()
    await expect(page.locator('.ref-count')).toHaveText(/\d+ \/ 3$/)

    // 超出上限的复选框当场禁用，而不是等提交才报错。
    const boxes = page.locator('.asset-reference-option input[type=checkbox]')
    const total = await boxes.count()
    expect(total).toBeGreaterThan(3)
    let chosen = await page.locator('.asset-reference-option input:checked').count()
    for (let i = 0; i < total && chosen < 3; i++) {
      if (await boxes.nth(i).isEnabled()) { await boxes.nth(i).check(); chosen += 1 }
    }
    await expect(page.locator('.ref-count')).toHaveText('3 / 3')
    await expect(page.locator('.asset-reference-option input[type=checkbox]:disabled'))
      .toHaveCount(total - 3)
  })

  test('单镜头预检上限来自 /api/v2/h3/capabilities', async ({ page }) => {
    await patchJson(page, (url: URL) => url.pathname === '/api/v2/h3/capabilities', body => {
      body.reference_limits = {
        ...body.reference_limits, max_images: 4, max_videos: 1, max_audios: 2,
      }
      return body
    })
    await login(page)
    await page.goto(`/projects/${CLIP}`, { waitUntil: 'domcontentloaded' })
    await expect(page.locator('.preflight')).toContainText('参考图 0/4 · 视频 0/1 · 音频 0/2')
  })

  test('镜头视频地址带文件版本号，素材被覆盖后版本号跟着变', async ({ page }) => {
    await login(page)
    const before = await storyDetail(page)
    const first = before.assets.find((a: any) => a.metadata?.shot_id === 'shot_001')
    expect(first.url).toMatch(/\/file\?v=\d{10,}$/)              // mtime_ns，不是 created_at

    const media = e2eFile('media', STORY, 'assets', 'shot_001.mp4')
    expect(media.startsWith(e2eFile())).toBe(true)               // 只在一次性工作区内
    const stamp = Math.floor(Date.now() / 1000) + 5
    fs.utimesSync(media, stamp, stamp)

    const refreshed = (await storyDetail(page)).assets
      .find((a: any) => a.metadata?.shot_id === 'shot_001')
    expect(refreshed.url).not.toBe(first.url)

    await page.goto(`/projects/${STORY}`, { waitUntil: 'domcontentloaded' })
    await page.locator('.stage-nav button').filter({ hasText: '分镜' }).click()
    const src = await page.locator('.shot-review-card').first().locator('video').getAttribute('src')
    expect(src).toBe(refreshed.url)
  })

  test('正式分辨率与采样步数可保存，并同步到 legacy meta', async ({ page }) => {
    await openStoryPage(page, '故事')
    const original = (await storyDetail(page)).config || {}
    const panel = page.locator('.output-settings')
    const stepsInput = panel.locator('input[type=number]')
    await expect(stepsInput).toHaveValue('12')
    await expect(panel.locator('button')).toHaveText('已应用')

    await stepsInput.fill('18')
    await page.keyboard.press('Tab')                             // dirty 只在 @change 时置位
    await expect(panel.locator('button')).toHaveText('应用成片参数')
    await panel.locator('button').click()

    await expect.poll(async () => (await storyDetail(page)).story.meta.steps, { timeout: 25_000 })
      .toBe(18)
    expect((await storyDetail(page)).config.creative.default_steps).toBe(18)

    await api(page, `/api/v2/projects/${STORY}`, {
      method: 'PATCH',
      body: { config: { ...original, creative: { ...(original.creative || {}), default_steps: 12 } } },
    })
    await expect.poll(async () => (await storyDetail(page)).story.meta.steps, { timeout: 25_000 })
      .toBe(12)
  })
})

test.describe('分镜规划进度：长 AI 调用不能看起来像卡死', () => {
  /** Inject a running `shots.plan` task into the real task list response. */
  async function showPlanningTask(page: Page, progress: { current: number | null, total: number | null },
                                  message: string, stage = 'shot_directing') {
    await patchJson(page, (url: URL) => url.pathname === '/api/v2/tasks', (body) => {
      const tasks = Array.isArray(body?.tasks) ? body.tasks : []
      return {
        ...body,
        tasks: [{
          id: 'task_e2e_plan', project_id: STORY, operation: 'shots.plan',
          status: 'running', stage, message,
          progress: { determinate: progress.current !== null && progress.total !== null, ...progress },
          created_at: 5_000, updated_at: 6_000, result: {}, error: {},
          can_cancel: true, can_retry: false, safe_to_leave: true,
        }, ...tasks],
      }
    })
  }

  test('分块计数在真实浏览器里画出进度条，并随任务更新推进', async ({ page }) => {
    await showPlanningTask(page, { current: 2, total: 4 },
      'AI 导演进行中：已完成 2/4 个分块（已用 41 秒）')
    await openStoryPage(page, '分镜')

    const strip = page.locator('.plan-progress')
    await expect(strip).toBeVisible()
    await expect(strip).toContainText('2/4')
    await expect(strip.locator('[role=progressbar]')).toHaveAttribute('aria-valuenow', '50')
    // 半条：填充宽度必须是轨道的一半左右，而不是 0 或满格。
    const fillBox = await strip.locator('.plan-progress-fill').boundingBox()
    const trackBox = await strip.locator('.plan-progress-bar').boundingBox()
    expect(fillBox && trackBox ? fillBox.width / trackBox.width : -1).toBeGreaterThan(0.35)
    expect(fillBox && trackBox ? fillBox.width / trackBox.width : -1).toBeLessThan(0.65)
    // 规划进行中不允许再排一次，否则会重复花掉同一笔 AI 开销。
    await expect(page.locator('button').filter({ hasText: '规划分镜' })).toBeDisabled()
  })

  test('没有计数的阶段显示说明文字，而不是假装 0% 或什么都不显示', async ({ page }) => {
    await showPlanningTask(page, { current: null, total: null },
      '已加载剧本：12 个剧情节拍，开始 AI 分镜导演', 'shot_script')
    await openStoryPage(page, '分镜')

    const strip = page.locator('.plan-progress')
    await expect(strip).toBeVisible()
    await expect(strip).toContainText('只调用一次模型')
    await expect(strip.locator('[role=progressbar]')).toHaveCount(0)
  })

  test('任务结束后进度条自己消失，不需要刷新页面', async ({ page }) => {
    await showPlanningTask(page, { current: 4, total: 4 }, 'AI 导演进行中：已完成 4/4 个分块')
    await openStoryPage(page, '分镜')
    await expect(page.locator('.plan-progress')).toBeVisible()

    // SSE/轮询把任务推向终态后，界面必须立刻收回这条状态。
    await patchJson(page, (url: URL) => url.pathname === '/api/v2/tasks', (body) => {
      const tasks = (Array.isArray(body?.tasks) ? body.tasks : []).map((task: any) =>
        task.id === 'task_e2e_plan' ? { ...task, status: 'succeeded', stage: 'complete' } : task)
      return { ...body, tasks }
    })
    await page.reload({ waitUntil: 'domcontentloaded' })
    await page.locator('.stage-nav button').filter({ hasText: '分镜' }).click()
    await expect(page.locator('.plan-progress')).toHaveCount(0)
  })
})
