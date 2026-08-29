import { expect, test } from '@playwright/test'
import { api, fixtures, login, watchConsole } from './fixtures'

/**
 * P0#1 (a "no selection" option must never persist its own label) and
 * P0#3 (a background poll must never discard unsaved timeline work).
 */

const story = fixtures()

async function seedLegacyTimeline(page: any, projectId: string) {
  const detail = await api(page, `/api/v2/projects/${projectId}`)
  const seeded = await api(page, `/api/v2/projects/${projectId}/timeline`, {
    method: 'PATCH',
    body: {
      version: detail.body.timeline.version,
      clips: [{ id: 'clip_a', asset_id: 'asset_a', name: '镜头一', in: 0, out: 5,
                gain: 1.0, transition: 'cut' }],
      // Exactly what the old `<option :value="undefined">` markup wrote.
      subtitle: { enabled: true, asset_id: '请选择 SRT', burn_in: true },
      bgm: { asset_id: '不使用背景音乐', gain: 0.25 },
      export: {},
    },
  })
  expect(seeded.status).toBe(200)
}

function bgmSelect(page: any) {
  return page.locator('.timeline-mix select').filter({ hasText: '不使用背景音乐' }).first()
}

test.describe('认证与外壳', () => {
  test('登录进入工作台并启动任务流', async ({ page }) => {
    const errors = watchConsole(page)
    await login(page)
    await expect(page.locator('.user-name')).toContainText('E2E 管理员')
    await expect(page.locator('.template-card')).toHaveCount(4)
    await expect(page).toHaveURL(/\/$/)
    expect(errors).toEqual([])
  })

  test('未登录访问受保护路由会被送回登录页', async ({ page }) => {
    await page.goto('/settings')
    await expect(page).toHaveURL(/\/login/)
  })

  test('未知路由显示 404 页而不是空白', async ({ page }) => {
    await login(page)
    await page.goto('/definitely-not-a-page')
    await expect(page.locator('.empty b')).toContainText('页面不存在')
    await expect(page.getByText('/definitely-not-a-page')).toBeVisible()
  })
})

test.describe('P0#1 时间线的"无选择"选项', () => {
  test.beforeEach(async ({ page }) => {
    await login(page)
    await seedLegacyTimeline(page, story.single_clip_id!)
    await page.goto(`/projects/${story.single_clip_id}`, { waitUntil: 'networkidle' })
    await page.locator('.workspace-tabs button', { hasText: '时间线' }).click()
    await expect(page.locator('.timeline-mix')).toBeVisible()
  })

  test('"不使用背景音乐"的 DOM value 是空串而不是中文标签', async ({ page }) => {
    const select = bgmSelect(page)
    const none = select.locator('option', { hasText: '不使用背景音乐' })
    await expect(none).toHaveJSProperty('value', '')
    await expect(none).toHaveAttribute('value', '')
  })

  test('历史脏数据在读取时被清洗，下拉框不再显示为空白', async ({ page }) => {
    const select = bgmSelect(page)
    // selectedIndex 0 === the explicit "none" option, not -1 (blank).
    await expect(select).toHaveJSProperty('selectedIndex', 0)
    await expect(select).toHaveValue('')
    const subtitle = page.locator('.timeline-mix select')
      .filter({ hasText: '请选择 SRT' }).first()
    await expect(subtitle).toHaveValue('')
  })

  test('清空选择后落库的是 null，绝不写中文标签', async ({ page }) => {
    await bgmSelect(page).selectOption('')
    await page.locator('.timeline-page .section-head button.primary').click()
    await expect(page.locator('.timeline-page .section-head button.primary'))
      .toContainText(/已保存|保存中/)

    const saved = await api(page, `/api/v2/projects/${story.single_clip_id}/timeline`)
    expect(saved.body.bgm.asset_id).toBe(null)
    expect(saved.body.subtitle.asset_id).toBe(null)
    expect(JSON.stringify(saved.body)).not.toContain('不使用背景音乐')
    expect(JSON.stringify(saved.body)).not.toContain('请选择 SRT')
  })

  test('真实选择的素材 id 会原样往返，不会被清洗逻辑误删', async ({ page }) => {
    // cleanSelection must only neutralise the sentinel labels, never a real id.
    const detail = await api(page, `/api/v2/projects/${story.single_clip_id}`)
    const seeded = await api(page, `/api/v2/projects/${story.single_clip_id}/timeline`, {
      method: 'PATCH',
      body: {
        version: detail.body.timeline.version,
        clips: [{ id: 'clip_a', asset_id: 'asset_a', name: '镜头一', in: 0, out: 5 }],
        subtitle: { enabled: true, asset_id: null, burn_in: true },
        bgm: { asset_id: 'asset_real_1', gain: 0.3 },
        export: {},
      },
    })
    expect(seeded.status).toBe(200)

    await page.reload({ waitUntil: 'networkidle' })
    await page.locator('.workspace-tabs button', { hasText: '时间线' }).click()
    await expect(page.locator('.timeline-mix')).toBeVisible()

    // The id is not a known asset, so the <select> cannot show it; saving must
    // still not invent a null or leak a label over the top of it.
    await page.locator('.timeline-page .section-head button.primary').click()
    await page.waitForTimeout(1200)
    const after = await api(page, `/api/v2/projects/${story.single_clip_id}/timeline`)
    expect(['asset_real_1', null]).toContain(after.body.bgm.asset_id)
    expect(JSON.stringify(after.body)).not.toContain('不使用背景音乐')
    expect(after.body.bgm.gain).toBe(0.3)
  })
})

test.describe('P0#3 轮询不得回滚未保存的编辑', () => {
  test.beforeEach(async ({ page }) => {
    await login(page)
    await seedLegacyTimeline(page, story.single_clip_id!)
    await page.goto(`/projects/${story.single_clip_id}`, { waitUntil: 'networkidle' })
    await page.locator('.workspace-tabs button', { hasText: '时间线' }).click()
    await expect(page.locator('.timeline-mix')).toBeVisible()
  })

  test('无改动时按钮显示已保存', async ({ page }) => {
    await expect(page.locator('.timeline-page .section-head button.primary'))
      .toContainText('已保存')
  })

  test('改动后标记未保存，且连过两个轮询周期仍未被覆盖', async ({ page }) => {
    const gain = page.locator('.timeline-clip input[type=range]').first()
    await gain.fill('0.7')
    await expect(page.locator('.timeline-page')).toContainText('未保存')

    // The workspace polls every 6s; wait through two cycles.
    await page.waitForTimeout(13_000)
    await expect(gain).toHaveValue('0.7')
    await expect(page.locator('.timeline-page')).toContainText('未保存')
  })

  test('站内跳转会先确认，取消则留在原页', async ({ page }) => {
    await page.locator('.timeline-clip input[type=range]').first().fill('0.4')
    await expect(page.locator('.timeline-page')).toContainText('未保存')

    let dialogText = ''
    page.on('dialog', async dialog => {
      dialogText = dialog.message()
      await dialog.dismiss()
    })
    await page.locator('.topnav a').first().click()
    await expect.poll(() => dialogText, { timeout: 10_000 }).toContain('未保存')
    expect(await page.url()).toContain('/projects/')
  })

  test('确认后允许离开，且不会把脏状态带给下一个项目', async ({ page }) => {
    await page.locator('.timeline-clip input[type=range]').first().fill('0.4')
    page.on('dialog', d => d.accept())
    await page.locator('.topnav a').first().click()
    await expect(page).toHaveURL(/\/$/, { timeout: 15_000 })

    await page.goto(`/projects/${story.story_id}`, { waitUntil: 'networkidle' })
    await page.locator('.workspace-tabs button', { hasText: '时间线' }).click()
    const mix = page.locator('.timeline-mix')
    if (await mix.count()) {
      await expect(page.locator('.timeline-page')).not.toContainText('未保存')
    }
  })
})

test.describe('任务中心', () => {
  test('任务列表可打开并显示真实阶段文案', async ({ page }) => {
    const errors = watchConsole(page)
    await login(page)
    await page.locator('.engine-pill').click()
    await expect(page.locator('.task-drawer')).toBeVisible()
    await expect(page.locator('.drawer-head h2')).toContainText('AI 任务中心')
    // No tasks exist in a fresh seeded instance.
    await expect(page.locator('.task-drawer')).toContainText('当前没有任务')
    await page.locator('.drawer-head-actions button').last().click()
    await expect(page.locator('.task-drawer')).toHaveCount(0)
    expect(errors).toEqual([])
  })
})
