import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import HRPayrollPanel from './HRPayrollPanel.vue'
import { read } from '../api'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn(), download: vi.fn() }))

let unmount: (() => void) | undefined
beforeEach(() => { vi.clearAllMocks() })
afterEach(() => { unmount?.(); unmount = undefined })

it('按流程阶段渲染月度工资表指标与操作按钮，并可切换员工薪资方案视图', async () => {
  vi.mocked(read).mockImplementation(async path => {
    if (path === '/business/hr-payroll/') {
      return {
        month: '2026-08',
        attendance_locked: true,
        attendance_status: 'locked',
        period: { id: 1, month: '2026-08', status: 'finance_review', status_label: '待财务复核', submitted_by_name: '人事专员' },
        totals: {
          employee_count: 1,
          overtime_pay_total: '700.00',
          travel_allowance_total: '300.00',
          attendance_deduction_total: '1000.00',
          gross_pay_total: '12000.00',
          social_security_total: '800.00',
          housing_fund_total: '500.00',
          income_tax_total: '300.00',
          net_pay_total: '10400.00',
        },
        rows: [
          {
            id: 10,
            month: '2026-08',
            employee: 5,
            username: 'zhangsan',
            employee_name: '张三',
            scheduled_days: '20.0',
            actual_days: '16.5',
            daily_wage: '500.00',
            overtime_hourly_wage: '50.00',
            base_salary: '8000.00',
            position_allowance: '2000.00',
            fixed_allowance: '500.00',
            performance_pay: '1500.00',
            overtime_pay: '700.00',
            travel_allowance: '300.00',
            other_addition: '0.00',
            attendance_deduction: '1000.00',
            gross_pay: '12000.00',
            social_security_personal: '800.00',
            housing_fund_personal: '500.00',
            income_tax: '300.00',
            other_deduction: '0.00',
            net_pay: '10400.00',
            adjustment_note: '',
          },
        ],
        permissions: {
          can_generate: false,
          can_edit_hr: false,
          can_submit: false,
          can_edit_finance: true,
          can_finance_confirm: true,
          needs_self_confirm_reason: false,
          can_approve_pay: false,
          needs_self_approve_reason: false,
          can_reject: true,
        },
      }
    }
    return {
      can_edit: true,
      configured_count: 1,
      total_count: 1,
      rows: [
        {
          employee: 5,
          username: 'zhangsan',
          employee_name: '张三',
          role_labels: '普通成员',
          configured: true,
          base_salary: '8000.00',
          position_allowance: '2000.00',
          fixed_allowance: '500.00',
          performance_base: '1000.00',
          travel_allowance_per_day: '100.00',
          sick_leave_deduction_rate: '40.00',
          social_security_personal: '800.00',
          housing_fund_personal: '500.00',
        },
      ],
    }
  })

  const wrapper = mount(HRPayrollPanel, { global: { plugins: [ElementPlus], stubs: { RouterLink: true } } })
  unmount = () => wrapper.unmount()
  await flushPromises()

  expect(wrapper.text()).toContain('待财务复核')
  expect(wrapper.text()).toContain('10,400.00')
  expect(wrapper.text()).toContain('批量导入个税')
  expect(wrapper.text()).toContain('财务复核确认')

  await wrapper.findAll('button').find(b => b.text() === '员工薪资方案')!.trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('已配置薪资方案：1 / 1')
  expect(wrapper.text()).toContain('8,000.00')
})
