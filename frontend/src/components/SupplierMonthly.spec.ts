import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { download, read } from '../api'
import { user } from '../session'
import type { Command } from '../types'
import ActionDialog from './ActionDialog.vue'
import SupplierMonthly from './SupplierMonthly.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn(), all: vi.fn() }))
const PATH = '/business/reconciliations/supplier-monthly/'
const amounts = { opening: '0.00', received: '500.00', returned: '0.00', paid: '0.00', closing: '500.00' }
const row = (supplier: number, name: string, status: string, label: string, extra = {}) => ({
  supplier, supplier_name: name, supplier_code: `S${supplier}`, orders: 1, active: true, ...amounts,
  status, status_label: label, confirmed_by: status === 'pending' ? '' : '财务甲', confirmed_at: null, check_hash: `h${supplier}`, ...extra,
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

it('不选供应商列出当月全部供应商，对账只登记标记', async () => {
  user.value = { id: 1, roles: ['finance'] }
  const wrapper = mountPanel()
  await flushPromises()
  expect(vi.mocked(read).mock.calls[0]![0]).toBe(PATH)
  expect(vi.mocked(read).mock.calls[0]![1]).not.toHaveProperty('supplier')
  expect(wrapper.text()).toContain('当月有往来的供应商 3 家，已对账 1 家')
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
  expect(command.notice?.text).toContain('不生成付款依据')
  expect(command.prepare!({ reason: '' })).toMatchObject({ supplier: 1, expected_snapshot: 'h1' })
  dialog.vm.$emit('saved', { id: 9 })
  await flushPromises()
  expect(wrapper.text()).toContain('已登记对账')
  await button(wrapper, '导出 Excel')[0]!.trigger('click')
  expect(vi.mocked(download).mock.calls[0]![2]).not.toHaveProperty('supplier')
  wrapper.unmount()
})

it('采购只能查看状态，不能对账或撤销', async () => {
  user.value = { id: 2, roles: ['purchaser'] }
  const wrapper = mountPanel()
  await flushPromises()
  expect(wrapper.text()).toContain('已对账')
  for (const name of ['对账', '重新对账', '撤销']) expect(button(wrapper, name)).toHaveLength(0)
  expect(button(wrapper, '查看明细')).toHaveLength(3)
  wrapper.unmount()
})
