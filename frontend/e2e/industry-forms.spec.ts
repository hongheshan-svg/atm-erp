import { cancelEditing } from './fixtures'
import { selectRemoteOption } from './remote-select-helpers'
import { test, expect, login, authenticate, businessDate, submitDialog } from './fixtures'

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
