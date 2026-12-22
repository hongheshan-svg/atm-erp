import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import SupplierReplyReader from './SupplierReplyReader.vue'
import { write } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

const row = {
  id: 9, purchase: 3, purchase_code: 'PO-1', item_name: '气缸', open_quantity: '5', unit: '支', due_date: '2026-01-01', new_date: '2026-02-01',
  cannot_supply: false, note: '供应商回复：下周', warnings: ['按今天推算'], project_code: 'PRJ-1', project_name: '装配线', required_date: '2026-01-10',
  late: true, milestones: [{ title: '发货', due_date: '2026-01-20', at_risk: true }],
}

beforeEach(() => {
  vi.clearAllMocks()
  document.body.innerHTML = ''
  vi.mocked(write).mockResolvedValue({ alerts: ['请按档案里的电话核实'], rows: [row], unmatched: [{ text: '阀门', reason: '没有找到' }] })
})

it('识别后列出影响和提示，点“填入跟进”交给原表单保存', async () => {
  const wrapper = mount(SupplierReplyReader, {
    props: { supplier: null, saved: [] },
    global: { plugins: [ElementPlus], stubs: { ElDialog: { template: '<div><slot /></div>' } } },
  })
  await wrapper.setProps({ supplier: { supplier: 4, supplier_name: '甲供应商' } })
  await wrapper.get('textarea').setValue('气缸下周发')
  await wrapper.findAll('button').find(b => b.text() === '识别')!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/purchases/read-reply/', { supplier: 4, text: '气缸下周发' }, expect.any(String))
  for (const text of ['请按档案里的电话核实', '新交期 2026-02-01', '赶不上', '里程碑 发货', '按今天推算', '阀门：没有找到']) expect(wrapper.text()).toContain(text)
  await wrapper.findAll('button').find(b => b.text() === '填入跟进')!.trigger('click')
  expect(wrapper.emitted('follow')![0]).toEqual([row])
  expect(write).toHaveBeenCalledTimes(1)
  await wrapper.setProps({ saved: [9] })
  expect(wrapper.text()).toContain('已保存')
})
