import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { read, write } from '../api'
import { actionCommand } from '../business'
import type { Command } from '../types'
import ActionDialog from './ActionDialog.vue'
import TitleBlockReader from './TitleBlockReader.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn(), all: vi.fn() }))
vi.mock('../business', () => ({ actionCommand: vi.fn(), createCommand: vi.fn(), display: vi.fn() }))
vi.mock('../session', async original => ({ ...await original<typeof import('../session')>(), materialEditor: () => true }))
beforeEach(() => { vi.resetAllMocks() })
const files = [{ id: 5, original_name: '图.pdf' }, { id: 6, original_name: '图.dwg' }]
const open = async (status = { ready: true, documents: true, name: '测试AI' }) => {
  vi.mocked(read).mockImplementation(async (path: string) => path.endsWith('judge-similar/') ? status : { id: 3 })
  const wrapper = mount(TitleBlockReader, { props: { item: { id: 3 }, files }, global: { plugins: [ElementPlus], stubs: { ActionDialog: true } } })
  await flushPromises()
  return wrapper
}
const click = async (wrapper: Awaited<ReturnType<typeof open>>, text: string) => {
  await wrapper.findAll('button').find(button => button.text().includes(text))!.trigger('click')
  await flushPromises()
}

it('只给 PDF 和图片识别按钮；空项预填编辑表单，由人保存', async () => {
  const wrapper = await open()
  expect(wrapper.findAll('button')).toHaveLength(1)
  expect(wrapper.text()).toContain('DWG、DXF 不支持识别')
  expect(wrapper.text()).toContain('整页图纸发给 AI（测试AI）')
  vi.mocked(write).mockResolvedValue({ rows: [{ field: 'name', label: '名称', drawing: '底板', system: '板', status: 'differ' }], fill: { drawing_revision: 'A' }, upgrade: null, notices: [] })
  await click(wrapper, '识别标题栏')
  expect(vi.mocked(write).mock.calls[0]!.slice(0, 2)).toEqual(['/business/items/3/read-title-block/', { document: 5 }])
  expect(wrapper.text()).toContain('不一致（系统：板）')
  vi.mocked(actionCommand).mockResolvedValue({ title: '编辑', path: '/x/', fields: [], initial: { name: '板' } } as Command)
  await click(wrapper, '填到编辑表单')
  expect((wrapper.getComponent(ActionDialog).props('command') as Command).initial).toEqual({ name: '板', drawing_revision: 'A' })
  expect(write).toHaveBeenCalledTimes(1)
})

it('版本不同时打开原来的升版表单', async () => {
  const wrapper = await open()
  vi.mocked(write).mockResolvedValue({ rows: [], fill: {}, notices: ['版本和系统不一样：请走“升版”流程'], upgrade: { revision: 'B', lines: [{ id: 9, project: 'P1', assembly_unit: '' }] } })
  await click(wrapper, '识别标题栏')
  expect(wrapper.text()).not.toContain('填到编辑表单')
  vi.mocked(actionCommand).mockResolvedValue({ title: '升版', path: '/u/', fields: [], initial: { quantity: '1' } } as Command)
  await click(wrapper, '在 P1 升版')
  expect(vi.mocked(actionCommand).mock.calls[0]![2]).toBe('升版')
  expect((wrapper.getComponent(ActionDialog).props('command') as Command).initial).toEqual({ quantity: '1', drawing_revision: 'B' })
})

it('没启用 AI 时说明找管理员', async () => {
  const wrapper = await open({ ready: false, documents: false, name: '' })
  expect(wrapper.find('button').exists()).toBe(false)
  expect(wrapper.text()).toContain('请管理员')
})
