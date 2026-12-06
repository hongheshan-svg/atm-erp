import { afterEach, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import PurchaseExpeditePanel from './PurchaseExpeditePanel.vue'
import { read, write } from '../api'
import { user } from '../session'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

afterEach(() => {
  user.value = null
  vi.clearAllMocks()
  vi.restoreAllMocks()
})

it('按供应商展示催货看板并支持切换范围和提交催货跟进', async () => {
  user.value = { roles: ['purchaser'] }
  vi.spyOn(ElMessage, 'success').mockReturnValue({ close: vi.fn() })
  vi.mocked(read).mockResolvedValue({
    today: '2026-12-06',
    scope: 'all',
    summary: { total_open_lines: 2, overdue_lines: 1, due_3d_lines: 1, due_7d_lines: 1, supplier_count: 1 },
    suppliers: [
      {
        supplier: 42,
        supplier_code: 'S042',
        supplier_name: '精密传动有限公司',
        contact: '李经理',
        phone: '13900001111',
        overdue_lines: 1,
        due_3d_lines: 1,
        total_lines: 2,
        lines: [
          {
            id: 101,
            purchase: 50,
            purchase_code: 'PO000050',
            project: 10,
            project_code: 'P010',
            project_name: '装配线',
            item_code: 'M101',
            item_name: '伺服电机',
            specification: '400W',
            unit: '台',
            quantity: '5',
            open_quantity: '5',
            pending_quantity: '0',
            due_date: '2026-12-03',
            overdue: true,
            overdue_days: 3,
            latest_note: null,
          },
        ],
      },
    ],
  })
  vi.mocked(write).mockResolvedValue({ id: 50 })

  const wrapper = mount(PurchaseExpeditePanel, {
    global: { plugins: [ElementPlus], stubs: { RouterLink: { template: '<a><slot /></a>' } } },
  })
  await flushPromises()
  expect(wrapper.text()).toContain('精密传动有限公司')
  expect(wrapper.text()).toContain('已逾期 3 天')

  await wrapper.findAll('button').find(b => b.text().includes('已逾期未到'))!.trigger('click')
  await flushPromises()
  expect(read).toHaveBeenLastCalledWith('/business/purchases/expedite/', { scope: 'overdue' })

  await wrapper.findAll('button').find(b => b.text() === '催货跟进')!.trigger('click')
  await flushPromises()
  await wrapper.get('textarea[aria-label="催货跟进说明"]').setValue('已电话确认，明日发出')
  await wrapper.findAll('button').find(b => b.text() === '保存跟进')!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenCalledWith('/business/purchases/50/expedite/', { note: '已电话确认，明日发出' }, expect.any(String))
  wrapper.unmount()
})
