import { test, expect, observePage, login, openRowAction, searchList } from './fixtures'
import { selectRoles } from './role-helpers'

test('项目经理单独授权后查看筛选报表，撤销后接口和入口均拒绝', async ({ page, browser }, info) => {
  const name = 'reportgm' + Date.now()
  const password = 'Report-QA-2026-only'
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  await page.goto('/erp/settings')
  await page.getByRole('button', { name: '新增用户', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByLabel('用户名', { exact: true }).fill(name)
  await dialog.getByLabel('姓名', { exact: true }).fill('总经理报表验收')
  await selectRoles(dialog, ['manager'])
  await dialog.getByLabel('密码', { exact: true }).fill(password)
  await dialog.getByLabel('经营报表权限（仅项目经理角色，总经理默认可看）', { exact: true }).check()
  const created = page.waitForResponse(r => r.url().endsWith('/auth/users/') && r.request().method() === 'POST')
  await dialog.locator('button[type="submit"]').click()
  const result = await created
  expect(result.status()).toBe(201)
  const account = await result.json()
  await expect(dialog).not.toBeVisible()
  const context = await browser.newContext({ baseURL: info.project.use.baseURL, viewport: info.project.use.viewport, isMobile: info.project.use.isMobile, hasTouch: info.project.use.hasTouch })
  const errors: string[] = []
  try {
    const gm = await context.newPage()
    observePage(gm, errors)
    await login(gm, name, password)
    const menuToggle = gm.getByRole('button', { name: '菜单', exact: true })
    const reportLink = gm.getByRole('navigation').getByRole('link', { name: '经营报表', exact: true })
    // 先等页面外壳画出来，再判断是不是手机端菜单。
    await expect(menuToggle.or(reportLink).first()).toBeVisible()
    if (await menuToggle.isVisible()) {
      // 手机端侧栏在路由变化时自动收起；登录刚完成时首个点击可能被路由更新收回，未展开就再点一次。
      await expect(async () => {
        if (await menuToggle.getAttribute('aria-expanded') !== 'true') await menuToggle.click()
        await expect(reportLink).toBeVisible({ timeout: 1000 })
      }).toPass()
    }
    await reportLink.click()
    await expect(gm.getByRole('region', { name: '项目经营明细', exact: true })).toBeVisible()
    await gm.screenshot({ path: info.outputPath('management-report.png'), fullPage: true, animations: 'disabled' })
    await gm.getByLabel('搜索项目', { exact: true }).fill('不存在的项目' + name)
    const filtered = gm.waitForResponse(r => r.url().includes('/business/reports/') && !new URL(r.url()).searchParams.has('view') && r.request().method() === 'GET')
    await gm.getByRole('button', { name: '查询', exact: true }).click()
    expect((await (await filtered).json()).count).toBe(0)
    await expect(gm.getByText('没有符合筛选条件的项目', { exact: true })).toBeVisible()
    // 用户列表分页：按账号搜索定位新用户，不假设它排在最后一页。
    const userPanel = await searchList(page, '用户管理', name)
    const row = userPanel.locator('.el-table__body tr').filter({ hasText: name })
    await expect(row).toHaveCount(1)
    await openRowAction(page, row, '编辑')
    await dialog.getByLabel('经营报表权限（仅项目经理角色，总经理默认可看）', { exact: true }).uncheck()
    const revoked = page.waitForResponse(r => r.url().endsWith(`/auth/users/${account.id}/`) && r.request().method() === 'PATCH')
    await dialog.locator('button[type="submit"]').click()
    expect((await revoked).status()).toBe(200)
    const gmToken = await gm.evaluate(() => localStorage.getItem('access_token'))
    expect((await gm.request.get('/api/business/reports/', { headers: { Authorization: `Bearer ${gmToken}` } })).status()).toBe(403)
    await gm.reload()
    await expect(gm).toHaveURL(/workbench/)
    await expect(gm.getByRole('navigation').getByRole('link', { name: '经营报表', exact: true })).toHaveCount(0)
  } finally { await context.close() }
  expect(errors).toEqual([])
})
