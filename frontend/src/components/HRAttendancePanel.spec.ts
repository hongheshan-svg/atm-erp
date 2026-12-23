import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import HRAttendancePanel from './HRAttendancePanel.vue'
import { read, write } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn() }))

let unmount: (() => void) | undefined
beforeEach(() => { vi.clearAllMocks() })
afterEach(() => { unmount?.(); unmount = undefined })

it('展示企微月度考勤核对状态、待核销提示与锁账权限按钮', async () => {
  vi.mocked(read).mockResolvedValue({
    month: '2026-08',
    through: '2026-08-31',
    can_manage: true,
    can_lock: false,
    can_unlock: false,
    payroll_status: '',
    period: {
      id: 1,
      month: '2026-08',
      status: 'open',
      status_label: '核对中',
      source_filename: '企微月报-2026-08.xlsx',
      imported_by_name: '人事专员',
    },
    totals: {
      employee_count: 1,
      pending_review_count: 1,
      leave_days: '3.0',
      business_trip_days: '2.0',
      overtime_pay_hours: '6.5',
      overtime_comp_hours: '8.0',
      effective_absent_days: '0.5',
    },
    rows: [
      {
        id: 2,
        month: '2026-08',
        employee: 5,
        username: 'zhangsan',
        employee_name: '张三',
        department: '研发部',
        scheduled_days: '20.0',
        actual_days: '16.5',
        absent_days: '0.5',
        effective_absent_days: '0.5',
        missing_card_count: 1,
        effective_missing_cards: 1,
        late_count: 1,
        effective_late_count: 1,
        early_leave_count: 0,
        effective_early_leave_count: 0,
        annual_leave_days: '2.0',
        personal_leave_days: '1.0',
        sick_leave_days: '0.0',
        comp_leave_days: '0.0',
        business_trip_days: '2.0',
        overtime_workday_hours: '4.0',
        overtime_weekend_hours: '2.5',
        overtime_holiday_hours: '0.0',
        overtime_comp_hours: '8.0',
        review_status: 'pending_review',
        review_status_label: '待人事核销',
        auto_findings: ['企微记录缺卡 1 次'],
        resolution_note: '',
      },
    ],
  })

  const wrapper = mount(HRAttendancePanel, { global: { plugins: [ElementPlus], stubs: { RouterLink: true } } })
  unmount = () => wrapper.unmount()
  await flushPromises()

  expect(wrapper.text()).toContain('企微月报-2026-08.xlsx')
  expect(wrapper.text()).toContain('待人事核销')
  expect(wrapper.text()).toContain('企微记录缺卡 1 次')
  expect(wrapper.text()).toContain('导入企微考勤')
  expect(wrapper.text()).toContain('核销调整')
  expect(wrapper.text()).not.toContain('锁定本月考勤')
})

it('直接从企业微信取数后先预览，列出没取到的人，再确认', async () => {
  const report = { month: '2026-08', through: '2026-08-31', can_manage: true, period: { status: 'open', status_label: '核对中' }, totals: {}, rows: [] }
  vi.mocked(read).mockResolvedValue(report)
  vi.mocked(write).mockResolvedValueOnce({ source_format_label: '企业微信打卡月报（自动取数）', matched_count: 1, pending_review_count: 0, error_count: 0, errors: [], rows: [], missing: ['李四：没有绑定企业微信'], can_confirm: true, preview_token: 'T' }).mockResolvedValueOnce(report)
  const wrapper = mount(HRAttendancePanel, { attachTo: document.body, global: { plugins: [ElementPlus] } })
  unmount = () => wrapper.unmount()
  await flushPromises()
  const click = async (text: string) => {
    [...document.querySelectorAll('button')].find(button => button.textContent?.trim() === text)!.click()
    await flushPromises()
  }
  await click('导入企微考勤')
  await click('直接从企业微信取')
  expect(vi.mocked(write).mock.calls[0][0]).toBe('/business/hr-attendance/fetch/')
  expect(document.body.textContent).toContain('李四：没有绑定企业微信')
  await click('确认导入')
  expect(vi.mocked(write).mock.calls[1].slice(0, 2)).toEqual(['/business/hr-attendance/confirm/', { preview_token: 'T' }])
})
