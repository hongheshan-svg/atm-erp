import { randomUUID } from 'node:crypto'
import { businessDate, submitDialog, test, expect, login, accountTokens } from './fixtures'

test('人力行政企微考勤导入、假期额度自动查询、三段式自动算薪与个人工资条闭环', async ({ page, browser }, info) => {
  test.setTimeout(180000)
  const stamp = String(Date.now()).slice(-6)
  const userPass = 'Hr-Role-Audit-2026'
  const currentMonth = businessDate(0).slice(0, 7)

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
  const gmUser = `hrgm_${stamp}`
  await post('/api/auth/users/', { username: hrUser, display_name: `人事${stamp}`, roles: ['hr_admin'], password: userPass })
  const empAccount = await post('/api/auth/users/', { username: empUser, display_name: `员工${stamp}`, roles: ['member'], password: userPass })
  await post('/api/auth/users/', { username: finUser, display_name: `财务${stamp}`, roles: ['finance'], password: userPass })
  await post('/api/auth/users/', { username: gmUser, display_name: `总经理${stamp}`, roles: ['general_manager'], password: userPass })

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

  // 1) 人事行政登录：验证纯人事行政菜单隔离、维护年假与期初调休、导入企微月度考勤并核销锁账
  const hr = await openSession(hrUser)
  try {
    await hr.page.goto('/erp/workbench')
    const hrNav = hr.page.getByRole('navigation', { name: '主导航', includeHidden: true })
    await expect(hrNav.getByRole('link', { includeHidden: true }).first()).toBeAttached()
    const hrNavTexts = await hrNav.getByRole('link', { includeHidden: true }).evaluateAll(nodes => nodes.map(n => n.textContent?.trim()))
    expect(hrNavTexts).toEqual(['工作台', '收件目录', '人力行政', '基础资料', '设置'])

    // 设置员工当年年假（10 天）与期初调休（16 小时）
    await hr.page.goto('/erp/hr?section=quotas')
    const quotaPanel = hr.page.getByRole('region', { name: '假期额度', exact: true })
    await quotaPanel.getByLabel('搜索员工假期额度', { exact: true }).fill(empUser)
    await expect(quotaPanel).toContainText(`员工${stamp}`)
    await quotaPanel.getByRole('button', { name: '设置年假', exact: true }).first().click()
    const annDlg = hr.page.getByRole('dialog')
    await annDlg.getByLabel('当年年假额度（天）', { exact: true }).fill('10.0')
    await submitDialog(hr.page, 'business/hr-quotas/annual/', 200, annDlg)

    await quotaPanel.getByRole('button', { name: '调休调账', exact: true }).first().click()
    const compDlg = hr.page.getByRole('dialog')
    await compDlg.getByLabel('调整小时数（正数）', { exact: true }).fill('16.0')
    await compDlg.getByLabel('调账原因', { exact: true }).fill('结转历史调休余额')
    await submitDialog(hr.page, 'business/hr-quotas/comp-off-adjust/', 200, compDlg)
    await expect(quotaPanel).toContainText('16.0 小时')
    await hr.page.screenshot({ path: info.outputPath('hr-quotas.png'), fullPage: true, animations: 'disabled' })

    // 导入企业微信月度考勤 CSV（含缺卡 1 次、年假 2 天、事假 1 天、调休 0.5 天、出差 3 天、工作日加班 4h、休息日加班 2.5h、加班转调休 8h）
    await hr.page.goto('/erp/hr?section=attendance')
    const attPanel = hr.page.getByRole('region', { name: '企微考勤核对', exact: true })
    await attPanel.getByRole('button', { name: '导入企微考勤', exact: true }).click()
    const impDlg = hr.page.getByRole('dialog')
    const csvBody = [
      '系统账号,员工姓名,部门,应出勤天数,实际出勤天数,迟到次数,迟到时长(分钟),早退次数,早退时长(分钟),缺卡次数,旷工天数,年假(天),事假(天),病假(天),调休(天),其他带薪假(天),出差(天),外出(天),工作日加班费(小时),休息日加班费(小时),节假日加班费(小时),加班转调休(小时),备注',
      `${empUser},员工${stamp},自动化研发部,20.0,16.5,1,10,0,0,1,0.0,2.0,1.0,0.0,0.5,0.0,3.0,0.0,4.0,2.5,0.0,8.0,企微终表`,
    ].join('\n')
    await impDlg.getByLabel('选择企微考勤文件', { exact: true }).setInputFiles({
      name: `企微月报-${currentMonth}.csv`,
      mimeType: 'text/csv',
      buffer: Buffer.from('\uFEFF' + csvBody, 'utf8'),
    })
    await impDlg.getByRole('button', { name: '解析预览', exact: true }).click()
    await expect(impDlg).toContainText('匹配成功 1 人')
    await expect(impDlg).toContainText('待核销差异 1 条')
    await impDlg.getByRole('button', { name: '确认导入', exact: true }).click()
    await expect(impDlg).toHaveCount(0)
    await expect(attPanel).toContainText(`员工${stamp}`)
    await expect(attPanel).toContainText('待人事核销')
    // 尚有待核销差异时不可锁账
    await expect(attPanel.getByRole('button', { name: '锁定本月考勤', exact: true })).toHaveCount(0)

    // 核销缺卡异常 -> 锁定当月考勤底表
    await attPanel.getByRole('button', { name: '核销调整', exact: true }).first().click()
    const resDlg = hr.page.getByRole('dialog')
    await resDlg.getByLabel('最终计扣缺卡次数', { exact: true }).fill('0')
    await resDlg.getByLabel('核销说明', { exact: true }).fill('已核实外勤补卡豁免')
    await submitDialog(hr.page)
    await expect(attPanel).toContainText('已核销确认')
    await attPanel.getByRole('button', { name: '锁定本月考勤', exact: true }).click()
    await submitDialog(hr.page, 'business/hr-attendance/lock/', 200)
    await expect(attPanel).toContainText('已锁定')
    await hr.page.screenshot({ path: info.outputPath('hr-attendance.png'), fullPage: true, animations: 'disabled' })

    // 配置员工薪资方案（基本 8000 + 岗位 2000 = 10000，应出勤 20 天 -> 日薪 500，加班时薪 50；出差 100/天，社保 800，公积金 500）
    await post('/api/business/hr-compensation/', {
      employee: empAccount.id,
      base_salary: '8000.00',
      position_allowance: '2000.00',
      fixed_allowance: '500.00',
      performance_base: '1000.00',
      travel_allowance_per_day: '100.00',
      sick_leave_deduction_rate: '40.00',
      late_deduction_per_time: '50.00',
      social_security_personal: '800.00',
      housing_fund_personal: '500.00',
      effective_date: businessDate(0),
    })

    // 人事生成月度工资表 -> 提交财务复核
    await hr.page.goto('/erp/hr?section=payroll')
    const payPanel = hr.page.getByRole('region', { name: '薪资核算', exact: true })
    await payPanel.getByRole('button', { name: '生成月度工资表', exact: true }).click()
    await submitDialog(hr.page, 'business/hr-payroll/generate/', 200)
    await expect(payPanel).toContainText(`员工${stamp}`)
    await expect(payPanel).toContainText('人事核算草稿')
    await payPanel.getByRole('button', { name: '提交财务复核', exact: true }).click()
    await submitDialog(hr.page, 'business/hr-payroll/submit/', 200)
    await expect(payPanel).toContainText('待财务复核')
  } finally {
    await hr.ctx.close()
  }

  // 2) 财务登录复核个税并确认提交审批
  const fin = await openSession(finUser)
  try {
    await fin.page.goto('/erp/hr?section=payroll')
    const payPanel = fin.page.getByRole('region', { name: '薪资核算', exact: true })
    await expect(payPanel).toContainText('待财务复核')
    await expect(payPanel.getByRole('button', { name: '导出税前申报表', exact: true })).toBeVisible()
    await payPanel.getByRole('button', { name: '填个税', exact: true }).first().click()
    const taxDlg = fin.page.getByRole('dialog')
    await taxDlg.getByLabel('当月个人所得税（元）', { exact: true }).fill('300.00')
    await submitDialog(fin.page)
    await expect(payPanel).toContainText('300.00')
    await fin.page.screenshot({ path: info.outputPath('hr-payroll.png'), fullPage: true, animations: 'disabled' })

    await payPanel.getByRole('button', { name: '财务复核确认', exact: true }).click()
    await submitDialog(fin.page, 'business/hr-payroll/finance-confirm/', 200)
    await expect(payPanel).toContainText('待批准发放')
  } finally {
    await fin.ctx.close()
  }

  // 3) 总经理批准并发放工资（纯管理员不再拥有业务审批权限）
  await page.goto('/erp/hr?section=payroll')
  const adminPay = page.getByRole('region', { name: '薪资核算', exact: true })
  await expect(adminPay).toContainText('待批准发放')
  await expect(adminPay.getByRole('button', { name: '批准并发放', exact: true })).toHaveCount(0)
  const gm = await openSession(gmUser)
  try {
    await gm.page.goto('/erp/hr?section=payroll')
    const gmPay = gm.page.getByRole('region', { name: '薪资核算', exact: true })
    await expect(gmPay).toContainText('待批准发放')
    await gmPay.getByRole('button', { name: '批准并发放', exact: true }).click()
    await submitDialog(gm.page, 'business/hr-payroll/approve-pay/', 200)
    await expect(gmPay).toContainText('已批准发放')
  } finally {
    await gm.ctx.close()
  }

  // 4) 普通员工登录：仅见「我的假期与工资条」，自动查到剩余年假 8.0 天、可用调休 20.0 小时、企微考勤与已发放工资条明细
  const emp = await openSession(empUser)
  try {
    await emp.page.goto('/erp/hr')
    const myPanel = emp.page.getByRole('region', { name: '我的假期与工资条', exact: true })
    await expect(myPanel).toBeVisible()
    await expect(emp.page.getByRole('tab', { name: '企微考勤核对', exact: true })).toHaveCount(0)
    await expect(emp.page.getByRole('tab', { name: '薪资核算', exact: true })).toHaveCount(0)
    await expect(myPanel).toContainText('8.0 天')
    await expect(myPanel).toContainText('20.0 小时')
    await expect(myPanel).toContainText(currentMonth)
    await myPanel.getByRole('button', { name: '查看明细', exact: true }).first().click()
    const slipDlg = emp.page.getByRole('dialog')
    await expect(slipDlg).toContainText('实发工资')
    await expect(slipDlg).toContainText('300.00')
    await emp.page.screenshot({ path: info.outputPath('hr-my-payslip.png'), fullPage: true, animations: 'disabled' })
    await slipDlg.getByRole('button', { name: '关闭', exact: true }).click()
  } finally {
    await emp.ctx.close()
  }
})
