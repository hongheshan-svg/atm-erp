import { supplierDetails, test, expect, login, api, businessDate, type Page } from './fixtures'

const row = (page: Page, text: string) => page.locator('.el-table__body tr:visible').filter({ hasText: text }).first()

// 询价比价：两家报价，选非最低价写原因后定标生成采购草稿；协议价、供应商评价与管控规则页可用。
test('询价比价定标、协议价与管控规则', async ({ page }) => {
  const suffix = String(Date.now())
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const me = await api(page, 'auth/me/')
  const customer = await api(page, 'business/partners/', { name: `询价客户${suffix}`, kind: 'customer' }, 201)
  const first = await api(page, 'business/partners/', { ...supplierDetails, name: `询价甲${suffix}`, kind: 'supplier' }, 201)
  const second = await api(page, 'business/partners/', { ...supplierDetails, name: `询价乙${suffix}`, kind: 'supplier' }, 201)
  const project = await api(page, 'business/projects/', { name: `询价验收${suffix}`, customer: customer.id, manager: me.id }, 201)
  const material = await api(page, 'business/items/', { name: `询价导轨${suffix}`, unit: '件' }, 201)
  const inquiry = await api(page, 'business/inquiries/', { project: project.id, title: `导轨询价${suffix}`, due_date: businessDate(), lines: [{ item: material.id, quantity: '4' }] }, 201)
  const line = (await api(page, `business/inquiries/${inquiry.id}/`)).lines[0].id
  await api(page, `business/inquiries/${inquiry.id}/quote/`, { supplier: first.id, lines: [{ line, unit_price: '20' }] })
  await api(page, `business/inquiries/${inquiry.id}/quote/`, { supplier: second.id, lead_days: 5, lines: [{ line, unit_price: '22' }] })

  await page.goto('/erp/purchases?section=inquiries')
  const panel = page.getByRole('region', { name: '询价比价' })
  await row(page, `导轨询价${suffix}`).getByRole('button', { name: inquiry.code }).click()
  const compare = page.getByRole('dialog', { name: `${inquiry.code} · 导轨询价${suffix}` })
  await expect(compare.getByRole('table', { name: '比价表' })).toContainText('¥80.00')
  await expect(compare.getByRole('table', { name: '比价表' })).toContainText('¥88.00')
  await compare.locator('td.lowest, td:not(.lowest)').filter({ hasText: '¥88.00' }).getByRole('button', { name: '定标' }).click()
  const award = page.getByRole('dialog', { name: `定标 · 询价乙${suffix}` })
  await expect(award).toContainText('不是最低报价')
  await award.getByLabel('定标原因', { exact: true }).fill('交期更短')
  // 定标后比价对话框保留并刷新为已定标，这里只等接口返回，不要求所有对话框关闭。
  const awarded = page.waitForResponse(response => response.url().includes(`business/inquiries/${inquiry.id}/award/`))
  await award.getByRole('button', { name: '定标并生成采购草稿' }).click()
  expect((await awarded).status()).toBe(200)
  await expect(award).toBeHidden()
  await expect(compare).toContainText('已定标')
  await compare.getByRole('button', { name: '关闭' }).last().click()
  await expect(panel).toBeVisible()

  await api(page, 'business/price-agreements/', { supplier: first.id, item: material.id, unit_price: '19', valid_from: '2026-01-01' }, 201)
  await page.goto('/erp/purchases?section=agreements')
  await expect(row(page, `询价导轨${suffix}`)).toContainText('¥19.00')
  await page.goto('/erp/purchases?section=scorecard')
  await expect(page.getByRole('region', { name: '供应商评价' })).toBeVisible()
  await page.goto('/erp/purchases?section=rules')
  const rules = page.getByRole('region', { name: '审批与管控规则' })
  await expect(page).toHaveURL(/\/settings\?section=rules/)
  await expect(rules.getByLabel('长周期件预留天数', { exact: true })).toHaveValue('30')
})
