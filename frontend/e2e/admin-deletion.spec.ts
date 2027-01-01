import { supplierDetails, businessDate } from './fixtures'
import { test, expect, login, api, searchList, submitDialog, openRowAction, expectHttpError, goToListPage } from './fixtures'

// 删除入口默认收起，本文件的用例都在「批量管理」开启的状态下进行；开关本身由下面第一条用例验证。
test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => { try { if (!sessionStorage.getItem('e2e-batch-default')) localStorage.setItem('erp.batch-mode', '1') } catch { /* 无存储的文档 */ } })
})

test('删除入口默认收起，开启批量管理后才显示选择列和删除按钮', async ({ page }, info) => {
  await page.addInitScript(() => { try { sessionStorage.setItem('e2e-batch-default', '1'); if (!sessionStorage.getItem('e2e-batch-cleared')) { localStorage.removeItem('erp.batch-mode'); sessionStorage.setItem('e2e-batch-cleared', '1') } } catch { /* 无存储的文档 */ } })
  await login(page, process.env.E2E_ADMIN_USERNAME || 'admin', process.env.E2E_ADMIN_PASSWORD!)
  // 自备一条物料：按影响范围只跑部分用例时本条可能最先执行，空库在手机端显示空状态而不是表格。
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const created = await page.request.post('/api/business/items/', {
    headers: { Authorization: 'Bearer ' + token, 'Idempotency-Key': crypto.randomUUID() },
    data: { code: 'TOGGLE-' + Date.now() + '-' + info.project.name, name: '批量管理开关验收', specification: '隔离验收', unit: '件' },
  })
  expect(created.ok(), await created.text()).toBeTruthy()
  await page.goto('/erp/masterdata?section=items')
  const panel = page.getByRole('region', { name: '物料', exact: true })
  await expect(panel.getByRole('table').first()).toBeVisible()
  await expect(page.getByRole('button', { name: '已删除记录', exact: true })).toHaveCount(0)
  await expect(panel.getByRole('checkbox')).toHaveCount(0)
  await page.getByRole('button', { name: '批量管理', exact: true }).click()
  await expect(page.getByRole('button', { name: '已删除记录', exact: true })).toBeVisible()
  await expect(panel.getByRole('button', { name: /^全选筛选结果|^选择筛选结果前/ })).toBeVisible()
  await page.reload()
  await expect(page.getByRole('button', { name: '退出批量管理', exact: true })).toBeVisible()
  await page.getByRole('button', { name: '退出批量管理', exact: true }).click()
  await expect(page.getByRole('button', { name: '已删除记录', exact: true })).toHaveCount(0)
})

test('BOM删除失败自动定位具体单元，完整列始终可横向查看', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const headers = { Authorization: 'Bearer ' + token }
  const suffix = Date.now() + '-' + info.project.name
  const post = async (path: string, data: object) => {
    const response = await page.request.post('/api/business/' + path, { headers: { ...headers, 'Idempotency-Key': crypto.randomUUID() }, data })
    expect(response.ok(), await response.text()).toBeTruthy()
    return response.json()
  }
  const get = async (path: string) => (await page.request.get('/api/' + path, { headers })).json()
  const me = await get('auth/me/')
  const partner = await post('partners/', { ...supplierDetails, name: '删除定位验收' + suffix, kind: 'both' })
  const project = await post('projects/', { name: '删除定位项目' + suffix, customer: partner.id, manager: me.id })
  const item = await post('items/', { code: 'LOC-' + suffix, name: '定位测试滑块', specification: 'HGW20-' + suffix, unit: '件' })
  const demandPath = 'business/projects/' + project.id + '/demand/'
  const initial = await get(demandPath)
  await post('projects/' + project.id + '/revise-bom/', { expected_revision: initial.revision, lines: Array.from({ length: 160 }, (_, i) => ({ item: item.id, assembly_unit: '单元' + String(i + 1).padStart(3, '0'), quantity: '1', change_note: '隔离定位验收' })) })
  const before = await get(demandPath)
  const protectedLine = before.lines.find((row: { assembly_unit: string }) => row.assembly_unit === '单元133')
  await post('purchases/', { project: project.id, supplier: partner.id, due_date: businessDate(60), lines: [{ item: item.id, bom_line: protectedLine.bom_line, quantity: '1', unit_price: '10' }] })
  await page.goto('/erp/bom?project=' + project.id)
  const bom = page.getByRole('region', { name: 'BOM 缺料需求', exact: true })
  await bom.getByLabel('每页显示条目').selectOption('10')
  const wrap = bom.locator('.bom-details-table .el-table__body-wrapper .el-scrollbar__wrap')
  // 手机窄屏模式只留勾选、物料摘要和操作，不再横向滚动，也没有「展开完整列」。
  if (info.project.name === 'mobile') {
    await expect(bom.getByRole('button', { name: '展开完整列（图号、品牌等）', exact: true })).toHaveCount(0)
    await expect(bom.locator('.bom-details-table .bom-mobile-summary').first()).toContainText('单元')
    expect(await wrap.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
  } else {
    await bom.getByRole('button', { name: '展开完整列（图号、品牌等）', exact: true }).click()
    const horizontalBar = bom.locator('.bom-details-table .el-scrollbar__bar.is-horizontal')
    await expect(horizontalBar).toBeVisible()
    await bom.getByRole('button', { name: '向右查看 →', exact: true }).click()
    await expect.poll(() => wrap.evaluate(el => el.scrollLeft)).toBeGreaterThan(0)
    await bom.getByRole('button', { name: '← 向左查看', exact: true }).click()
    await expect.poll(() => wrap.evaluate(el => el.scrollLeft)).toBe(0)
    const thumb = await horizontalBar.locator('.el-scrollbar__thumb').boundingBox()
    const track = await horizontalBar.boundingBox()
    await page.mouse.move(thumb!.x + thumb!.width / 2, thumb!.y + thumb!.height / 2)
    await page.mouse.down()
    await page.mouse.move(Math.min(track!.x + track!.width - 8, thumb!.x + thumb!.width / 2 + 100), thumb!.y + thumb!.height / 2, { steps: 8 })
    await page.mouse.up()
    await expect.poll(() => wrap.evaluate(el => el.scrollLeft)).toBeGreaterThan(0)
    await wrap.evaluate(el => { el.scrollTop = el.scrollHeight })
    await page.mouse.move(0, 0)
    await expect(horizontalBar).toBeVisible()
  }
  await page.screenshot({ path: info.outputPath('bom-horizontal-controls.png'), animations: 'disabled' })

  await bom.getByRole('button', { name: '全选筛选结果（160项，跨页）', exact: true }).click()
  await bom.getByRole('button', { name: '批量删除（160）', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '确认删除 160 条BOM明细', exact: true })
  await expect.poll(async () => (await dialog.boundingBox())!.y).toBeGreaterThanOrEqual(0)
  await expect.poll(async () => (await dialog.boundingBox())!.height).toBeLessThanOrEqual(page.viewportSize()!.height)
  await dialog.getByLabel('删除原因', { exact: true }).fill('隔离验收：检查具体物料定位')
  await dialog.getByRole('checkbox').check()
  const stopExpecting = expectHttpError(page, '/api/business/record-deletions/', 409)
  const pending = page.waitForResponse(response => response.url().endsWith('/record-deletions/') && response.request().method() === 'POST')
  await dialog.getByRole('button', { name: '确认删除 160 条', exact: true }).click()
  expect((await pending).status()).toBe(409)
  const highlighted = dialog.locator('.deletion-blocked')
  await expect(highlighted).toHaveAttribute('data-record-id', String(protectedLine.bom_line))
  await expect(highlighted).toBeInViewport({ ratio: 1 })
  await expect(highlighted).toContainText('单元133')
  await expect(dialog.getByRole('alert').first()).toContainText('LOC-' + suffix)
  await expect(dialog.getByRole('alert').first()).toContainText('整批未删除')
  await expect(dialog.getByLabel('删除原因', { exact: true })).toHaveValue('隔离验收：检查具体物料定位')
  await page.screenshot({ path: info.outputPath('bom-blocked-record.png'), animations: 'disabled' })
  await dialog.getByLabel('搜索已选记录').fill('单元001')
  await expect(dialog.locator('.deletion-records li')).toHaveCount(1)
  await dialog.getByRole('button', { name: '定位不能删除的记录', exact: true }).click()
  await expect(highlighted).toBeInViewport({ ratio: 1 })
  expect((await get(demandPath)).lines).toHaveLength(160)
  expect((await get('business/record-deletions/?resource=bom&project=' + project.id)).count).toBe(0)
  stopExpecting()
})

test('已整理的收款冲销后重新出现在待收列表并保留删除和恢复记录', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const headers = { Authorization: `Bearer ${token}` }
  const suffix = `${Date.now()}-${info.project.name}`
  const title = `冲销恢复${suffix}`
  const today = businessDate()
  const get = async (path: string) => {
    const response = await page.request.get(`/api/${path}`, { headers })
    expect(response.ok(), await response.text()).toBeTruthy()
    return response.json()
  }
  const post = async (path: string, data: object) => {
    const response = await page.request.post(`/api/business/${path}`, {
      headers: { ...headers, 'Idempotency-Key': crypto.randomUUID() }, data,
    })
    expect(response.ok(), await response.text()).toBeTruthy()
    return response.json()
  }
  const me = await get('auth/me/')
  const customer = await post('partners/', { name: title, kind: 'customer' })
  const sale = await post('sales/', { name: title, customer: customer.id, manager: me.id })
  await post(`sales/${sale.id}/quote/`, { amount: '100', reason: '隔离验收' })
  const signed = await post(`sales/${sale.id}/sign/`, {
    date: today, manager: me.id, milestones: [{ title, amount: '100', due_date: today }],
  })
  const entry = (await get(`business/entries/?project=${signed.project}`)).results[0]
  const payment = await post(`entries/${entry.id}/pay/`, { amount: '100', date: today, method: 'cash', reason: '原始收款' })
  await post('record-deletions/', { resource: 'payments', ids: [payment.id], reason: '已结清流水整理' })
  await post('record-deletions/', { resource: 'entries', ids: [entry.id], reason: '已结清款项整理' })
  await page.goto(`/erp/projects/${signed.project}?tab=finance&section=entries`)
  const rows = page.locator('.el-table__body tr:visible').filter({ hasText: title })
  await expect(rows).toHaveCount(0)
  await post(`payments/${payment.id}/reverse/`, { date: today, reason: '核对发现收款误录' })
  await page.reload()
  await expect(rows).toHaveCount(1)
  await expect(rows).toContainText('100.00')
  await openRowAction(page, rows, '查看收付流水')
  const dialog = page.getByRole('dialog')
  await expect(dialog).toContainText('原始收款')
  await expect(dialog).toContainText('核对发现收款误录')
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()
  await page.getByRole('button', { name: '已删除记录', exact: true }).click()
  await expect(dialog).toContainText('已结清款项整理')
  await expect(dialog).toContainText('已恢复')
  await page.screenshot({ path: info.outputPath('reopened-entry-history.png'), animations: 'disabled' })
  const payments = (await get(`business/payments/?entry=${entry.id}`)).results
  expect(payments).toHaveLength(2)
  expect(payments.reduce((sum: number, row: { amount: string }) => sum + Number(row.amount), 0)).toBe(0)
})

test('管理员批量删除后可核对记录，普通岗位没有删除入口', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const headers = { Authorization: `Bearer ${token}` }
  const suffix = `${Date.now()}-${info.project.name}`
  const name = `删除验收${suffix}`
  const ids: number[] = []
  for (const index of [1, 2]) {
    const response = await page.request.post('/api/business/partners/', {
      headers: { ...headers, 'Idempotency-Key': crypto.randomUUID() }, data: { name: `${name}-${index}`, kind: 'customer' },
    })
    expect(response.status(), await response.text()).toBe(201)
    ids.push((await response.json()).id)
  }
  await page.goto('/erp/masterdata?section=partners')
  await page.locator('input[type="search"]').fill(name)
  await page.locator('form.resource-search').evaluate((element: HTMLFormElement) => element.requestSubmit())
  const rows = page.locator('.el-table__body tr:visible').filter({ hasText: name })
  await expect(rows).toHaveCount(2)
  for (const row of await rows.all()) await row.getByRole('checkbox').check()
  await page.getByRole('button', { name: '批量删除（2）', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toContainText(`${name}-1`)
  await expect(dialog.getByRole('button', { name: '确认删除 2 条', exact: true })).toBeDisabled()
  await dialog.getByLabel('删除原因', { exact: true }).fill('隔离环境验收：清理误建资料')
  await dialog.getByRole('checkbox').check()
  await page.screenshot({ path: info.outputPath('delete-confirm.png'), animations: 'disabled' })
  const pending = page.waitForResponse(response => response.request().method() === 'POST' && response.url().includes('/record-deletions/'))
  await dialog.getByRole('button', { name: '确认删除 2 条', exact: true }).click()
  expect((await pending).status()).toBe(200)
  await expect(dialog).toBeHidden()
  await expect(rows).toHaveCount(0)
  await page.getByRole('button', { name: '已删除记录', exact: true }).click()
  await expect(dialog).toContainText(`${name}-1`)
  await expect(dialog).toContainText('隔离环境验收：清理误建资料')
  await dialog.getByRole('button', { name: '查看删除时内容', exact: true }).first().click()
  await expect(dialog.locator('dl')).toContainText(name)
  await page.screenshot({ path: info.outputPath('deleted-history.png'), animations: 'disabled' })
  const history = await page.request.get('/api/business/record-deletions/?resource=partners', { headers })
  expect(history.status()).toBe(200)
  expect((await history.json()).results.filter((record: { detail: { record: { id: number } } }) => ids.includes(record.detail.record.id))).toHaveLength(2)

  const username = `deletion_finance_${suffix}`, password = 'Deletion-Test-Only-2026'
  const created = await page.request.post('/api/auth/users/', {
    headers: { ...headers, 'Idempotency-Key': crypto.randomUUID() }, data: { username, password, display_name: '删除权限验收', role: 'finance' },
  })
  expect(created.status(), await created.text()).toBe(201)
  await page.evaluate(() => localStorage.clear())
  await login(page, username, password)
  await page.goto('/erp/finance?section=entries')
  await expect(page.locator('h1')).toContainText('收付款')
  await expect(page.getByRole('button', { name: /批量删除|已删除记录/ })).toHaveCount(0)
  const financeToken = await page.evaluate(() => localStorage.getItem('access_token'))
  const denied = await page.request.post('/api/business/record-deletions/', {
    headers: { Authorization: `Bearer ${financeToken}`, 'Idempotency-Key': crypto.randomUUID() },
    data: { resource: 'partners', ids, reason: '越权应拒绝' },
  })
  expect(denied.status()).toBe(403)
})

test('BOM独立列表及销售附件支持删除和已删除记录', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const headers = { Authorization: `Bearer ${token}` }
  const suffix = `${Date.now()}-${info.project.name}`
  const get = async (path: string) => {
    const response = await page.request.get(`/api/${path}`, { headers })
    expect(response.status(), await response.text()).toBe(200)
    return response.json()
  }
  const post = async (path: string, data: object) => {
    const response = await page.request.post(`/api/business/${path}`, { headers: { ...headers, 'Idempotency-Key': crypto.randomUUID() }, data })
    expect(response.ok(), await response.text()).toBeTruthy()
    return response.json()
  }
  const me = await get('auth/me/')
  const partner = await post('partners/', { name: `删除独立列表${suffix}`, kind: 'customer' })
  const project = await post('projects/', { name: `BOM删除${suffix}`, customer: partner.id, manager: me.id })
  const item = await post('items/', { code: `DEL-${suffix}`, name: `删除物料${suffix}`, specification: '测试', unit: '件' })
  const demand = await get(`business/projects/${project.id}/demand/`)
  await post(`projects/${project.id}/revise-bom/`, { expected_revision: demand.revision, lines: [
    { item: item.id, assembly_unit: 'A单元', quantity: '2', change_note: '首次录入' },
    { item: item.id, assembly_unit: 'B单元', quantity: '3', change_note: '首次录入' },
  ] })
  await page.goto(`/erp/projects/${project.id}?tab=bom`)
  const bom = page.getByRole('region', { name: 'BOM 缺料需求', exact: true })
  await expect(bom).toBeVisible()
  const rows = bom.locator('.el-table__body tr:visible')
  await expect(rows).toHaveCount(2)
  for (const row of await rows.all()) await row.getByRole('checkbox').check()
  await bom.getByRole('button', { name: '批量删除（2）', exact: true }).click()
  let dialog = page.getByRole('dialog', { name: '确认删除 2 条BOM明细', exact: true })
  await dialog.getByLabel('删除原因').fill('误建两条用料')
  await dialog.getByRole('checkbox').check()
  await dialog.getByRole('button', { name: '确认删除 2 条', exact: true }).click()
  await expect(dialog).toBeHidden()
  await expect(bom).toContainText('尚未维护 BOM')
  expect((await get(`business/projects/${project.id}/demand/`)).lines).toHaveLength(0)
  await bom.getByRole('button', { name: '更多BOM操作', exact: true }).click()
  await page.getByRole('menuitem', { name: '已删除记录', exact: true }).click()
  dialog = page.getByRole('dialog', { name: 'BOM明细 · 已删除记录', exact: true })
  await expect(dialog.locator('article')).toHaveCount(2)
  await page.screenshot({ path: info.outputPath('bom-deleted-history.png'), animations: 'disabled' })
  await page.keyboard.press('Escape')
  await expect(dialog).toBeHidden()

  const sale = await post('sales/', { name: `附件删除${suffix}`, customer: partner.id, manager: me.id })
  const uploaded = await page.request.post('/api/business/documents/', {
    headers: { ...headers, 'Idempotency-Key': crypto.randomUUID() }, multipart: {
      sale: String(sale.id), category: 'other', file: { name: `误传${suffix}.txt`, mimeType: 'text/plain', buffer: Buffer.from('隔离测试资料') },
    },
  })
  expect(uploaded.status(), await uploaded.text()).toBe(201)
  await page.goto('/erp/sales')
  await page.locator('input[type="search"]').fill(`附件删除${suffix}`)
  await page.locator('form.resource-search').evaluate((element: HTMLFormElement) => element.requestSubmit())
  const saleRow = page.locator('.el-table__body tr:visible').filter({ hasText: `附件删除${suffix}` })
  await openRowAction(page, saleRow, '附件')
  const attachments = page.getByRole('dialog').filter({ has: page.getByRole('button', { name: '上传附件', exact: true }) })
  await expect(attachments).toContainText(`误传${suffix}.txt`)
  await attachments.getByRole('button', { name: '删除', exact: true }).click()
  dialog = page.getByRole('dialog', { name: '确认删除 1 条附件', exact: true })
  await dialog.getByLabel('删除原因').fill('附件误传验收')
  await dialog.getByRole('checkbox').check()
  await dialog.getByRole('button', { name: '确认删除 1 条', exact: true }).click()
  await expect(dialog).toBeHidden()
  await expect(attachments).not.toContainText(`误传${suffix}.txt`)
  await attachments.getByRole('button', { name: '已删除记录', exact: true }).click()
  dialog = page.getByRole('dialog', { name: '附件 · 已删除记录', exact: true })
  await expect(dialog.locator('article')).toHaveCount(1)
  await expect(dialog).toContainText('附件误传验收')
  await page.screenshot({ path: info.outputPath('attachment-deleted-history.png'), animations: 'disabled' })
})

// 跨页勾选、全选筛选结果按选择组件分别覆盖一次：BOM 明细（本条，前端筛选）、基础物料（列表）、销售附件（弹窗，限当前单据）。
// 同为列表的采购草稿与物料走同一组件和同一删除接口，不再重复；单次上限与大批量由 test_deletions 覆盖。
test('BOM按筛选跨页全选标准件并一次删除，保留筛选外明细', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const headers = { Authorization: 'Bearer ' + token }
  const suffix = Date.now() + '-' + info.project.name
  const post = async (path: string, data: object) => {
    const response = await page.request.post('/api/business/' + path, { headers: { ...headers, 'Idempotency-Key': crypto.randomUUID() }, data })
    expect(response.ok(), await response.text()).toBeTruthy()
    return response.json()
  }
  const me = await (await page.request.get('/api/auth/me/', { headers })).json()
  const customer = await post('partners/', { name: '跨页BOM客户' + suffix, kind: 'customer' })
  const project = await post('projects/', { name: '跨页BOM验收' + suffix, customer: customer.id, manager: me.id })
  const item = await post('items/', { code: 'STD-' + suffix, name: '跨页删除标准物料', specification: '验收' + suffix, unit: '件', part_type: 'standard' })
  const other = await post('items/', { code: 'CUSTOM-' + suffix, name: '应保留的非标物料', specification: '验收' + suffix, unit: '件', part_type: 'custom' })
  const demandUrl = '/api/business/projects/' + project.id + '/demand/'
  const before = await (await page.request.get(demandUrl, { headers })).json()
  await post('projects/' + project.id + '/revise-bom/', { expected_revision: before.revision, lines: [
    ...Array.from({ length: 21 }, (_, i) => ({ item: item.id, assembly_unit: '单元' + (i + 1), quantity: '1', change_note: '隔离批量删除验收' })),
    { item: other.id, assembly_unit: '保留单元', quantity: '1', change_note: '筛选外应保留' },
  ] })
  await page.goto('/erp/projects/' + project.id + '?tab=bom')
  const bom = page.getByRole('region', { name: 'BOM 缺料需求', exact: true })
  await bom.getByLabel('每页显示条目').selectOption('10')
  await bom.getByRole('checkbox', { name: '选择本页BOM明细', exact: true }).check()
  await expect(bom.getByLabel('BOM批量选择')).toContainText('已选 10 项')
  await goToListPage(bom, 2)
  await bom.getByRole('checkbox', { name: '选择本页BOM明细', exact: true }).check()
  await expect(bom.getByLabel('BOM批量选择')).toContainText('已选 20 项')
  // 手机上次级筛选收在「筛选 ▾」里，先展开。
  const filterToggle = bom.getByRole('button', { name: /^筛选( · \d+)? [▾▴]$/ })
  if (await filterToggle.isVisible()) await filterToggle.click()
  await bom.getByLabel('筛选类别').selectOption('standard')
  await expect(bom.getByLabel('BOM批量选择')).toContainText('已选 0 项')
  await bom.getByRole('button', { name: '全选筛选结果（21项，跨页）', exact: true }).click()
  await expect(bom.getByRole('button', { name: '批量删除（21）', exact: true })).toBeEnabled()
  await page.screenshot({ path: info.outputPath('bom-select-filtered.png'), animations: 'disabled' })
  await bom.getByRole('button', { name: '批量删除（21）', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '确认删除 21 条BOM明细', exact: true })
  await expect(dialog.locator('.deletion-records li')).toHaveCount(21)
  await expect(dialog).not.toContainText('应保留的非标物料')
  await dialog.getByLabel('删除原因').fill('隔离验收：批量清理筛选出的标准件BOM')
  await dialog.getByRole('checkbox').check()
  await page.screenshot({ path: info.outputPath('bom-confirm-filtered.png'), animations: 'disabled' })
  const started = Date.now()
  const pending = page.waitForResponse(response => response.request().method() === 'POST' && response.url().includes('/record-deletions/'))
  await dialog.getByRole('button', { name: '确认删除 21 条', exact: true }).click()
  expect((await pending).status()).toBe(200)
  await info.attach('批量删除耗时', { body: Buffer.from((Date.now() - started) + ' ms'), contentType: 'text/plain' })
  await expect(dialog).toBeHidden()
  const after = await (await page.request.get(demandUrl, { headers })).json()
  expect(after.lines).toHaveLength(1)
  expect(after.lines[0].item_name).toBe('应保留的非标物料')
  const history = await (await page.request.get('/api/business/record-deletions/?resource=bom&project=' + project.id, { headers })).json()
  expect(history.count).toBe(21)
})

test('基础物料跨页勾选与全选筛选结果后批量删除，保留未选物料', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const headers = { Authorization: 'Bearer ' + token }
  const suffix = Date.now() + '-' + info.project.name
  const name = '跨页物料' + suffix
  const create = async (index: number, title: string) => {
    const response = await page.request.post('/api/business/items/', {
      headers: { ...headers, 'Idempotency-Key': crypto.randomUUID() },
      data: { code: 'BATCH-' + suffix + '-' + index, name: title, specification: '隔离验收', unit: '件' },
    })
    expect(response.ok(), await response.text()).toBeTruthy()
    return response.json()
  }
  for (let i = 1; i <= 21; i++) await create(i, name + '-' + i)
  const kept = await create(22, '筛选外保留' + suffix)
  await page.goto('/erp/masterdata?section=items')
  await page.locator('input[type="search"]').fill(name)
  await page.locator('form.resource-search').evaluate((element: HTMLFormElement) => element.requestSubmit())
  await page.getByLabel('每页显示条目').selectOption('10')
  await page.getByRole('checkbox', { name: '选择本页物料', exact: true }).check()
  await expect(page.getByLabel('物料批量选择')).toContainText('已选 10 项')
  await goToListPage(page, 2)
  await expect(page.getByRole('checkbox', { name: '选择本页物料', exact: true })).not.toBeChecked()
  await page.getByRole('checkbox', { name: '选择本页物料', exact: true }).check()
  await expect(page.getByLabel('物料批量选择')).toContainText('已选 20 项')
  await page.getByRole('button', { name: '全选筛选结果（21项，跨页）', exact: true }).click()
  await page.getByRole('button', { name: '批量删除（21）', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '确认删除 21 条物料', exact: true })
  await expect(dialog.locator('.deletion-records li')).toHaveCount(21)
  await dialog.getByLabel('删除原因').fill('隔离验收：跨页删除21项未使用物料')
  await dialog.getByRole('checkbox').check()
  await page.screenshot({ path: info.outputPath('items-confirm-21.png'), animations: 'disabled' })
  const pending = page.waitForResponse(response => response.request().method() === 'POST' && response.url().includes('/record-deletions/'))
  await dialog.getByRole('button', { name: '确认删除 21 条', exact: true }).click()
  expect((await pending).status()).toBe(200)
  await expect(dialog).toBeHidden()
  await expect(page.getByLabel('物料批量选择')).toContainText('已选 0 项')
  const remaining = await page.request.get('/api/business/items/?search=' + encodeURIComponent(name), { headers })
  expect((await remaining.json()).count).toBe(0)
  expect((await page.request.get('/api/business/items/' + kept.id + '/', { headers })).status()).toBe(200)
})

test('销售附件弹窗跨页全选21个文件，仅删除当前单据的附件', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const headers = { Authorization: 'Bearer ' + token }
  const suffix = Date.now() + '-' + info.project.name
  const post = async (path: string, data: object) => {
    const response = await page.request.post('/api/business/' + path, { headers: { ...headers, 'Idempotency-Key': crypto.randomUUID() }, data })
    expect(response.ok(), await response.text()).toBeTruthy()
    return response.json()
  }
  const me = await (await page.request.get('/api/auth/me/', { headers })).json()
  const customer = await post('partners/', { name: '附件客户' + suffix, kind: 'customer' })
  const sale = await post('sales/', { name: '跨页附件验收' + suffix, customer: customer.id, manager: me.id })
  const other = await post('sales/', { name: '附件范围外' + suffix, customer: customer.id, manager: me.id })
  for (let i = 0; i < 22; i++) {
    const response = await page.request.post('/api/business/documents/', {
      headers: { ...headers, 'Idempotency-Key': crypto.randomUUID() },
      multipart: { sale: String(i < 21 ? sale.id : other.id), category: 'other',
        file: { name: '隔离测试文件' + i + '.txt', mimeType: 'text/plain', buffer: Buffer.from('只用于附件跨页删除验收') } },
    })
    expect(response.status(), await response.text()).toBe(201)
  }
  await page.goto('/erp/sales')
  await page.locator('input[type="search"]').fill('跨页附件验收' + suffix)
  await page.locator('form.resource-search').evaluate((element: HTMLFormElement) => element.requestSubmit())
  const row = page.locator('.el-table__body tr:visible').filter({ hasText: '跨页附件验收' + suffix })
  await openRowAction(page, row, '附件')
  const attachments = page.getByRole('dialog', { name: /^销售附件 · / })
  await attachments.getByLabel('每页显示条目').selectOption('10')
  const allPage = attachments.getByRole('checkbox', { name: '选择本页附件', exact: true })
  await allPage.check()
  await goToListPage(attachments, 2)
  await expect(allPage).not.toBeChecked()
  await allPage.check()
  await expect(attachments.getByLabel('附件批量选择')).toContainText('已选 20 项')
  await attachments.getByRole('button', { name: '全选筛选结果（21项，跨页）', exact: true }).click()
  await attachments.getByRole('button', { name: '批量删除（21）', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '确认删除 21 条附件', exact: true })
  await expect(dialog.locator('.deletion-records li')).toHaveCount(21)
  await dialog.getByLabel('删除原因').fill('隔离验收：批量清理当前销售单误传文件')
  await dialog.getByRole('checkbox').check()
  await page.screenshot({ path: info.outputPath('attachment-delete-21.png'), animations: 'disabled' })
  const pending = page.waitForResponse(response => response.request().method() === 'POST' && response.url().includes('/record-deletions/'))
  await dialog.getByRole('button', { name: '确认删除 21 条', exact: true }).click()
  expect((await pending).status()).toBe(200)
  await expect(dialog).toBeHidden()
  await expect(attachments.getByLabel('附件批量选择')).toContainText('已选 0 项')
  expect((await (await page.request.get('/api/business/documents/?sale=' + sale.id, { headers })).json()).count).toBe(0)
  expect((await (await page.request.get('/api/business/documents/?sale=' + other.id, { headers })).json()).count).toBe(1)
})

test('批量删除一次列出全部被拦记录可去掉后删其余，有历史单据的往来单位停用归档并可恢复', async ({ page }, info) => {
  test.skip(info.project.name === 'mobile', '同一删除确认框，桌面端验证一次即可')
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const suffix = Date.now() + '-' + info.project.name
  const me = await api(page, 'auth/me/')
  const partner = async (label: string) => (await api(page, 'business/partners/', { name: `${label}${suffix}`, kind: 'customer' }, 201))
  const [unused, quoting, history] = [await partner('未使用'), await partner('报价中'), await partner('有历史')]
  const sale = await api(page, 'business/sales/', { name: '报价' + suffix, customer: quoting.id, manager: me.id }, 201)
  const project = await api(page, 'business/projects/', { name: '已取消项目' + suffix, customer: history.id, manager: me.id }, 201)
  await api(page, `business/projects/${project.id}/cancel/`, { reason: '客户取消' })
  const saleCode = (await api(page, `business/sales/${sale.id}/`)).code

  await page.goto('/erp/masterdata?section=partners')
  const panel = await searchList(page, '客户与供应商', String(suffix))
  await panel.getByRole('button', { name: '全选筛选结果（3项，跨页）', exact: true }).click()
  await panel.getByRole('button', { name: '批量删除（3）', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '确认删除 3 条客户与供应商', exact: true })
  await expect(dialog).toContainText('停用并移出列表')
  await dialog.getByLabel('删除原因', { exact: true }).fill('隔离验收：清理往来单位')
  await dialog.getByRole('checkbox').check()
  const stopExpecting = expectHttpError(page, '/api/business/record-deletions/', 409)
  await dialog.getByRole('button', { name: '确认删除 3 条', exact: true }).click()
  // 被拦的只有仍在报价的客户；原因写明是哪张销售单，其余两条可以继续删除。
  const blocked = dialog.getByRole('region', { name: '不能删除的记录', exact: true })
  await expect(blocked).toContainText('1 条不能删除，其余 2 条可以删除')
  await expect(blocked).toContainText('报价中' + suffix)
  await expect(blocked).toContainText(saleCode)
  await page.screenshot({ path: info.outputPath('deletion-blocked-list.png'), animations: 'disabled' })
  stopExpecting()
  await dialog.getByRole('button', { name: '去掉这 1 条，只删其余 2 条', exact: true }).click()
  const remaining = page.getByRole('dialog', { name: '确认删除 2 条客户与供应商', exact: true })
  await expect(remaining.locator('.deletion-records li')).toHaveCount(2)
  await expect(remaining.getByLabel('删除原因', { exact: true })).toHaveValue('隔离验收：清理往来单位')
  await submitDialog(page, 'business/record-deletions/', 200, remaining)
  await expect(panel.getByRole('row').filter({ hasText: '报价中' + suffix })).toHaveCount(1)
  await expect(panel.getByRole('row').filter({ hasText: '未使用' + suffix })).toHaveCount(0)
  await expect(panel.getByRole('row').filter({ hasText: '有历史' + suffix })).toHaveCount(0)

  // 从未使用的直接删除；已有历史项目的只是停用并移出列表，可在已删除记录中恢复，恢复后仍停用。
  const removed = await api(page, 'business/record-deletions/?resource=partners&page_size=100')
  const modes = Object.fromEntries(removed.results.map((row: { detail: { mode: string; record: { id: number } } }) => [row.detail.record.id, row.detail.mode]))
  expect(modes[unused.id]).toBe('soft')
  expect(modes[history.id]).toBe('disable')
  await page.getByRole('button', { name: '已删除记录', exact: true }).click()
  const records = page.getByRole('dialog', { name: '客户与供应商 · 已删除记录', exact: true })
  const retired = records.locator('.deletion-history').filter({ hasText: '有历史' + suffix })
  await expect(retired).toContainText('处理方式：已停用并移出列表，编码和历史单据保留')
  await expect(records.locator('.deletion-history').filter({ hasText: '未使用' + suffix }).getByRole('button', { name: '恢复到列表', exact: true })).toHaveCount(0)
  await retired.getByRole('button', { name: '恢复到列表', exact: true }).click()
  await retired.getByLabel('恢复原因', { exact: true }).fill('隔离验收：仍有往来')
  await page.screenshot({ path: info.outputPath('deletion-restore-masterdata.png'), animations: 'disabled' })
  const restored = page.waitForResponse(response => response.url().endsWith('/record-deletions/restore/') && response.request().method() === 'POST')
  await retired.getByRole('button', { name: '确认恢复', exact: true }).click()
  expect((await restored).status()).toBe(200)
  await expect(retired).toContainText('已恢复')
  expect((await api(page, `business/partners/${history.id}/`)).is_active).toBe(false)
})

test('删除已取消的项目时销售单和款项随项目一并移出列表，客户随后可停用归档', async ({ page }, info) => {
  test.skip(info.project.name === 'mobile', '同一删除确认框，桌面端验证一次即可')
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const suffix = Date.now() + '-' + info.project.name
  const me = await api(page, 'auth/me/')
  const customer = await api(page, 'business/partners/', { name: '连带客户' + suffix, kind: 'customer' }, 201)
  const sale = await api(page, 'business/sales/', { name: '连带删除' + suffix, customer: customer.id, manager: me.id }, 201)
  await api(page, `business/sales/${sale.id}/quote/`, { amount: '1000.00', reason: '双方确认方案' })
  const signed = await api(page, `business/sales/${sale.id}/sign/`, { date: businessDate(), milestones: [{ title: '合同款' + suffix, amount: '1000.00', due_date: businessDate() }] })
  const listed = async (resource: string) => (await api(page, `business/${resource}/?search=${encodeURIComponent(String(suffix))}&page_size=100`)).results.length

  await page.goto('/erp/projects')
  const panel = await searchList(page, '项目列表', String(suffix))
  const row = panel.getByRole('row').filter({ hasText: '连带删除' + suffix })
  // 执行中的项目先拦住，并写明是哪张销售单、下一步做什么。
  await row.getByRole('button', { name: '删除', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '确认删除 1 条项目列表', exact: true })
  await expect(dialog).toContainText('销售单、采购单、任务、工时和款项随项目一并移出列表')
  await dialog.getByLabel('删除原因', { exact: true }).fill('隔离验收：清理已取消项目')
  await dialog.getByRole('checkbox').check()
  const stopExpecting = expectHttpError(page, '/api/business/record-deletions/', 409)
  await dialog.getByRole('button', { name: '确认删除 1 条', exact: true }).click()
  await expect(dialog.getByRole('alert').first()).toContainText('请先在项目页取消项目或完成结项')
  stopExpecting()
  await api(page, `business/projects/${signed.project}/cancel/`, { reason: '客户取消' })
  await submitDialog(page, 'business/record-deletions/', 200, dialog)
  await expect(page.locator('.el-message--success')).toContainText('随项目一并移出列表：销售单 1、款项 1')
  await expect(row).toHaveCount(0)
  // 不必再到销售、收付款列表各删一遍；原始记录都还在，只是移入各自的已删除记录。
  expect(await listed('sales')).toBe(0)
  expect(await listed('entries')).toBe(0)
  const removedSales = await api(page, 'business/record-deletions/?resource=sales&project=' + signed.project)
  expect(removedSales.results[0].detail.via.resource).toBe('projects')
  expect((await api(page, `business/sales/${sale.id}/`)).status).toBe('signed')
  const retired = await api(page, 'business/record-deletions/', { resource: 'partners', ids: [customer.id], reason: '隔离验收：客户不再往来' })
  expect(retired.records[0].mode).toBe('disable')
})
