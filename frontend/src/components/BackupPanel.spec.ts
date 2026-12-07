import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { installElementPlus } from '../plugins/elementPlus'
import BackupPanel from './BackupPanel.vue'
import { read, write } from '../api'
// 与应用相同的按需注册：漏注册的组件在测试里同样无法解析。
const ElementPlus = { install: installElementPlus }

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

const archive = {
  name: 'atm-erp-backup-20261201-020005-scheduled-4.tar', trigger: 'scheduled', trigger_label: '每日自动备份',
  created_at: '2026-12-01T02:00:05+08:00', size_bytes: 5 * 1024 * 1024, version: '1.8.79', uploads: 12, valid: true, restorable: true,
}
const newer = { ...archive, name: 'atm-erp-backup-20261202-020005-manual-5.tar', trigger: 'manual', trigger_label: '手动备份', version: '9.0.0', restorable: false }
const state = (extra = {}) => ({
  available: true, reason: '', version: '1.8.80', confirm_text: '恢复',
  settings: { daily: true, hour: 2, keep: 7 }, archives: [newer, archive], jobs: [], active: null, ...extra,
})

beforeEach(() => { vi.resetAllMocks() })

function mountPanel() {
  return mount(BackupPanel, { global: { plugins: [ElementPlus] }, attachTo: document.body })
}

it('列出备份；较新版本的备份不能恢复；立即备份与自动备份设置', async () => {
  vi.mocked(read).mockResolvedValue(state())
  vi.mocked(write).mockResolvedValue({ daily: false, hour: 2, keep: 14 })
  const wrapper = mountPanel()
  await flushPromises()
  const rows = wrapper.findAll('.el-table__body tr')
  expect(rows).toHaveLength(2)
  expect(rows[1].text()).toContain('每日自动备份')
  expect(rows[1].text()).toContain('5.0 MB')
  const restoreButtons = (row: number) => rows[row].findAll('button').filter(button => button.text() === '恢复')
  expect(restoreButtons(0)[0].attributes('disabled')).toBeDefined()
  expect(restoreButtons(1)[0].attributes('disabled')).toBeUndefined()

  await wrapper.get('[aria-label="自动备份设置"]').get('.el-switch').trigger('click')
  await wrapper.get('[aria-label="自动备份设置"]').trigger('submit')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[0].slice(0, 2)).toEqual(['/core/backups/settings/', { daily: false, hour: 2, keep: 7 }])

  vi.mocked(write).mockResolvedValue({ id: 3 })
  await wrapper.findAll('button').find(button => button.text() === '立即备份')!.trigger('click')
  await flushPromises()
  expect(vi.mocked(write).mock.calls[1].slice(0, 2)).toEqual(['/core/backups/', {}])
  wrapper.unmount()
})

it('不可用时说明原因并禁用立即备份', async () => {
  vi.mocked(read).mockResolvedValue(state({ available: false, reason: '当前 Docker 镜像版本较旧，不含网页备份功能', archives: [] }))
  const wrapper = mountPanel()
  await flushPromises()
  expect(wrapper.text()).toContain('镜像版本较旧')
  expect(wrapper.findAll('button').find(button => button.text() === '立即备份')!.attributes('disabled')).toBeDefined()
  wrapper.unmount()
})

it('恢复须输入密码和确认字样；开始后服务暂停时继续等待并提示结果', async () => {
  vi.useFakeTimers()
  vi.mocked(read).mockResolvedValue(state())
  const wrapper = mountPanel()
  await flushPromises()
  await wrapper.findAll('.el-table__body tr')[1].findAll('button').find(button => button.text() === '恢复')!.trigger('click')
  await flushPromises()
  const dialog = document.body.querySelector('.el-dialog') as HTMLElement
  expect(dialog.textContent).toContain('覆盖当前全部数据')
  expect(dialog.textContent).toContain('恢复后自动升级数据到当前版本 1.8.80')
  const start = () => Array.from(dialog.querySelectorAll('button')).find(button => button.textContent?.includes('开始恢复'))!
  expect(start().disabled).toBe(true)
  const password = dialog.querySelector('input[aria-label="当前登录密码"]') as HTMLInputElement
  const confirm = dialog.querySelector('input[aria-label="输入恢复确认"]') as HTMLInputElement
  password.value = 'Secret-1'
  password.dispatchEvent(new Event('input'))
  confirm.value = '恢复'
  confirm.dispatchEvent(new Event('input'))
  await flushPromises()
  expect(start().disabled).toBe(false)

  const running = { id: 9, kind: 'restore', kind_label: '恢复', trigger: '', trigger_label: '', status: 'running', archive: archive.name, detail: '正在停止业务服务', created_at: '', finished_at: null, created_by: 'admin' }
  vi.mocked(write).mockResolvedValue({ id: 9 })
  vi.mocked(read).mockResolvedValueOnce(state({ active: running, jobs: [running] }))
  start().click()
  await flushPromises()
  expect(vi.mocked(write).mock.calls[0]).toEqual(['/core/backups/restore/', { archive: archive.name, password: 'Secret-1', confirm: '恢复' }, expect.any(String)])
  expect(wrapper.text()).toContain('正在恢复数据，系统暂停使用')

  // 服务停止期间接口不可用：不报错，继续等待。
  vi.mocked(read).mockRejectedValueOnce(new Error('502'))
  await vi.advanceTimersByTimeAsync(3000)
  expect(wrapper.text()).toContain('正在恢复数据，系统暂停使用')
  vi.mocked(read).mockResolvedValueOnce(state({ jobs: [{ ...running, id: 10, status: 'succeeded', detail: '已恢复' }] }))
  await vi.advanceTimersByTimeAsync(5000)
  await flushPromises()
  expect(wrapper.text()).not.toContain('系统暂停使用')
  vi.useRealTimers()
  wrapper.unmount()
})
