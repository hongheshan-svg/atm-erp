import { flushPromises, shallowMount } from '@vue/test-utils'
import { beforeEach, expect, it, vi } from 'vitest'
import { read, write } from '../api'
import { user } from '../session'
import FinanceAutoMatchBar from './FinanceAutoMatchBar.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

const stubs = {
  ElButton: { props: ['disabled', 'loading'], template: '<button :disabled="disabled"><slot /></button>' },
  ElAlert: { props: ['title'], template: '<p role="status">{{ title }}</p>' },
  ElTag: { template: '<span><slot /></span>' },
  ElDialog: { template: '<div class="dialog-stub"><slot /><slot name="footer" /></div>' },
}

beforeEach(() => {
  vi.resetAllMocks()
  user.value = { id: 1, roles: ['finance'] }
})

it('展示确定流水与疑点条数，支持展开明细并一键自动匹配后刷新列表', async () => {
  vi.mocked(read)
    .mockResolvedValueOnce({
      ready_count: 2,
      doubt_count: 1,
      manual_count: 1,
      ready: [
        { id: 10, date: '2026-08-01', counterparty: '中国工商银行', amount: '-15.00', label: '非经营往来核销：银行手续费 / 工本费 · 15.00', basis: '摘要含「手续费」' },
        { id: 11, date: '2026-08-02', counterparty: '甲客户', amount: '4000.00', label: '汇总认领到 P1 的 2 笔应收（4000.00）', basis: '金额等于该项目全部未结应收合计' },
      ],
      doubt: [
        { id: 12, date: '2026-08-03', counterparty: '乙供应商', amount: '-300.00', label: '核销对账单', reason: '实际付到尾号 9999 的账号，与档案不一致' },
      ],
    })
    .mockResolvedValueOnce({ ready_count: 0, doubt_count: 1, manual_count: 1, ready: [], doubt: [] })
  vi.mocked(write).mockResolvedValueOnce({ count: 2, done: [{ id: 10 }, { id: 11 }], skipped: [{ id: 12 }], failed: [] })

  const wrapper = shallowMount(FinanceAutoMatchBar, {
    props: { resource: 'bank-records', projectId: 7, revision: 1 },
    global: { stubs },
  })
  await flushPromises()
  expect(read).toHaveBeenCalledWith('/business/bank-records/auto-apply/', { project: 7 })
  expect(wrapper.text()).toContain('已识别 2 笔确定流水可直接自动匹配')
  expect(wrapper.text()).toContain('另有 1 笔存在疑点需人工核对')
  expect(wrapper.text()).toContain('已跳过 1 笔人工撤销记录')

  await wrapper.findAll('button').find(b => b.text() === '查看明细')!.trigger('click')
  expect(wrapper.text()).toContain('银行手续费')
  expect(wrapper.text()).toContain('尾号 9999')

  await wrapper.findAll('button').find(b => b.text().startsWith('一键自动匹配确定流水'))!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/bank-records/auto-apply/', { project: 7 }, expect.any(String))
  expect(wrapper.emitted('changed')).toHaveLength(1)
  expect(wrapper.text()).toContain('已自动匹配 2 笔流水；1 笔存在疑点已留给人工核对')
  wrapper.unmount()
})

it('非财务角色不请求接口且不渲染自动匹配条', async () => {
  user.value = { id: 2, roles: ['purchaser'] }
  const wrapper = shallowMount(FinanceAutoMatchBar, {
    props: { resource: 'acceptance-bills', revision: 1 },
    global: { stubs },
  })
  await flushPromises()
  expect(read).not.toHaveBeenCalled()
  expect(wrapper.find('.auto-match-bar').exists()).toBe(false)
  wrapper.unmount()
})

it('支持联合结算一键核销、待对账指引展示与 AI 智能对账批量勾选确认', async () => {
  vi.mocked(read)
    .mockResolvedValueOnce({
      ready_count: 0,
      doubt_count: 0,
      manual_count: 0,
      pending_reconciliation_count: 1,
      combo_ready_count: 1,
      combo_doubt_count: 0,
      unmatched_count: 3,
      ai: { ready: true, name: 'DeepSeek' },
      ready: [],
      doubt: [],
      pending_reconciliation: [
        {
          id: 21,
          date: '2026-08-05',
          counterparty: '丙供应商',
          amount: '-800.00',
          label: '待先对账：PO-001（800.00），请先生成并确认付款对账单后再核销',
          guidance_link: '/finance?section=entries',
        },
      ],
      combo_ready: [
        {
          key: 'combo:abc123',
          partner_name: '甲客户',
          total: '10000.00',
          label: '联合结算（银行流水 2026-08-01 ¥4000.00 + 银行承兑 2026-08-02 ¥6000.00）→ 设备发货款',
          basis: '银行流水与承兑汇票合计 ¥10000.00，与单笔精确相等',
        },
      ],
      combo_doubt: [],
    })
    .mockResolvedValueOnce({
      ready_count: 0,
      doubt_count: 0,
      manual_count: 0,
      pending_reconciliation_count: 1,
      combo_ready_count: 0,
      combo_doubt_count: 0,
      unmatched_count: 2,
      ai: { ready: true, name: 'DeepSeek' },
      ready: [],
      doubt: [],
      pending_reconciliation: [],
      combo_ready: [],
      combo_doubt: [],
    })
    .mockResolvedValueOnce({
      ready_count: 0,
      doubt_count: 0,
      manual_count: 0,
      pending_reconciliation_count: 0,
      combo_ready_count: 0,
      combo_doubt_count: 0,
      unmatched_count: 0,
      ai: { ready: true, name: 'DeepSeek' },
      ready: [],
      doubt: [],
      pending_reconciliation: [],
      combo_ready: [],
      combo_doubt: [],
    })

  vi.mocked(write)
    // 1) 一键核销联合结算
    .mockResolvedValueOnce({ count: 1, done: [{ key: 'combo:abc123' }], failed: [] })
    // 2) AI 智能对账分析
    .mockResolvedValueOnce({
      ai_ready: true,
      provider_name: 'DeepSeek',
      message: 'AI 已分析 2 条未匹配记录，生成 2 条校验通过的对账建议。',
      suggestions: [
        {
          key: 'ai:bank:31',
          source_kind: 'bank',
          source_id: 31,
          date: '2026-08-06',
          counterparty: '电信公司',
          amount: '-1200.00',
          remaining: '1200.00',
          direction: 'out',
          action: 'company_expense',
          target: 5,
          amount_to_apply: '1200.00',
          items: [],
          confidence: 'high',
          match_type: '公司费用识别',
          label: '核销公司费用：宽带年费 · ¥1200.00',
          reason: '摘要写明光纤年费',
          warnings: [],
          is_partial: false,
          executable: true,
          guidance_link: '',
          default_checked: true,
        },
        {
          key: 'ai:bank:32',
          source_kind: 'bank',
          source_id: 32,
          date: '2026-08-07',
          counterparty: '王总代付',
          amount: '3000.00',
          remaining: '3000.00',
          direction: 'in',
          action: 'allocate',
          target: 9,
          items: [{ entry: 9, amount: '2000.00', label: '第一项目进度款' }, { entry: 10, amount: '1000.00', label: '第二项目尾款' }],
          confidence: 'high',
          match_type: '代付识别',
          label: '认领到应收 ¥3000.00：预付款',
          reason: '摘要写明代付甲客户',
          warnings: ['对方户名与客户名称不同，请确认代付关系'],
          is_partial: false,
          executable: true,
          guidance_link: '',
          default_checked: false,
        },
      ],
    })
    // 3) 批量确认勾选的 AI 建议
    .mockResolvedValueOnce({ count: 2, done: [{ source_kind: 'bank', source_id: 31 }, { source_kind: 'bank', source_id: 32 }], failed: [] })

  const wrapper = shallowMount(FinanceAutoMatchBar, {
    props: { resource: 'bank-records', revision: 1 },
    global: { stubs },
  })
  await flushPromises()

  expect(wrapper.text()).toContain('已识别 1 组银行流水与承兑汇票联合结算可直接核销')
  await wrapper.findAll('button').find(b => b.text().startsWith('一键核销联合结算'))!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenNthCalledWith(1, '/business/smart-reconcile/apply-combos/', {}, expect.any(String))
  expect(wrapper.emitted('changed')).toHaveLength(1)

  // 点击 AI 智能对账
  await wrapper.findAll('button').find(b => b.text().startsWith('AI 智能对账'))!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenNthCalledWith(2, '/business/smart-reconcile/ai-analyze/', { scope: 'bank' }, expect.any(String))

  // 默认只勾选无风险提醒的高置信项（1 条）
  expect(wrapper.text()).toContain('批量确认勾选的 AI 建议（1）')
  expect(wrapper.text()).toContain('对方户名与客户名称不同')
  expect(wrapper.text()).toContain('第二项目尾款')

  // 手动全选可执行项（2 条）后批量确认
  await wrapper.findAll('button').find(b => b.text() === '全选可执行项')!.trigger('click')
  expect(wrapper.text()).toContain('批量确认勾选的 AI 建议（2）')
  await wrapper.findAll('button').find(b => b.text().startsWith('批量确认勾选的 AI 建议'))!.trigger('click')
  await flushPromises()

  expect(write).toHaveBeenNthCalledWith(
    3,
    '/business/smart-reconcile/apply-ai/',
    expect.objectContaining({
      items: expect.arrayContaining([
        expect.objectContaining({ source_kind: 'bank', source_id: 31, action: 'company_expense' }),
        expect.objectContaining({ source_kind: 'bank', source_id: 32, action: 'allocate' }),
      ]),
    }),
    expect.any(String),
  )
  expect(wrapper.emitted('changed')).toHaveLength(2)
  expect(wrapper.text()).toContain('已确认并入账 2 条 AI 对账建议')
  wrapper.unmount()
})

it('支持打开银行流水聚类批量清淤弹窗并执行勾选归类', async () => {
  vi.mocked(read)
    .mockResolvedValueOnce({
      ready_count: 0,
      doubt_count: 0,
      manual_count: 0,
      pending_reconciliation_count: 0,
      combo_ready_count: 0,
      combo_doubt_count: 0,
      unmatched_count: 5,
      ai: { ready: true, name: 'DeepSeek' },
      ready: [],
      doubt: [],
      pending_reconciliation: [],
      combo_ready: [],
      combo_doubt: [],
    })
    .mockResolvedValueOnce({
      ready_count: 0,
      doubt_count: 0,
      manual_count: 0,
      pending_reconciliation_count: 0,
      combo_ready_count: 0,
      combo_doubt_count: 0,
      unmatched_count: 1,
      ai: { ready: true, name: 'DeepSeek' },
      ready: [],
      doubt: [],
      pending_reconciliation: [],
      combo_ready: [],
      combo_doubt: [],
    })

  vi.mocked(write)
    .mockResolvedValueOnce({
      total_unmatched_count: 5,
      ready_row_count: 4,
      ai: { ready: true, name: 'DeepSeek' },
      clusters: [
        {
          key: 'out:elec',
          direction_label: '支出',
          counterparty: '深圳供电局',
          count: 4,
          total_amount: '3200.00',
          action: 'company_expense',
          category: 'utilities',
          action_label: '公司费用 · 水电网通讯',
          confidence: 'high',
          reason: '公用事业水电单位支出',
          executable: true,
          default_checked: true,
          bank_ids: [101, 102, 103, 104],
        },
      ],
    })
    .mockResolvedValueOnce({ applied_rows: 4, learned_counterparties: 1 })

  const wrapper = shallowMount(FinanceAutoMatchBar, {
    props: { resource: 'bank-records', revision: 1 },
    global: { stubs },
  })
  await flushPromises()
  const openBtn = wrapper.findAll('button').find(b => b.text() === '批量清淤归类')
  expect(openBtn).toBeTruthy()
  await openBtn!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenNthCalledWith(1, '/business/smart-reconcile/triage/', { use_ai: false }, expect.any(String))
  expect(wrapper.text()).toContain('深圳供电局')

  const execBtn = wrapper.findAll('button').find(b => b.text().startsWith('执行所选归类'))
  await execBtn!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenNthCalledWith(
    2,
    '/business/smart-reconcile/triage-apply/',
    {
      items: [
        {
          action: 'company_expense',
          category: 'utilities',
          counterparty: '深圳供电局',
          reason: '公用事业水电单位支出',
          bank_ids: [101, 102, 103, 104],
        },
      ],
    },
    expect.any(String),
  )
  expect(wrapper.emitted('changed')).toHaveLength(1)
  expect(wrapper.text()).toContain('已完成批量清淤入账 4 笔银行流水')
  wrapper.unmount()
})

it('连续分析保留已查记录，按游标接力并在切换项目时清空', async () => {
  vi.mocked(read).mockResolvedValue({ unmatched_count: 31, ai: { ready: true } })
  vi.mocked(write)
    .mockResolvedValueOnce({ message: '第一批', analyzed_count: 15, suggestions: [], next_cursor: 'p2' })
    .mockResolvedValueOnce({ analyzed_count: 15, registered_review: 1, suggestions: [], next_cursor: 'p3' })
    .mockResolvedValueOnce({ analyzed_count: 1, suggestions: [] })
  const wrapper = shallowMount(FinanceAutoMatchBar, {
    props: { resource: 'bank-records', revision: 1, projectId: 7 }, global: { stubs },
  })
  await flushPromises()
  const click = async (label: string) => {
    await wrapper.findAll('button').find(b => b.text().startsWith(label))!.trigger('click')
    await flushPromises()
  }
  await click('AI 智能对账')
  expect(wrapper.text()).toContain('继续下一批')
  await click('连续分析至多 5 批')
  expect(vi.mocked(write).mock.calls.map(call => call[1])).toEqual([
    { project: 7, scope: 'bank' }, { project: 7, scope: 'bank', cursor: 'p2' }, { project: 7, scope: 'bank', cursor: 'p3' },
  ])
  expect(wrapper.text()).toContain('已分析 31 条')
  expect(wrapper.text()).toContain('1 笔已登记')
  expect(wrapper.text()).not.toContain('继续下一批')
  await wrapper.setProps({ projectId: 99 })
  expect(wrapper.text()).not.toContain('已分析 31 条')
  wrapper.unmount()
})

it('更换财务账号后丢弃旧账号迟到的结果和续查入口', async () => {
  vi.mocked(read).mockResolvedValue({ unmatched_count: 2, ai: { ready: true } })
  let finish!: (result: Record<string, unknown>) => void
  vi.mocked(write).mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  const wrapper = shallowMount(FinanceAutoMatchBar, {
    props: { resource: 'acceptance-bills', revision: 1 }, global: { stubs },
  })
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text().startsWith('AI 智能对账'))!.trigger('click')
  user.value = { id: 2, roles: ['finance'] }
  await flushPromises()
  finish({ message: '原账号记录', next_cursor: 'p2' })
  await flushPromises()
  expect(wrapper.text()).not.toContain('原账号记录')
  expect(wrapper.text()).not.toContain('继续下一批')
  wrapper.unmount()
})
