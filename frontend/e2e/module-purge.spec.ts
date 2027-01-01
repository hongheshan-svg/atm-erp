import { randomUUID } from 'node:crypto'
import { supplierDetails, approveApi, businessDate, expect, expectHttpError, login, test } from './fixtures'

test('管理员强制清空模块数据支持级联预览、密码拦截、清零复验与审计留痕', async ({ page }, info) => {
  const adminPassword = process.env.E2E_ADMIN_PASSWORD!
  const stamp = String(Date.now()).slice(-6)
  await login(page, 'admin', adminPassword)
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const post = async (url: string, data: Record<string, unknown>, authToken = token) => {
    const res = await page.request.post(url, {
      headers: { Authorization: `Bearer ${authToken}`, 'Idempotency-Key': randomUUID() },
      data,
    })
    expect(res.ok(), `${url} -> ${res.status()} ${await res.text()}`).toBeTruthy()
    return res.json()
  }

  // 1) 造一条采购→收货→应付的业务链（采购员提单、管理员审批，符合分离审批规则），验证级联预览与真实物理清零
  const me = await (await page.request.get('/api/auth/me/', { headers: { Authorization: `Bearer ${token}` } })).json()
  const buyerName = `purgebuyer${stamp}`
  const buyerPass = 'Purge-Buyer-QA-2026!'
  await post('/api/auth/users/', { username: buyerName, display_name: '清空验证采购', roles: ['standard_purchaser'], password: buyerPass })
  const buyerLogin = await page.request.post('/api/auth/login/', { data: { username: buyerName, password: buyerPass } })
  expect(buyerLogin.ok()).toBeTruthy()
  const buyerToken = (await buyerLogin.json()).access as string
  // 顺带核对非管理员无法访问清空接口
  expect((await page.request.get('/api/business/module-purge/', { headers: { Authorization: `Bearer ${buyerToken}` } })).status()).toBe(403)

  const customer = await post('/api/business/partners/', { name: `清空客户${stamp}`, kind: 'customer', contact: '张', phone: '13800001111', address: '上海' })
  const supplier = await post('/api/business/partners/', { ...supplierDetails, name: `清空供方${stamp}`, kind: 'supplier', contact: '李', phone: '13800002222', address: '苏州' })
  const item = await post('/api/business/items/', { name: `清空物料${stamp}`, part_type: 'standard', product_category: '21', specification: 'S-1', unit: '件' })
  const today = businessDate()
  const project = await post('/api/business/projects/', { name: `清空项目${stamp}`, customer: customer.id, manager: me.id, members: [me.id], equipment_quantity: 1, warranty_months: 12, due_date: today })
  const po = await post('/api/business/purchases/', {
    project: project.id,
    supplier: supplier.id,
    due_date: today,
    lines: [{ item: item.id, quantity: '2', unit_price: '100' }],
  }, buyerToken)
  await post(`/api/business/purchases/${po.id}/submit/`, {}, buyerToken)
  await approveApi(page, `business/purchases/${po.id}/approve/`, { reason: '批准采购' })
  const poDetail = await (await page.request.get(`/api/business/purchases/${po.id}/`, { headers: { Authorization: `Bearer ${token}` } })).json()
  await post(`/api/business/purchases/${po.id}/receive/`, { received_date: today, lines: [{ line: poDetail.lines[0].id, quantity: '2' }] })

  // 2) 进入「设置 → 管理员初始化」，勾选「采购」确认自动级联「库存」「收付款」
  await page.goto('/erp/settings?section=initialization')
  const section = page.getByRole('region', { name: '强制清空模块数据', exact: true })
  await expect(section).toBeVisible()
  const purchaseCard = section.locator('.module-purge-card[data-module="purchases"]')
  // 计数是「10 条」时也含「0 条」，按计数元素整段比对，确认有待清空的数据。
  await expect(purchaseCard.locator('.module-purge-count')).not.toHaveText('0 条')
  await purchaseCard.locator('input[type="checkbox"]').check()
  const preview = section.locator('.module-purge-preview')
  await expect(preview).toContainText('自动级联下游模块：库存、收付款')
  await page.screenshot({ path: info.outputPath('module-purge-preview.png'), fullPage: true, animations: 'disabled' })

  // 3) 打开高危确认弹窗：错误密码拦截，正确密码执行成功
  await section.getByRole('button', { name: /预览并确认清空/ }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog).toBeVisible()
  await dialog.locator('#module-purge-reason').fill(`E2E 强制清空验证 ${stamp}`)
  await dialog.locator('#module-purge-confirm-text').fill('确认清空')
  await dialog.locator('#module-purge-password').fill('Wrong-Password-000')
  await dialog.locator('.module-purge-ack input[type="checkbox"]').check()
  await page.screenshot({ path: info.outputPath('module-purge-dialog.png'), animations: 'disabled' })
  expectHttpError(page, '/api/business/module-purge/', 400)
  await dialog.getByRole('button', { name: '确认强制清空', exact: true }).click()
  await expect(dialog).toContainText('管理员密码不正确')

  await dialog.locator('#module-purge-password').fill(adminPassword)
  const purged = page.waitForResponse(r => r.url().endsWith('/api/business/module-purge/') && r.request().method() === 'POST')
  await dialog.getByRole('button', { name: '确认强制清空', exact: true }).click()
  expect((await purged).status()).toBe(200)
  await expect(dialog).not.toBeVisible()
  await expect(section).toContainText('已完成强制清空')
  await expect(purchaseCard.locator('.module-purge-count')).toHaveText('0 条')
  await expect(section.locator('.module-purge-card[data-module="inventory"] .module-purge-count')).toHaveText('0 条')
  await expect(section.locator('.module-purge-card[data-module="finance"] .module-purge-count')).toHaveText('0 条')
  // 上游项目与基础资料保持不变
  await expect(section.locator('.module-purge-card[data-module="projects"] .module-purge-count')).not.toHaveText('0 条')

  // 4) 核对操作审计日志永久留痕
  await section.getByRole('link', { name: '查看操作审计记录', exact: true }).click()
  const auditPanel = page.getByRole('region', { name: '操作审计', exact: true })
  await expect(auditPanel).toContainText('业务模块 · 强制清空')
  await expect(auditPanel).toContainText(`E2E 强制清空验证 ${stamp}`)
})
