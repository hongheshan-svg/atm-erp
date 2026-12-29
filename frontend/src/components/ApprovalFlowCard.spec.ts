import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, expect, test, vi } from 'vitest'
import ApprovalFlowCard from './ApprovalFlowCard.vue'

const readMock = vi.fn()
vi.mock('../api', () => ({ read: (...args: unknown[]) => readMock(...args) }))

beforeEach(() => {
  readMock.mockReset()
})

test('fetches record approval flow and renders actor names, usernames, and roles', async () => {
  readMock.mockResolvedValue({
    resource: 'purchaseorder:12',
    has_flow: true,
    waiting_on_me: true,
    steps: [
      {
        label: '提交',
        state: 'done',
        who: '小李',
        who_detail: '小李（li · 采购员）',
        actors: [{ name: '小李', username: 'li', roles: ['采购员'] }],
        actor_total: 1,
        role_hint: '提交人',
        at: '2026-10-01T08:00:00Z',
        note: '',
      },
      {
        label: '经理审批',
        state: 'now',
        who: '王经理',
        who_detail: '王经理（wang · 采购经理/项目经理）',
        actors: [{ name: '王经理', username: 'wang', roles: ['采购经理', '项目经理'] }],
        actor_total: 1,
        role_hint: '采购/项目经理',
        at: null,
        note: '',
      },
      {
        label: '下单',
        state: 'todo',
        who: '',
        who_detail: '',
        actors: [],
        actor_total: 0,
        role_hint: '采购',
        at: null,
        note: '',
      },
    ],
  })

  const wrapper = mount(ApprovalFlowCard, { props: { resource: 'purchaseorder:12' } })
  await flushPromises()

  expect(readMock).toHaveBeenCalledWith('/business/approval-progress/', { resource: 'purchaseorder:12' })
  const text = wrapper.text()
  expect(text).toContain('审批流程')
  expect(text).toContain('待我处理')
  expect(text).toContain('当前节点：经理审批 · 等 王经理（wang · 采购经理/项目经理）')
  expect(text).toContain('@li')
  expect(text).toContain('采购员')
  expect(text).toContain('等 王经理')
  expect(text).toContain('@wang')
  expect(text).toContain('采购经理')
  expect(text).toContain('项目经理')
  expect(text).toContain('待 采购 办理')
})

test('renders inline progress prop directly without making an API call', async () => {
  const wrapper = mount(ApprovalFlowCard, {
    props: {
      compact: true,
      progress: {
        waiting_on_me: false,
        steps: [
          {
            label: '总经理审批',
            state: 'no',
            who: '张总',
            who_detail: '张总（zhang · 总经理）',
            actors: [{ name: '张总', username: 'zhang', roles: ['总经理'] }],
            actor_total: 1,
            role_hint: '总经理',
            at: null,
            note: '请补充报价对比',
          },
        ],
      },
    },
  })
  await flushPromises()

  expect(readMock).not.toHaveBeenCalled()
  expect(wrapper.text()).toContain('在「总经理审批」未通过')
  expect(wrapper.text()).toContain('@zhang')
  expect(wrapper.text()).toContain('总经理')
  expect(wrapper.text()).toContain('请补充报价对比')
})

test('renders nothing when record has no approval flow', async () => {
  readMock.mockResolvedValue({ resource: 'item:5', has_flow: false, steps: [] })
  const wrapper = mount(ApprovalFlowCard, { props: { resource: 'item:5' } })
  await flushPromises()
  expect(wrapper.find('.approval-flow').exists()).toBe(false)
})
