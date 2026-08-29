import { defineConfig, devices } from '@playwright/test'
import { fileURLToPath } from 'url'
import * as path from 'path'

// package.json sets "type": "module", so __dirname does not exist here.
const here = path.dirname(fileURLToPath(import.meta.url))

/**
 * E2E runs against a throwaway instance built by scripts/e2e_backend.py, which
 * redirects H3_DB_PATH / H3_PROJECT_MEDIA_DIR / H3_PROJECTS_DIR into .e2e-tmp.
 * Nothing here may read or write real user work.
 */
// `here` is frontend/; the project root one level up holds .venv-v3, scripts/
// and the throwaway .e2e-tmp workspace.
const projectRoot = path.resolve(here, '..')
const port = Number(process.env.H3_E2E_PORT || 8191)
const baseURL = `http://127.0.0.1:${port}`
const python = process.env.H3_PYTHON || path.join(projectRoot, '.venv-v3', 'bin', 'python')

export default defineConfig({
  testDir: './e2e',
  timeout: 90_000,
  expect: { timeout: 15_000 },
  // The seeded instance is shared and stateful; parallel workers would fight
  // over the same fixtures.
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [['github'], ['list']] : [['list']],
  use: {
    baseURL,
    viewport: { width: 1500, height: 950 },
    // The repo ships playwright-core without downloading browsers; use the
    // system Chrome unless told otherwise.
    launchOptions: {
      executablePath: process.env.H3_CHROME || '/usr/bin/google-chrome',
      args: ['--no-sandbox', '--disable-dev-shm-usage'],
    },
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: {
    command: `${python} ${path.join(projectRoot, 'scripts', 'e2e_backend.py')}`
      + ` --root ${path.join(projectRoot, '.e2e-tmp')} --port ${port}`,
    url: `${baseURL}/api/v2/health`,
    timeout: 180_000,
    reuseExistingServer: !process.env.CI,
    stdout: 'pipe',
    stderr: 'pipe',
  },
})
