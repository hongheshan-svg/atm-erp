import { beforeEach, describe, it, expect, vi } from 'vitest'
import { nextTick, reactive } from 'vue'
import { shallowMount, flushPromises } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import ResourcePanel from './ResourcePanel.vue'
import { user } from '../session'
import { actionNames, endpoint } from '../business'
import { removableResources } from '../modules/deletions'
import { read } from '../api'
import { pageSize, setPageSize } from '../pagination'
import { batchMode } from '../batch-mode'
// 删除入口默认收起；本文件验证开启「批量管理」后的选择与删除，并按每页 10 条构造跨页场景。
batchMode.value = true
pageSize.value = 10
import ListPagination from './ListPagination.vue'
import TransferTools from './TransferTools.vue'
import ActionDialog from './ActionDialog.vue'
import TaskTimeRecords from './TaskTimeRecords.vue'
import RecordDeletionDialog from './RecordDeletionDialog.vue'
import type { Row } from '../types'
const route = reactive<{ query: Record<string, string> }>({ query: {} })
vi.mock('vue-router', () => ({ useRoute: () => route, useRouter: () => ({ replace: vi.fn() }) }))

// 只包一层计数，动作规则仍走真实实现。
vi.mock('../business', async importOriginal => {
  const actual = await importOriginal<typeof import('../business')>()
  return { ...actual, actionNames: vi.fn(actual.actionNames) }
})
vi.mock('../api', () => ({
  read: vi.fn().mockResolvedValue({ count: 0, results: [] }),
  all: vi.fn().mockResolvedValue([]),
  write: vi.fn(),
  download: vi.fn(),
}))

describe('列表创建入口', () => {
  beforeEach(() => { route.query = {}; sessionStorage.clear(); vi.clearAllMocks() })
  it('登记工时回执显示真实小时数，并直接打开所属任务明细', async () => {
    user.value = { id: 1, role: 'admin' }
    vi.mocked(read).mockResolvedValue({ count: 0, results: [] })
    const wrapper = shallowMount(ResourcePanel, { props: { resource: 'tasks', title: '任务' }, global: { plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { BusinessTable: { name: 'BusinessTable', template: '<div />' } } } })
    await flushPromises()
    const vm = wrapper.vm as any
    vm.command = { title: '登记工时', path: '/business/tasks/7/time/', fields: [] }
    await flushPromises()
    wrapper.findComponent(ActionDialog).vm.$emit('saved', { id: 25, task: 7, hours: '9.00', date: '2026-11-09', user_name: '刘工' })
    await flushPromises()
    expect(wrapper.text()).toContain('工时已提交：刘工 · 2026-11-09 · 9.00 小时')
    wrapper.findAllComponents({ name: 'ElButton' }).find(button => button.text() === '查看工时明细')!.vm.$emit('click')
    await flushPromises()
    expect(wrapper.findComponent(TaskTimeRecords).props('taskId')).toBe(7)
    await wrapper.setProps({ projectId: 9 })
    await flushPromises()
    expect(wrapper.findComponent(TaskTimeRecords).exists()).toBe(false)
    expect(wrapper.text()).not.toContain('工时已提交')
    wrapper.unmount()
  })
  it('库存页上下文：收货面板不显示 BOM 下单入口；退料只在原领料流水里作主按钮', async () => {
    user.value = { id: 1, roles: ['admin'] }
    vi.mocked(read).mockResolvedValue({ count: 0, results: [] })
    const mountIt = (props: { resource: string; title: string } & Record<string, unknown>) => shallowMount(ResourcePanel, { props, global: { plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { BusinessTable: { template: '<div />' }, TransferTools: true } } })
    const purchases = mountIt({ resource: 'purchases', title: '采购订单' })
    await flushPromises()
    expect(purchases.text()).toContain('从 BOM 多选下单')
    const receipts = mountIt({ resource: 'purchases', title: '待收货采购', allowCreate: false, params: { status: 'approved' }, emptyHint: '没有待收货的采购单。' })
    await flushPromises()
    expect(receipts.text()).not.toContain('从 BOM 多选下单')
    expect(receipts.text()).toContain('没有待收货的采购单。')
    const issue = { id: 3, kind: 'issue' }
    const moves = mountIt({ resource: 'moves', title: '库存流水' })
    await flushPromises()
    expect((moves.vm as any).primaryAction(issue)).toBeUndefined()
    expect((moves.vm as any).soleAction(issue)).toBe('退料')
    const returns = mountIt({ resource: 'moves', title: '原领料流水', params: { kind: 'issue' } })
    await flushPromises()
    expect((returns.vm as any).primaryAction(issue)).toBe('退料')
    for (const w of [purchases, receipts, moves, returns]) w.unmount()
  })
  it('每行动作按记录与岗位只算一次：重绘（输入搜索词）复用结果，岗位变化后重算', async () => {
    user.value = { id: 1, roles: ['finance'] }
    vi.mocked(read).mockResolvedValue({ count: 2, results: [
      { id: 1, title: '采购款', kind: 'payable', balance: '100', purchase: 5, status: 'open' },
      { id: 2, title: '差旅费', kind: 'expense', balance: '0', status: 'paid' },
    ] })
    const wrapper = shallowMount(ResourcePanel, { props: { resource: 'entries', title: '收付款' }, global: { plugins: [ElementPlus], stubs: { BusinessTable: true } } })
    await flushPromises()
    const vm = wrapper.vm as any
    const view = () => ({ width: vm.actionWidth, rows: vm.records.map((row: Row) => [vm.primaryAction(row), vm.soleAction(row), vm.menuGroups(row).map((group: Row) => `${group.key}:${group.actions.join('/')}`)]) })
    const reference = 'reference:查看收付流水/查看到期明细'
    vi.mocked(actionNames).mockClear()
    const first = view()
    expect(first).toEqual({ width: 180, rows: [
      ['登记收付款', undefined, ['advance:生成对账单/申请预付款核准', reference]],
      [undefined, undefined, ['correct:取消费用', reference]],
    ] })
    expect(view()).toEqual(first)
    expect(actionNames).toHaveBeenCalledTimes(2)
    vm.search = '差旅'
    await nextTick()
    expect(view()).toEqual(first)
    expect(actionNames).toHaveBeenCalledTimes(2)
    user.value = { id: 1, roles: ['member'] }
    expect(view()).toEqual({ width: 96, rows: [[undefined, undefined, [reference]], [undefined, undefined, [reference]]] })
    expect(actionNames).toHaveBeenCalledTimes(4)
    wrapper.unmount()
    vi.mocked(read).mockResolvedValue({ count: 0, results: [] })
  })
  it('空状态：页面给了 emptyHint 就用它，并且不再提示联系同事', async () => {
    user.value = { id: 1, role: 'admin' }
    vi.mocked(read).mockResolvedValue({ count: 0, results: [] })
    const mountIt = (extra: Record<string, unknown>) => shallowMount(ResourcePanel, { props: { resource: 'deliveries', title: '交付批次', ...extra }, global: { plugins: [ElementPlus], stubs: { BusinessTable: true } } })
    const plain = mountIt({})
    await flushPromises()
    expect(plain.text()).toContain('可联系负责此业务的同事处理')
    const hinted = mountIt({ emptyHint: '尚未发货。' })
    await flushPromises()
    expect(hinted.text()).toContain('尚未发货。')
    expect(hinted.text()).not.toContain('联系负责此业务')
    const hidden = mountIt({ hideContactHint: true })
    await flushPromises()
    expect(hidden.text()).not.toContain('联系负责此业务')
    for (const w of [plain, hinted, hidden]) w.unmount()
  })
  it('手机宽度：列表只留名称、状态，其余并入名称格摘要；筛选超过 2 个时收起并显示生效数', async () => {
    const original = window.matchMedia
    window.matchMedia = ((query: string) => ({ matches: true, media: query, addEventListener: vi.fn(), removeEventListener: vi.fn() })) as unknown as typeof window.matchMedia
    try {
      user.value = { id: 1, role: 'admin' }
      vi.mocked(read).mockResolvedValue({ count: 0, results: [] })
      const purchases = shallowMount(ResourcePanel, { props: { resource: 'purchases', title: '采购订单' }, global: { plugins: [ElementPlus], stubs: { BusinessTable: true } } })
      await flushPromises()
      const vm = purchases.vm as any
      expect(vm.shownColumns.map((c: { key: string }) => c.key)).toEqual(['code', 'status'])
      expect(vm.mobileSummary({ supplier_name: '甲供', project_name: '乙项目', total_amount: '1200.50', next_delivery_date: '2026-12-01' })).toEqual(['甲供 · 乙项目', '金额 1,200.50 · 下一交期 2026-12-01'])
      expect(vm.mobileSummary({ supplier_name: '甲供', project_name: '乙项目' })).toEqual(['甲供 · 乙项目'])
      purchases.unmount()
      const items = shallowMount(ResourcePanel, { props: { resource: 'items', title: '物料' }, global: { plugins: [ElementPlus], stubs: { BusinessTable: true } } })
      await flushPromises()
      expect((items.vm as any).mobileSummary({ name: '导轨', specification: 'HSR15', brand: 'THK', unit: '根', part_type: 'standard' })[0]).toBe('导轨 · HSR15 · THK')
      expect((items.vm as any).mobileSummary({ name: '导轨', part_type: 'custom', unit: '根' }).join(' ')).toContain('非标件')
      expect((items.vm as any).mobileSummary({ name: '导轨', part_type: 'standard' }).join(' ')).toContain('标准件')
      expect(items.find('.filter-toggle').exists()).toBe(false)
      items.unmount()
      // 摘要里不能漏出英文枚举值。
      const raw = /\b(custom|standard|supplier|customer|both|receivable|payable|expense|admin|manager)\b/
      for (const [resource, row] of [
        ['partners', { name: '甲', kind: 'supplier', contact: '李', phone: '1', payment_term: 'manual', payment_days: 0 }],
        ['entries', { title: '合同款', kind: 'receivable', balance: '10.00', partner_name: '乙', status: 'open' }],
        ['users', { display_name: '王', username: 'wang', roles: ['admin', 'manager'] }],
        ['tasks', { title: '任务', due_date: '2026-11-01', assignee_name: '赵', stage_label: '设计阶段', status: 'open' }],
      ] as const) {
        const panel = shallowMount(ResourcePanel, { props: { resource, title: resource }, global: { plugins: [ElementPlus], stubs: { BusinessTable: true } } })
        await flushPromises()
        const text = (panel.vm as any).mobileSummary(row).join(' | ')
        expect(text).not.toMatch(raw)
        // 用户名与款项类型已由主列副行展示，窄屏摘要不再重复拼接。
        if (resource === 'users') {
          expect(text).toBe('管理员、项目经理')
          expect(text).not.toContain('wang')
        }
        if (resource === 'entries') {
          expect(text).toContain('待结算 10.00')
          expect(text).not.toContain('应收')
        }
        panel.unmount()
      }
      // 只由本人执行的任务不再写自己的名字；多人共同执行时列出全部执行人。
      user.value = { id: 3, roles: ['member'] }
      const own = shallowMount(ResourcePanel, { props: { resource: 'tasks', title: '任务' }, global: { plugins: [ElementPlus], stubs: { BusinessTable: true } } })
      await flushPromises()
      expect((own.vm as any).mobileSummary({ title: '任务', due_date: '2026-11-01', assignee: 3, assignees: [3], assignee_name: '钱' })[0]).toBe('计划 2026-11-01')
      expect((own.vm as any).mobileSummary({ title: '任务', due_date: '2026-11-01', assignee: 3, assignees: [3, 5], assignee_name: '钱；孙' })[0]).toBe('计划 2026-11-01 · 钱；孙')
      expect((own.vm as any).mobileSummary({ title: '任务', due_date: '2026-11-01', assignee: 5, assignee_name: '孙' })[0]).toBe('计划 2026-11-01 · 孙')
      own.unmount()
      // 库存流水：保留物料与类型列；摘要首行「数量 · 时间」，次行项目与来源采购单可点击。
      user.value = { id: 1, roles: ['warehouse'] }
      const moves = shallowMount(ResourcePanel, { props: { resource: 'moves', title: '库存流水' }, global: { plugins: [ElementPlus], stubs: { BusinessTable: true } } })
      await flushPromises()
      const mv = moves.vm as any
      expect(mv.shownColumns.map((c: { key: string }) => c.key)).toEqual(['item_name', 'kind'])
      const move = { id: 1, project: 4, project_code: 'ATM2680', project_name: '上料线', purchase: 8, purchase_code: 'PO-8', item_code: 'M-1', item_name: '伺服电机', quantity: '2.000', unit: '台', created_at: '2026-11-11T09:30:00+08:00' }
      expect(mv.mobileSummary(move)).toEqual(['2 台 · 2026-11-11 09:30'])
      // 采购收货流水在摘要里带入库日期（实际到货日），与登记时间区分。
      expect(mv.mobileSummary({ ...move, kind: 'receipt', business_date: '2026-11-10' })).toEqual(['2 台 · 入库 2026-11-10 · 2026-11-11 09:30'])
      // 补录的领料写出业务日期；当天登记的不重复写。
      expect(mv.mobileSummary({ ...move, kind: 'issue', business_date: '2025-03-04' })).toEqual(['2 台 · 日期 2025-03-04 · 2026-11-11 09:30'])
      expect(mv.mobileLinks(move)).toEqual([
        { text: 'ATM2680 · 上料线', to: '/projects/4' },
        { text: 'PO-8', to: { path: '/purchases', query: { resource: 'purchases', focus: '8', project: '4' } } },
      ])
      expect(mv.mobileLinks({ ...move, project: null, project_code: '', project_name: '', purchase: null, purchase_code: '' })).toEqual([])
      expect(mv.mobileNote({ ...move, remark: '一号工位' })).toBe('一号工位')
      expect(mv.mobileNote(move)).toBe('')
      moves.unmount()
      // 现有库存窄屏摘要：最近入库日期带「入库」字样。
      const stocks = shallowMount(ResourcePanel, { props: { resource: 'stocks', title: '现有库存' }, global: { plugins: [ElementPlus], stubs: { BusinessTable: true } } })
      await flushPromises()
      expect((stocks.vm as any).mobileSummary({ item_code: 'M-1', item_name: '伺服电机', location: '主仓', quantity: '3.000', unit: '台', last_received_date: '2026-11-08' }).join(' ')).toContain('入库 2026-11-08')
      stocks.unmount()
      user.value = { id: 1, role: 'admin' }
      const projects = shallowMount(ResourcePanel, { props: { resource: 'projects', title: '项目' }, global: { plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { RouterLink: true, BusinessTable: { template: '<div />' } } } })
      await flushPromises()
      const toggle = projects.find('.filter-toggle')
      expect(toggle.attributes('aria-expanded')).toBe('false')
      expect(projects.find('.resource-filter-group').classes()).toContain('is-collapsed')
      expect(toggle.text()).toBe('筛选 ▾')
      ;(projects.vm as any).extraValues.overdue = 'true'
      await flushPromises()
      expect(projects.find('.filter-toggle').text()).toContain('筛选 · 1')
      await projects.find('.filter-toggle').trigger('click')
      expect(projects.find('.filter-toggle').attributes('aria-expanded')).toBe('true')
      expect(projects.find('.resource-filter-group').classes()).not.toContain('is-collapsed')
      expect(projects.find('.filter-toggle').attributes('aria-controls')).toBe(projects.find('.resource-filter-group').attributes('id'))
      projects.unmount()
    } finally { window.matchMedia = original }
  })
  it('管理员勾选后可批量删除，切换项目清除选择和弹窗，普通岗位无删除入口', async () => {
    user.value = { roles: ['finance', 'admin'] }
    vi.mocked(read).mockResolvedValue({ count: 1, results: [{ id: 21, title: '费用' }], next: null })
    const wrapper = shallowMount(ResourcePanel, { props: { resource: 'entries', title: '费用', params: { project: 3 } }, global: { plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { BusinessTable: { name: 'ElTable', template: '<div />' } } } })
    await flushPromises()
    expect(wrapper.text()).toContain('批量删除')
    expect(wrapper.text()).toContain('已删除记录')
    await wrapper.findAllComponents({ name: 'ElButton' }).find(button => button.text() === '全选筛选结果（1项，跨页）')!.trigger('click')
    await flushPromises()
    const button = wrapper.findAllComponents({ name: 'ElButton' }).find(button => button.text().includes('批量删除'))!
    expect(button.props('disabled')).toBe(false)
    button.vm.$emit('click')
    await flushPromises()
    expect(wrapper.findComponent(RecordDeletionDialog).props('rows')).toEqual([{ id: 21, title: '费用' }])
    await wrapper.setProps({ params: { project: 4 } })
    await flushPromises()
    expect(wrapper.findComponent(RecordDeletionDialog).exists()).toBe(false)
    expect(wrapper.findAllComponents({ name: 'ElButton' }).find(button => button.text().includes('批量删除'))!.props('disabled')).toBe(true)
    user.value = { role: 'finance' }
    await flushPromises()
    expect(wrapper.text()).not.toContain('批量删除')
    expect(wrapper.text()).not.toContain('已删除记录')
    wrapper.unmount()
    vi.mocked(read).mockResolvedValue({ count: 0, results: [] })
  })
  it('项目范围变化时关闭原表单，避免乙项目页面继续提交甲项目内容', async () => {
    user.value = { id: 1, role: 'admin' }
    const wrapper = shallowMount(ResourcePanel, { props: { resource: 'entries', title: '费用', params: { project: 3 }, projectId: 3 }, global: { plugins: [ElementPlus], stubs: { BusinessTable: true } } })
    await flushPromises()
    await (wrapper.vm as any).create()
    expect(wrapper.findComponent(ActionDialog).props('command')?.initial?.project).toBe(3)
    await wrapper.setProps({ params: { project: 4 }, projectId: 4 })
    await flushPromises()
    expect(wrapper.findComponent(ActionDialog).props('command')).toBeNull()
    await (wrapper.vm as any).create()
    expect(wrapper.findComponent(ActionDialog).props('command')?.initial?.project).toBe(4)
    wrapper.unmount()
  })
  it('收付款结果链接打开真实流水字段，不落入空任务详情', async () => {
    user.value = { id: 1, role: 'finance' }
    route.query = { resource: 'payments', focus: '25' }
    vi.mocked(read).mockImplementation(async path => path.endsWith('/25/') ? { id: 25, entry_title: '采购款', amount: '50.00', date: '2026-10-21', evidence: [] } : { count: 0, results: [] })
    const wrapper = shallowMount(ResourcePanel, { props: { resource: 'payments', title: '收付款流水' }, global: { plugins: [ElementPlus], stubs: { BusinessTable: true } } })
    await flushPromises()
    const command = wrapper.findComponent(ActionDialog).props('command')
    expect(command?.title).toBe('收付款流水详情')
    expect(command?.initial?.entry_title).toBe('采购款')
    expect(command?.initial?.amount).toContain('50.00')
    wrapper.unmount()
    vi.mocked(read).mockResolvedValue({ count: 0, results: [] })
  })
  it('任务提醒深链与点行打开同一份详情：行高亮，并先确认放弃未保存的表单', async () => {
    user.value = { id: 1, roles: ['admin'] }
    const task = { id: 25, title: '3D画图', project: 7, project_name: '甲项目', status: 'open', kind: 'design', started_date: '2026-11-01', elapsed_days: 3, schedule_variance_days: -2, due_date: '2099-01-01', description: '' }
    vi.mocked(read).mockImplementation(async path => path.endsWith('/25/') ? task : { count: 1, results: [task] })
    let leave = true
    const ActionDialogStub = { name: 'ActionDialog', props: ['command'], setup(_: unknown, { expose }: { expose: (value: object) => void }) { expose({ confirmLeave: async () => leave }) }, template: '<div />' }
    const mountTasks = () => shallowMount(ResourcePanel, { props: { resource: 'tasks', title: '项目任务', projectId: 7 }, global: { plugins: [ElementPlus], stubs: { BusinessTable: { name: 'BusinessTable', props: ['rowClassName'], template: '<div />' }, ActionDialog: ActionDialogStub } } })
    const viaRow = mountTasks()
    await flushPromises()
    await (viaRow.vm as any).inspect(task)
    const fromRow = viaRow.findComponent(ActionDialogStub).props('command')
    viaRow.unmount()
    route.query = { resource: 'tasks', focus: '25' }
    const wrapper = mountTasks()
    await flushPromises()
    const command = wrapper.findComponent(ActionDialogStub).props('command')
    expect(command.title).toBe('项目任务详情')
    expect(command.subject).toBe('3D画图')
    expect(command.fields.map((field: { key: string }) => field.key)).toEqual(fromRow.fields.map((field: { key: string }) => field.key))
    expect(command.initial).toEqual(fromRow.initial)
    expect(command.initial.description).toBe('未填写')
    expect(command.initial.elapsed_days).toBe('3 天（进行中）')
    const rowClass = wrapper.findComponent({ name: 'BusinessTable' }).props('rowClassName')
    expect(rowClass({ row: task })).toContain('selected-record')
    wrapper.unmount()
    // 已有未保存的表单且用户选择留下：深链不覆盖当前表单。
    leave = false
    route.query = {}
    const dirty = mountTasks()
    await flushPromises()
    const draft = { title: '登记工时', path: '/business/tasks/9/time/', fields: [] }
    ;(dirty.vm as any).command = draft
    route.query = { resource: 'tasks', focus: '25' }
    await flushPromises()
    expect(read).toHaveBeenCalledWith('/business/tasks/25/')
    expect(dirty.findComponent(ActionDialogStub).props('command')).toEqual(draft)
    dirty.unmount()
    route.query = {}
    vi.mocked(read).mockResolvedValue({ count: 0, results: [] })
  })
  it.each(['payments', 'reconciliations', 'time'])('%s 不打开其他项目的 focus，范围变化也不重新打开旧记录', async resource => {
    user.value = { id: 1, roles: ['finance'] }
    route.query = { resource, focus: '25' }
    vi.mocked(read).mockImplementation(async path => path.endsWith('/25/') ? { id: 25, project: 7, entry_title: '甲项目款项', amount: '50.00', evidence: [] } : { count: 0, results: [] })
    const projectParam = resource === 'time' ? 'task__project' : 'entry__project'
    const wrapper = shallowMount(ResourcePanel, { props: { resource, title: '导入明细', params: { [projectParam]: 8 } }, global: { plugins: [ElementPlus], stubs: { BusinessTable: true } } })
    await flushPromises()
    expect(read).toHaveBeenCalledWith(`/business/${resource}/25/`)
    expect(wrapper.findComponent(ActionDialog).props('command')).toBeNull()
    await wrapper.setProps({ projectId: 9, params: { [projectParam]: 9 } })
    await flushPromises()
    expect(wrapper.findComponent(ActionDialog).props('command')).toBeNull()
    expect(read).toHaveBeenCalledWith(`/business/${resource}/`, expect.objectContaining({ [projectParam]: 9 }))
    wrapper.unmount()
    vi.mocked(read).mockResolvedValue({ count: 0, results: [] })
  })
  it('工作台销售链接优先使用单号筛选，同页切换链接重新查询，分页保留已提交搜索', async () => {
    user.value = { id: 8, role: 'sales_manager' }
    sessionStorage.setItem('resource-search-8-sales-{}', '原来搜索')
    route.query.search = 'SALE-ONE'
    const wrapper = shallowMount(ResourcePanel, { props: { resource: 'sales', title: '销售订单' }, global: { plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { RouterLink: true, BusinessTable: { template: '<div />' } } } })
    await flushPromises()
    expect(wrapper.get('input[type="search"]').element).toHaveProperty('value', 'SALE-ONE')
    expect(read).toHaveBeenLastCalledWith('/business/sales/', { page: 1, page_size: pageSize.value, search: 'SALE-ONE' })
    route.query.search = 'SALE-TWO'
    await flushPromises()
    expect(wrapper.get('input[type="search"]').element).toHaveProperty('value', 'SALE-TWO')
    expect(read).toHaveBeenLastCalledWith('/business/sales/', { page: 1, page_size: pageSize.value, search: 'SALE-TWO' })
    await wrapper.get('input[type="search"]').setValue('手工筛选')
    await wrapper.get('form').trigger('submit')
    setPageSize(20)
    await flushPromises()
    expect(read).toHaveBeenLastCalledWith('/business/sales/', { page: 1, page_size: 20, search: '手工筛选' })
    wrapper.unmount()
    setPageSize(10)
  })
  it('状态筛选从第一页查询，分页和导出沿用同一筛选', async () => {
    user.value = { role: 'admin' }
    const wrapper = shallowMount(ResourcePanel, { props: { resource: 'sales', title: '销售订单' }, global: { plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { RouterLink: true, BusinessTable: { template: '<div />' } } } })
    await flushPromises()
    wrapper.findComponent(ListPagination).vm.$emit('change', 3)
    await flushPromises()
    await wrapper.findAll('.resource-status-tabs button').find(button => button.text() === '已报价')!.trigger('click')
    await flushPromises()
    expect(read).toHaveBeenLastCalledWith('/business/sales/', { status: 'quoted', page: 1, page_size: pageSize.value, search: '' })
    expect(wrapper.findComponent(TransferTools).props('params')).toEqual({ status: 'quoted', search: '' })
    wrapper.findComponent(ListPagination).vm.$emit('change', 2)
    await flushPromises()
    expect(read).toHaveBeenLastCalledWith('/business/sales/', { status: 'quoted', page: 2, page_size: pageSize.value, search: '' })
    wrapper.unmount()
  })
  it('采购列表按供应商筛选并可重置；其他列表没有该筛选', async () => {
    user.value = { role: 'admin' }
    vi.mocked(read).mockResolvedValue({ count: 0, results: [] })
    const global = { plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { RouterLink: true, BusinessTable: { template: '<div />' } } }
    const wrapper = shallowMount(ResourcePanel, { props: { resource: 'purchases', title: '采购订单' }, global })
    await flushPromises()
    const filter = wrapper.findComponent({ name: 'RemoteSelect' })
    expect(filter.props()).toMatchObject({ path: '/business/partners/', label: '供应商筛选', commitOnSelect: true })
    expect(filter.props('accept')({ kind: 'customer' })).toBe(false)
    expect(filter.props('accept')({ kind: 'supplier' })).toBe(true)
    wrapper.findComponent(ListPagination).vm.$emit('change', 2)
    await flushPromises()
    filter.vm.$emit('update:modelValue', 8)
    await flushPromises()
    expect(read).toHaveBeenLastCalledWith('/business/purchases/', { supplier: 8, page: 1, page_size: pageSize.value, search: '' })
    expect(wrapper.findComponent(TransferTools).props('params')).toEqual({ supplier: 8, search: '' })
    const calls = vi.mocked(read).mock.calls.length
    wrapper.findAllComponents({ name: 'ElButton' }).find(button => button.text() === '重置')!.vm.$emit('click')
    await flushPromises()
    expect(read).toHaveBeenLastCalledWith('/business/purchases/', { page: 1, page_size: pageSize.value, search: '' })
    expect(vi.mocked(read).mock.calls.length).toBe(calls + 1)
    wrapper.unmount()
    const sales = shallowMount(ResourcePanel, { props: { resource: 'sales', title: '销售订单' }, global })
    await flushPromises()
    expect(sales.findComponent({ name: 'RemoteSelect' }).exists()).toBe(false)
    sales.unmount()
  })
  it('跨项目的应收列表在款项前标出项目名，项目页内和应付不重复', async () => {
    user.value = { role: 'admin' }
    const rows = [
      { id: 1, title: '合同款', kind: 'receivable', project_name: '甲线', balance: '10.00', status: 'open' },
      { id: 2, title: '采购 PO1', kind: 'payable', project_name: '甲线', balance: '5.00', status: 'open' },
    ]
    vi.mocked(read).mockResolvedValue({ count: 2, results: rows })
    const wrapper = shallowMount(ResourcePanel, { props: { resource: 'entries', title: '应收应付' }, global: { plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { BusinessTable: { template: '<div />' } } } })
    await flushPromises()
    const cell = (wrapper.vm as any).cell
    expect(cell(rows[0], 'title')).toBe('甲线 · 合同款')
    expect(cell(rows[1], 'title')).toBe('采购 PO1')
    await wrapper.setProps({ projectId: 3 })
    await flushPromises()
    expect(cell(rows[0], 'title')).toBe('合同款')
    wrapper.unmount()
  })
  it('把项目页上下文透传给导入导出工具，不依赖参数名', async () => {
    user.value = { role: 'admin' }
    const wrapper = shallowMount(ResourcePanel, { props: { resource: 'time', title: '工时记录', params: { task__project: 7 } }, global: { plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { RouterLink: true, BusinessTable: { template: '<div />' } } } })
    await flushPromises()
    expect(wrapper.findComponent(TransferTools).props('projectId')).toBe(7)
    wrapper.unmount()
  })
  it('改变统一每页数量回到第一页并持久化，翻页请求保留数量', async () => {
    const values = new Map<string, string>()
    vi.stubGlobal('localStorage', { getItem: (key: string) => values.get(key) ?? null, setItem: (key: string, value: string) => values.set(key, value) })
    user.value = { role: 'admin' }
    setPageSize(10)
    const wrapper = shallowMount(ResourcePanel, { props: { resource: 'projects', title: '项目' }, global: { plugins: [ElementPlus], stubs: { RouterLink: true, BusinessTable: { template: '<div />' } } } })
    await flushPromises()
    wrapper.findComponent(ListPagination).vm.$emit('change', 3)
    await flushPromises()
    expect(read).toHaveBeenLastCalledWith('/business/projects/', { page: 3, page_size: 10, search: '' })
    await wrapper.setProps({ revision: 1 })
    await flushPromises()
    expect(read).toHaveBeenLastCalledWith('/business/projects/', { page: 3, page_size: 10, search: '' })
    setPageSize(20)
    await flushPromises()
    expect(read).toHaveBeenLastCalledWith('/business/projects/', { page: 1, page_size: 20, search: '' })
    expect(window.localStorage.getItem('erp.page-size')).toBe('20')
    setPageSize(999)
    expect(pageSize.value).toBe(20)
    wrapper.unmount()
    setPageSize(10)
  })
  it('有权限时默认显示新建；项目状态禁止时才隐藏；普通成员没有创建权限', async () => {
    user.value = { role: 'manager' }
    const wrapper = shallowMount(ResourcePanel, {
      props: { resource: 'projects', title: '项目' },
      global: { plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { BusinessTable: { template: '<div />' } } },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('新建项目')
    await wrapper.setProps({ allowCreate: false })
    expect(wrapper.text()).not.toContain('新建项目')
    await wrapper.setProps({ allowCreate: true })
    user.value = { role: 'member' }
    await flushPromises()
    expect(wrapper.text()).not.toContain('新建项目')
    wrapper.unmount()
  })
})

it('物料全选按当前筛选跨页加载，翻页保留，刷新清空', async () => {
  user.value = { roles: ['admin'] }
  pageSize.value = 10
  route.query = {}
  sessionStorage.clear()
  const items = Array.from({ length: 427 }, (_, i) => ({ id: i + 1, code: 'B' + i, name: '批量物料' }))
  vi.mocked(read).mockImplementation(async (_url, params = {}) => ({
    count: items.length, results: items.slice((Number(params.page) - 1) * Number(params.page_size), Number(params.page) * Number(params.page_size)),
    next: Number(params.page) * Number(params.page_size) < items.length ? 'next' : null,
  }))
  const wrapper = shallowMount(ResourcePanel, { props: { resource: 'items', title: '物料', params: { part_type: 'standard' } }, global: {
    plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { BusinessTable: { name: 'ElTable', template: '<div />' } },
  } })
  await flushPromises()
  await wrapper.findAllComponents({ name: 'ElButton' }).find(b => b.text() === '全选筛选结果（427项，跨页）')!.trigger('click')
  await flushPromises()
  expect(read).toHaveBeenCalledWith('/business/items/', { part_type: 'standard', page: 3, page_size: 200, search: '' })
  expect(wrapper.get('[aria-label="物料批量选择"]').text()).toContain('已选 427')
  wrapper.getComponent(ListPagination).vm.$emit('change', 2)
  await flushPromises()
  expect(wrapper.get('[aria-label="物料批量选择"]').text()).toContain('已选 427')
  await wrapper.findAllComponents({ name: 'ElButton' }).find(b => b.text() === '批量删除（427）')!.trigger('click')
  expect(wrapper.getComponent(RecordDeletionDialog).props('rows')).toHaveLength(427)
  wrapper.getComponent(RecordDeletionDialog).vm.$emit('close')
  await wrapper.setProps({ revision: 1 })
  await flushPromises()
  expect(wrapper.get('[aria-label="物料批量选择"]').text()).toContain('已选 0')
  wrapper.unmount()
  vi.mocked(read).mockResolvedValue({ count: 0, results: [] })
})

it('物料全选加载期间切换筛选，旧请求不能勾选新列表', async () => {
  user.value = { roles: ['admin'] }
  sessionStorage.clear()
  let finish!: (value: object) => void
  vi.mocked(read).mockResolvedValue({ count: 427, results: [{ id: 1 }], next: null })
  const wrapper = shallowMount(ResourcePanel, { props: { resource: 'items', title: '物料' }, global: {
    plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { BusinessTable: { name: 'ElTable', template: '<div />' } },
  } })
  await flushPromises()
  vi.mocked(read).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  await wrapper.findAllComponents({ name: 'ElButton' }).find(b => b.text() === '全选筛选结果（427项，跨页）')!.trigger('click')
  await wrapper.setProps({ params: { part_type: 'custom' } })
  await flushPromises()
  finish({ results: [{ id: 99 }], next: null })
  await flushPromises()
  expect(wrapper.get('[aria-label="物料批量选择"]').text()).toContain('已选 0')
  wrapper.unmount()
  vi.mocked(read).mockResolvedValue({ count: 0, results: [] })
})

it.each([...removableResources].filter(resource => resource !== 'bom'))('%s全选最多1000项，分页保留且切换资源清空', async resource => {
  user.value = { roles: ['admin'] }
  pageSize.value = 10
  route.query = {}
  sessionStorage.clear()
  const rows = Array.from({ length: 1001 }, (_, i) => ({ id: i + 1, name: '记录' + i }))
  vi.mocked(read).mockClear().mockImplementation(async (_url, params = {}) => ({
    count: rows.length, results: rows.slice((Number(params.page) - 1) * Number(params.page_size), Number(params.page) * Number(params.page_size)),
    next: Number(params.page) * Number(params.page_size) < rows.length ? 'next' : null,
  }))
  const wrapper = shallowMount(ResourcePanel, { props: { resource, title: '测试记录' }, global: {
    plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { BusinessTable: { name: 'ElTable', template: '<div />' } },
  } })
  await flushPromises()
  await wrapper.findAllComponents({ name: 'ElButton' }).find(button => button.text() === '选择筛选结果前1000项（跨页）')!.trigger('click')
  await flushPromises()
  // 收付款默认「仅看未结」、任务默认不含已取消，跨页全选同样只选筛选结果。
  expect(read).toHaveBeenLastCalledWith(endpoint(resource), { page: 5, page_size: 200, search: '', ...(resource === 'entries' ? { unsettled: 'true' } : {}), ...(resource === 'tasks' ? { hide_cancelled: 'true' } : {}) })
  expect(wrapper.get('[aria-label="测试记录批量选择"]').text()).toContain('已选 1000')
  wrapper.getComponent(ListPagination).vm.$emit('change', 2)
  await flushPromises()
  expect(wrapper.get('[aria-label="测试记录批量选择"]').text()).toContain('已选 1000')
  await wrapper.findAllComponents({ name: 'ElButton' }).find(button => button.text() === '批量删除（1000）')!.trigger('click')
  await flushPromises()
  expect(wrapper.getComponent(RecordDeletionDialog).props('rows')).toHaveLength(1000)
  expect(wrapper.getComponent(RecordDeletionDialog).props('resource')).toBe(resource)
  await wrapper.setProps({ resource: resource === 'items' ? 'partners' : 'items' })
  await flushPromises()
  expect(wrapper.findComponent(RecordDeletionDialog).exists()).toBe(false)
  expect(wrapper.get('[aria-label="测试记录批量选择"]').text()).toContain('已选 0')
  wrapper.unmount()
  vi.mocked(read).mockResolvedValue({ count: 0, results: [] })
})

it('收付款页默认只看未结；全部结清时说明原因并可一键显示已结清，带搜索词进入或在项目内时不加限制', async () => {
  user.value = { roles: ['finance'] }
  route.query = {}
  sessionStorage.clear()
  vi.mocked(read).mockClear().mockResolvedValue({ count: 0, results: [], next: null })
  const mountPanel = () => shallowMount(ResourcePanel, { props: { resource: 'entries', title: '收付款' }, global: { plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { BusinessTable: { name: 'ElTable', template: '<div />' } } } })
  const wrapper = mountPanel()
  await flushPromises()
  expect(vi.mocked(read).mock.calls[0]![1]).toMatchObject({ unsettled: 'true' })
  expect(wrapper.get('.empty-guidance').text()).toContain('没有未结清的款项')
  await wrapper.findAllComponents({ name: 'ElButton' }).find(button => button.text() === '显示已结清款项')!.trigger('click')
  await flushPromises()
  expect(vi.mocked(read).mock.lastCall![1]).not.toHaveProperty('unsettled')
  wrapper.unmount()
  route.query = { search: 'AR-9' }
  vi.mocked(read).mockClear()
  const searched = mountPanel()
  await flushPromises()
  expect(vi.mocked(read).mock.calls[0]![1]).not.toHaveProperty('unsettled')
  searched.unmount()
  // 项目内的款项是完整台账（已付费用也可能要取消退款），不默认隐藏已结清的。
  route.query = {}
  vi.mocked(read).mockClear()
  const scoped = shallowMount(ResourcePanel, { props: { resource: 'entries', title: '项目款项', projectId: 7, params: { project: 7 } }, global: { plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { BusinessTable: { name: 'ElTable', template: '<div />' } } } })
  await flushPromises()
  expect(vi.mocked(read).mock.calls[0]![1]).not.toHaveProperty('unsettled')
  scoped.unmount()
})

it('项目列表搜索栏常驻重置按钮，清空搜索词与筛选后重新查询', async () => {
  user.value = { roles: ['admin'] }
  route.query = {}
  sessionStorage.clear()
  vi.mocked(read).mockClear().mockResolvedValue({ count: 0, results: [], next: null })
  const wrapper = shallowMount(ResourcePanel, {
    props: { resource: 'projects', title: '项目列表' },
    global: { plugins: [ElementPlus], renderStubDefaultSlot: true, stubs: { RouterLink: true, BusinessTable: { template: '<div />' } } },
  })
  await flushPromises()
  const resetBtn = () => wrapper.findAllComponents({ name: 'ElButton' }).find(button => button.text() === '重置')
  expect(resetBtn()?.exists()).toBe(true)

  const input = wrapper.get('input[type="search"]')
  await input.setValue('A2604')
  await wrapper.get('form.resource-search').trigger('submit')
  await flushPromises()
  expect(vi.mocked(read).mock.lastCall![1]).toMatchObject({ search: 'A2604', page: 1 })

  // 即使手动清空输入框但未重新点搜索，重置按钮仍可见且可恢复全部列表。
  await input.setValue('')
  expect(resetBtn()?.exists()).toBe(true)
  resetBtn()!.vm.$emit('click')
  await flushPromises()
  expect(vi.mocked(read).mock.lastCall![1]).toMatchObject({ search: '', page: 1 })
  wrapper.unmount()
})
