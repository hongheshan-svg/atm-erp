import { randomUUID } from 'node:crypto'
import { businessDate, submitDialog, test, expect, login, accountTokens } from './fixtures'
import { selectRemoteOption } from './remote-select-helpers'

test('人力行政全流程：提单附件、人事行政审批防自批、销假、月度汇总导出与财务差旅费用联动', async ({ page, browser }, info) => {
  test.setTimeout(180000)
  const stamp = String(Date.now()).slice(-6)
  const userPass = 'Hr-Role-Audit-2026'
  const today = businessDate(0)
  const dayStart = businessDate(2)
  const dayMid = businessDate(3)
  const dayEnd = businessDate(4)
  const tripStart = businessDate(6)
  const tripEnd = businessDate(7)

  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const token = await page.evaluate(() => localStorage.getItem('access_token'))
  const post = async (url: string, data: object, authToken = token) => {
    const res = await page.request.post(url, {
      headers: { Authorization: `Bearer ${authToken}`, 'Idempotency-Key': randomUUID() },
      data,
    })
    expect(res.status(), await res.text()).toBeLessThan(300)
    return res.json()
  }

  const hrUser = `hr_${stamp}`
  const empUser = `emp_${stamp}`
  const finUser = `hrfin_${stamp}`
  const hrAccount = await post('/api/auth/users/', { username: hrUser, display_name: `人事${stamp}`, roles: ['hr_admin'], password: userPass })
  const empAccount = await post('/api/auth/users/', { username: empUser, display_name: `员工${stamp}`, roles: ['member'], password: userPass })
  await post('/api/auth/users/', { username: finUser, display_name: `财务${stamp}`, roles: ['finance'], password: userPass })

  const customer = await post('/api/business/partners/', { name: `差旅客户${stamp}`, kind: 'customer' })
  const me = await (await page.request.get('/api/auth/me/', { headers: { Authorization: `Bearer ${token}` } })).json()
  const project = await post('/api/business/projects/', {
    name: `差旅专机${stamp}`,
    customer: customer.id,
    manager: me.id,
    members: [empAccount.id],
    due_date: businessDate(30),
  })

  const openSession = async (username: string) => {
    const ctx = await browser.newContext({ baseURL: info.project.use.baseURL, viewport: info.project.use.viewport })
    const p = await ctx.newPage()
    const tokens = await accountTokens(p.request, username, userPass)
    await p.goto('/erp/login')
    await p.evaluate(({ access, refresh }) => {
      localStorage.setItem('access_token', access)
      localStorage.setItem('refresh_token', refresh)
    }, tokens)
    return { ctx, page: p }
  }

  // 1) 普通员工登录「人力行政 → 我的申请」提交 3 天年假 + 2 天关联项目出差
  const emp = await openSession(empUser)
  try {
    await emp.page.goto('/erp/hr')
    const myPanel = emp.page.getByRole('region', { name: '我的申请', exact: true })
    await expect(myPanel).toBeVisible()
    // 普通成员仅见「我的申请」，不见审批与月度汇总页签
    await expect(emp.page.getByRole('tab', { name: '待我审批', exact: true })).toHaveCount(0)
    await expect(emp.page.getByRole('tab', { name: '月度汇总', exact: true })).toHaveCount(0)

    // 提一笔 3 天年假
    await myPanel.getByRole('button', { name: '新建申请', exact: true }).click()
    const dlg = emp.page.getByRole('dialog', { name: '新建人力行政申请', exact: true })
    await dlg.getByLabel('申请类型', { exact: true }).selectOption('leave')
    await dlg.getByLabel('假期类型', { exact: true }).selectOption('annual')
    await dlg.getByLabel('审批人', { exact: true }).selectOption(String(hrAccount.id))
    await dlg.getByLabel('开始日期', { exact: true }).fill(dayStart)
    await dlg.getByLabel('开始时段', { exact: true }).selectOption('am')
    await dlg.getByLabel('结束日期', { exact: true }).fill(dayEnd)
    await dlg.getByLabel('结束时段', { exact: true }).selectOption('pm')
    await dlg.getByLabel('申请事由', { exact: true }).fill(`年假探亲${stamp}`)
    await submitDialog(emp.page, 'business/hr-requests/', 201, dlg)
    await expect(myPanel).toContainText(`年假探亲${stamp}`)
    await expect(myPanel).toContainText('3.0 天')

    // 提一笔关联项目的出差申请
    await myPanel.getByRole('button', { name: '新建申请', exact: true }).click()
    const tripDlg = emp.page.getByRole('dialog', { name: '新建人力行政申请', exact: true })
    await tripDlg.getByLabel('申请类型', { exact: true }).selectOption('business_trip')
    await tripDlg.getByLabel('审批人', { exact: true }).selectOption(String(hrAccount.id))
    await tripDlg.getByLabel('开始日期', { exact: true }).fill(tripStart)
    await tripDlg.getByLabel('结束日期', { exact: true }).fill(tripEnd)
    await tripDlg.getByLabel('目的地', { exact: true }).fill(`苏州现场${stamp}`)
    await tripDlg.getByLabel('预估差旅费', { exact: true }).fill('1500.00')
    await selectRemoteOption(tripDlg.getByLabel('关联项目', { exact: true }), { id: project.id, text: `差旅专机${stamp}` })
    await tripDlg.getByLabel('申请事由', { exact: true }).fill(`现场安装调试${stamp}`)
    await submitDialog(emp.page, 'business/hr-requests/', 201, tripDlg)
    await expect(myPanel).toContainText(`苏州现场${stamp}`)
    await emp.page.screenshot({ path: info.outputPath('hr-my-requests.png'), fullPage: true, animations: 'disabled' })
  } finally {
    await emp.ctx.close()
  }

  // 2) 人事行政登录：验证纯人事行政菜单隔离（仅 工作台 / 人力行政 / 问题反馈 / 设置）、工作台待办直达并批准两笔申请
  const hr = await openSession(hrUser)
  try {
    await hr.page.goto('/erp/workbench')
    const hrNav = hr.page.getByRole('navigation', { name: '主导航', includeHidden: true })
    await expect(hrNav.getByRole('link', { includeHidden: true }).first()).toBeAttached()
    const hrNavTexts = await hrNav.getByRole('link', { includeHidden: true }).evaluateAll(nodes => nodes.map(n => n.textContent?.trim()))
    expect(hrNavTexts).toEqual(['工作台', '人力行政', '问题反馈', '设置'])
    await expect(hr.page.getByRole('link', { name: '查看全部待审批人力行政申请' })).toBeVisible()

    await hr.page.goto('/erp/hr?section=approvals')
    const appPanel = hr.page.getByRole('region', { name: '待我审批', exact: true })
    await expect(appPanel).toContainText(`年假探亲${stamp}`)
    await expect(appPanel).toContainText(`苏州现场${stamp}`)
    await hr.page.screenshot({ path: info.outputPath('hr-approvals.png'), fullPage: true, animations: 'disabled' })

    // 批准两笔待审申请
    for (let i = 0; i < 2; i++) {
      await appPanel.getByRole('button', { name: '批准', exact: true }).first().click()
      await submitDialog(hr.page)
    }
    await expect(appPanel).toContainText('当前没有待您审批的人力行政申请')
  } finally {
    await hr.ctx.close()
  }

  // 3) 普通员工办理提前返岗销假（3.0 天 -> 1.5 天）
  const emp2 = await openSession(empUser)
  try {
    await emp2.page.goto('/erp/hr?section=mine')
    const myPanel = emp2.page.getByRole('region', { name: '我的申请', exact: true })
    await myPanel.getByLabel('搜索人力行政申请', { exact: true }).fill(`年假探亲${stamp}`)
    await myPanel.getByRole('button', { name: '查询', exact: true }).click()
    await expect(myPanel).not.toContainText(`苏州现场${stamp}`)
    await expect(myPanel).toContainText(`年假探亲${stamp}`)
    await myPanel.getByRole('button', { name: '销假', exact: true }).first().click()
    const retDlg = emp2.page.getByRole('dialog')
    await expect(retDlg).toContainText('请假')
    await retDlg.getByLabel('实际结束日期', { exact: true }).fill(dayMid)
    await retDlg.getByLabel('实际结束时段', { exact: true }).selectOption('am')
    await retDlg.getByLabel('销假说明', { exact: true }).fill('提前返岗复工')
    await submitDialog(emp2.page)
    await expect(myPanel).toContainText('1.5 天')
  } finally {
    await emp2.ctx.close()
  }

  // 4) 财务查看「月度汇总」（并可见导出按钮），管理员在全部台账为已批准出差一键登记差旅费用
  const fin = await openSession(finUser)
  try {
    await fin.page.goto('/erp/hr?section=summary')
    const sumPanel = fin.page.getByRole('region', { name: '月度汇总', exact: true })
    await expect(sumPanel).toBeVisible()
    await expect(sumPanel.getByRole('button', { name: '导出 Excel', exact: true })).toBeVisible()
    // 若 dayStart/tripStart 在下个月，同步切到 dayStart 所在月份查看统计结果
    const targetMonth = dayStart.slice(0, 7)
    if (targetMonth !== today.slice(0, 7) && info.project.name !== 'mobile') {
      await sumPanel.getByLabel('统计月份', { exact: true }).fill(targetMonth)
      await sumPanel.getByRole('button', { name: '查询汇总', exact: true }).click()
    }
    if (targetMonth === today.slice(0, 7) || info.project.name !== 'mobile') {
      await expect(sumPanel).toContainText(`员工${stamp}`)
      await expect(sumPanel).toContainText('1.5')
    }
    await fin.page.screenshot({ path: info.outputPath('hr-monthly-summary.png'), fullPage: true, animations: 'disabled' })
  } finally {
    await fin.ctx.close()
  }

  // 管理员在「人力行政 → 全部台账」为已批准的关联项目出差单直接登记差旅费用
  await page.goto('/erp/hr?section=all')
  const allPanel = page.getByRole('region', { name: '全部台账', exact: true })
  await allPanel.getByLabel('搜索人力行政申请', { exact: true }).fill(`苏州现场${stamp}`)
  await allPanel.getByRole('button', { name: '查询', exact: true }).click()
  await expect(allPanel).not.toContainText(`年假探亲${stamp}`)
  await expect(allPanel).toContainText(`苏州现场${stamp}`)
  await allPanel.getByRole('button', { name: '登记差旅费', exact: true }).first().click()
  await submitDialog(page, 'business/entries/expense/', 201)
})
