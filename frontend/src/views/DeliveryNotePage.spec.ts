import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import DeliveryNotePage from './DeliveryNotePage.vue'
import { read, write } from '../api'

vi.mock('vue-router', () => ({ useRoute: () => ({ params: { id: '5' }, path: '/inventory/delivery-notes/5' }) }))
vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

const note = {
  id: 5, code: 'JF000005', customer_name: '虚构新能源', contract_number: 'HT-8', sale_code: 'SO000008', project_code: 'PRJ-1', project_name: '装配线',
  order_name: '自动装配线', quantity: 1, shipped_date: '2026-12-24', serial_numbers: 'SN-1', logistics_info: '', note: '', can_edit: true, updated_at: 'v1', company: { name: '示例自动化' },
  receiver: { receiver_company: '虚构新能源', receiver_name: '王经理', receiver_phone: '', receiver_address: '', source: 'customer' },
  materials: [{ item_code: 'M-1', item_name: '气缸', specification: '', brand: '', quantity: '2.000', unit: '个' }],
}
const open = async (values = {}) => {
  vi.mocked(read).mockResolvedValue({ ...note, ...values })
  const wrapper = mount(DeliveryNotePage, { global: { plugins: [ElementPlus], stubs: {
    RouterLink: { props: ['to'], template: '<a :href="to"><slot /></a>' },
    ElDialog: { template: '<section class="dialog"><slot /><slot name="footer" /></section>' },
  } } })
  await flushPromises()
  return wrapper
}
const button = (wrapper: any, text: string) => wrapper.findAll('button').find((item: any) => item.text().includes(text))
beforeEach(() => vi.clearAllMocks())

it('带出客户和订单信息，物料清单勾选后才附上', async () => {
  const wrapper = await open()
  const paper = wrapper.get('article')
  for (const text of ['JF000005', '虚构新能源', 'HT-8', 'SO000008', 'PRJ-1 · 装配线', '自动装配线', 'SN-1', '收货人签章']) expect(paper.text()).toContain(text)
  expect(document.title).toBe('送货单-虚构新能源-JF000005')
  expect(wrapper.get('a').attributes('href')).toBe('/inventory?section=delivery-notes')
  expect(paper.text()).not.toContain('气缸')
  await wrapper.get('input[type="checkbox"]').setValue(true)
  expect(paper.text()).toContain('气缸')
})

it('收货信息没核对时提醒，补齐地址后保存并重新读取', async () => {
  vi.mocked(write).mockResolvedValue({ id: 5 })
  const wrapper = await open()
  expect(wrapper.text()).toContain('收货信息取自客户档案')
  await button(wrapper, '编辑收货信息').trigger('click')
  await wrapper.get('form').trigger('submit')
  expect(wrapper.text()).toContain('请填写收货地址')
  expect(write).not.toHaveBeenCalled()
  await wrapper.get('textarea').setValue('虚构路 8 号')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/delivery-notes/5/', { receiver_company: '虚构新能源', receiver_name: '王经理', receiver_phone: '', receiver_address: '虚构路 8 号', expected_updated_at: 'v1' }, expect.any(String))
  expect(read).toHaveBeenCalledTimes(2)
  expect(wrapper.find('.dialog').exists()).toBe(false)
})

it('已保存的不再提醒，项目取消后不能编辑', async () => {
  const wrapper = await open({ can_edit: false, receiver: { ...note.receiver, source: 'saved' } })
  expect(wrapper.text()).not.toContain('请核对后点')
  expect(button(wrapper, '编辑收货信息')).toBeUndefined()
})
