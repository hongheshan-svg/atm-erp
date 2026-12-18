import { test, expect, login, openRowAction, submitDialog, api, businessDate } from './fixtures'

// 已签约合同填错：「更正合同」原地改节点金额，已收款留在原节点，只拦低于已收的那一处；「调整工期」按原因顺延任务与收款。
test('更正已收款合同的节点金额并按客户原因调整工期', async ({ page }) => {
  const suffix = String(Date.now())
  const name = `更正合同${suffix}`
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const me = await api(page, 'auth/me/')
  const customer = await api(page, 'business/partners/', { name: `更正客户${suffix}`, kind: 'customer' }, 201)
  const sale = await api(page, 'business/sales/', { name, customer: customer.id, manager: me.id }, 201)
  await api(page, `business/sales/${sale.id}/quote/`, { amount: '1000' })
  const day = businessDate()
  const signed = await api(page, `business/sales/${sale.id}/sign/`, {
    date: day,
    manager: me.id,
    milestones: [{ title: '预付款', amount: '300', due_date: day }, { title: '尾款', amount: '700', due_date: day }],
  })
  const entries = (await api(page, `business/entries/?project=${signed.project}&kind=receivable`)).results
  const advance = entries.find((item: { title: string }) => item.title === '预付款')
  await api(page, `business/entries/${advance.id}/pay/`, { amount: '200', date: day, reason: '预付款部分到账' })

  await page.goto('/erp/sales')
  const row = page.locator('.el-table__body tr:visible').filter({ hasText: name }).first()
  await openRowAction(page, row, '更正合同')
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByLabel('已发生', { exact: true }).first()).toHaveValue(/已收 200.00/)
  const amounts = dialog.getByLabel('金额（元）', { exact: true })
  await amounts.nth(0).fill('150')
  await dialog.getByLabel('更正原因', { exact: true }).fill('预付款比例填错')
  await submitDialog(page, `business/sales/${sale.id}/correct/`, 409)
  await expect(dialog.getByRole('alert').filter({ hasText: '不能这样更正' })).toContainText('已收款 200.00 元')
  await amounts.nth(0).fill('400')
  await amounts.nth(1).fill('800')
  await expect(dialog.getByLabel('更正后合同金额', { exact: true })).toHaveValue('1,200.00 元')
  await submitDialog(page, `business/sales/${sale.id}/correct/`, 200)
  expect(await api(page, `business/sales/${sale.id}/`)).toMatchObject({ contract_amount: '1200.00', status: 'signed' })

  const projectPath = `business/projects/${signed.project}/`
  await api(page, projectPath + 'edit/', { due_date: day, reason: '单独安排项目计划' })
  await openRowAction(page, row, '调整工期')
  await expect(dialog.getByLabel('未完成任务的计划日期按同样天数顺延')).not.toBeChecked()
  await expect(page.getByRole('dialog').getByLabel('未收清的固定日期收款节点一起顺延（避免显示逾期）')).toBeChecked()
  const later = new Date(Date.parse(day) + 30 * 86400000).toISOString().slice(0, 10)
  await page.getByRole('dialog').getByLabel('新的合同交期', { exact: true }).fill(later)
  await page.getByRole('dialog').getByLabel('延误说明', { exact: true }).fill('客户场地推迟交付')
  await submitDialog(page, `business/sales/${sale.id}/delay/`, 200)
  const history = await api(page, `business/sales/${sale.id}/delay/`)
  expect(history.results[0]).toMatchObject({ cause: 'customer', after: later })
  expect(await api(page, projectPath)).toMatchObject({ due_date: day, contract_due_date: later })
  await openRowAction(page, row, '工期调整记录')
  await expect(page.getByRole('dialog')).toContainText('客户原因')
})
