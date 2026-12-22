import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { read } from '../api'
import { actionCommand } from '../business'
import { materialEditor } from '../session'
import type { Command } from '../types'
import ActionDialog from './ActionDialog.vue'
import DuplicateItems from './DuplicateItems.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn(), all: vi.fn() }))
vi.mock('../business', () => ({ actionCommand: vi.fn(), createCommand: vi.fn(), display: vi.fn() }))
vi.mock('../session', async original => ({ ...await original<typeof import('../session')>(), materialEditor: vi.fn() }))
beforeEach(() => { vi.resetAllMocks(); document.body.innerHTML = '' })
const item = (id: number, extra = {}) => ({ id, code: `M${id}`, name: '气缸', specification: 'SC50-100', stock: '3', bom_lines: 1, purchase_lines: 0, bom_projects: [{ id: 7, code: 'P7' }], ...extra })
const open = async (items: unknown[], editor = true) => {
  vi.mocked(materialEditor).mockReturnValue(editor)
  vi.mocked(read).mockImplementation(async (path: string) => path.endsWith('duplicates/') ? { count: 1, results: [{ verdict: 'same', total: 2, items }] } : path.endsWith('judge-similar/') ? { ready: false } : { id: 1, code: 'M1' })
  const wrapper = mount(DuplicateItems, { attachTo: document.body, global: { plugins: [ElementPlus], stubs: { ActionDialog: true, ListPagination: true, RouterLink: { props: ['to'], template: '<a :data-to="typeof to === \'string\' ? to : to.path"><slot /></a>' } } } })
  await wrapper.get('button').trigger('click')
  await flushPromises()
  return wrapper
}
const buttons = () => [...document.querySelectorAll('button')].filter(button => button.textContent?.trim() === '停用或修改')

it('按组列出库存和引用，停用走原有编辑表单', async () => {
  const wrapper = await open([item(1), item(2)])
  expect(document.body.textContent).toContain('库存 3 · BOM 1 行 · 采购 0 行')
  expect(document.querySelector('[data-to="/projects/7?tab=bom"]')).not.toBeNull()
  vi.mocked(actionCommand).mockResolvedValue({ title: '编辑', path: '/business/items/1/', fields: [] } as Command)
  buttons()[0]!.click()
  await flushPromises()
  expect((wrapper.getComponent(ActionDialog).props('command') as Command).notice!.text).toContain('启用')
})

it('没有权限的数量不显示，也没有停用按钮', async () => {
  await open([item(1, { stock: null, purchase_lines: null }), item(2)], false)
  expect(document.body.textContent).toContain('BOM 1 行')
  expect(document.body.textContent).not.toContain('库存 null')
  expect(buttons()).toHaveLength(0)
})
