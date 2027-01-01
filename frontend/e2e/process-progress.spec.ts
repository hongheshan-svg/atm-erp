import { supplierDetails, test, expect, login, accountTokens, approverTokens, businessDate, openRowAction } from './fixtures'

test('项目相关人员和销售可查看流程节点与跟进人员，原单权限继续隔离', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const headers = { Authorization: `Bearer ${token}`, 'Idempotency-Key': '' }
  const suffix = `${Date.now()}-${info.project.name}`
  const password = 'Progress-Isolated-2026'
  const today = businessDate()
  const due = businessDate(1)
  const post = async (path: string, data: object, auth = headers) => {
    const response = await page.request.post(`/api/${path}`, { headers: { ...auth, 'Idempotency-Key': crypto.randomUUID() }, data })
    expect(response.ok(), await response.text()).toBeTruthy()
    return response.json()
  }
  const staff: Record<string, { id: number; username: string }> = {}
  for (const [role, name] of [['mechanical_engineer', '设计张工'], ['purchase_manager', '采购李经理'], ['sales_manager', '销售王经理'], ['finance', '财务赵会计']]) {
    staff[role!] = await post('auth/users/', { username: `flow-${role}-${suffix}`, display_name: name, role, password })
  }
  const meResponse = await page.request.get('/api/auth/me/', { headers })
  expect(meResponse.ok()).toBeTruthy()
  const me = await meResponse.json()
  const customer = await post('business/partners/', { name: `进度客户${suffix}`, kind: 'customer' })
  const supplier = await post('business/partners/', { ...supplierDetails, name: `进度供应商${suffix}`, kind: 'supplier' })
  const sale = await post('business/sales/', { name: `流程可见${suffix}`, customer: customer.id, manager: staff.sales_manager!.id })
  await post(`business/sales/${sale.id}/quote/`, { amount: '98765', reason: '隔离页面验收夹具' })
  const signed = await post(`business/sales/${sale.id}/sign/`, {
    date: today, manager: me.id, members: [staff.mechanical_engineer!.id],
    milestones: [{ title: '合同款', amount: '98765', due_date: due }],
  })
  const project = signed.project
  await post('business/tasks/', { project, kind: 'design', title: '图纸设计', assignee: staff.mechanical_engineer!.id, due_date: due })
  const item = await post('business/items/', { code: `FLOW-${suffix}`, name: `流程测试物料${suffix}`, specification: '测试规格', unit: '件' })
  const purchase = await post('business/purchases/', { project, supplier: supplier.id, due_date: due, lines: [{ item: item.id, quantity: '1', unit_price: '123.45' }] })
  await post(`business/purchases/${purchase.id}/submit/`, {})
  const purchaseResponse = await page.request.get(`/api/business/purchases/${purchase.id}/`, { headers })
  expect(purchaseResponse.ok()).toBeTruthy()
  const purchaseDetail = await purchaseResponse.json()

  await page.evaluate(() => localStorage.clear())
  await login(page, staff.mechanical_engineer!.username, password)
  await page.goto(`/erp/projects/${project}?tab=progress`)
  const progress = page.getByRole('region', { name: '流程进度', exact: true })
  await expect(progress).toContainText('图纸设计')
  await expect(progress).toContainText('设计张工')
  await progress.getByRole('button', { name: /采购到货/ }).click()
  await expect(progress).toContainText(purchaseDetail.code)
  await expect(progress).toContainText('采购李经理')
  await expect(progress.getByRole('link', { name: '查看原单' })).toHaveCount(0)
  await expect(progress).not.toContainText('123.45')
  await expect(progress).not.toContainText('98765')
  await progress.locator('summary').filter({ hasText: '查看流程节点' }).click()
  await expect(progress.locator('.process-current')).toContainText('待批准')
  await page.screenshot({ path: info.outputPath('participant-progress.png'), fullPage: true, animations: 'disabled' })
  const participantToken = await page.evaluate(() => localStorage.getItem('access_token'))
  const denied = await page.request.get(`/api/business/purchases/${purchase.id}/`, { headers: { Authorization: `Bearer ${participantToken}` } })
  expect(denied.status()).toBe(403)

  const approver = await accountTokens(page.request, staff.purchase_manager!.username, password)
  await post(`business/purchases/${purchase.id}/approve/`, {}, { Authorization: `Bearer ${approver.access}`, 'Idempotency-Key': '' })
  await progress.getByRole('button', { name: '刷新进度', exact: true }).click()
  await expect(progress.locator('.progress-status')).toHaveText('待收货')
  await progress.getByRole('button', { name: /收付款进度/ }).click()
  await expect(progress).toContainText('待起算付款')
  await expect(progress).not.toContainText('123.45')

  // Real prepayment used to leak its exact excess through the shared progress hint.
  const entriesResponse = await page.request.get(`/api/business/entries/?project=${project}`, { headers })
  expect(entriesResponse.ok()).toBeTruthy()
  const payable = (await entriesResponse.json()).results.find((entry: { purchase: number }) => entry.purchase === purchase.id)
  expect(payable).toBeTruthy()
  const finance = await accountTokens(page.request, staff.finance!.username, password)
  const financeHeaders = { Authorization: `Bearer ${finance.access}`, 'Idempotency-Key': '' }
  const pmHeaders = { Authorization: `Bearer ${approver.access}`, 'Idempotency-Key': '' }
  const prepayment = await post('business/reconciliations/', {
    entry: payable.id, kind: 'prepayment', counterparty_balance: '123.45', approved_amount: '100',
    basis: '隔离测试合同约定预付100元', reason: '申请预付款',
  }, pmHeaders)
  const gm = await approverTokens(page.request, token!)
  await post(`business/reconciliations/${prepayment.id}/confirm/`, { reason: '项目负责人核对合同后批准' }, { Authorization: `Bearer ${gm.access}`, 'Idempotency-Key': '' })
  await post(`business/entries/${payable.id}/pay/`, {
    amount: '100', date: today, method: 'cash', reconciliation: prepayment.id, reason: '实际预付款',
  }, financeHeaders)
  await progress.getByRole('button', { name: '刷新进度', exact: true }).click()
  await expect(progress).toContainText('存在预付款，待后续到货或取消余量后再结算。')
  await expect(progress).not.toContainText('100.00')
  await expect(progress).not.toContainText('123.45')
  await page.screenshot({ path: info.outputPath('prepayment-progress-no-amount.png'), fullPage: true, animations: 'disabled' })

  await page.evaluate(() => localStorage.clear())
  await login(page, staff.sales_manager!.username, password)
  await page.goto('/erp/sales')
  await page.locator('input[type="search"]').fill(`流程可见${suffix}`)
  await page.locator('form.resource-search').evaluate((form: HTMLFormElement) => form.requestSubmit())
  const row = page.locator('.el-table__body tr:visible').filter({ hasText: `流程可见${suffix}` })
  await expect(row).toHaveCount(1)
  await openRowAction(page, row, '交付与回款')
  const salesProgress = page.getByRole('region', { name: '流程进度', exact: true })
  await expect(salesProgress).toContainText('设计张工')
  await salesProgress.getByRole('button', { name: /采购到货/ }).click()
  await expect(salesProgress).toContainText('待收货')
  await expect(salesProgress.getByRole('link', { name: '查看原单' })).toHaveCount(0)
  const salesCard = salesProgress.locator('.progress-record').first()
  await salesCard.scrollIntoViewIfNeeded()
  const cardBounds = await salesCard.boundingBox()
  expect(cardBounds!.width).toBeGreaterThan(280)
  expect(cardBounds!.x).toBeGreaterThanOrEqual(0)
  expect(cardBounds!.x + cardBounds!.width).toBeLessThanOrEqual(page.viewportSize()!.width)
  await page.screenshot({ path: info.outputPath('sales-progress.png'), fullPage: true, animations: 'disabled' })
})
