import { test, expect, login, openRowAction } from './fixtures'

test('工作台巡检本人可见的 ERP 存量，不发起办理', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  await page.goto('/erp/workbench')
  const panel = page.locator('.agent-box')
  const request = page.waitForResponse(r => r.url().includes('/business/agents/suggestions/?review=1'))
  await panel.getByRole('button', { name: '存量巡检（只读）', exact: true }).click()
  const result = await request
  expect(result.request().method()).toBe('GET')
  expect(result.status()).toBe(200)
  await panel.getByText(/查看本人可查的/).click()
  await expect(panel.locator('.source-counts')).toContainText('采购单')
  await expect(panel.locator('.source-counts')).toContainText('银行流水')
  await panel.screenshot({ path: info.outputPath('erp-existing-data.png'), animations: 'disabled' })
})

test('设置页签按需加载，键盘切换并保留内容', async ({ page }, info) => {
  const requests: string[] = []
  page.on('request', request => {
    const path = new URL(request.url()).pathname
    if (['/api/core/company/', '/api/core/codes/', '/api/core/audit/'].includes(path)) requests.push(path)
  })
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  await Promise.all([
    page.waitForResponse(r => r.url().includes('/api/auth/users/') && r.status() === 200),
    page.goto('/erp/settings'),
  ])
  await expect(page.getByRole('button', { name: '新增用户', exact: true })).toBeVisible()
  expect(requests).toEqual([])
  await page.screenshot({ path: info.outputPath('settings-tabs.png'), fullPage: true, animations: 'disabled' })
  for (const [title, endpoint] of [['公司资料', 'company'], ['编号规则', 'codes'], ['操作审计', 'audit']]) {
    const tab = page.getByRole('tab', { name: title, exact: true })
    const panel = page.getByRole('region', { name: title, exact: true })
    await expect(panel).toHaveCount(0)
    const response = page.waitForResponse(r => new URL(r.url()).pathname === `/api/core/${endpoint}/`)
    if (info.project.name === 'desktop') { await tab.focus(); await tab.press('Enter') }
    else await tab.tap()
    expect((await response).status()).toBe(200)
    await expect(panel).toBeVisible()
    await page.getByRole('tab', { name: '用户管理', exact: true }).click()
    await expect(panel).not.toBeVisible()
    await tab.click()
    await expect(panel).toBeVisible()
    expect(requests.filter(path => path === `/api/core/${endpoint}/`)).toHaveLength(1)
  }
  await page.getByRole('tab', { name: '编号规则', exact: true }).click()
  await expect(page).toHaveURL(/section=codes/)
  await page.reload()
  await expect(page.getByRole('tab', { name: '编号规则', exact: true })).toHaveAttribute('aria-selected', 'true')
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const response = await page.request.get('/api/core/codes/', { headers: { Authorization: `Bearer ${token}` } })
  expect(response.ok()).toBeTruthy()
  const original = (await response.json()).results.find((r: { key: string }) => r.key === 'item')
  const suffix = String(Date.now()).slice(-7)
  const prefix = 'T' + suffix
  const edit = async (values: { prefix: string; date_format: string; padding: number; reset_cycle: string }) => {
    const row = page.getByRole('region', { name: '编号规则', exact: true }).locator('.el-table__body tr').filter({ hasText: '物料' })
    await openRowAction(page, row, '编辑')
    const dialog = page.getByRole('dialog')
    await dialog.getByLabel('前缀', { exact: true }).fill(values.prefix)
    await dialog.getByLabel('日期格式', { exact: true }).selectOption(values.date_format || 'none')
    await dialog.getByLabel('流水位数（1–10）', { exact: true }).fill(String(values.padding))
    await dialog.getByLabel('重置周期', { exact: true }).selectOption(values.reset_cycle)
    await dialog.getByLabel('修改原因', { exact: true }).fill('隔离测试编号配置与恢复')
    if (values.prefix === prefix) await page.screenshot({ path: info.outputPath('number-rule-dialog.png'), animations: 'disabled' })
    const saved = page.waitForResponse(r => r.url().includes('/configure/') && r.request().method() === 'POST')
    await dialog.locator('button[type="submit"]').click()
    expect((await saved).status()).toBe(200)
    await expect(dialog).not.toBeVisible()
  }
  await edit({ prefix, date_format: 'YYYYMMDD', padding: 4, reset_cycle: 'day' })
  try {
    await page.goto('/erp/masterdata')
    await page.getByRole('button', { name: '新增物料', exact: true }).click()
    const dialog = page.getByRole('dialog')
    await dialog.getByLabel('物料名称', { exact: true }).fill('规则验证' + suffix)
    const created = page.waitForResponse(r => r.url().endsWith('/items/') && r.request().method() === 'POST')
    await dialog.locator('button[type="submit"]').click()
    expect((await created).status()).toBe(201)
    await expect(dialog).not.toBeVisible()
    const row = page.getByRole('region', { name: '物料', exact: true }).locator('.el-table__body tr').filter({ hasText: '规则验证' + suffix })
    await expect(row).toContainText(new RegExp(prefix + '\\d{12,}'))
  } finally {
    await page.goto('/erp/settings')
    await page.getByRole('tab', { name: '编号规则', exact: true }).click()
    await edit(original)
  }
})

test('设置页合并为单一 AI 与助手页签，支持内部分组切换并兼容旧链接跳转', async ({ page }) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  await page.goto('/erp/settings?section=agents')
  await expect(page).toHaveURL(/section=ai/)
  await expect(page).toHaveURL(/sub=agents/)
  await expect(page.getByRole('tab', { name: 'AI 与助手', exact: true })).toHaveAttribute('aria-selected', 'true')
  await expect(page.getByRole('tab', { name: 'AI 识别', exact: true })).toHaveCount(0)
  await expect(page.getByRole('tab', { name: '岗位助手', exact: true })).toHaveCount(0)
  await expect(page.getByRole('tab', { name: '助手技能', exact: true })).toHaveCount(0)
  await expect(page.getByRole('region', { name: '岗位助手', exact: true })).toBeVisible()
  await expect(page.getByRole('region', { name: '自动办理规则', exact: true })).toBeVisible()

  const subtabs = page.getByRole('tablist', { name: 'AI 与助手分类', exact: true })
  await subtabs.getByRole('tab', { name: /助手技能/ }).click()
  await expect(page).toHaveURL(/sub=skills/)
  await expect(page.getByRole('region', { name: '助手技能', exact: true })).toBeVisible()

  await subtabs.getByRole('tab', { name: /模型与识别/ }).click()
  await expect(page).not.toHaveURL(/sub=/)
  await expect(page.getByRole('region', { name: 'AI 识别设置', exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: '服务商和模型', exact: true })).toBeVisible()

  await page.goto('/erp/settings?section=skills')
  await expect(page).toHaveURL(/section=ai/)
  await expect(page).toHaveURL(/sub=skills/)
  await expect(page.getByRole('region', { name: '助手技能', exact: true })).toBeVisible()
})
