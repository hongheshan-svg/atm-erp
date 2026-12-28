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

it('写明每个节点的姓名、用户名、角色、当前办理人及未通过原因', async () => {
  vi.mocked(read).mockResolvedValue({
    results: [{
      key: 'purchase:1',
      kind: '采购',
      title: 'PO-1',
      amount: '2500.00',
      link: '/purchases',
      waiting_on_me: true,
      steps: [
        { label: '提交', state: 'done', who: '小李', who_detail: '小李（li · 采购员）', actors: [{ name: '小李', username: 'li', roles: ['采购员'] }], actor_total: 1, role_hint: '提交人', at: null, note: '' },
        { label: '总经理审批', state: 'now', who: '张总', who_detail: '张总（zhang · 总经理）', actors: [{ name: '张总', username: 'zhang', roles: ['总经理'] }], actor_total: 1, role_hint: '总经理', at: null, note: '' },
        { label: '下单', state: 'todo', who: '', who_detail: '', actors: [], actor_total: 0, role_hint: '采购', at: null, note: '' },
        { label: '审核', state: 'no', who: '王经理', who_detail: '王经理（wang · 采购经理）', actors: [{ name: '王经理', username: 'wang', roles: ['采购经理'] }], actor_total: 1, role_hint: '采购经理', at: null, note: '价格偏高' },
      ],
    }],
  })
  const wrapper = await render()
  expect(wrapper.text()).toContain('待我处理')
  expect(wrapper.text()).toContain('当前节点：总经理审批 · 等 张总（zhang · 总经理）')
  const items = wrapper.findAll('li').map(item => item.text())
  expect(items[0]).toContain('小李')
  expect(items[0]).toContain('@li')
  expect(items[0]).toContain('采购员')
  expect(items[1]).toContain('等 张总')
  expect(items[1]).toContain('@zhang')
  expect(items[1]).toContain('总经理')
  expect(items[2]).toContain('待 采购 办理')
  expect(items[3]).toContain('价格偏高')
})

it('没有在办的或读不到时不显示', async () => {
  vi.mocked(read).mockResolvedValue({ results: [] })
  expect((await render()).find('section').exists()).toBe(false)
  vi.mocked(read).mockRejectedValue(new Error('x'))
  expect((await render()).find('section').exists()).toBe(false)
})
