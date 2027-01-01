import { supplierDetails, test, expect, api, businessDate, login, openRowAction, submitDialog, type Page } from './fixtures'
import { selectRemoteOption } from './remote-select-helpers'

const dialog = (page: Page) => page.getByRole('dialog')

test('补录往年领料：领料日期改成过去，领料单、流水和打印页按填写的日期显示，更正走红冲', async ({ page }, info) => {
  const suffix = `${Date.now()}${info.project.name}`, opened = businessDate(-400), past = businessDate(-300)
  await login(page, 'admin', process.env.E2E_ADMIN_PASSWORD!)
  const admin = await api(page, 'auth/me/')
  const partner = await api(page, 'business/partners/', { ...supplierDetails, name: `补录往来${suffix}`, kind: 'both' }, 201)
  const project = await api(page, 'business/projects/', { name: `往年补录${suffix}`, customer: partner.id, manager: admin.id }, 201)
  const item = await api(page, 'business/items/', { name: `补录气缸${suffix}`, unit: '件' }, 201)
  const demand = await api(page, `business/projects/${project.id}/demand/`)
  await api(page, `business/projects/${project.id}/revise-bom/`, { expected_revision: demand.revision, lines: [{ item: item.id, quantity: '5' }] })
  await api(page, 'business/stocks/opening/', { item: item.id, location: '主仓', quantity: '5', unit_cost: '20', date: opened })
  const stock = (await api(page, `business/stocks/?item=${item.id}`)).results[0]

  await page.goto(`/erp/inventory?section=stocks&project=${project.id}&item=${item.id}`)
  const row = page.locator('.el-table__body tr:visible').filter({ hasText: item.name }).first()
  await openRowAction(page, row, '领料')
  await selectRemoteOption(dialog(page).getByLabel('项目', { exact: true }), { id: project.id })
  const date = dialog(page).getByLabel('领料日期', { exact: false })
  await expect(date).toHaveValue(businessDate())
  await date.fill(past)
  await date.press('Enter')
  await dialog(page).getByLabel('数量', { exact: true }).fill('2')
  await page.screenshot({ path: info.outputPath('issue-dialog.png'), fullPage: true })
  await submitDialog(page, 'business/stocks/issue/')

  const slips = (await api(page, `business/issue-slips/?project=${project.id}&date_from=${past}&date_to=${past}`)).results
  expect(slips).toHaveLength(1)
  await page.goto(`/erp/inventory?section=slips&project=${project.id}`)
  await expect(page.locator('.el-table__body tr:visible').filter({ hasText: slips[0].code }).first()).toContainText(past)
  await page.goto(`/erp/inventory?section=moves&project=${project.id}`)
  await expect(page.locator('.el-table__body tr:visible').filter({ hasText: '项目领料' }).first()).toContainText(past)
  await page.screenshot({ path: info.outputPath('moves.png'), fullPage: true })
  await page.goto(`/erp/inventory/issue-slips/${slips[0].id}`)
  await expect(page.getByText('领料日期')).toBeVisible()
  await expect(page.getByText(past)).toBeVisible()
  await page.screenshot({ path: info.outputPath('slip.png'), fullPage: true })
  expect(await api(page, `business/issue-slips/${slips[0].id}/reverse-check/`)).toMatchObject({ mode: 'red' })
  expect(Number((await api(page, `business/stocks/${stock.id}/`)).quantity)).toBe(3)
})
