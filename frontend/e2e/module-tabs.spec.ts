import { test, expect, login } from './fixtures'

test('分模块页签支持直达、刷新、记忆和无效入口回退', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  for (const [path, first, second, section] of [
    ['masterdata', '物料', '客户与供应商', 'partners'],
    ['sales', '销售订单', '客户对账', 'reconciliation'],
    ['purchases', '采购订单', '供应商月度对账', 'monthly'],
    ['inventory', '现有库存', '库存流水', 'moves'],
    ['finance', '应收应付与费用', '收付款流水', 'payments'],
    ['hr', '我的假期与工资条', '假期额度', 'quotas'],
  ]) {
    await page.goto(`/erp/${path}`)
    await expect(page.getByRole('region', { name: first, exact: true })).toBeVisible()
    await expect(page.getByRole('region', { name: second, exact: true })).toHaveCount(0)
    await page.getByRole('tab', { name: second, exact: true }).click()
    await expect(page).toHaveURL(new RegExp(`section=${section}`))
    await expect(page.getByRole('region', { name: first, exact: true })).not.toBeVisible()
    await expect(page.getByRole('region', { name: second, exact: true })).toBeVisible()
    await page.reload()
    await expect(page.getByRole('tab', { name: second, exact: true })).toHaveAttribute('aria-selected', 'true')
    await page.goto(`/erp/${path}?section=unknown`)
    await expect(page).toHaveURL(new RegExp(`section=${section}`))
    await expect(page.getByRole('region', { name: second, exact: true })).toBeVisible()
    await page.screenshot({ path: info.outputPath(`${path}-tabs.png`), fullPage: true, animations: 'disabled' })
  }
  if (info.project.name === 'mobile') {
    // 手机上页签换行全部露出，不必横向滑动去找后面的页签。
    await page.goto('/erp/settings?section=users')
    for (const tab of await page.locator('.module-tabs > .el-tabs__header [role="tab"]').all()) await expect(tab).toBeInViewport()
    await page.getByRole('tab', { name: '我的账户', exact: true }).click()
    await page.reload()
    await expect(page.getByRole('tab', { name: '我的账户', exact: true })).toBeInViewport()
  }
})
