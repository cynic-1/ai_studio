import { expect, test } from '@playwright/test'
import { api, fixtures, login } from './fixtures'

/**
 * P0#2 (a failed config load must not render a blank page), P1#11/A1 (a personal
 * profile stays a patch, and one override can be cleared) and A2 (a project can
 * explicitly re-adopt the current global defaults).
 */

const story = fixtures()
const PROFILE = '/api/v2/config/profiles'

async function currentEffective(page: any) {
  return (await api(page, '/api/v2/config/effective')).body
}

async function setField(page: any, label: string, value: string) {
  await page.evaluate(([l, v]) => {
    const el = [...document.querySelectorAll('.settings-content input')]
      .find((i: any) => i.closest('label')?.textContent?.includes(l)) as HTMLInputElement
    if (!el) throw new Error(`field not found: ${l}`)
    el.value = v
    el.dispatchEvent(new Event('input', { bubbles: true }))
  }, [label, value])
}

async function saveSettings(page: any) {
  await page.locator('.settings-footer button.primary').click()
  await expect(page.locator('.settings-footer')).toContainText(/已保存|没有需要保存/, { timeout: 15_000 })
}

/** Wipe both profiles so assertions never inherit another file's state. */
async function resetConfig(page: any) {
  await api(page, PROFILE, { method: 'PUT', body: { name: '个人创作默认值', scope: 'user', config: {}, merge: false } })
  await api(page, PROFILE, { method: 'PUT', body: { name: '系统默认', scope: 'system', config: {}, merge: false } })
}

test.beforeEach(async ({ page }) => {
  await login(page)
  await resetConfig(page)
  await page.goto('/settings', { waitUntil: 'networkidle' })
  await expect(page.locator('.settings-layout')).toBeVisible({ timeout: 20_000 })
})

test.describe('P0#2 配置页的失败可见性', () => {
  test('表单能正常渲染', async ({ page }) => {
    await expect(page.getByText('创作默认值').first()).toBeVisible()
    await expect(page.locator('label', { hasText: '默认镜头时长' })).toBeVisible()
  })

  test('任一接口失败时给出可操作错误而不是白屏', async ({ page }) => {
    await page.route('**/api/v2/skills', r => r.fulfill({
      status: 500, contentType: 'application/json',
      body: JSON.stringify({ summary: '技能库读取失败（e2e 注入）' }),
    }))
    await page.reload({ waitUntil: 'networkidle' })
    const banner = page.locator('.workspace-error')
    await expect(banner).toBeVisible()
    await expect(banner).toContainText('配置加载失败')
    await expect(banner).toContainText('技能库读取失败（e2e 注入）')
    await page.unroute('**/api/v2/skills')
  })

  test('点重试可以恢复', async ({ page }) => {
    await page.route('**/api/v2/markets', r => r.abort())
    await page.reload({ waitUntil: 'networkidle' })
    await expect(page.locator('.workspace-error')).toBeVisible()
    await page.unroute('**/api/v2/markets')
    await page.locator('.workspace-error button', { hasText: '重试' }).click()
    await expect(page.locator('.settings-layout')).toBeVisible({ timeout: 20_000 })
  })
})

test.describe('P1#11 + A1 个人覆盖是一条补丁', () => {
  test('只提交真正改过的叶子，并带 merge', async ({ page }) => {
    await setField(page, '默认镜头时长', '11')
    await saveSettings(page)
    const eff = await currentEffective(page)
    expect(eff.config.creative.default_duration).toBe(11)
    // The personal profile must hold just that one key: check the effective
    // config still resolves builtins for everything else.
    expect(eff.config.export.preview_height).toBe(360)
    expect(eff.sources.user).toBeTruthy()
    expect(eff.sources.builtin).toBe(true)
  })

  test('无改动时不发请求', async ({ page }) => {
    let puts = 0
    page.on('request', r => { if (r.method() === 'PUT' && r.url().includes(PROFILE)) puts += 1 })
    await page.locator('.settings-footer button.primary').click()
    await expect(page.locator('.settings-footer')).toContainText('没有需要保存的修改')
    expect(puts).toBe(0)
  })

  test('每个字段可单独撤销，兄弟覆盖不受影响', async ({ page }) => {
    await setField(page, '默认镜头时长', '13')
    await saveSettings(page)
    await page.locator('.settings-nav button', { hasText: '导出' }).click()
    await setField(page, '画质 CRF', '25')
    await saveSettings(page)

    let eff = await currentEffective(page)
    expect(eff.config.creative.default_duration).toBe(13)
    expect(eff.config.export.crf).toBe(25)

    await page.locator('.settings-nav button', { hasText: '创作默认值' }).click()
    const reset = page.locator('label', { hasText: '默认镜头时长' }).locator('.field-reset')
    await expect(reset).toBeVisible()
    await reset.click()
    await expect(page.locator('.settings-footer')).toContainText('已放弃', { timeout: 15_000 })

    eff = await currentEffective(page)
    expect(eff.config.creative.default_duration).toBe(7.3)  // back to builtin
    expect(eff.config.export.crf).toBe(25)                  // sibling preserved
  })

  test('无个人覆盖时不提供撤销入口', async ({ page }) => {
    await expect(page.locator('.field-reset')).toHaveCount(0)
  })
})

test.describe('A2 项目显式重新采用全局默认', () => {
  test('老项目不会被动跟随，同步后才更新', async ({ page }) => {
    const projectId = story.single_clip_id!
    await api(page, PROFILE, { method: 'PUT', body: {
      name: '系统默认', scope: 'system',
      config: { creative: { default_resolution: '864x480' } }, merge: false } })

    await api(page, `/api/v2/projects/${projectId}/config/revert-defaults`, { method: 'POST' })
    const frozen = await api(page, `/api/v2/projects/${projectId}`)
    expect(frozen.body.config.creative.default_resolution).toBe('864x480')

    // System default moves on AFTER the project adopted it.
    await api(page, PROFILE, { method: 'PUT', body: {
      name: '系统默认', scope: 'system',
      config: { creative: { default_resolution: '1920x1080' } }, merge: false } })
    const still = await api(page, `/api/v2/projects/${projectId}`)
    expect(still.body.config.creative.default_resolution).toBe('864x480')

    // Now through the UI button.
    await page.goto(`/projects/${projectId}`, { waitUntil: 'networkidle' })
    await page.locator('details.advanced summary').click()
    const button = page.locator('button', { hasText: '采用当前全局默认值' })
    await expect(button).toBeVisible()
    page.on('dialog', d => d.accept())
    await button.click()
    await expect(page.locator('.inspector select').first()).toHaveValue('1920x1080', { timeout: 20_000 })
    const after = await api(page, `/api/v2/projects/${projectId}`)
    expect(after.body.config.creative.default_resolution).toBe('1920x1080')
  })

  test('取消确认则什么都不改', async ({ page }) => {
    const projectId = story.single_clip_id!
    const before = await api(page, `/api/v2/projects/${projectId}`)
    await page.goto(`/projects/${projectId}`, { waitUntil: 'networkidle' })
    await page.locator('details.advanced summary').click()
    page.on('dialog', d => d.dismiss())
    await page.locator('button', { hasText: '采用当前全局默认值' }).click()
    await page.waitForTimeout(1200)
    const after = await api(page, `/api/v2/projects/${projectId}`)
    expect(JSON.stringify(after.body.config)).toBe(JSON.stringify(before.body.config))
  })

  test('同步端点要求 CSRF 与存在的项目', async ({ page }) => {
    const noCsrf = await page.evaluate(async pid => (await fetch(
      `/api/v2/projects/${pid}/config/revert-defaults`, { method: 'POST', credentials: 'include' })).status,
    story.single_clip_id!)
    expect(noCsrf).toBe(403)
    const missing = await api(page, '/api/v2/projects/project_nope/config/revert-defaults',
      { method: 'POST' })
    expect(missing.status).toBe(404)
  })
})

test.afterEach(async ({ page }) => {
  await resetConfig(page).catch(() => {})
})
