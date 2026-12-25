import { flushPromises, mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import { read } from '../api'
import ApprovalProgress from './ApprovalProgress.vue'

vi.mock('../api', () => ({ read: vi.fn() }))
async function render() {
  const wrapper = mount(ApprovalProgress, { props: { revision: 0 }, global: { stubs: { RouterLink: { template: '<a><slot /></a>' } } } })
  await flushPromises()
  return wrapper
}

it('写明谁批过、现在等谁、没通过的原因', async () => {
  vi.mocked(read).mockResolvedValue({ results: [{ key: 'purchase:1', kind: '采购', title: 'PO-1', amount: '2500.00', link: '/purchases', steps: [
    { label: '提交', state: 'done', who: '小李', at: null, note: '' },
    { label: '总经理审批', state: 'now', who: '张总', at: null, note: '' },
    { label: '下单', state: 'todo', who: '', at: null, note: '' },
    { label: '审核', state: 'no', who: '王经理', at: null, note: '价格偏高' },
  ] }] })
  const items = (await render()).findAll('li').map(item => item.text())
  expect(items[0]).toContain('小李')
  expect(items[1]).toContain('等 张总')
  expect(items[2]).toContain('还没到')
  expect(items[3]).toContain('价格偏高')
})

it('没有在办的或读不到时不显示', async () => {
  vi.mocked(read).mockResolvedValue({ results: [] })
  expect((await render()).find('section').exists()).toBe(false)
  vi.mocked(read).mockRejectedValue(new Error('x'))
  expect((await render()).find('section').exists()).toBe(false)
})
