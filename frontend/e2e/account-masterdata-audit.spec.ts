import { searchRemote } from './remote-select-helpers'
import { supplierDetails, fillSupplierDetails, test, expect, login, loginThroughForm, expectHttpError, openRowAction, submitDialog, searchList, cancelEditing, type Page, type Locator } from './fixtures'

const dialog = (page: Page) => page.getByRole('dialog')
const row = (page: Page, text: string) => page.locator('.el-table__body tr:visible').filter({ hasText: text }).first()
async function api(page: Page) {
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const headers = { Authorization: `Bearer ${token}` }
  return {
    get: async (path: string) => {
      const response = await page.request.get(`/api/${path}`, { headers })
      expect(response.status(), await response.text()).toBe(200)
      return response.json()
    },
    post: async (path: string, data: object) => {
      const response = await page.request.post(`/api/${path}`, { headers: { ...headers, 'Idempotency-Key': crypto.randomUUID() }, data })
      expect(response.status(), await response.text()).toBeLessThan(300)
      return response.json()
    },
  }
}
async function edit(page: Page, target: Locator) {
  await openRowAction(page, target, '编辑')
  await expect(dialog(page)).toBeVisible()
}
// 经登录表单提交并核对被拒（401）；登录限流时由 loginThroughForm 等待后重新提交。
async function rejectedLogin(page: Page, username: string, password: string) {
  await loginThroughForm(page, username, password, 401)
  await expect(page).toHaveURL(/\/erp\/login$/)
  expect(await page.evaluate(() => localStorage.getItem('access_token'))).toBeNull()
}

for (const role of ['hr_admin', 'finance']) {
  test(`${role} 建立和维护服务供应商，不能切到客户或新建物料`, async ({ page }, info) => {
    await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
    const admin = await api(page)
    const username = 'service_' + role + Date.now()
    const password = 'Supplier-e2e-only-2026'
    await admin.post('auth/users/', { username, display_name: username, roles: [role], password })
    await login(page, username, password)
    await page.goto('/erp/masterdata?section=partners')
    const title = role === 'finance' ? '客户与供应商' : '供应商资料'
    const panel = page.getByRole('region', { name: title, exact: true })
    await expect(panel).toBeVisible()
    if (role === 'hr_admin') await expect(page.getByRole('tab', { name: '物料', exact: true })).toHaveCount(0)
    await expect(page.getByRole('button', { name: '新增物料' })).toHaveCount(0)
    await page.getByRole('button', { name: '新增往来单位', exact: true }).click()
    const kind = dialog(page).getByLabel('类型', { exact: true })
    await expect(kind).toHaveValue('supplier')
    await expect(kind.locator('option:not([value=""])')).toHaveCount(1)
    const name = (role === 'finance' ? '审计机构' : '培训机构') + Date.now()
    await dialog(page).getByLabel('单位名称', { exact: true }).fill(name)
    await fillSupplierDetails(dialog(page))
    await page.screenshot({ path: info.outputPath(role + '-supplier.png'), animations: 'disabled' })
    const created = await submitDialog(page, '/api/business/partners/', 201)
    await searchList(page, title, name)
    await edit(page, row(page, name))
    await dialog(page).getByLabel('联系人', { exact: true }).fill('机构对接人')
    await submitDialog(page, `/api/business/partners/${created.id}/`, 200)
    const client = await api(page)
    expect(await client.get(`business/partners/${created.id}/`)).toMatchObject({ kind: 'supplier', contact: '机构对接人' })
    await page.getByRole('button', { name: '批量补齐供应商资料' }).click()
    const supplement = page.getByRole('dialog', { name: '批量补齐供应商资料' })
    const record = await client.get('business/partners/' + created.id + '/')
    const headers = '往来单位编码,往来单位,电话,邮箱,税号'
    const conflicting = [record.code, name, '', 'changed@example.com', ''].join(',')
    await supplement.getByLabel('上传供应商补齐文件').setInputFiles({
      name: 'partners.csv', mimeType: 'text/csv', buffer: Buffer.from([headers, conflicting].join('\n')),
    })
    await expect(supplement).toContainText('邮箱与已有资料冲突')
    await expect(supplement.getByRole('button', { name: '确认补齐' })).toBeDisabled()
    await supplement.getByRole('button', { name: '取消' }).click()
    const schema = await client.get('business/partners/import-schema/')
    expect(schema.columns.find((column: { key: string }) => column.key === 'kind').options).toEqual(['供应商'])
    const search = await client.get('business/search/?q=' + encodeURIComponent(name))
    expect(search.groups).toContainEqual(expect.objectContaining({
      key: 'partners', items: [expect.objectContaining({ id: created.id, title: name })],
    }))
  })
}

test('往来单位账期随客户和供应商类型切换并正确保存', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const admin = await api(page), suffix = `${Date.now()}-${info.project.name}`
  await page.goto('/erp/masterdata?section=partners')
  await page.getByRole('button', { name: '新增往来单位', exact: true }).click()
  const kind = dialog(page).getByLabel('类型', { exact: true })
  const term = dialog(page).getByLabel('供应商默认采购账期', { exact: true })
  const days = dialog(page).getByLabel('自定义月结天数（0～365）', { exact: true })
  await expect(term).toHaveCount(0)
  await dialog(page).getByLabel('单位名称', { exact: true }).fill(`客户账期验收${suffix}`)
  await kind.selectOption('supplier')
  await term.selectOption('custom')
  await days.fill('错误天数')
  await kind.selectOption('customer')
  await expect(term).toHaveCount(0)
  await expect(days).toHaveCount(0)
  await page.screenshot({ path: info.outputPath('customer-payment-fields.png'), animations: 'disabled' })
  const customer = await submitDialog(page, '/api/business/partners/', 201)
  expect(await admin.get(`business/partners/${customer.id}/`)).toMatchObject({ kind: 'customer', payment_term: 'manual', payment_days: 0 })
  await edit(page, row(page, `客户账期验收${suffix}`))
  await expect(term).toHaveCount(0)
  await expect(days).toHaveCount(0)
  await cancelEditing(dialog(page))

  await page.getByRole('button', { name: '新增往来单位', exact: true }).click()
  await dialog(page).getByLabel('单位名称', { exact: true }).fill(`供应商账期验收${suffix}`)
  await kind.selectOption('supplier')
  await term.selectOption('custom')
  await days.fill('45')
  await kind.selectOption('customer')
  await expect(term).toHaveCount(0)
  await kind.selectOption('both')
  await fillSupplierDetails(dialog(page))
  await expect(term).toHaveValue('custom')
  await expect(days).toHaveValue('45')
  await page.screenshot({ path: info.outputPath('supplier-payment-fields.png'), animations: 'disabled' })
  const supplier = await submitDialog(page, '/api/business/partners/', 201)
  expect(await admin.get(`business/partners/${supplier.id}/`)).toMatchObject({ kind: 'both', payment_term: 'custom', payment_days: 45 })
  await edit(page, row(page, `供应商账期验收${suffix}`))
  await expect(term).toHaveValue('custom')
  await kind.selectOption('customer')
  await expect(term).toHaveCount(0)
  await expect(days).toHaveCount(0)
  await submitDialog(page, `/api/business/partners/${supplier.id}/`, 200)
  expect(await admin.get(`business/partners/${supplier.id}/`)).toMatchObject({ kind: 'customer', payment_term: 'manual', payment_days: 0 })
})

test('管理员从用户表单新增并停用专用账号，停用账号不能登录', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const admin = await api(page), username = `disabled_audit_${Date.now()}`
  const password = 'Disabled-user-audit-2026-only'
  await page.goto('/erp/settings?section=users')
  await page.getByRole('button', { name: '新增用户', exact: true }).click()
  await dialog(page).getByLabel('用户名', { exact: true }).fill(username)
  await dialog(page).getByLabel('姓名', { exact: true }).fill('停用账号专项验收')
  await dialog(page).getByLabel('密码', { exact: true }).fill(password)
  await dialog(page).getByLabel('启用', { exact: true }).check()
  const created = await submitDialog(page, '/api/auth/users/', 201)
  expect(await admin.get(`auth/users/${created.id}/`)).toMatchObject({ username, roles: ['member'], is_active: true })
  await searchList(page, '用户管理', username)
  await edit(page, row(page, username))
  await dialog(page).getByLabel('启用', { exact: true }).uncheck()
  await submitDialog(page, `/api/auth/users/${created.id}/`, 200)
  expect(await admin.get(`auth/users/${created.id}/`)).toMatchObject({ id: created.id, username, is_active: false })
  await expect(row(page, username)).toContainText('停用')
  await page.screenshot({ path: info.outputPath('disabled-user.png'), fullPage: true, animations: 'disabled' })
  await rejectedLogin(page, username, password)
})

test('专用成员修改本人密码后退出，旧密码失效而新密码正常登录', async ({ page }, info) => {
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const admin = await api(page), username = `password_audit_${Date.now()}`
  const oldPassword = 'Old-password-audit-2026-only', newPassword = 'New-password-audit-2026-only'
  const account = await admin.post('auth/users/', { username, display_name: '本人改密专项验收', roles: ['member'], password: oldPassword })
  await login(page, username, oldPassword)
  await page.goto('/erp/settings?section=account')
  await page.getByRole('button', { name: '修改密码', exact: true }).click()
  await dialog(page).getByLabel('原密码', { exact: true }).fill(oldPassword)
  await dialog(page).getByLabel('新密码', { exact: true }).fill(newPassword)
  await submitDialog(page, '/api/auth/password/', 200)
  await expect(page).toHaveURL(/\/erp\/login$/)
  expect(await page.evaluate(() => localStorage.getItem('access_token'))).toBeNull()
  await rejectedLogin(page, username, oldPassword)
  await login(page, username, newPassword)
  const current = await api(page)
  expect(await current.get('auth/me/')).toMatchObject({ id: account.id, username, roles: ['member'] })
  await page.goto('/erp/settings?section=account')
  await expect(page.getByRole('heading', { name: '我的账户', exact: true })).toBeVisible()
  await page.screenshot({ path: info.outputPath('password-changed.png'), fullPage: true, animations: 'disabled' })
})

test('物料和往来单位编辑停用后退出新单选项，原采购关联继续可查', async ({ page }, info) => {
  test.setTimeout(120000)
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const admin = await api(page), suffix = `${Date.now()}-${info.project.name}`
  const me = await admin.get('auth/me/')
  const partner = await admin.post('business/partners/', { ...supplierDetails, name: `停用前单位${suffix}`, kind: 'both', contact: '旧联系人' })
  const material = await admin.post('business/items/', { code: `INACTIVE-${suffix}`, name: `停用前物料${suffix}`, unit: '件', specification: '旧规格' })
  const project = await admin.post('business/projects/', { name: `资料停用验收${suffix}`, customer: partner.id, manager: me.id })
  const day = new Date().toLocaleDateString('sv-SE')
  const purchase = await admin.post('business/purchases/', { project: project.id, supplier: partner.id, due_date: day, lines: [{ item: material.id, quantity: '1', unit_price: '10' }] })
  const oldOrder = await admin.get(`business/purchases/${purchase.id}/`)

  await page.goto('/erp/masterdata?section=items')
  await searchList(page, '物料', `INACTIVE-${suffix}`)
  await edit(page, row(page, `INACTIVE-${suffix}`))
  await dialog(page).getByLabel('物料名称', { exact: true }).fill(`停用后物料${suffix}`)
  // 物料已被采购使用：改写规格会改变原采购的含义，服务端拒绝并在表单内说明，整次修改都不保存。
  await dialog(page).getByLabel('规格', { exact: true }).fill('已核对的新规格')
  const stopExpected = expectHttpError(page, `/api/business/items/${material.id}/`, 400)
  const rejected = page.waitForResponse(response => response.request().method() === 'PATCH' && new URL(response.url()).pathname === `/api/business/items/${material.id}/`)
  await dialog(page).locator('button[type="submit"]').click()
  expect((await rejected).status()).toBe(400)
  await expect(dialog(page)).toContainText('不能改写已有的规格')
  stopExpected()
  expect(await admin.get(`business/items/${material.id}/`)).toMatchObject({ name: `停用前物料${suffix}`, specification: '旧规格', is_active: true })
  await dialog(page).getByLabel('规格', { exact: true }).fill('旧规格')
  await dialog(page).getByLabel('启用', { exact: true }).uncheck()
  await submitDialog(page, `/api/business/items/${material.id}/`, 200)
  expect(await admin.get(`business/items/${material.id}/`)).toMatchObject({ id: material.id, code: `INACTIVE-${suffix}`, name: `停用后物料${suffix}`, specification: '旧规格', is_active: false })
  await expect(row(page, `INACTIVE-${suffix}`)).toContainText('停用')

  await page.goto('/erp/masterdata?section=partners')
  await searchList(page, '客户与供应商', `停用前单位${suffix}`)
  await edit(page, row(page, `停用前单位${suffix}`))
  await dialog(page).getByLabel('单位名称', { exact: true }).fill(`停用后单位${suffix}`)
  await dialog(page).getByLabel('联系人', { exact: true }).fill('核对后联系人')
  await dialog(page).getByLabel('启用', { exact: true }).uncheck()
  await submitDialog(page, `/api/business/partners/${partner.id}/`, 200)
  expect(await admin.get(`business/partners/${partner.id}/`)).toMatchObject({ id: partner.id, name: `停用后单位${suffix}`, contact: '核对后联系人', is_active: false })

  await page.goto('/erp/purchases')
  await page.getByRole('button', { name: '新建采购', exact: true }).click()
  for (const [label, resource, name] of [
    ['供应商', 'partners', `停用后单位${suffix}`, partner.id],
    ['物料', 'items', `停用后物料${suffix}`, material.id],
  ] as const) {
    const control = dialog(page).locator('.remote-select').filter({ has: page.getByRole('combobox', { name: label, exact: true }) })
    const pending = page.waitForResponse(response => {
      const url = new URL(response.url())
      return url.pathname === `/api/business/${resource}/` && url.searchParams.get('search') === name
    })
    await searchRemote(control.getByRole('combobox', { name: label, exact: true }), name)
    const response = await pending
    expect(response.status()).toBe(200)
    expect(new URL(response.url()).searchParams.get('is_active')).toBe('true')
    expect((await response.json()).count).toBe(0)
    await expect(control.getByRole('option')).toHaveCount(0)
    await expect(control.getByRole('status')).toHaveText('无匹配结果')
  }
  await cancelEditing(dialog(page))
  await page.goto(`/erp/purchases?resource=purchases&focus=${purchase.id}`)
  await expect(dialog(page).getByRole('heading', { name: '查看明细', exact: true })).toBeVisible()
  // 手机端只读明细按行显示成卡片列表，桌面是表格。
  const line = info.project.name === 'mobile'
    ? dialog(page).getByRole('list', { name: '采购明细', exact: true }).getByText(`停用后物料${suffix}`, { exact: true })
    : dialog(page).getByRole('cell', { name: `停用后物料${suffix}` })
  await expect(line).toBeVisible()
  const preserved = await admin.get(`business/purchases/${purchase.id}/`)
  expect(preserved).toMatchObject({ id: purchase.id, code: oldOrder.code, supplier: partner.id, status: 'draft' })
  expect(preserved.lines[0]).toMatchObject({ id: oldOrder.lines[0].id, item: material.id, quantity: '1.000', unit_price: '10.00' })
  await page.screenshot({ path: info.outputPath('inactive-masterdata-original-purchase.png'), fullPage: true, animations: 'disabled' })
})
