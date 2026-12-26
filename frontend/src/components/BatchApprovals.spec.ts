import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, expect, it, vi } from 'vitest'

const { read, write, confirm } = vi.hoisted(() => ({ read: vi.fn(), write: vi.fn(), confirm: vi.fn() }))
vi.mock('../api', () => ({ read, write }))
vi.mock('element-plus', () => ({ ElMessageBox: { confirm } }))
import BatchApprovals from './BatchApprovals.vue'

const row = (id: number, extra = {}) => ({ type: 'purchase', type_label: '采购', id, code: `PO${id}`, title: '甲厂', amount: '100.10', applicant: '小李', version: `v${id}`, link: '/purchases', blocked: '', warnings: [], note: '', ...extra })
const stubs = { 'router-link': { template: '<a><slot /></a>' }, 'el-alert': { props: ['title'], template: '<p class="alert">{{ title }}</p>' }, 'el-button': { props: ['disabled', 'loading'], template: '<button :disabled="disabled"><slot /></button>' } }
const open = async () => { const view = mount(BatchApprovals, { props: { revision: 1 }, global: { stubs } }); await flushPromises(); return view }
beforeEach(() => {
  vi.clearAllMocks()
  confirm.mockResolvedValue('confirm')
  read.mockResolvedValue({ results: [row(1), row(2), row(3, { blocked: '超预算' }), row(4, { warnings: ['超出 BOM'] })] })
})

it('approves everything routine after showing count and total, and leaves the rest', async () => {
  write.mockResolvedValue({ approved: 1, failed: 1, results: [{ type: 'purchase', id: 1, ok: true, message: '已批准' }, { type: 'purchase', id: 2, ok: false, message: '单据已变化' }] })
  const view = await open()
  await view.findAll('button')[1]!.trigger('click'); await flushPromises()
  expect(confirm.mock.calls[0]![0]).toContain('共 2 张')
  expect(confirm.mock.calls[0]![0]).toContain('200.20')
  expect(confirm.mock.calls[0]![0]).toContain('另有 2 张')
  expect(write.mock.calls[0]![1]).toEqual({ items: [{ type: 'purchase', id: 1, version: 'v1' }, { type: 'purchase', id: 2, version: 'v2' }] })
  expect(view.text()).toContain('1 张没有批')
  expect(view.text()).toContain('单据已变化')
  expect(view.emitted('changed')).toHaveLength(1)
})

it('lets a reviewed warning be picked, never a blocked one, and reuses the key after a lost reply', async () => {
  const view = await open()
  const boxes = view.findAll('input[type=checkbox]')
  expect(boxes[2]!.attributes('disabled')).toBeDefined()
  await boxes[3]!.setValue(true)
  write.mockRejectedValue(new Error('网络中断'))
  for (let i = 0; i < 2; i++) { await view.findAll('button')[0]!.trigger('click'); await flushPromises() }
  expect(write.mock.calls.map(call => call[1].items[0].id)).toEqual([4, 4])
  expect(write.mock.calls[0]![2]).toBe(write.mock.calls[1]![2])
  expect(view.find('.alert').text()).toContain('网络中断')
})

it('does nothing when the person backs out', async () => {
  confirm.mockRejectedValue('cancel')
  const view = await open()
  await view.findAll('button')[1]!.trigger('click'); await flushPromises()
  expect(write).not.toHaveBeenCalled()
})
