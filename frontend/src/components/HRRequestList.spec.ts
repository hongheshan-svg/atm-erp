import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import ElementPlus from 'element-plus'
import { download, read } from '../api'
import { user } from '../session'
import { previewDays } from '../modules/hr'
import HRPage from '../views/HRPage.vue'
import HRRequestList from './HRRequestList.vue'
import HRMonthlySummary from './HRMonthlySummary.vue'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn() }))

const sampleList = {
  count: 1,
  results: [
    {
      id: 10, code: 'HR000001', category: 'business_trip', category_label: '出差', leave_type: '', leave_type_label: '',
      status: 'approved', status_label: '已批准', applicant: 5, applicant_name: '张工', approver: 2, approver_name: '李经理',
      project: 7, project_code: 'ATM2601', project_name: '视觉检测机', start_date: '2026-08-01', start_half: 'am',
      end_date: '2026-08-03', end_half: 'pm', duration_days: '3.0', duration_hours: '24.0',
      effective_days: '3.0', effective_hours: '24.0', effective_end_date: '2026-08-03', effective_end_half: 'pm',
      destination: '苏州客户现场', transport: 'train', transport_label: '高铁/火车', estimated_cost: '1200.00',
      reason: '现场联调', handover_note: '', returned_early: false, document_count: 1,
      can_edit: false, can_submit: false, can_withdraw: false, can_approve: false, can_reject: false,
      self_requested: false, can_return_early: true, can_cancel: true, can_upload_documents: true, can_log_expense: true,
    },
  ],
}

const sampleSummary = {
  month: '2026-08',
  through: '2026-08-31',
  mine: false,
  pending_count: 1,
  totals: {
    employee_count: 1, request_count: 2, leave_days: '1.5', annual_days: '1.5', personal_days: '0.0',
    sick_days: '0.0', comp_days: '0.0', other_leave_days: '0.0', business_trip_days: '3.0', outing_days: '0.5', overtime_hours: '4.0',
  },
  rows: [
    {
      applicant: 5, username: 'member', applicant_name: '张工', role_labels: '普通成员',
      annual_days: '1.5', personal_days: '0.0', sick_days: '0.0', comp_days: '0.0', other_leave_days: '0.0',
      leave_days: '1.5', business_trip_days: '3.0', outing_days: '0.5', overtime_hours: '4.0', request_count: 2,
    },
  ],
}

beforeEach(() => { vi.resetAllMocks(); sessionStorage.clear(); user.value = null })
afterEach(() => { user.value = null; document.body.innerHTML = '' })

it('半天时长预览计算准确且过滤倒置时段', () => {
  expect(previewDays('2026-08-01', 'am', '2026-08-01', 'am')).toBe('0.5')
  expect(previewDays('2026-08-01', 'am', '2026-08-01', 'pm')).toBe('1.0')
  expect(previewDays('2026-08-01', 'pm', '2026-08-02', 'am')).toBe('1.0')
  expect(previewDays('2026-08-01', 'pm', '2026-08-01', 'am')).toBe('')
})

it('人力行政页签按岗位精准显隐', async () => {
  vi.mocked(read).mockResolvedValue({ count: 0, results: [], payslips: [], attendance_records: [] })
  const mountTabs = async (roles: string[], management_reports = false) => {
    sessionStorage.clear()
    user.value = { id: 10, roles, management_reports }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/hr', component: HRPage }] })
    await router.push('/hr')
    const wrapper = mount({ template: '<router-view />' }, {
      global: {
        plugins: [ElementPlus, router],
        stubs: { HRMyOverview: true, HRAttendancePanel: true, HRQuotaPanel: true, HRPayrollPanel: true, ExpenseClaimPanel: true },
      },
    })
    await flushPromises()
    const labels = wrapper.findAll('[role="tab"]').map(tab => tab.text())
    wrapper.unmount()
    return labels
  }

  expect(await mountTabs(['member'])).toEqual(['我的假期与工资条', '我的报销'])
  expect(await mountTabs(['manager'])).toEqual(['我的假期与工资条', '我的报销'])
  expect(await mountTabs(['finance'])).toEqual(['我的假期与工资条', '我的报销', '企微考勤核对', '假期额度', '薪资核算'])
  expect(await mountTabs(['hr_admin'])).toEqual(['我的假期与工资条', '我的报销', '企微考勤核对', '假期额度', '薪资核算'])
  expect(await mountTabs(['manager'], true)).toEqual(['我的假期与工资条', '我的报销', '企微考勤核对', '假期额度', '薪资核算'])
})

it('人力行政列表支持差旅费用联动与月度考勤导出', async () => {
  user.value = { id: 4, roles: ['finance'] }
  vi.mocked(read).mockImplementation(async path => path.includes('monthly-summary') ? sampleSummary : sampleList)
  vi.mocked(download).mockResolvedValue(undefined)
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/hr', component: { template: '<div />' } }] })
  await router.push('/hr')

  const list = mount(HRRequestList, {
    props: { scope: 'mine' },
    global: { plugins: [ElementPlus, router], stubs: { RouterLink: RouterLinkStub, RemoteSelect: true, AttachmentDialog: true, RecordDeletionDialog: true } },
  })
  await flushPromises()
  expect(list.text()).toContain('HR000001')
  expect(list.text()).toContain('登记差旅费')
  expect(list.text()).toContain('销假')
  await list.findAll('button').find(b => b.text() === '导出 Excel')!.trigger('click')
  expect(download).toHaveBeenCalledWith('/business/hr-requests/', '我的申请.xlsx', expect.objectContaining({ scope: 'mine', file_format: 'xlsx' }))
  list.unmount()

  const summary = mount(HRMonthlySummary, {
    global: { plugins: [ElementPlus, router] },
  })
  await flushPromises()
  expect(summary.text()).toContain('张工')
  expect(summary.text()).toContain('3.0 天')
  await summary.findAll('button').find(b => b.text() === '导出 CSV')!.trigger('click')
  expect(download).toHaveBeenCalledWith(
    '/business/hr-requests/monthly-summary/',
    expect.stringContaining('月度考勤汇总-'),
    expect.objectContaining({ file_format: 'csv' }),
  )
  summary.unmount()
})

it('人事行政可把已批准申请退回申请人修改，原因必填', async () => {
  user.value = { id: 3, roles: ['hr_admin'] }
  const row = { ...sampleList.results[0]!, can_send_back: true }
  vi.mocked(read).mockResolvedValue({ count: 1, results: [row] })
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/hr', component: { template: '<div />' } }] })
  await router.push('/hr')
  const list = mount(HRRequestList, {
    props: { scope: 'all' },
    global: { plugins: [ElementPlus, router], stubs: { RouterLink: RouterLinkStub, RemoteSelect: true, AttachmentDialog: true, RecordDeletionDialog: true, ActionDialog: true } },
  })
  await flushPromises()
  const button = list.findAll('button').find(b => b.text() === '退回修改')
  expect(button).toBeTruthy()
  await button!.trigger('click')
  const dialog = list.findComponent({ name: 'ActionDialog' })
  const command = dialog.props('command') as { path: string, fields: { key: string, optional?: boolean }[] }
  expect(command.path).toBe('/business/hr-requests/10/send-back/')
  expect(command.fields.find(f => f.key === 'reason')?.optional).toBeFalsy()
  list.unmount()
})
