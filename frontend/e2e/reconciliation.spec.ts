import { businessDate } from './fixtures'
import { cancelEditing, choose, submitDialog } from './fixtures'
import { selectRemoteOption } from './remote-select-helpers'
import { test, expect, expectHttpError, login, detailAction, type Page, type Locator, openRowAction } from './fixtures'

const dialog = (p: Page) => p.getByRole('dialog')
async function action(p: Page, row: Locator, name: string) {
  await openRowAction(p, row, name)
  await expect(dialog(p)).toBeVisible()
}
async function read(p: Page, path: string) {
  const token = await p.evaluate(() => localStorage.getItem('access_token'))
  const response = await p.request.get('/api/business/' + path, { headers: { Authorization: `Bearer ${token}` } })
  expect(response.status()).toBe(200)
  return response.json()
}

test('对账差异阻断确认，银行到账认领匹配和多汇退回不重复记账', async ({ page }, info) => {
  test.setTimeout(180000)
  const name = '对账验收' + Date.now(), bankRef = 'BANK-' + Date.now()
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  await page.goto('/erp/masterdata?section=partners')
  await page.getByRole('button', { name: '新增往来单位', exact: true }).click()
  await dialog(page).getByLabel('单位名称', { exact: true }).fill(name)
  await dialog(page).getByLabel('类型', { exact: true }).selectOption('customer')
  await submitDialog(page, 'business/partners/')
  await page.goto('/erp/sales')
  await page.getByRole('button', { name: '新建销售', exact: true }).click()
  await dialog(page).getByLabel('销售名称', { exact: true }).fill(name)
  await choose(page, '客户', name)
  await choose(page, '负责人', '管理员')
  const sale = await submitDialog(page, 'business/sales/')
  const saleRow = page.locator('.el-table__body tr:visible').filter({ hasText: name }).first()
  await action(page, saleRow, '报价')
  await dialog(page).getByLabel('报价金额（元）', { exact: true }).fill('1000')
  await dialog(page).getByLabel('报价说明', { exact: true }).fill('客户确认')
  await submitDialog(page, `business/sales/${sale.id}/quote/`)
  // 报价保存后列表重新加载；等本行显示「已报价」再签约，手机上「签约」按钮随刷新出现在名称格里。
  await expect(saleRow).toContainText('已报价')
  await action(page, saleRow, '签约')
  await dialog(page).getByLabel('收款到期日', { exact: true }).fill(businessDate(60))
  const signed = await submitDialog(page, `business/sales/${sale.id}/sign/`)
  const id = signed.project
  const entry = (await read(page, `entries/?project=${id}`)).results[0]
  await page.goto(`/erp/projects/${id}?tab=finance&section=entries`)
  await action(page, page.locator('.el-table__body tr:visible').filter({ hasText: '合同款' }).first(), '生成对账单')
  await dialog(page).getByLabel('对方确认余额（待退款填负数）', { exact: true }).fill('999')
  await dialog(page).getByLabel('原因 / 说明', { exact: true }).fill('对方账单少一元')
  const statement = await submitDialog(page, 'business/reconciliations/')
  await page.goto(`/erp/finance?section=reconciliations&resource=reconciliations&focus=${statement.id}`)
  await expect(dialog(page)).toContainText('-1.00')
  await expect(dialog(page).getByRole('button', { name: '关闭', exact: true })).toBeInViewport()
  await page.screenshot({ path: info.outputPath('reconciliation-difference.png'), animations: 'disabled' })
  await detailAction(page, '确认对账')
  await dialog(page).getByLabel('原因 / 说明', { exact: true }).fill('尝试确认未解决差异')
  expectHttpError(page, `/api/business/reconciliations/${statement.id}/confirm/`, 409)
  const rejected = page.waitForResponse(r => r.url().endsWith(`/reconciliations/${statement.id}/confirm/`))
  await dialog(page).locator('button[type="submit"]').click()
  expect((await rejected).status()).toBe(409)
  await expect(dialog(page).getByRole('alert').filter({ hasText: '对账差异未解决' })).toBeVisible()
  await cancelEditing(dialog(page))
  await page.goto(`/erp/finance?section=reconciliations&resource=reconciliations&focus=${statement.id}`)
  await detailAction(page, '作废对账')
  await dialog(page).getByLabel('原因 / 说明', { exact: true }).fill('原错误账单作废')
  await submitDialog(page, `business/reconciliations/${statement.id}/void/`)

  async function bank(amount: string, reference: string) {
    await page.goto('/erp/finance?section=bank')
    await page.getByRole('button', { name: '登记银行到账 / 出账', exact: true }).click()
    for (const [label, value] of [['账户标识', 'BANK-E2E'], ['银行流水号', reference], ['对方户名', name], ['银行金额（收入正数、支出负数）', amount], ['原因 / 说明', '银行真实记录']]) await dialog(page).getByLabel(label!, { exact: true }).fill(value!)
    await choose(page, '已知项目（不确定可留空）', name)
    return (await submitDialog(page, 'business/bank-records/')).id as number
  }
  async function focusBank(bankId: number) {
    await page.goto(`/erp/finance?section=bank&resource=bank-records&focus=${bankId}`)
    await expect(dialog(page)).toBeVisible()
  }
  const incoming = await bank('1100', bankRef)
  expect((await read(page, `entries/${entry.id}/`)).balance).toBe('1000.00')
  await focusBank(incoming)
  await detailAction(page, '认领到账')
  await choose(page, '认领款项', name)
  await dialog(page).getByLabel('认领金额（元）', { exact: true }).fill('400')
  await dialog(page).getByLabel('原因 / 说明', { exact: true }).fill('认领首笔合同款')
  await submitDialog(page, `business/bank-records/${incoming}/allocate/`)
  expect((await read(page, `entries/${entry.id}/`)).balance).toBe('600.00')
  expect((await read(page, `bank-records/${incoming}/`)).remaining_amount).toBe('700.00')
  await page.goto(`/erp/projects/${id}?tab=finance&section=entries`)
  await action(page, page.locator('.el-table__body tr:visible').filter({ hasText: '合同款' }).first(), '登记收付款')
  await dialog(page).getByLabel('结算方式', { exact: true }).selectOption('bank')
  await dialog(page).getByLabel('账户标识', { exact: true }).fill('BANK-E2E')
  await dialog(page).getByLabel('银行流水号', { exact: true }).fill(bankRef)
  await dialog(page).getByLabel('原因 / 说明', { exact: true }).fill('先登记剩余合同款')
  await submitDialog(page, `business/entries/${entry.id}/pay/`)
  await focusBank(incoming)
  await detailAction(page, '匹配已有收付款')
  await choose(page, '已有收付款流水', '600.00')
  await dialog(page).getByLabel('原因 / 说明', { exact: true }).fill('核对已登记流水')
  await submitDialog(page, `business/bank-records/${incoming}/match/`)
  const outgoing = await bank('-100', bankRef + '-RETURN')
  await focusBank(incoming)
  await detailAction(page, '关联未认领款退回')
  await choose(page, '实际退回的银行支出', bankRef + '-RETURN')
  await dialog(page).getByLabel('原因 / 说明', { exact: true }).fill('退回客户多汇的一百元')
  await submitDialog(page, `business/bank-records/${incoming}/return-unclaimed/`)
  for (const bankId of [incoming, outgoing]) expect((await read(page, `bank-records/${bankId}/`)).remaining_amount).toBe('0.00')
  expect((await read(page, `entries/${entry.id}/`)).balance).toBe('0.00')
  expect((await read(page, `payments/?entry=${entry.id}`)).count).toBe(2)
  await focusBank(incoming)
  await expect(dialog(page).getByRole('button', { name: '认领到账', exact: true })).toHaveCount(0)
  await expect(dialog(page).getByRole('button', { name: '关闭', exact: true })).toBeInViewport()
  await page.screenshot({ path: info.outputPath('bank-reconciled.png'), animations: 'disabled' })

  await detailAction(page, '撤销银行匹配')
  await choose(page, '原匹配', ' · 600')
  await dialog(page).getByLabel('原因 / 说明', { exact: true }).fill('核对后撤销匹配，不撤销真实收款')
  await submitDialog(page, `business/bank-records/${incoming}/unmatch/`)
  const unmatched = await read(page, `bank-records/${incoming}/`)
  expect(unmatched.remaining_amount).toBe('600.00')
  expect(unmatched.matches.some((m: { reversal_of: number | null }) => m.reversal_of)).toBe(true)
  expect((await read(page, `entries/${entry.id}/`)).balance).toBe('0.00')
  expect((await read(page, `payments/?entry=${entry.id}`)).count).toBe(2)

  await focusBank(incoming)
  await detailAction(page, '撤销退回关联')
  await choose(page, '原退回关联', ' · 100')
  await dialog(page).getByLabel('原因 / 说明', { exact: true }).fill('核对关联错误，保留原银行记录')
  await submitDialog(page, `business/bank-records/${incoming}/reverse-return/`)
  const restored = await read(page, `bank-records/${incoming}/`)
  expect(restored.remaining_amount).toBe('700.00')
  expect(restored.returns.some((r: { reversal_of: number | null }) => r.reversal_of)).toBe(true)
  expect((await read(page, `bank-records/${outgoing}/`)).remaining_amount).toBe('100.00')

  await focusBank(outgoing)
  await detailAction(page, '作废误录银行记录')
  await dialog(page).getByLabel('原因 / 说明', { exact: true }).fill('误录退回流水作废')
  await submitDialog(page, `business/bank-records/${outgoing}/void/`)
  expect((await read(page, `bank-records/${outgoing}/`)).void_reason).toBe('误录退回流水作废')
  expect((await read(page, `payments/?entry=${entry.id}`)).count).toBe(2)
  await focusBank(outgoing)
  await expect(dialog(page).getByRole('button', { name: '作废误录银行记录', exact: true })).toHaveCount(0)
})

test('销售客户对账与采购供应商月度对账按岗位隔离并支持对账闭环', async ({ page, session }, info) => {
  const adminPass = process.env.E2E_ADMIN_PASSWORD!
  const stamp = String(Date.now()).slice(-6)
  const userPass = 'Domain-Recon-QA-2026!'
  await login(page, 'admin', adminPass)
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const post = async (url: string, data: Record<string, unknown>, auth = token) => {
    const res = await page.request.post(url, {
      headers: { Authorization: `Bearer ${auth}`, 'Idempotency-Key': crypto.randomUUID() },
      data,
    })
    expect(res.ok(), `${url} -> ${res.status()} ${await res.text()}`).toBeTruthy()
    return res.json()
  }
  const me = await (await page.request.get('/api/auth/me/', { headers: { Authorization: `Bearer ${token}` } })).json()
  const salesUser = `reconsales${stamp}`
  const buyerUser = `reconbuyer${stamp}`
  await post('/api/auth/users/', { username: salesUser, display_name: '客户对账销售', roles: ['sales_manager'], password: userPass })
  await post('/api/auth/users/', { username: buyerUser, display_name: '月结采购员', roles: ['standard_purchaser'], password: userPass })
  const salesToken = (await (await page.request.post('/api/auth/login/', { data: { username: salesUser, password: userPass } })).json()).access as string
  const buyerToken = (await (await page.request.post('/api/auth/login/', { data: { username: buyerUser, password: userPass } })).json()).access as string

  const customer = await post('/api/business/partners/', { name: `对账客户${stamp}`, kind: 'customer', contact: '甲', phone: '13800112233', address: '上海' })
  const supplier = await post('/api/business/partners/', { name: `对账供方${stamp}`, kind: 'supplier', contact: '乙', phone: '13800445566', address: '苏州' })
  const item = await post('/api/business/items/', { name: `对账物料${stamp}`, part_type: 'standard', product_category: '21', specification: 'M1', unit: '件' })
  const today = businessDate()
  const sale = await post('/api/business/sales/', { name: `客户对账专机${stamp}`, customer: customer.id, manager: (await (await page.request.get('/api/auth/me/', { headers: { Authorization: `Bearer ${salesToken}` } })).json()).id, equipment_quantity: 1, warranty_months: 12, due_date: businessDate(15) }, salesToken)
  await post(`/api/business/sales/${sale.id}/quote/`, { amount: '8800', reason: '报价' }, salesToken)
  const signed = await post(`/api/business/sales/${sale.id}/sign/`, {
    date: today,
    manager: me.id,
    members: [me.id],
    milestones: [{ title: '合同首付款', amount: '8800', due_date: businessDate(15) }],
  }, salesToken)
  const po = await post('/api/business/purchases/', {
    project: signed.project,
    supplier: supplier.id,
    due_date: businessDate(10),
    lines: [{ item: item.id, quantity: '3', unit_price: '200' }],
  }, buyerToken)
  await post(`/api/business/purchases/${po.id}/submit/`, {}, buyerToken)
  await post(`/api/business/purchases/${po.id}/approve/`, { reason: '批准' })
  const poDetail = await (await page.request.get(`/api/business/purchases/${po.id}/`, { headers: { Authorization: `Bearer ${token}` } })).json()
  await post(`/api/business/purchases/${po.id}/receive/`, { received_date: today, lines: [{ line: poDetail.lines[0].id, quantity: '3' }] })

  // 1) 管理员/财务在「销售 → 客户对账」发起并确认客户应收对账
  await page.goto('/erp/sales?section=reconciliation')
  const crPanel = page.getByRole('region', { name: '客户对账', exact: true })
  await expect(crPanel).toBeVisible()
  await crPanel.getByLabel('搜索客户对账', { exact: true }).fill(`对账客户${stamp}`)
  await crPanel.getByRole('button', { name: '查询', exact: true }).click()
  await expect(crPanel).toContainText(`对账客户${stamp}`)
  await expect(crPanel).toContainText('8,800.00')
  await page.screenshot({ path: info.outputPath('sales-customer-reconciliation.png'), fullPage: true, animations: 'disabled' })
  await crPanel.getByRole('button', { name: '发起对账', exact: true }).first().click()
  const created = await submitDialog(page, 'business/reconciliations/')
  await expect(crPanel).toContainText('待确认')
  await crPanel.getByRole('button', { name: '确认对账', exact: true }).first().click()
  await submitDialog(page, `business/reconciliations/${created.id}/confirm/`)
  await expect(crPanel).toContainText('已确认')

  // 2) 销售经理只能只读查看本人客户对账，不能发起/确认
  const salesPage = await session(salesUser, userPass)
  await salesPage.goto('/erp/sales?section=reconciliation')
  const smPanel = salesPage.getByRole('region', { name: '客户对账', exact: true })
  await expect(smPanel).toContainText(`对账客户${stamp}`)
  await expect(smPanel.getByRole('button', { name: '发起对账', exact: true })).toHaveCount(0)
  await expect(smPanel.getByRole('button', { name: '确认对账', exact: true })).toHaveCount(0)

  // 3) 采购员在「采购 → 供应商月度对账」核对并完成对账，但无「确认月度对账」按钮
  const buyerPage = await session(buyerUser, userPass)
  await buyerPage.goto('/erp/purchases?section=monthly')
  const mPanel = buyerPage.getByRole('region', { name: '供应商月度对账', exact: true })
  await expect(mPanel).toBeVisible()
  await selectRemoteOption(mPanel.getByLabel('对账供应商', { exact: true }), { id: supplier.id, text: supplier.name })
  await mPanel.getByRole('button', { name: '查询月度对账', exact: true }).click()
  await expect(mPanel).toContainText('600.00')
  await expect(mPanel.getByRole('button', { name: '确认月度对账', exact: true })).toHaveCount(0)
  await expect(mPanel.getByRole('button', { name: '导出 Excel', exact: true })).toBeVisible()
  await mPanel.getByRole('button', { name: '对账', exact: true }).click()
  await expect(buyerPage.getByRole('dialog')).toContainText('按 600.00 元开票')
  await buyerPage.getByRole('dialog').getByLabel('备注', { exact: true }).fill('对账单 12 号')
  await submitDialog(buyerPage, 'business/reconciliations/supplier-monthly/check/')
  await expect(mPanel).toContainText('已对账')
  await expect(mPanel).toContainText('还有 600.00 元没有收到发票。采购备注：对账单 12 号')
  await expect(mPanel.getByRole('button', { name: '确认月度对账', exact: true })).toHaveCount(0)
  await buyerPage.screenshot({ path: info.outputPath('purchases-supplier-monthly-buyer.png'), fullPage: true, animations: 'disabled' })

  // 4) 供应商按对账金额开票：只填供应商和金额，登记后自动关联采购单
  await page.goto('/erp/finance?section=invoices')
  await page.getByRole('button', { name: '登记进项收票', exact: true }).click()
  await dialog(page).getByLabel('发票号码', { exact: true }).fill(`HB${stamp}`)
  await dialog(page).getByLabel('含税金额（元）', { exact: true }).fill('600')
  await selectRemoteOption(dialog(page).getByLabel('供应商（未选采购单时必填）', { exact: true }), { id: supplier.id, text: supplier.name })
  await submitDialog(page, 'business/invoices/')
  await expect(page.getByText(`自动关联 ${poDetail.code}`)).toBeVisible()
  await mPanel.getByRole('button', { name: '查询月度对账', exact: true }).click()
  await expect(mPanel).toContainText('对账金额已确认，发票已齐')
})

test('银行流水与承兑汇票支持一键自动匹配确定记录并保留人工核对边界', async ({ page }) => {
  test.setTimeout(180000)
  const stamp = String(Date.now()).slice(-7)
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const apiPost = async (path: string, data: Record<string, unknown>, expected = 201) => {
    const res = await page.request.post('/api/business/' + path, {
      headers: { Authorization: `Bearer ${token}`, 'Idempotency-Key': `auto-e2e-${stamp}-${Math.random()}` },
      data,
    })
    expect(res.status(), await res.text()).toBe(expected)
    return res.json()
  }
  const me = await (await page.request.get('/api/auth/me/', { headers: { Authorization: `Bearer ${token}` } })).json()
  const customerName = `自动匹配客户${stamp}`
  const customer = await apiPost('partners/', { name: customerName, kind: 'customer' })
  const sale = await apiPost('sales/', { name: `自动匹配项目${stamp}`, customer: customer.id, manager: me.id })
  await apiPost(`sales/${sale.id}/quote/`, { amount: '3950' }, 200)
  const signed = await apiPost(`sales/${sale.id}/sign/`, {
    date: businessDate(),
    manager: me.id,
    milestones: [
      { title: '发货款', amount: '1200', due_date: businessDate(15) },
      { title: '验收款', amount: '1800', due_date: businessDate(30) },
      { title: '票据尾款', amount: '950', due_date: businessDate(45) },
    ],
  }, 200)
  const entries = (await read(page, `entries/?project=${signed.project}&kind=receivable`)).results
  const billEntry = entries.find((item: { title: string }) => item.title === '票据尾款')
  expect(billEntry).toBeTruthy()

  const bankMulti = await apiPost('bank-records/', {
    date: businessDate(), account: `AUTO-${stamp}`, reference: `AM-MULTI-${stamp}`,
    counterparty: customerName, amount: '3000.00', reason: '客户两笔合并回款',
  })
  const bankFee = await apiPost('bank-records/', {
    date: businessDate(), account: `AUTO-${stamp}`, reference: `AM-FEE-${stamp}`,
    counterparty: '中国工商银行', amount: '-12.00', reason: '网银转账手续费',
  })
  const bill = await apiPost('acceptance-bills/', {
    bill_type: 'bank_acceptance', direction: 'in', bill_no: `53900000000000000000000${stamp}`,
    amount: '950.00', trade_date: businessDate(), counterparty: customerName,
  })

  // 1) 银行流水页：识别确定流水 → 展开查看明细 → 一键自动匹配入账
  await page.goto('/erp/finance?section=bank')
  const bankBar = page.getByRole('region', { name: '流水自动匹配', exact: true })
  await expect(bankBar).toBeVisible()
  await bankBar.getByRole('button', { name: '查看明细', exact: true }).click()
  await expect(bankBar).toContainText('银行手续费')
  await expect(bankBar).toContainText('汇总认领')
  const bankApply = page.waitForResponse(r => r.url().endsWith('/bank-records/auto-apply/') && r.request().method() === 'POST')
  await bankBar.getByRole('button', { name: /^一键自动匹配确定流水/ }).click()
  expect((await bankApply).status()).toBe(200)
  await expect(bankBar).toContainText('已自动匹配')
  expect((await read(page, `bank-records/${bankMulti.id}/`)).remaining_amount).toBe('0.00')
  expect((await read(page, `bank-records/${bankFee.id}/`)).remaining_amount).toBe('0.00')

  // 2) 承兑汇票页：一键自动匹配确定票据
  await page.goto('/erp/finance?section=bills')
  const billBar = page.getByRole('region', { name: '票据自动匹配', exact: true })
  await expect(billBar).toBeVisible()
  const billApply = page.waitForResponse(r => r.url().endsWith('/acceptance-bills/auto-apply/') && r.request().method() === 'POST')
  await billBar.getByRole('button', { name: /^一键自动匹配确定票据/ }).click()
  expect((await billApply).status()).toBe(200)
  await expect(billBar).toContainText('已自动匹配')
  expect((await read(page, `acceptance-bills/${bill.id}/`)).remaining_amount).toBe('0.00')
  expect((await read(page, `entries/${billEntry.id}/`)).balance).toBe('0.00')
})
