import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import StatementPrintPage from '../views/StatementPrintPage.vue'
import ElementPlus from 'element-plus'
import { download, read } from '../api'
import { user } from '../session'
import type { Command } from '../types'
import ActionDialog from './ActionDialog.vue'
import SupplierMonthly from './SupplierMonthly.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn(), all: vi.fn() }))
const PATH = '/business/reconciliations/supplier-monthly/'
const amounts = { opening: '0.00', received: '500.00', returned: '0.00', paid: '0.00', closing: '500.00', invoiced: '500.00', uninvoiced: '0.00' }
const row = (supplier: number, name: string, status: string, label: string, extra = {}) => ({
  supplier, kind: 'standard', kind_label: '标准件', supplier_name: name, supplier_code: `S${supplier}`, orders: 1, active: true, ...amounts,
  status, status_label: label, confirmed_by: status === 'pending' ? '' : '采购甲', confirmed_at: null, check_reason: '', checked_uninvoiced: status === 'pending' ? null : '0.00', check_hash: `h${supplier}`, ...extra,
})
const overview = { month: '2026-12', through: '2026-12-16', rows: [
  row(1, '甲供应商', 'pending', '未对账'), row(2, '乙供应商', 'confirmed', '已对账'), row(3, '丙供应商', 'changed', '对账后有变动'),
  row(4, '丁供应商', 'pending', '未对账', { active: false }),
] }
const mountPanel = () => mount(SupplierMonthly, { global: {
  plugins: [ElementPlus],
  stubs: { RouterLink: RouterLinkStub, RemoteSelect: true, ActionDialog: { props: ['command'], emits: ['saved', 'close'], template: '<div />' } },
} })
const button = (wrapper: ReturnType<typeof mountPanel>, text: string) => wrapper.findAll('button').filter(b => b.text() === text)

beforeEach(() => { vi.resetAllMocks(); vi.mocked(read).mockResolvedValue(overview) })
afterEach(() => { user.value = null; document.body.innerHTML = '' })

it('明细勾选跨项目多张采购单，按分核对，切换报告清空选择', async () => {
  user.value = { role: 'purchaser' }
  const detail = { supplier: 1, kind: 'standard', kind_label: '标准件', month: '2026-12', through: '2026-12-16',
    totals: amounts, statement: overview.rows[0], snapshot_hash: 'month-v1',
    rows: ['15600.10', '698.20', '50000.00'].map((value, i) => ({
      ...amounts, purchase: 40 + i, entry: 10 + i, project_name: '项目' + i, code: 'PO-' + i, received: value, closing: value,
    })) }
  vi.mocked(read).mockImplementation(async (path, params) => path === PATH ? (params as { supplier?: number }).supplier ? detail : overview : { name: '甲供应商' })
  const w = mountPanel()
  await flushPromises()
  await button(w, '查看明细')[0]!.trigger('click')
  await flushPromises()
  for (const i of [0, 1]) await w.get('[aria-label="选择 PO-' + i + '"]').setValue(true)
  expect(w.text()).toContain('已选 2 / 3 单')
  expect(w.text()).toContain('仅打印、导出和比对所选 2 单')
  expect(w.findAllComponents(RouterLinkStub).find(link => link.text() === '打印对账函')?.props('to')).toMatchObject({
    query: { supplier: '1', buy: 'standard', month: '2026-12', purchases: '40,41' },
  })
  for (const label of ['导出 Excel', '导出收退货明细 (Excel)', '导出 CSV']) {
    await button(w, label)[0]!.trigger('click')
    await flushPromises()
    const [, name, params] = vi.mocked(download).mock.calls.at(-1)!
    expect(name).toContain('所选2单')
    expect(params).toMatchObject({ supplier: 1, kind: 'standard', purchases: '40,41', file_format: label.endsWith('CSV') ? 'csv' : 'xlsx' })
    expect(params?.detail).toBe(label.includes('明细') ? 'true' : undefined)
  }
  await button(w, '对账所选 PO')[0]!.trigger('click')
  const cmd = w.getComponent(ActionDialog).props('command') as Command
  expect(cmd.notice?.text).toContain('16,298.30')
  expect(cmd.prepare!({})).toMatchObject({ purchases: [40, 41], expected_snapshot: 'month-v1' })
  await w.get('input[type=month]').setValue('2026-10')
  expect(w.text()).not.toContain('已选 2')
  expect(w.getComponent(ActionDialog).props('command')).toBeNull()
  w.unmount()
})

it('项目经理能勾选可见订单导出，清空恢复整月，不能办理采购对账或确认付款', async () => {
  user.value = { role: 'manager' }
  const detail = { supplier: 1, kind: 'standard', month: '2026-12', totals: amounts, statement: overview.rows[0],
    rows: [{ ...amounts, code: 'PO-7', purchase: 7 }] }
  vi.mocked(read).mockImplementation(async (path, params) => path === PATH ? params?.supplier ? detail : overview : { name: '甲供应商' })
  const w = mountPanel()
  await flushPromises()
  await button(w, '查看明细')[0]!.trigger('click')
  await flushPromises()
  await w.get('[aria-label="选择 PO-7"]').setValue(true)
  expect(button(w, '对账所选 PO')).toHaveLength(0)
  expect(button(w, '确认所选 PO')).toHaveLength(0)
  await button(w, '导出 Excel')[0]!.trigger('click')
  await flushPromises()
  expect(vi.mocked(download).mock.calls[0]![2]).toMatchObject({ purchases: '7' })
  await button(w, '清空选择')[0]!.trigger('click')
  await button(w, '导出 Excel')[0]!.trigger('click')
  await flushPromises()
  expect(vi.mocked(download).mock.calls[1]![2]).not.toHaveProperty('purchases')
  expect(w.text()).toContain('打印、导出和比对整月')
  w.unmount()
})

it('打印使用勾选范围，返回额外订单时阻止打印', async () => {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: StatementPrintPage }] })
  await router.push({ path: '/', query: { kind: 'supplier', supplier: '1', buy: 'standard', month: '2026-12', purchases: '40,41' } })
  const rows = [{ purchase: 40, code: 'P40' }, { purchase: 41, code: 'P41' }]
  vi.mocked(read).mockImplementation(async path => path === PATH ? { rows, totals: amounts } : { name: '甲供应商' })
  const w = mount(StatementPrintPage, { global: { plugins: [ElementPlus, router] } })
  await flushPromises()
  expect(read).toHaveBeenCalledWith(PATH, { supplier: '1', kind: 'standard', month: '2026-12', purchases: '40,41' })
  expect(w.get('article').text()).toContain('仅含所选 2 张采购单')
  expect(w.get('article').text()).toContain('P41')
  await router.replace({ path: '/', query: { ...router.currentRoute.value.query, purchases: '40' } })
  await flushPromises()
  expect(w.find('article').exists()).toBe(false)
  expect(w.text()).toContain('与勾选范围不一致')
  w.unmount()
})

it('不选供应商列出当月全部供应商，采购核对后完成对账', async () => {
  user.value = { id: 1, roles: ['purchaser'] }
  const wrapper = mountPanel()
  await flushPromises()
  expect(vi.mocked(read).mock.calls[0]![0]).toBe(PATH)
  expect(vi.mocked(read).mock.calls[0]![1]).not.toHaveProperty('supplier')
  expect(wrapper.text()).toContain('当月要对的账 3 份，已复核生效 1 份')
  expect(wrapper.text()).not.toContain('丁供应商')
  await wrapper.get('input[type=checkbox]').setValue(true)
  expect(wrapper.text()).toContain('丁供应商')
  await wrapper.get('select[aria-label="对账状态"]').setValue('changed')
  expect(wrapper.text()).toContain('丙供应商')
  expect(wrapper.text()).not.toContain('甲供应商')
  await wrapper.get('select[aria-label="对账状态"]').setValue('pending')

  await button(wrapper, '对账')[0]!.trigger('click')
  const dialog = wrapper.getComponent(ActionDialog), command = dialog.props('command') as Command
  expect(command.path).toBe(`${PATH}check/`)
  expect(command.notice?.text).toContain('请与供应商对账单核对')
  expect(command.fields[0]).toMatchObject({ key: 'reason', optional: true })
  expect(command.prepare!({ reason: '' })).toMatchObject({ supplier: 1, expected_snapshot: 'h1' })
  dialog.vm.$emit('saved', { id: 9, needs_pm_review: true })
  await flushPromises()
  expect(wrapper.text()).toContain('已提交采购经理复核')
  await button(wrapper, '导出 Excel')[0]!.trigger('click')
  expect(vi.mocked(download).mock.calls[0]![2]).not.toHaveProperty('supplier')
  wrapper.unmount()
})

it('先对账后开票：没收到发票也能对账，完成后提示应开票金额', async () => {
  user.value = { id: 2, roles: ['purchase_manager'] }
  const open = { invoiced: '300.00', uninvoiced: '200.00' }
  vi.mocked(read).mockResolvedValue({ ...overview, rows: [row(1, '甲供应商', 'pending', '未对账', open), row(2, '乙供应商', 'confirmed', '已对账', open), row(3, '丙供应商', 'confirmed', '已对账'), row(4, '丁供应商', 'confirmed', '已对账', { ...open, no_invoice: true })] })
  const wrapper = mountPanel()
  await flushPromises()
  expect(wrapper.text().match(/待供应商开票 200.00/g)).toHaveLength(1)
  expect(wrapper.text().match(/发票已齐/g)).toHaveLength(1)
  await button(wrapper, '对账')[0]!.trigger('click')
  const dialog = wrapper.getComponent(ActionDialog), command = dialog.props('command') as Command
  expect(command.notice?.type).toBe('info')
  expect(command.notice?.text).toContain('按 200.00 元开票')
  expect(command.fields[0]).toMatchObject({ key: 'reason', optional: true })
  dialog.vm.$emit('saved', { id: 9, linked: 1, to_invoice: '200.00' })
  await flushPromises()
  expect(wrapper.text()).toContain('已把先到的 1 张发票关联到采购单。请供应商按 200.00 元开票')
  wrapper.unmount()
})

it('按原 PO 汇总并登记一张发票，分配到原应付并排除同供应商的其他单', async () => {
  user.value = { id: 3, roles: ['finance'] }
  const po = { ...amounts, original_po: 'X-01', projects: ['P1', 'P2'], uninvoiced: '500.00' }
  const detail = { supplier: 1, totals: amounts, po_totals: [po],
    rows: ['200.00', '300.00', '50.00'].map((uninvoiced, i) => ({
      entry: i + 1, original_po: i === 2 ? 'X-02' : 'X-01', project_code: 'P' + (i + 1), code: 'C' + i, uninvoiced,
    })) }
  vi.mocked(read).mockImplementation(async (path, params) => path === PATH ? (params as { supplier?: number }).supplier ? detail : overview : { name: '甲供应商' })
  const wrapper = mountPanel()
  await flushPromises()
  await button(wrapper, '查看明细')[0]!.trigger('click')
  await flushPromises()
  await button(wrapper, '合并收票')[0]!.trigger('click')
  const cmd = wrapper.getComponent(ActionDialog).props('command') as Command
  expect(cmd.path).toBe('/business/invoices/')
  expect(cmd.prepare!(cmd.initial!)).toMatchObject({ direction: 'input', partner: 1, original_po: 'X-01',
    amount: '500.00', allocations: [{ entry: 1, amount: '200.00' }, { entry: 2, amount: '300.00' }] })
  wrapper.unmount()
})

it('财务不能代替采购对账，采购完成对账后才能确认付款', async () => {
  user.value = { id: 3, roles: ['finance'] }
  const detail = (status: string, extra = {}) => ({ supplier: 1, month: '2026-12', through: '2026-12-16', totals: amounts, snapshot_hash: 's',
    rows: [{ entry: 1, purchase: 1, code: 'PO-1', project_name: '项目', ...amounts }],
    statement: { status, status_label: '', confirmed_by: '', confirmed_at: null, check_reason: '', checked_uninvoiced: null, ...extra } })
  let current = detail('pending')
  vi.mocked(read).mockImplementation(async (path, params) => path === PATH ? (params as { supplier?: number }).supplier ? current : overview : { name: '甲供应商' })
  const wrapper = mountPanel()
  await flushPromises()
  for (const name of ['对账', '重新对账', '撤销']) expect(button(wrapper, name)).toHaveLength(0)
  const open = async () => { await button(wrapper, '查看明细')[0]!.trigger('click'); await flushPromises() }
  await open()
  expect(button(wrapper, '确认月度对账')).toHaveLength(0)
  expect(wrapper.text()).toContain('采购尚未完成本月对账')
  for (const [status, count] of [['changed', 0], ['confirmed', 1]] as const) {
    await button(wrapper, '← 返回当月全部供应商')[0]!.trigger('click')
    await flushPromises()
    current = detail(status, status === 'confirmed' ? { check_reason: '对账单 12 号' } : {})
    await open()
    expect(button(wrapper, '确认月度对账')).toHaveLength(count)
  }
  expect(wrapper.text()).toContain('对账金额已复核确认，发票已齐。 采购备注：对账单 12 号')
  wrapper.unmount()
})

it('采购员提交后待采购经理复核，采购经理可复核通过或退回，纯管理员不可对账或复核', async () => {
  const pendingRow = row(1, '甲供应商', 'pending_review', '待采购经理复核', { submitted_by: '采购甲', submitted_at: '2026-12-16T09:00:00Z' })
  vi.mocked(read).mockResolvedValue({ ...overview, rows: [pendingRow] })

  user.value = { id: 10, roles: ['admin'] }
  const adminW = mountPanel()
  await flushPromises()
  for (const label of ['对账', '复核通过', '退回', '撤销']) expect(button(adminW, label)).toHaveLength(0)
  adminW.unmount()

  user.value = { id: 2, roles: ['purchase_manager'] }
  const pmW = mountPanel()
  await flushPromises()
  expect(button(pmW, '复核通过')).toHaveLength(1)
  expect(button(pmW, '退回')).toHaveLength(1)
  await button(pmW, '复核通过')[0]!.trigger('click')
  const reviewCmd = pmW.getComponent(ActionDialog).props('command') as Command
  expect(reviewCmd.path).toBe(`${PATH}review/`)
  expect(reviewCmd.prepare!({ reason: '已核对无误' })).toMatchObject({ supplier: 1, kind: 'standard', expected_snapshot: 'h1', reason: '已核对无误' })
  await button(pmW, '退回')[0]!.trigger('click')
  const rejectCmd = pmW.getComponent(ActionDialog).props('command') as Command
  expect(rejectCmd.path).toBe(`${PATH}reject/`)
  expect(rejectCmd.prepare!({ reason: '差异未清' })).toMatchObject({ supplier: 1, kind: 'standard', reason: '差异未清' })
  pmW.unmount()

  vi.mocked(read).mockResolvedValue({ ...overview, rows: [{ ...pendingRow, can_review: false }] })
  const other = mountPanel()
  await flushPromises()
  expect(button(other, '复核通过')).toHaveLength(0)
  expect(button(other, '退回')).toHaveLength(0)
  other.unmount()
})

it('两类都供货的供应商按类别分开对账', async () => {
  user.value = { id: 1, roles: ['purchase_manager'] }
  const report = (kind: string, label: string) => ({ supplier: 1, kind, kind_label: label, kinds: [{ value: 'standard', label: '标准件' }, { value: 'custom', label: '非标件' }], month: '2026-12', through: '2026-12-16', totals: amounts, rows: [{ code: 'PO1', entry: 1, purchase: 1, ...amounts }], po_totals: [], paid_methods: [], statement: { status: 'pending', status_label: '未对账', check_hash: `h-${kind}` } })
  vi.mocked(read).mockImplementation(async (path, params) => {
    if (path !== PATH) return { name: '甲供应商' }
    const query = params as Record<string, unknown>
    if (!query.supplier) return { ...overview, rows: [row(1, '甲供应商', 'pending', '未对账'), row(1, '甲供应商', 'pending', '未对账', { kind: 'custom', kind_label: '非标件', check_hash: 'h1c' })] }
    return query.kind === 'custom' ? report('custom', '非标件') : report('standard', '标准件')
  })
  const wrapper = mountPanel()
  await flushPromises()
  const command = () => wrapper.getComponent(ActionDialog).props('command') as Command
  await button(wrapper, '对账')[1]!.trigger('click')
  expect(command().subject).toContain('非标件')
  expect(command().prepare!({ reason: '' })).toMatchObject({ supplier: 1, kind: 'custom', expected_snapshot: 'h1c' })
  await button(wrapper, '查看明细')[1]!.trigger('click')
  await flushPromises()
  expect(vi.mocked(read).mock.calls.filter(call => call[0] === PATH).at(-1)![1]).toMatchObject({ supplier: 1, kind: 'custom' })
  expect(wrapper.text()).toContain('当前报告：甲供应商 · 非标件')
  await button(wrapper, '标准件')[0]!.trigger('click')
  await flushPromises()
  await button(wrapper, '对账')[0]!.trigger('click')
  expect(command().prepare!({ reason: '' })).toMatchObject({ kind: 'standard', expected_snapshot: 'h-standard' })
  wrapper.unmount()
})

it('无新往来的前期已对账供应商显示沿用说明且不显示撤销；筛选未对账时提示隐藏的无往来待处理项', async () => {
  user.value = { id: 2, roles: ['purchase_manager'] }
  vi.mocked(read).mockResolvedValue({
    month: '2026-12',
    through: '2026-12-31',
    rows: [
      row(1, '当月已对账供应商', 'confirmed', '已对账'),
      row(2, '广东博亿精科', 'confirmed', '已对账', { active: false, carried_from: '2026-03', reviewed_by: '刘敏', confirmed_at: '2026-12-29T05:36:00Z' }),
      row(3, '补录待对账供应商', 'pending', '未对账', { active: false }),
    ],
  })
  const wrapper = mountPanel()
  await flushPromises()
  // 复选框标明无往来项中有 1 份待处理。
  expect(wrapper.text()).toContain('显示当月无往来、仍有余额的 2 份（其中 1 份待处理）')

  // 筛选「未对账」时，提示隐藏的无往来项中有 1 份符合，并提供一键「展开查看」。
  await wrapper.get('select[aria-label="对账状态"]').setValue('pending')
  expect(wrapper.text()).toContain('当前隐藏的「当月无往来、仍有余额」中有 1 份符合当前状态筛选')
  await button(wrapper, '展开查看')[0]!.trigger('click')
  expect(wrapper.text()).toContain('补录待对账供应商')

  // 切回「全部」后，沿用 2026-03 的供应商显示沿用说明，且不显示「撤销」按钮。
  await wrapper.get('select[aria-label="对账状态"]').setValue('')
  expect(wrapper.text()).toContain('沿用 2026-03 已复核对账（本月无新发生）')
  expect(button(wrapper, '撤销')).toHaveLength(1)
  wrapper.unmount()
})

it('确认供应商月度对账时自动按上期结余带出期末余额，整月与勾选单据均无需手动输入', async () => {
  user.value = { id: 3, roles: ['finance'] }
  const detail = {
    supplier: 1,
    kind: 'standard',
    kind_label: '标准件',
    month: '2026-04',
    through: '2026-04-30',
    snapshot_hash: 'snap-04',
    totals: { opening: '10000.00', received: '20000.00', returned: '1000.00', paid: '2000.00', closing: '27000.00', invoiced: '27000.00', uninvoiced: '0.00' },
    statement: { status: 'confirmed', status_label: '已对账', confirmed_by: '采购经理', confirmed_at: '2026-04-30T10:00:00Z', checked_purchases: [11, 12] },
    rows: [
      { entry: 1, purchase: 11, code: 'PO260301705', project_name: '项目甲', opening: '10000.00', received: '12000.00', returned: '0.00', paid: '2000.00', closing: '20000.00', invoiced: '20000.00', uninvoiced: '0.00' },
      { entry: 2, purchase: 12, code: 'PO260301706', project_name: '项目乙', opening: '0.00', received: '8000.00', returned: '1000.00', paid: '0.00', closing: '7000.00', invoiced: '7000.00', uninvoiced: '0.00' },
    ],
  }
  vi.mocked(read).mockImplementation(async (path, params) =>
    path === PATH ? (params as { supplier?: number }).supplier ? detail : overview : { name: '深圳国特自动化科技有限公司' },
  )
  const wrapper = mountPanel()
  await flushPromises()
  await wrapper.get('input[type=month]').setValue('2026-04')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  await button(wrapper, '查看明细')[0]!.trigger('click')
  await flushPromises()

  // 1) 整月确认：自动带出期末余额 27000.00，并展示「期初 + 收货 - 退货 - 净付款 = 期末」算式。
  await button(wrapper, '确认月度对账')[0]!.trigger('click')
  const fullCmd = wrapper.getComponent(ActionDialog).props('command') as Command
  expect(fullCmd.initial?.counterparty_balance).toBe('27000.00')
  expect(fullCmd.fields.find(f => f.key === 'counterparty_balance')?.initial).toBe('27000.00')
  expect(fullCmd.notice?.text).toContain('上期结余（期初）10,000.00')
  expect(fullCmd.notice?.text).toContain('期末余额 27,000.00 元')
  expect(fullCmd.prepare!(fullCmd.initial!)).toMatchObject({
    supplier: 1,
    kind: 'standard',
    month: '2026-04',
    counterparty_balance: '27000.00',
    expected_snapshot: 'snap-04',
  })

  // 2) 仅勾选单张采购单：自动带出该单期末余额 20000.00。
  await wrapper.get('[aria-label="选择 PO260301705"]').setValue(true)
  await button(wrapper, '确认所选 PO')[0]!.trigger('click')
  const pickedCmd = wrapper.getComponent(ActionDialog).props('command') as Command
  expect(pickedCmd.initial?.counterparty_balance).toBe('20000.00')
  expect(pickedCmd.notice?.text).toContain('所选 1 张采购单系统按上期结余自动计算')
  expect(pickedCmd.notice?.text).toContain('期末余额 20,000.00 元')
  expect(pickedCmd.prepare!(pickedCmd.initial!)).toMatchObject({
    purchases: [11],
    counterparty_balance: '20000.00',
  })
  wrapper.unmount()
})

it('从收件目录按复验范围勾选多张 PO 并沿用原件比对，调整勾选后不沿用旧结论', async () => {
  user.value = { role: 'purchaser' }
  const report = { supplier: 1, kind: 'standard', kind_label: '标准件', month: '2026-12', through: '2026-12-31',
    totals: amounts, statement: overview.rows[0], snapshot_hash: 'v1',
    rows: [40, 41, 42].map(purchase => ({ ...amounts, purchase, entry: purchase, project_name: '项目', code: 'PO-' + purchase })) }
  const preview = { purchases: [40, 42], pending_file: 9, name: '甲供应商.xlsx', comparison: {
    matched: 2, differences: [], notices: [], skipped: [], our_rows: 2, their_rows: 2,
    ours_total: '1000.00', theirs_total: '1000.00', difference: '0.00',
  } }
  vi.mocked(read).mockImplementation(async path => path === PATH ? report
    : path.endsWith('/statement/') ? preview : { name: '甲供应商' })
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: { template: '<i/>' } }] })
  await router.push('/?supplier=1&month=2026-12&kind=standard&inbox=9')
  const w = mount(SupplierMonthly, { global: { plugins: [ElementPlus, router], stubs: { RemoteSelect: true, ActionDialog: true } } })
  await flushPromises()
  expect(read).toHaveBeenCalledWith('/business/inbox/files/9/statement/', {
    supplier: 1, month: '2026-12', kind: 'standard', snapshot: 'v1',
  })
  expect(w.text()).toContain('已按来件「甲供应商.xlsx」选中本批采购单')
  expect(w.text()).toContain('已选 2 / 3 单')
  expect(w.text()).toContain('对上 2 笔，差异 0 处')
  expect(w.text()).toContain('把收件目录里的这份标为已处理')
  expect((w.get('[aria-label="选择 PO-41"]').element as HTMLInputElement).checked).toBe(false)
  expect(read).not.toHaveBeenCalledWith('/business/inbox/files/', expect.anything())
  await w.get('[aria-label="选择 PO-41"]').setValue(true)
  expect(w.text()).not.toContain('对上 2 笔')
  expect(w.text()).not.toContain('已按来件')
  preview.purchases = [40, 99]
  await router.replace('/?supplier=1&month=2026-12&kind=standard&inbox=10')
  await flushPromises()
  expect(w.text()).toContain('采购单范围有变化')
  expect(w.text()).not.toContain('整月对账')
  w.unmount()
})

it('收件中尚有一张未收货时显示等待，不退回整月或仅选已收货部分', async () => {
  user.value = { role: 'purchaser' }
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: { template: '<i/>' } }] })
  await router.push('/?supplier=1&month=2026-12&kind=standard&inbox=90')
  const report = { supplier: 1, kind: 'standard', month: '2026-12', snapshot_hash: 'v2', rows: [{ ...amounts, purchase: 5 }] }
  vi.mocked(read).mockImplementation(async path => path === PATH ? report : path.endsWith('/statement/')
    ? { name: '月结单.xlsx', waiting: 1, orders: 2 } : { name: '甲' })
  const w = mount(SupplierMonthly, { global: { plugins: [ElementPlus, router], stubs: { RemoteSelect: true, ActionDialog: true } } })
  await flushPromises()
  expect(w.text()).toContain('还有 1 / 2 张采购单缺少本月收退货记录')
  expect(w.text()).toContain('已保留原批次')
  expect(w.text()).not.toContain('整月对账')
  expect(w.text()).not.toContain('对账所选 PO')
  expect(w.text()).not.toContain('导出 Excel')
  await w.get('input[type=month]').setValue('2026-11')
  expect(w.text()).not.toContain('已保留原批次')
  w.unmount()
})
