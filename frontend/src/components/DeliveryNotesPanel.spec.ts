import { expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import DeliveryNotesPanel from './DeliveryNotesPanel.vue'
import { read } from '../api'

vi.mock('vue-router', () => ({ useRoute: () => ({ query: { delivery: 'SO000003' } }) }))
vi.mock('../api', () => ({ read: vi.fn() }))

it('从销售单进来先按单号查找，点单号在当前模块打开；没有时说明要先登记发货', async () => {
  vi.mocked(read).mockResolvedValue({ count: 1, results: [{ id: 5, code: 'JF000005', customer_name: '虚构客户', confirmed: false }] })
  const wrapper = mount(DeliveryNotesPanel, { props: { module: 'sales' }, global: { plugins: [ElementPlus], stubs: { RouterLink: { props: ['to'], template: '<a :href="to"><slot /></a>' } } } })
  await flushPromises()
  expect(read).toHaveBeenCalledWith('/business/delivery-notes/', expect.objectContaining({ search: 'SO000003', page: 1 }))
  expect(wrapper.get('a').attributes('href')).toBe('/sales/delivery-notes/5')
  expect(wrapper.text()).toContain('待核对')
  vi.mocked(read).mockResolvedValue({ count: 0, results: [] })
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(wrapper.text()).toContain('可能还没登记发货')
})
