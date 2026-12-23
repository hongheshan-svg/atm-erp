import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { write } from '../api'
import InboxFolderDialog from './InboxFolderDialog.vue'

vi.mock('../api', () => ({ write: vi.fn() }))
const roles = [{ value: 'finance', label: '财务' }]
const flows = [{ value: 'bank', label: '银行流水', mailed: true, roles }, { value: 'items', label: '物料档案', table: true, roles }]
let unmount: (() => void) | undefined
beforeEach(() => { vi.resetAllMocks(); vi.mocked(write).mockResolvedValue({}) })
afterEach(() => { unmount?.(); document.body.innerHTML = '' })

async function open(folder: object) {
  const wrapper = mount(InboxFolderDialog, {
    props: { modelValue: true, folder: { id: 3, name: '工行', flow: 'bank', roles: ['finance'], account: '', auto_post: false, is_active: true, ...folder }, flows, trial: null, drop: { problem: '没有配置', mail_ready: false, users: [{ value: 9, label: '小财', roles: ['finance'] }] } },
    attachTo: document.body, global: { plugins: [ElementPlus] },
  })
  unmount = () => wrapper.unmount()
  await flushPromises()
}
const submit = async () => {
  document.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true }))
  await flushPromises()
  return vi.mocked(write).mock.calls[0][1] as Record<string, unknown>
}

it('没有共享文件夹时也能按发件邮箱自动收', async () => {
  await open({ drop_user: 9, mail_from: ['a@bank.example.com'] })
  expect(document.body.textContent).toContain('现在还没有开启收信')
  const area = document.querySelector('textarea')!
  area.value = 'a@bank.example.com\n b@bank.example.com；'
  area.dispatchEvent(new Event('input'))
  expect(await submit()).toMatchObject({ drop_user: 9, mail_from: ['a@bank.example.com', 'b@bank.example.com'] })
})

it('其他目录不提供发件邮箱', async () => {
  await open({ flow: 'items', mail_from: [] })
  expect(document.querySelector('textarea')).toBeNull()
  expect(await submit()).toMatchObject({ mail_from: [] })
})
