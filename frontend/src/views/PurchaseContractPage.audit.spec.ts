import { afterEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { installElementPlus } from '../plugins/elementPlus'
import { all, read } from '../api'
import { user } from '../session'
import PurchaseContractPage from './PurchaseContractPage.vue'
import ActionDialog from '../components/ActionDialog.vue'
import type { Row } from '../types'

vi.mock('../api', () => ({ all: vi.fn(), read: vi.fn() }))
afterEach(() => { vi.restoreAllMocks(); vi.resetAllMocks(); user.value = null })

const complete = {
  code: 'PO-COMPLETE', draft: true, status: 'draft', payment_term: 'month30', payment_days: 30,
  warranty_months: 12, due_date: '2026-12-31', total: '320.00',
  buyer: { name: '采购方', address: '完整采购地址'.repeat(30) },
  supplier: { name: '非标加工供应商'.repeat(12), address: '完整供货地址'.repeat(30), contact: '联系人'.repeat(15) },
  project: '非标自动化装配线'.repeat(12), note: '补充约定完整保留。\n'.repeat(40), versions: [],
  clauses: { technical: ['确认图纸版本'], quality: ['按约验收', '验收合格之日起12个月'], automation: ['控制程序备份与接口要求'], liability: ['按约承担违约责任'] },
  lines: Array.from({ length: 32 }, (_, index) => ({ number: index + 1, code: `CODE-${index + 1}`, name: `物料${index + 1}`, specification: '完整规格'.repeat(30), drawing_number: 'DRW-1', drawing_revision: 'B', brand: '品牌', unit: '件', quantity: '1.000', unit_price: '10.00', amount: '10.00', due_date: '2026-12-31' })),
}
async function mountContract() {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/purchases/:id/contract', component: PurchaseContractPage }] })
  await router.push('/purchases/1/contract')
  const wrapper = mount(PurchaseContractPage, { global: { plugins: [{ install: installElementPlus }, router], stubs: { ActionDialog: true } } })
  await flushPromises()
  return { wrapper, router }
}

it('一份合同同时完整显示32项明细、长资料、全部条款及签章，打印无需切换或勾选', async () => {
  vi.mocked(read).mockResolvedValue(complete)
  const print = vi.spyOn(window, 'print').mockImplementation(() => {})
  const { wrapper } = await mountContract()
  const article = wrapper.get('article')
  expect(wrapper.findAll('article')).toHaveLength(1)
  expect(article.findAll('tbody tr')).toHaveLength(32)
  for (const value of [complete.buyer.address, complete.supplier.name, complete.supplier.address, complete.project, complete.lines[0]!.specification, '确认图纸版本', '控制程序备份与接口要求', '质量、验收与12个月质保', '验收合格之日起12个月', '月结30天', '甲方签字', '乙方签字']) expect(article.text()).toContain(value)
  expect(wrapper.get('.contract-note').element.textContent).toBe(complete.note)
  expect(wrapper.text()).not.toContain('查看完整附件')
  expect(wrapper.text()).not.toContain('详见同编号合同附件')
  expect(wrapper.find('input[type="checkbox"]').exists()).toBe(false)
  expect(document.title).toBe(`采购合同-${complete.supplier.name}-PO-COMPLETE-草稿`)
  expect(wrapper.get('.contract-print-tip').text()).toContain('「打印机」里选「另存为 PDF」')
  await wrapper.findAll('button').find(button => button.text() === '打印 / 另存为 PDF')!.trigger('click')
  expect(print).toHaveBeenCalledOnce()
  expect(wrapper.findAll('article')).toHaveLength(1)
  wrapper.unmount()
})

it('历史归档完整显示旧条款，新行业条款仅显示在有对应快照的版本中', async () => {
  vi.mocked(read).mockImplementation(async (_path, params) => params?.version === 'current' ? complete : {
    ...complete, archived_version: 1, versions: [{ version: 1 }],
    clauses: { quality: ['历史质量约定'], liability: ['历史违约约定'] },
  })
  const { wrapper } = await mountContract()
  expect(wrapper.get('article').text()).toContain('历史质量约定')
  expect(document.title).toBe(`采购合同-${complete.supplier.name}-PO-COMPLETE-第1版`)
  expect(wrapper.get('article').text()).not.toContain('控制程序备份与接口要求')
  expect(wrapper.findAll('tbody tr')).toHaveLength(32)
  await wrapper.get('select[aria-label="合同版本"]').setValue('current')
  await flushPromises()
  expect(wrapper.get('article').text()).toContain('控制程序备份与接口要求')
  expect(wrapper.get('article').text()).not.toContain('历史质量约定')
  wrapper.unmount()
})

it('切换采购单后忽略旧单迟到响应，避免显示或打印错合同', async () => {
  let resolveOld!: (value: Row) => void
  vi.mocked(read).mockImplementation(path => path.includes('/1/') ? new Promise(resolve => { resolveOld = resolve }) : Promise.resolve({ ...complete, code: 'PO-NEW' }))
  const { wrapper, router } = await mountContract()
  await router.push('/purchases/2/contract')
  await flushPromises()
  expect(wrapper.get('article').text()).toContain('PO-NEW')
  resolveOld({ ...complete, code: 'PO-OLD' })
  await flushPromises()
  expect(wrapper.get('article').text()).toContain('PO-NEW')
  expect(wrapper.get('article').text()).not.toContain('PO-OLD')
  wrapper.unmount()
})
it('已有归档可直接归档新版本，切回历史预览不改变已打开表单的当前快照', async () => {
  user.value = { id: 1, roles: ['purchaser'] }
  const common = { code: 'PO-1', draft: false, status: 'approved', buyer: {}, supplier: {}, lines: [], clauses: { quality: [], liability: [] }, versions: [{ version: 1 }] }
  vi.mocked(read).mockImplementation(async (_path, params) => params?.version === 'current'
    ? { ...common, archived_version: null, snapshot_hash: 'current-snapshot' }
    : { ...common, archived_version: 1, snapshot_hash: 'history-view-snapshot' })
  vi.mocked(all).mockResolvedValue([{ id: 8, original_name: '签署合同.pdf' }])
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/purchases/:id/contract', component: PurchaseContractPage }] })
  await router.push('/purchases/1/contract')
  const wrapper = mount(PurchaseContractPage, { global: { plugins: [{ install: installElementPlus }, router], stubs: { ActionDialog: true } } })
  await flushPromises()
  await wrapper.findAll('button').find(button => button.text() === '归档新版本')!.trigger('click')
  await flushPromises()
  expect(read).toHaveBeenCalledWith('/business/purchases/1/contract-preview/', { version: 'current' })
  const command = wrapper.findComponent(ActionDialog).props('command')!
  expect(command.prepare?.({ document: 8 }).expected_snapshot).toBe('current-snapshot')
  await wrapper.get('select[aria-label="合同版本"]').setValue('1')
  await flushPromises()
  expect(command.prepare?.({ document: 8 }).expected_snapshot).toBe('current-snapshot')
  wrapper.unmount()
})

it('归档后合同内容有变化（如换版改单）时，页面上方逐条列出并提醒归档新版本', async () => {
  vi.mocked(read).mockResolvedValue({ ...complete, draft: false, status: 'approved', archived_version: 1, latest_archived_version: 1, versions: [{ version: 1 }], changes_since_archive: ['JG-001（A 版） 数量 4 → 0', '新增 JG-001B（B 版） 夹爪安装板 4 件，单价 12.00'] })
  const { wrapper } = await mountContract()
  const alert = wrapper.get('.contract-changed')
  expect(alert.text()).toContain('合同内容自已归档第 1 版后已变化')
  expect(alert.findAll('li').map(li => li.text())).toEqual(['JG-001（A 版） 数量 4 → 0', '新增 JG-001B（B 版） 夹爪安装板 4 件，单价 12.00'])
  await alert.get('button').trigger('click')
  await flushPromises()
  expect(read).toHaveBeenLastCalledWith('/business/purchases/1/contract-preview/', { version: 'current' })
  wrapper.unmount()
  vi.mocked(read).mockResolvedValue({ ...complete, changes_since_archive: [] })
  expect((await mountContract()).wrapper.find('.contract-changed').exists()).toBe(false)
})

it('换版或取消余量后合同打印页按现行有效含税合计与有效行金额展示，不重复计入已取消旧版明细', async () => {
  vi.mocked(read).mockResolvedValue({
    ...complete,
    draft: false,
    status: 'approved',
    total: '88.00',
    cancelled_amount: '40.00',
    effective_total: '48.00',
    lines: [
      { number: 1, code: 'JG-001', name: '夹爪安装板', specification: 'A', drawing_number: 'D-1', drawing_revision: 'A', brand: '', unit: '件', quantity: '4.000', effective_quantity: '0.000', cancelled_quantity: '4.000', unit_price: '10.00', amount: '40.00', effective_amount: '0.00', due_date: '2026-12-31' },
      { number: 2, code: 'JG-001B', name: '夹爪安装板', specification: 'B', drawing_number: 'D-1', drawing_revision: 'B', brand: '', unit: '件', quantity: '4.000', effective_quantity: '4.000', cancelled_quantity: '0.000', unit_price: '12.00', amount: '48.00', effective_amount: '48.00', due_date: '2026-12-31' },
    ],
  })
  const { wrapper } = await mountContract()
  const total = wrapper.get('.contract-total').text()
  expect(total).toContain('现行有效含税合计：人民币 ¥ 48.00')
  expect(total).toContain('已取消 ¥ 40.00')
  expect(wrapper.findAll('tbody tr')[0]!.text()).toContain('原 40.00')
  wrapper.unmount()
})

it('合同显示项目号和甲方联系人，采购可按单修改；带出本人上次填写的联系方式，财务只读', async () => {
  user.value = { id: 1, roles: ['purchaser'] }
  const current = { ...complete, project_code: 'ATM26001', buyer: { name: '采购方', address: '公司地址', contact: '', phone: '123' }, contact_default: { contact: '上次联系人', phone: '139' } }
  vi.mocked(read).mockResolvedValue(current)
  const { wrapper } = await mountContract()
  expect(wrapper.get('article').text()).toContain('项目号：ATM26001')
  expect(wrapper.get('.contract-parties').text()).not.toContain('上次联系人')
  await wrapper.findAll('button').find(button => button.text() === '修改合同信息')!.trigger('click')
  await flushPromises()
  const dialog = wrapper.findComponent(ActionDialog), command = dialog.props('command')!
  expect(command.path).toBe('/business/purchases/1/contract-info/')
  expect(command.initial).toMatchObject({ code: current.code, order_date: undefined, project_code: 'ATM26001', buyer_name: '采购方', buyer_address: '公司地址', buyer_contact: '上次联系人', buyer_phone: '139', supplier_contact: current.supplier.contact || '', supplier_phone: '' })
  // 清空的项提交空串，服务端据此恢复默认。
  expect(command.prepare!({ code: 'HT-1', order_date: '2026-03-18', project_code: 'X' })).toEqual({ code: 'HT-1', order_date: '2026-03-18', project_code: 'X', buyer_name: '', buyer_address: '', buyer_contact: '', buyer_phone: '', supplier_contact: '', supplier_phone: '' })
  vi.mocked(read).mockResolvedValue({ ...current, project_code: 'X', buyer: { ...current.buyer, contact: '张工', phone: '139' } })
  dialog.vm.$emit('saved', {})
  await flushPromises()
  expect(read).toHaveBeenLastCalledWith('/business/purchases/1/contract-preview/', { version: 'current' })
  expect(wrapper.get('.contract-parties').text()).toContain('联系人：张工；电话：139')
  wrapper.unmount()
  user.value = { id: 2, roles: ['finance'] }
  const readonly = await mountContract()
  expect(readonly.wrapper.text()).not.toContain('修改合同信息')
  readonly.wrapper.unmount()
})
