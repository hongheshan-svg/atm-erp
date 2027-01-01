import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import AgentSettings from './AgentSettings.vue'
import { read, write } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

const agent = {
  name: 'purchasing', label: '采购助手', about: '查缺料', enabled: false, auto: true, owner: 5, owner_name: '王采购', people: ['王采购', '小陈'], split: false, gap: '', problem: '',
  last_run: null, stats: { open: 0, auto: 4, adopted: 3, edited: 1, dismissed: 2, expired: 0 },
}

beforeEach(() => { vi.clearAllMocks(); vi.mocked(read).mockResolvedValue({ agents: [agent] }); vi.mocked(write).mockResolvedValue({}) })

const render = async () => {
  const wrapper = mount(AgentSettings, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  return wrapper
}

it('写明不会做什么，详情里有负责人和效果；启用前先确认，取消就不变', async () => {
  const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel').mockResolvedValueOnce('confirm' as never)
  const wrapper = await render()
  expect(wrapper.text()).toContain('不会发起新的付款、催款、审批、改收款账号、发工资或签合同')
  await wrapper.findAll('button').find(item => item.text() === '详情')!.trigger('click')
  expect(wrapper.text()).toContain('自动处理 4（含提醒） · 已采用 3 · 改后采用 1 · 不用处理 2')
  expect(wrapper.text()).toContain('王采购、小陈，各跟自己下的采购单；没有归属的同岗位共用，自动办时用王采购的账号')
  const box = wrapper.get('input[aria-label="启用采购助手"]')
  await box.setValue(true)
  await flushPromises()
  expect(write).not.toHaveBeenCalled()
  expect((box.element as HTMLInputElement).checked).toBe(false)
  await box.setValue(true)
  await flushPromises()
  expect(confirm.mock.calls[1]![0]).toContain('发出后收不回来')
  expect(write).toHaveBeenCalledWith('/business/agents/settings/purchasing/', { enabled: true, auto: true }, expect.any(String))
})

it('停用不用确认；被拒绝时显示原因并退回开关', async () => {
  vi.mocked(read).mockResolvedValue({ agents: [{ ...agent, enabled: true }] })
  vi.mocked(write).mockRejectedValue(new Error('请指定负责人'))
  const wrapper = await render()
  const box = wrapper.get('input[aria-label="启用采购助手"]')
  await box.setValue(false)
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/agents/settings/purchasing/', { enabled: false, auto: true }, expect.any(String))
  expect(wrapper.find('[role="alert"]').exists()).toBe(true)
  expect((box.element as HTMLInputElement).checked).toBe(true)
})

it('一键启用先列出各助手的负责人，确认后一次提交；没有合适岗位的不含在内', async () => {
  const vacant = { ...agent, name: 'hr', label: '人事助手', owner: null, owner_name: '', people: [], problem: '没有在职的人事行政' }
  vi.mocked(read).mockResolvedValue({ agents: [agent, vacant] })
  vi.mocked(write).mockResolvedValue({ enabled: ['采购助手'], skipped: [] })
  const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel').mockResolvedValueOnce('confirm' as never)
  const wrapper = mount(AgentSettings, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  expect(wrapper.text()).toContain('还不能启用：没有在职的人事行政')
  const button = wrapper.findAll('button').find(item => item.text() === '一键启用 1 个助手')!
  await button.trigger('click')
  await flushPromises()
  expect(write).not.toHaveBeenCalled()
  expect(confirm.mock.calls[0]![0]).toContain('采购助手：王采购、小陈')
  await button.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/agents/settings/', {}, expect.any(String))
})
