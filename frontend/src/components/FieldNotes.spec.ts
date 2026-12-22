import { beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount, DOMWrapper } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { read, write } from '../api'
import FieldNotes from './FieldNotes.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))
beforeEach(() => { vi.resetAllMocks(); document.body.innerHTML = '' })

const card = (values: object) => ({
  kind: 'task', excerpt: '原话', title: '复查护罩', detail: '', task_kind: 'assembly', stage: 'fat', project: 1,
  project_candidates: [1], task: null, delivery: null, assignee: 5, date: '2026-10-07', hours: '', other_person: '', warnings: [], ...values,
})
const project = { id: 1, code: 'P1', name: '装配线', status: 'active', manager_name: '张经理', task_kinds: ['assembly'], punch: false }
async function organise(items: object[], rights = project) {
  vi.mocked(read).mockImplementation(async (_path: string, params: any) => params?.project
    ? { members: [{ id: 5, name: '老王' }], tasks: [{ id: 3, title: '接线', assignee_name: '我' }], deliveries: [] }
    : { ready: true, documents: true, name: '测试服务商' })
  vi.mocked(write).mockResolvedValueOnce({ items, projects: [rights], notices: [] })
  const wrapper = mount(FieldNotes, { attachTo: document.body, global: { plugins: [ElementPlus] } })
  await flushPromises()
  await wrapper.get('button').trigger('click')
  await flushPromises()
  const body = new DOMWrapper(document.body)
  await body.get('textarea[aria-label="现场情况"]').setValue('下周三让老王复查护罩')
  await body.get('form').trigger('submit')
  await flushPromises()
  return { wrapper, body }
}
const buttons = (body: DOMWrapper<Element>, label: string) => body.findAll('button').filter(button => button.text() === label)

it('没启用 AI 时不显示入口', async () => {
  vi.mocked(read).mockResolvedValue({ ready: false })
  const wrapper = mount(FieldNotes, { global: { plugins: [ElementPlus] } })
  await flushPromises()
  expect(wrapper.text()).toBe('')
})

it('逐条保存走原接口，连点两次只提交一次', async () => {
  const { body, wrapper } = await organise([card({}), card({ kind: 'time', task: 3, hours: '3.5', date: '2026-09-29' })])
  let finish!: (value: object) => void
  vi.mocked(write).mockReturnValueOnce(new Promise(done => { finish = done }))
  const save = buttons(body, '保存')[0]!
  await save.trigger('click')
  await save.trigger('click')
  finish({ id: 9 })
  await flushPromises()
  expect(write).toHaveBeenCalledTimes(2)
  expect(vi.mocked(write).mock.calls[1]!.slice(0, 2)).toEqual(['/business/tasks/', { project: 1, kind: 'assembly', title: '复查护罩', description: '', assignee: 5, due_date: '2026-10-07' }])
  expect(body.text()).toContain('已保存')
  expect(wrapper.emitted('changed')).toHaveLength(1)
  vi.mocked(write).mockRejectedValueOnce(new Error('工时超限')).mockResolvedValueOnce({})
  await buttons(body, '保存')[0]!.trigger('click')
  await flushPromises()
  await buttons(body, '保存')[0]!.trigger('click')
  await flushPromises()
  const [first, again] = vi.mocked(write).mock.calls.slice(2)
  expect(first!.slice(0, 2)).toEqual(['/business/time/self-drafts/', { task: 3, date: '2026-09-29', hours: '3.5', reason: '复查护罩' }])
  expect(again![2]).toBe(first![2])
})

it('没有权限、替别人报工时、归不了类的条目没有保存按钮', async () => {
  const { body } = await organise(
    [card({}), card({ kind: 'punch' }), card({ kind: 'time', other_person: '张三' }), card({ kind: 'other' })],
    { ...project, task_kinds: [] },
  )
  expect(buttons(body, '保存')).toHaveLength(0)
  expect(body.text()).toContain('请找项目经理 张经理')
  expect(body.text()).toContain('不能替“张三”报工时')
})

it('项目没对上时留空，选了项目才能保存', async () => {
  const { body } = await organise([card({ project: null, assignee: null })])
  expect(buttons(body, '保存')[0]!.attributes('disabled')).toBeDefined()
  await body.get('select[data-field="project"]').setValue('1')
  await flushPromises()
  expect(body.text()).toContain('请选择执行人')
})
