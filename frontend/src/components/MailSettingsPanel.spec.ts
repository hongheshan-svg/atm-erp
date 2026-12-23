import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import MailSettingsPanel from './MailSettingsPanel.vue'
import { read, write } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))
const saved = { enabled: true, host: 'smtp.example.com', port: 465, security: 'ssl', address: 'erp@example.com', sender: '公司', password_configured: true }

beforeEach(() => { vi.clearAllMocks(); vi.mocked(read).mockResolvedValue(saved); vi.mocked(write).mockResolvedValue(saved) })

it('授权码留空时不提交，填了才提交', async () => {
  const wrapper = mount(MailSettingsPanel, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[0]![1]).not.toHaveProperty('password')
  await wrapper.get('input[type="password"]').setValue(' code ')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[1]![1]).toMatchObject({ password: 'code' })
  expect((wrapper.get('input[type="password"]').element as HTMLInputElement).value).toBe('')
})

it('测试失败时显示原因', async () => {
  vi.mocked(write).mockResolvedValue({ sent: false, detail: '连不上邮件服务器。' })
  const wrapper = mount(MailSettingsPanel, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text().includes('测试收发'))!.trigger('click')
  await flushPromises()
  expect(wrapper.get('[role="alert"]').text()).toContain('连不上')
})
