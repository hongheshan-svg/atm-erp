import { api, cancelEditing, choose, choosePeople, openRowAction, searchList } from './fixtures'
import { selectRemoteOption } from './remote-select-helpers'
import { test, expect, login, authenticate, businessDate, submitDialog } from './fixtures'

test('内部研发无客户结项，售前项目由销售签约转正式', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const me = await api(page, 'auth/me/')
  const token = Date.now().toString()
  await page.goto('/erp/projects')
  await page.getByRole('button', { name: '新建项目', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await choose(page, '项目类型', '内部研发')
  await dialog.getByLabel('项目名称', { exact: true }).fill('视觉定位算法验证')
  await expect(dialog.getByLabel('设备数量', { exact: true })).toHaveCount(0)
  const internal = await submitDialog(page, 'business/projects/', 201)
  await page.goto(`/erp/projects/${internal.id}`)
  await expect(page.getByRole('tab', { name: '交付与售后' })).toHaveCount(0)
  const ready = page.getByRole('group', { name: '项目推进检查' })
  await expect(ready).toContainText('结项条件已满足')
  await expect(page.getByRole('button', { name: /设计阶段/ })).toBeVisible()
  await page.screenshot({ path: info.outputPath('research.png'), animations: 'disabled' })
  await ready.getByRole('button', { name: '结项', exact: true }).click()
  await dialog.getByLabel('研发评审结论', { exact: true }).fill('验证通过，成果归档')
  await submitDialog(page, `business/projects/${internal.id}/close/`, 200)
  expect(await api(page, `business/projects/${internal.id}/`)).toMatchObject({ customer: null, status: 'closed', project_type: 'research' })
  await page.goto('/erp/projects')
  const list = page.getByRole('region', { name: '项目列表', exact: true })
  await expect(list.getByRole('searchbox')).toBeVisible()
  const toggle = list.getByRole('button', { name: /^筛选/ })
  if (await toggle.isVisible()) await toggle.click()
  const filtered = page.waitForResponse(response => response.url().includes('/business/projects/?') && new URL(response.url()).searchParams.get('project_type') === 'research' && response.ok())
  await list.getByLabel('筛选项目类型').selectOption('research')
  await filtered
  await expect(list.locator('.el-loading-mask')).toHaveCount(0)
  if (await toggle.isVisible()) await toggle.click()
  await expect(list.locator('.el-table__body tr:visible').filter({ hasText: '视觉定位算法验证' }).first()).toContainText('内部研发')
  if (info.project.name === 'desktop') await expect(list.getByRole('columnheader', { name: '项目类型' })).toBeVisible()
  await page.screenshot({ path: info.outputPath('project-list.png'), animations: 'disabled' })
  const original = await api(page, 'business/projects/', { name: '视觉装配样机', manager: me.id, project_type: 'presale' }, 201)
  const project = await api(page, `business/projects/${original.id}/`)
  const customer = await api(page, 'business/partners/', { name: '演示客户' + token, kind: 'customer' }, 201)
  const sale = await api(page, 'business/sales/', { name: '视觉装配线' + token, customer: customer.id, manager: me.id, quote_amount: '12000' }, 201)
  await page.goto('/erp/sales')
  const panel = await searchList(page, '销售订单', token)
  await panel.getByRole('button', { name: '签约', exact: true }).click()
  await choose(page, '执行项目安排', '售前项目转正式')
  await selectRemoteOption(dialog.getByLabel('原售前项目', { exact: true }), { text: project.code, id: original.id })
  await expect(dialog.getByLabel('项目负责人', { exact: true })).toHaveCount(0)
  await dialog.getByLabel('收款到期日', { exact: true }).fill(businessDate())
  await dialog.getByLabel('执行项目安排', { exact: true }).evaluate(el => el.scrollIntoView({ block: 'center' }))
  await page.screenshot({ path: info.outputPath('convert.png'), animations: 'disabled' })
  const signed = await submitDialog(page, `business/sales/${sale.id}/sign/`, 200)
  expect(signed.project).toBe(original.id)
  expect(await api(page, `business/projects/${original.id}/`)).toMatchObject({ code: project.code, project_type: 'sales', customer: customer.id, has_sale: true })
})

test('设备需求提示、整数校验和多行输入适应桌面与移动端', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  // 自建客户：分片在全新安装上运行，不能依赖其他用例先建好往来单位。
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const customerName = `表单校验客户${Date.now()}`
  const created = await page.request.post('/api/business/partners/', {
    headers: { Authorization: `Bearer ${token}`, 'Idempotency-Key': crypto.randomUUID() },
    data: { name: customerName, kind: 'customer' },
  })
  expect(created.status(), await created.text()).toBe(201)
  const customer = await created.json()
  await page.goto('/erp/projects')
  await page.getByRole('button', { name: '新建项目', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '新建项目', exact: true })
  const requirements = dialog.getByLabel('需求说明', { exact: true })
  await expect(requirements).toHaveAttribute('placeholder', /节拍/)
  await expect(requirements).toHaveValue('')
  await expect(dialog.getByLabel('计划交期', { exact: true })).toHaveValue('')
  await requirements.fill('产品：电机转子\n节拍：待客户确认\n验收：连续运行测试')
  await expect(requirements).toHaveValue(/\n/)
  await dialog.getByLabel('项目名称', { exact: true }).fill('自动装配检测线 · 表单校验')
  await selectRemoteOption(dialog.getByLabel('客户', { exact: true }), { id: customer.id, text: customerName })
  const owner = dialog.getByLabel('负责人', { exact: true })
  const firstOwner = await owner.locator('option').nth(1).getAttribute('value')
  await owner.selectOption(firstOwner!)
  await page.screenshot({ path: info.outputPath('industry-project-form.png'), fullPage: true, animations: 'disabled' })
  await dialog.getByLabel('设备数量', { exact: true }).fill('1.5')
  let writes = 0
  page.on('request', request => { if (request.method() === 'POST' && request.url().endsWith('/api/business/projects/')) writes++ })
  await dialog.locator('button[type="submit"]').click()
  // 表单顶部另有「已签约销售自动生成项目」的提醒，这里只看填写问题汇总。
  await expect(dialog.getByRole('alert', { name: '填写问题汇总' })).toContainText('整数')
  expect(writes).toBe(0)
  await dialog.getByLabel('设备数量', { exact: true }).fill('1')
  await expect(dialog.getByRole('button', { name: '取消', exact: true })).toBeInViewport()
  await page.screenshot({ path: info.outputPath('industry-project-validation.png'), fullPage: true, animations: 'disabled' })
  await cancelEditing(dialog)
  expect(writes).toBe(0)
})

test('项目经理预关联报价，销售沿用原项目签约，项目提前启动和延期独立于合同', async ({ page, session }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const id = String(Date.now()), password = process.env.E2E_ADMIN_PASSWORD!
  const manager = await api(page, 'auth/users/', {
    username: 'pm' + id, display_name: '测试项目经理' + id, roles: ['manager'], password,
  }, 201)
  const owner = await api(page, 'auth/users/', {
    username: 'seller' + id, display_name: '测试销售' + id, roles: ['sales_manager'], password,
  }, 201)
  const customer = await api(page, 'business/partners/', { name: '测试客户' + id, kind: 'customer' }, 201)
  const pm = await session(manager.username, password)
  const seller = await session(owner.username, password)
  const name = '前期装配样机' + id
  const project = await api(page, 'business/projects/', {
    name, project_type: 'presale', manager: manager.id, members: [owner.id], kickoff_date: '2025-01-01', due_date: '2030-03-10',
  }, 201)
  const path = `business/projects/${project.id}/`
  const original = await api(page, path)
  const sale = await api(page, 'business/sales/', {
    name: '签约装配线' + id, customer: customer.id, manager: owner.id, quote_amount: '800', due_date: '2030-03-20',
  }, 201)
  const salePath = `business/sales/${sale.id}/`
  const quote = await api(page, salePath)
  await pm.goto('/erp/projects?section=projects')
  const row = pm.locator('.el-table__body tr:visible').filter({ hasText: name }).first()
  await openRowAction(pm, row, '关联待签销售单')
  const link = pm.getByRole('dialog', { name: '关联待签销售单', exact: true })
  await link.getByLabel('待签销售单号', { exact: true }).fill(quote.code)
  await link.getByLabel('原因 / 说明', { exact: true }).fill('已核对前期设计与报价')
  await pm.screenshot({ path: info.outputPath('link-sale.png'), animations: 'disabled' })
  await submitDialog(pm, path + 'pending-sale/', 200, link)
  expect(await api(page, salePath)).toMatchObject({ status: 'quoted', pending_project: project.id, updated_at: quote.updated_at })
  await seller.goto('/erp/sales')
  const panel = await searchList(seller, '销售订单', id)
  await panel.getByRole('button', { name: '签约', exact: true }).click()
  const sign = seller.getByRole('dialog', { name: '签约', exact: true })
  await expect(sign).toContainText(original.code)
  await expect(sign.getByLabel('执行项目安排')).toHaveCount(0)
  await sign.getByLabel('收款到期日', { exact: true }).fill(businessDate())
  await sign.getByText(/签约将沿用已关联售前项目/).first().scrollIntoViewIfNeeded()
  await seller.screenshot({ path: info.outputPath('sign-linked.png'), animations: 'disabled' })
  expect((await submitDialog(seller, salePath + 'sign/', 200, sign)).project).toBe(project.id)
  await pm.reload()
  await openRowAction(pm, pm.locator('.el-table__body tr:visible').filter({ hasText: '签约装配线' + id }).first(), '编辑项目')
  const edit = pm.getByRole('dialog', { name: '编辑项目', exact: true })
  await expect(edit).toContainText('2030-03-20')
  const plan = edit.getByLabel('计划交期', { exact: true })
  await expect(plan).toHaveValue('2030-03-10')
  await plan.fill('2030-04-01')
  await edit.getByLabel('原因 / 说明', { exact: true }).fill('现场调整')
  await pm.screenshot({ path: info.outputPath('plan.png'), animations: 'disabled' })
  await submitDialog(pm, path + 'edit/', 200, edit)
  expect(await api(pm, path)).toMatchObject({ code: original.code, kickoff_date: '2025-01-01', due_date: '2030-04-01', contract_due_date: '2030-03-20', project_type: 'sales' })
  expect(await api(seller, salePath)).toMatchObject({ due_date: '2030-03-20', status: 'signed', project: project.id })
})

test('签约后项目经理仅增补安装人员，不提交合同字段', async ({ page, session }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const me = await api(page, 'auth/me/')
  const suffix = String(Date.now()), password = 'Demo-Members-Only-2026'
  const manager = await api(page, 'auth/users/', {
    username: 'mgr' + suffix, display_name: '负责人' + suffix, roles: ['manager', 'purchase_manager'], password,
  }, 201)
  const person = '安装员' + suffix
  const installer = await api(page, 'auth/users/', {
    username: 'prod' + suffix, display_name: person, roles: ['production_manager'], password,
  }, 201)
  const customer = await api(page, 'business/partners/', { name: '测试客户' + suffix, kind: 'customer' }, 201)
  const name = '自动装配设备' + suffix
  const sale = await api(page, 'business/sales/', { name, customer: customer.id, manager: me.id }, 201)
  await api(page, `business/sales/${sale.id}/quote/`, { amount: '100' })
  const { project } = await api(page, `business/sales/${sale.id}/sign/`, {
    date: businessDate(), manager: manager.id, members: [me.id],
    milestones: [{ title: '合同款', amount: '100', due_date: businessDate() }],
  })
  const pm = await session(manager.username, password)
  await pm.goto('/erp/projects?section=projects')
  await openRowAction(pm, pm.locator('.el-table__body tr:visible').filter({ hasText: name }).first(), '编辑项目')
  const dialog = pm.getByRole('dialog', { name: '编辑项目', exact: true })
  await choosePeople(pm, dialog.getByLabel('项目成员', { exact: true }), [me.display_name, person])
  await dialog.getByLabel('原因 / 说明', { exact: true }).fill('安排安装')
  await pm.screenshot({ path: info.outputPath('project-members.png'), animations: 'disabled' })
  const path = `business/projects/${project}/edit/`
  const outgoing = pm.waitForRequest(r => r.method() === 'POST' && r.url().endsWith(path))
  await submitDialog(pm, path, 200, dialog)
  const body = (await outgoing).postDataJSON()
  expect(body).toEqual({ members: [me.id, installer.id], reason: '安排安装' })
  const updated = await api(pm, `business/projects/${project}/`)
  expect(updated.members).toEqual(expect.arrayContaining([me.id, installer.id]))
  expect(updated.name).toBe(name)
  expect(updated.due_date).toBeNull()
})

test('销售签单后项目经理可在原项目补填签约前的启动日期', async ({ page }, info) => {
  const password = process.env.E2E_ADMIN_PASSWORD!
  await login(page, 'admin', password)
  const api = await authenticate(page.request, 'admin', password)
  const me = await api.get('/api/auth/me/')
  const customer = await api.post('/api/business/partners/', { name: `提前设计客户${Date.now()}`, kind: 'customer' })
  const sale = await api.post('/api/business/sales/', { name: '提前设计设备', customer: customer.id, manager: me.id })
  await api.post(`/api/business/sales/${sale.id}/quote/`, { amount: '100' }, 200)
  const signed = businessDate()
  const kickoff = businessDate(-7)
  const { project } = await api.post(`/api/business/sales/${sale.id}/sign/`, {
    date: signed, manager: me.id, milestones: [{ title: '合同款', amount: '100', due_date: signed }],
  }, 200)
  await page.goto(`/erp/projects/${project}`)
  await page.getByRole('button', { name: '项目操作 ▾', exact: true }).click()
  await page.getByRole('menuitem', { name: '编辑项目', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '编辑项目', exact: true })
  await dialog.getByLabel('项目启动日期', { exact: true }).fill(kickoff)
  await dialog.getByLabel('原因 / 说明', { exact: true }).fill('补录方案设计实际启动日期')
  await submitDialog(page, `business/projects/${project}/edit/`, 200)
  await page.getByRole('button', { name: '展开项目概览', exact: true }).click()
  await expect(page.locator('.project-summary')).toContainText(kickoff)
  expect(await api.get(`/api/business/projects/${project}/`)).toMatchObject({ kickoff_date: kickoff, contract_date: signed })
  await page.screenshot({ path: info.outputPath('project-kickoff.png'), animations: 'disabled' })
})
