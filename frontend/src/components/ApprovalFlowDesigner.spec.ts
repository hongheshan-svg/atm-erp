import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import ApprovalFlowDesigner, { type FlowConfig, type FlowMeta } from './ApprovalFlowDesigner.vue'

const META: FlowMeta[] = [
  {
    key: 'purchase',
    label: '采购单审批',
    summary: '采购员提交后逐级审批。',
    configured: false,
    allow_amount: true,
    allow_skip_creator: false,
    two_stage: null,
    domain_roles: [
      { code: 'purchase_manager', label: '采购经理' },
      { code: 'manager', label: '项目经理' },
      { code: 'general_manager', label: '总经理' },
    ],
    eligible_users: [
      { id: 2, username: 'liumin', name: '刘敏', roles: ['项目经理', '采购经理'] },
      { id: 26, username: 'zhengshan', name: '郑山', roles: ['总经理'] },
    ],
    config: {
      strict_order: true,
      auto_skip_creator: false,
      steps: [
        { key: 'pm', label: '采购经理审批', mode: 'role', roles: ['purchase_manager'], user_ids: [], min_amount: null },
        { key: 'boss', label: '总经理终审', mode: 'role', roles: ['general_manager'], user_ids: [], min_amount: '1000.00' },
      ],
    },
    default: {
      strict_order: true,
      auto_skip_creator: false,
      steps: [
        { key: 'pm', label: '采购经理审批', mode: 'role', roles: ['purchase_manager'], user_ids: [], min_amount: null },
        { key: 'boss', label: '总经理终审', mode: 'role', roles: ['general_manager'], user_ids: [], min_amount: '1000.00' },
      ],
    },
  },
  {
    key: 'supplier_reconciliation',
    label: '供应商对账（月度/结算/退款）',
    summary: '采购发起后依次复核并确认。',
    configured: true,
    allow_amount: true,
    allow_skip_creator: true,
    two_stage: ['review', 'final'],
    domain_roles: [
      { code: 'purchase_manager', label: '采购经理' },
      { code: 'finance', label: '财务' },
    ],
    eligible_users: [
      { id: 2, username: 'liumin', name: '刘敏', roles: ['项目经理', '采购经理'] },
      { id: 16, username: 'huangzeman', name: '黄泽曼', roles: ['财务'] },
    ],
    config: {
      strict_order: true,
      auto_skip_creator: true,
      steps: [
        { key: 'pm', label: '采购经理复核', mode: 'role', roles: ['purchase_manager'], user_ids: [], min_amount: null, stage: 'review' },
        { key: 'fin', label: '财务确认', mode: 'role', roles: ['finance'], user_ids: [], min_amount: null, stage: 'final' },
      ],
    },
    default: {
      strict_order: true,
      auto_skip_creator: true,
      steps: [
        { key: 'pm', label: '采购经理复核', mode: 'role', roles: ['purchase_manager'], user_ids: [], min_amount: null, stage: 'review' },
        { key: 'fin', label: '财务确认', mode: 'role', roles: ['finance'], user_ids: [], min_amount: null, stage: 'final' },
      ],
    },
  },
]

describe('ApprovalFlowDesigner', () => {
  it('renders live resolved approvers with usernames and emits updated flow on adding a node', async () => {
    const wrapper = mount(ApprovalFlowDesigner, {
      props: {
        meta: META,
        modelValue: {},
        editable: true,
      },
      global: {
        stubs: {
          'el-button': {
            template: '<button :disabled="disabled" @click="$emit(\'click\', $event)"><slot /></button>',
            props: ['disabled', 'size', 'type', 'plain'],
          },
        },
      },
    })

    expect(wrapper.text()).toContain('采购经理审批')
    expect(wrapper.text()).toContain('刘敏 @liumin')
    expect(wrapper.text()).toContain('郑山 @zhengshan')
    expect(wrapper.text()).toContain('> ¥1000.00')

    const addBtn = wrapper.findAll('button').find((b) => b.text().includes('添加审批节点'))
    expect(addBtn).toBeTruthy()
    await addBtn!.trigger('click')

    const emitted = wrapper.emitted('update:modelValue')
    expect(emitted).toBeTruthy()
    const updated = emitted![0][0] as Record<string, FlowConfig>
    expect(updated.purchase.steps).toHaveLength(3)
    expect(updated.purchase.strict_order).toBe(true)
  })

  it('switches to user mode and pins a specific employee', async () => {
    const wrapper = mount(ApprovalFlowDesigner, {
      props: {
        meta: META,
        modelValue: { purchase: META[0].config },
        editable: true,
      },
      global: {
        stubs: {
          'el-button': {
            template: '<button :disabled="disabled" @click="$emit(\'click\', $event)"><slot /></button>',
            props: ['disabled', 'size', 'type', 'plain'],
          },
        },
      },
    })

    const userModeBtn = wrapper.findAll('.flow-mode-btn').find((b) => b.text() === '指定人员')
    expect(userModeBtn).toBeTruthy()
    await userModeBtn!.trigger('click')

    const emitted = wrapper.emitted('update:modelValue')
    expect(emitted).toBeTruthy()
    const updated = emitted![0][0] as Record<string, FlowConfig>
    expect(updated.purchase.steps[0].mode).toBe('user')
  })
})
