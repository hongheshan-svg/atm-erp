import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import AgentSettings from './AgentSettings.vue'
import { read, write } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

const agent = {
  name: 'purchasing', label: '采购助手', about: '查缺料', enabled: false, owner: null, problem: '',
  candidates: [{ id: 5, name: '王采购' }], last_run: null, stats: { open: 0, auto: 4, adopted: 3, edited: 1, dismissed: 2, expired: 0 },
}

beforeEach(() => { vi.clearAllMocks(); vi.mocked(read).mockResolvedValue({ agents: [agent] }); vi.mocked(write).mockResolvedValue({}) })

it('写明不会做什么，显示采用数量，启用时提交负责人', async () => {
  const wrapper = mount(AgentSettings, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  expect(wrapper.text()).toContain('助手不会发起新的付款、催款、审批、改收款账号、发工资或签合同')
  expect(wrapper.text()).toContain('自动办了 4 · 已采用 3 · 改后采用 1 · 不用处理 2')
  await wrapper.get('input[aria-label="启用采购助手"]').setValue(true)
  await wrapper.get('select[aria-label="采购助手负责人"]').setValue(5)
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/agents/settings/purchasing/', { enabled: true, auto: true, owner: 5 }, expect.any(String))
})

it('保存被拒绝时显示原因', async () => {
  vi.mocked(write).mockRejectedValue(new Error('请指定负责人'))
  const wrapper = mount(AgentSettings, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(wrapper.find('[role="alert"]').exists()).toBe(true)
})
