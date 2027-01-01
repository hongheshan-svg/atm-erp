import { supplierDetails, test, expect, login, openRowAction, api, approveApi, businessDate, type Page } from './fixtures'

const row = (page: Page, text: string) => page.locator('.el-table__body tr:visible').filter({ hasText: text }).first()

// 采购单「关联单据」下查收货，库存收发存汇总平衡，收付款「凭证导出」生成借贷平衡的收货凭证。
test('关联单据、收发存汇总与凭证导出', async ({ page }) => {
  const suffix = String(Date.now())
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const me = await api(page, 'auth/me/')
  const partner = await api(page, 'business/partners/', { ...supplierDetails, name: `洞察单位${suffix}`, kind: 'both' }, 201)
  const project = await api(page, 'business/projects/', { name: `洞察验收${suffix}`, customer: partner.id, manager: me.id }, 201)
  const material = await api(page, 'business/items/', { name: `洞察验收导轨${suffix}`, unit: '件', lead_days: 30 }, 201)
  expect((await api(page, `business/items/${material.id}/`)).lead_days).toBe(30)
  const day = businessDate()
  const purchase = await api(page, 'business/purchases/', { project: project.id, supplier: partner.id, due_date: day, lines: [{ item: material.id, quantity: '4', unit_price: '25' }] }, 201)
  await api(page, `business/purchases/${purchase.id}/submit/`, {})
  await approveApi(page, `business/purchases/${purchase.id}/approve/`, { reason: '验收用例审批' })
  const detail = await api(page, `business/purchases/${purchase.id}/`)
  await api(page, `business/purchases/${purchase.id}/receive/`, { lines: [{ line: detail.lines[0].id, quantity: '4' }], reason: '到货' })

  await page.goto(`/erp/projects/${project.id}?tab=purchases`)
  await openRowAction(page, row(page, detail.code), '关联单据')
  const flow = page.getByRole('dialog', { name: '关联单据', exact: true })
  await expect(flow).toContainText('收货与退货')
  await expect(flow).toContainText('采购收货')
  await expect(flow).toContainText('¥100.00')

  await page.goto('/erp/inventory?section=summary')
  const summary = page.getByRole('region', { name: '库存收发存汇总' })
  await summary.getByRole('searchbox', { name: '搜索物料' }).fill(`洞察验收导轨${suffix}`)
  await summary.getByRole('button', { name: '查询' }).click()
  await expect(summary).toContainText('收发存平衡')
  await expect(row(page, `洞察验收导轨${suffix}`)).toContainText('采购收货 4')

  await page.goto('/erp/finance?section=vouchers')
  const vouchers = page.getByRole('region', { name: '凭证导出' })
  await expect(vouchers).toContainText('全部借贷平衡')
  await expect(row(page, `${detail.code}`)).toBeVisible()
  await vouchers.getByRole('button', { name: '科目对照' }).click()
  await expect(page.getByRole('dialog', { name: '科目对照' }).getByLabel('库存材料科目名称')).toHaveValue('原材料')
})
