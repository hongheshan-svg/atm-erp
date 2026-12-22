import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { beforeEach, expect, it, vi } from 'vitest'
import { read, write } from '../api'
import { user } from '../session'
import MailInbox from './MailInbox.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn() }))
const letter = { id: 3, partner: 5, partner_name: '甲供应商', supplier: true, sender: 'a@example.com', subject: '回复', received_at: '2026-09-01T00:00:00Z', text: '周五发货', full: '周五发货\n旧内容', about: '催货：甲供应商', link: '/purchases?section=expedite', automatic: false, account_warning: true, attachments: [{ name: '流水.xlsx', size: 10 }], handled_by: '' }
let mail: object
beforeEach(() => {
  vi.resetAllMocks()
  user.value = { id: 1, roles: ['purchaser'] }
  mail = { ready: true, count: 1, results: [letter] }
  vi.mocked(read).mockImplementation(async path => path.endsWith('folders/') ? { folders: [{ id: 2, name: '工行流水', is_active: true }] } : mail)
  vi.mocked(write).mockResolvedValue({ status_label: '已处理', message: '' })
})
async function render() {
  const wrapper = mount(MailInbox, { global: { plugins: [ElementPlus], stubs: { RouterLink: { props: ['to'], template: '<a :data-to="JSON.stringify(to)"><slot /></a>' } } } })
  await flushPromises()
  return wrapper
}

it('没有开启收信也没有来信时不显示', async () => {
  mail = { ready: false, count: 0, results: [] }
  expect((await render()).find('section').exists()).toBe(false)
})

it('列出来信、提醒核实改账号，并能去识别交期和标为已处理', async () => {
  const wrapper = await render()
  expect(wrapper.text()).toContain('按档案里原来的电话打过去核实')
  expect(wrapper.findAll('a').some(link => link.attributes('data-to')?.includes('"mail":"3"'))).toBe(true)
  await wrapper.findAll('button').find(button => button.text() === '标为已处理')!.trigger('click')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[0]![0]).toBe('/business/mail/3/done/')
})

it('附件选好目录才放进收件目录', async () => {
  const wrapper = await render()
  const place = () => wrapper.findAll('button').find(button => button.text() === '放进去识别')!
  expect(place().attributes('disabled')).toBeDefined()
  await wrapper.get('select').setValue('2')
  await place().trigger('click')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[0]!.slice(0, 2)).toEqual(['/business/mail/3/file/', { folder: 2, attachment: 0 }])
})
