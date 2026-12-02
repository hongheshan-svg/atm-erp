import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import ElementPlus from 'element-plus'
import { download, read, write } from '../api'
import { user } from '../session'
import CustomerReconciliation from './CustomerReconciliation.vue'
import SupplierMonthly from './SupplierMonthly.vue'
import PurchasesPage from '../views/PurchasesPage.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn() }))

const sampleRows = {
  count: 1,
  page: 1,
  page_size: 20,
  totals: {
    sale_count: 1,
    row_count: 2,
    contract_amount: '10000.00',
    receivable_amount: '10000.00',
    paid_amount: '2000.00',
    balance_amount: '8000.00',
    overdue_amount: '3000.00',
    refund_amount: '0.00',
  },
  results: [
    {
      entry: 11, sale: 5, sale_code: 'SO001', contract_number: 'HT-01', sale_name: '专机A',
      customer: 1, customer_name: '甲客户', project: 9, project_code: 'ATM2601', project_name: '专机A', project_status: 'active',
      contract_amount: '10000.00', equipment_quantity: 2, shipped_quantity: 1, accepted_quantity: 0,
      title: '首付款', due_date: '2026-11-01', planned_date: '2026-11-01', trigger: '', trigger_label: '', trigger_days: 0,
      awaiting_trigger: false, overdue: true, status: 'overdue', status_label: '已逾期',
      amount: '5000.00', credit_amount: '0.00', net_amount: '5000.00', paid: '2000.00', balance: '3000.00',
      reconciliations: [], latest_reconciliation: null,
    },
    {
      entry: 12, sale: 5, sale_code: 'SO001', contract_number: 'HT-01', sale_name: '专机A',
      customer: 1, customer_name: '甲客户', project: 9, project_code: 'ATM2601', project_name: '专机A', project_status: 'active',
      contract_amount: '10000.00', equipment_quantity: 2, shipped_quantity: 1, accepted_quantity: 0,
      title: '发货款', due_date: '2026-12-20', planned_date: '2026-12-20', trigger: 'first_shipment', trigger_label: '首批发货', trigger_days: 7,
      awaiting_trigger: true, overdue: false, status: 'awaiting', status_label: '待起算',
      amount: '5000.00', credit_amount: '0.00', net_amount: '5000.00', paid: '0.00', balance: '5000.00',
      reconciliations: [{ id: 21, code: 'DZ001', kind: 'settlement', status: 'draft', approved_amount: '5000.00' }],
      latest_reconciliation: { id: 21, code: 'DZ001', kind: 'settlement', status: 'draft', approved_amount: '5000.00' },
    },
  ],
}

beforeEach(() => { vi.resetAllMocks(); sessionStorage.clear(); user.value = null })
afterEach(() => { user.value = null; document.body.innerHTML = '' })

it('销售经理在客户对账中只读查看与导出，不能发起或确认对账', async () => {
  user.value = { id: 3, roles: ['sales_manager'] }
  vi.mocked(read).mockResolvedValue(sampleRows)
  vi.mocked(download).mockResolvedValue(undefined)
  const wrapper = mount(CustomerReconciliation, {
    global: { plugins: [ElementPlus], stubs: { RouterLink: RouterLinkStub, RemoteSelect: true } },
  })
  await flushPromises()

  expect(wrapper.text()).toContain('甲客户')
  expect(wrapper.text()).toContain('其中已逾期 ¥ 3,000.00')
  expect(wrapper.text()).toContain('查看销售单')
  expect(wrapper.text()).not.toContain('发起对账')
  expect(wrapper.text()).not.toContain('确认对账')

  await wrapper.findAll('button').find(b => b.text() === '导出 Excel')!.trigger('click')
  expect(download).toHaveBeenCalledWith(
    '/business/sales/customer-reconciliation/',
    '客户对账单.xlsx',
    expect.objectContaining({ file_format: 'xlsx' }),
  )
  wrapper.unmount()
})

it('同一合同的多个收款节点合并为一个合同显示，合同级信息只出现一次', async () => {
  user.value = { id: 3, roles: ['sales_manager'] }
  vi.mocked(read).mockResolvedValue(sampleRows)
  const wrapper = mount(CustomerReconciliation, {
    global: { plugins: [ElementPlus], stubs: { RouterLink: RouterLinkStub, RemoteSelect: true } },
  })
  await flushPromises()

  const body = wrapper.get('.el-table__body')
  expect(body.findAll('tr')).toHaveLength(2)
  const text = body.text()
  expect(text.split('甲客户')).toHaveLength(2)
  expect(text.split('已发 1/2 台')).toHaveLength(2)
  expect(text.split('查看销售单')).toHaveLength(2)
  expect(text).toContain('合同额 ¥ 10,000.00 · 2 个收款节点')
  expect(text).toContain('合计待收 ¥ 8,000.00')
  expect(text).toContain('首付款')
  expect(text).toContain('发货款')
  const merged = body.findAll('td').filter(td => td.attributes('rowspan') === '2')
  expect(merged).toHaveLength(4)
  wrapper.unmount()
})

it('财务在客户对账中可直接发起与确认客户对账', async () => {
  user.value = { id: 4, roles: ['finance'] }
  vi.mocked(read).mockResolvedValue(sampleRows)
  vi.mocked(write).mockResolvedValue({ id: 33 })
  const wrapper = mount(CustomerReconciliation, {
    global: { plugins: [ElementPlus], stubs: { RouterLink: RouterLinkStub, RemoteSelect: true, ElDialog: { template: '<div><slot /></div>' } } },
  })
  await flushPromises()

  expect(wrapper.text()).toContain('发起对账')
  expect(wrapper.text()).toContain('确认对账')
  await wrapper.findAll('button').find(b => b.text() === '发起对账')!.trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('发起客户应收对账')
  wrapper.unmount()
})

it('采购员在采购页可见供应商月度对账并导出，不能确认月度对账；仓管隐藏该页签', async () => {
  user.value = { id: 5, roles: ['purchaser'] }
  vi.mocked(read).mockImplementation(async path => path.includes('supplier-monthly')
    ? { supplier: 2, month: '2026-11', through: '2026-11-30', snapshot_hash: 'h', totals: { opening: '0.00', received: '500.00', returned: '0.00', paid: '0.00', closing: '500.00' }, rows: [{ entry: 7, purchase: 9, code: 'PO009', project: 1, project_name: '专机', opening: '0.00', received: '500.00', returned: '0.00', paid: '0.00', closing: '500.00' }] }
    : { id: 2, name: '供方乙' })
  const monthly = mount(SupplierMonthly, {
    global: {
      plugins: [ElementPlus],
      stubs: { RouterLink: RouterLinkStub, RemoteSelect: { props: ['modelValue'], emits: ['update:modelValue'], template: '<button class="pick" @click="$emit(\'update:modelValue\', 2)" />' } },
    },
  })
  await monthly.get('.pick').trigger('click')
  await monthly.get('form').trigger('submit')
  await flushPromises()
  expect(monthly.text()).toContain('查看采购单')
  expect(monthly.text()).not.toContain('核对应付')
  expect(monthly.findAll('button').some(b => b.text() === '确认月度对账')).toBe(false)
  expect(monthly.text()).toContain('导出 Excel')
  monthly.unmount()

  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/purchases', component: PurchasesPage }] })
  await router.push('/purchases')
  user.value = { id: 6, roles: ['warehouse'] }
  const whPage = mount({ template: '<router-view />' }, {
    global: { plugins: [ElementPlus, router], stubs: { RemoteSelect: true, ResourcePanel: true, SupplierMonthly: true } },
  })
  await flushPromises()
  expect(whPage.text()).toContain('采购订单')
  expect(whPage.text()).not.toContain('供应商月度对账')
  whPage.unmount()
})

it('采购页在记忆月度对账页签时，带 resource=purchases 聚焦直达仍回到采购订单页签', async () => {
  user.value = { id: 7, roles: ['purchaser'] }
  sessionStorage.setItem('module-tab-7-purchases', 'monthly')
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/purchases', component: PurchasesPage }] })
  await router.push('/purchases?resource=purchases&focus=9')
  const page = mount({ template: '<router-view />' }, {
    global: { plugins: [ElementPlus, router], stubs: { RemoteSelect: true, ResourcePanel: { template: '<div data-panel="orders" />' }, SupplierMonthly: { template: '<div data-panel="monthly" />' } } },
  })
  await flushPromises()
  expect(router.currentRoute.value.query.section).toBe('orders')
  expect(page.find('[data-panel="orders"]').exists()).toBe(true)
  page.unmount()
})
