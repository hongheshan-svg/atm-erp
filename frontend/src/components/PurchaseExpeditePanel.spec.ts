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
        earliest_due_date: '2026-12-03',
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

it('左右分栏一次只展示选中供应商明细，支持切换、未跟进筛选与勾选复制催货清单', async () => {
  user.value = { roles: ['purchaser'] }
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  vi.spyOn(ElMessage, 'success').mockReturnValue({ close: vi.fn() })
  vi.mocked(read).mockResolvedValue({
    today: '2026-12-06',
    scope: 'all',
    summary: { total_open_lines: 3, overdue_lines: 1, due_3d_lines: 1, due_7d_lines: 2, supplier_count: 2 },
    suppliers: [
      {
        supplier: 42,
        supplier_code: 'S042',
        supplier_name: '精密传动有限公司',
        contact: '李经理',
        overdue_lines: 1,
        due_3d_lines: 0,
        total_lines: 2,
        earliest_due_date: '2026-12-03',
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
            unit: '台',
            quantity: '5',
            open_quantity: '5',
            pending_quantity: '0',
            due_date: '2026-12-03',
            overdue: true,
            overdue_days: 3,
            latest_note: null,
          },
          {
            id: 102,
            purchase: 51,
            purchase_code: 'PO000051',
            project: 10,
            project_code: 'P010',
            project_name: '装配线',
            item_code: 'M102',
            item_name: '行星减速机',
            unit: '台',
            quantity: '2',
            open_quantity: '2',
            pending_quantity: '0',
            due_date: '2026-12-10',
            overdue: false,
            overdue_days: 0,
            days_left: 4,
            latest_note: { note: '下周三发出', actor: '张采购', date: '2026-12-05 10:00' },
          },
        ],
      },
      {
        supplier: 43,
        supplier_code: 'S043',
        supplier_name: '星辰气动有限公司',
        contact: '王工',
        overdue_lines: 0,
        due_3d_lines: 1,
        total_lines: 1,
        earliest_due_date: '2026-12-08',
        lines: [
          {
            id: 201,
            purchase: 60,
            purchase_code: 'PO000060',
            project: 11,
            project_code: 'P011',
            project_name: '包装线',
            item_code: 'M201',
            item_name: '薄型气缸',
            unit: '支',
            quantity: '10',
            open_quantity: '10',
            pending_quantity: '0',
            due_date: '2026-12-08',
            overdue: false,
            overdue_days: 0,
            days_left: 2,
            latest_note: { note: '已排产', actor: '张采购', date: '2026-12-05 15:00' },
          },
        ],
      },
    ],
  })

  const wrapper = mount(PurchaseExpeditePanel, {
    global: { plugins: [ElementPlus], stubs: { RouterLink: { template: '<a><slot /></a>' } } },
  })
  await flushPromises()

  // 默认只展示第一家供应商的明细，不展开第二家
  const detail = () => wrapper.get('.expedite-detail')
  expect(detail().text()).toContain('伺服电机')
  expect(detail().text()).toContain('行星减速机')
  expect(detail().text()).not.toContain('薄型气缸')

  // 勾选单行复制催货清单：只复制选中的那一行
  await wrapper.get('input[aria-label="勾选 PO000050 伺服电机"]').setValue(true)
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text().includes('复制已选催货清单（1）'))!.trigger('click')
  await flushPromises()
  expect(writeText).toHaveBeenCalledTimes(1)
  expect(writeText.mock.calls[0][0]).toContain('伺服电机')
  expect(writeText.mock.calls[0][0]).not.toContain('行星减速机')

  // 点击左侧切换到第二家供应商，清空旧勾选并只显示第二家明细
  await wrapper.findAll('.expedite-sup-item').find(b => b.text().includes('星辰气动有限公司'))!.trigger('click')
  await flushPromises()
  expect(detail().text()).toContain('薄型气缸')
  expect(detail().text()).not.toContain('伺服电机')

  // 开启“仅看暂无跟进”：过滤掉已跟进的星辰气动和 PO000051，自动切回有未跟进明细的精密传动
  await wrapper.get('.expedite-check input[type="checkbox"]').setValue(true)
  await flushPromises()
  expect(wrapper.findAll('.expedite-sup-item')).toHaveLength(1)
  expect(detail().text()).toContain('伺服电机')
  expect(detail().text()).not.toContain('行星减速机')

  wrapper.unmount()
  vi.unstubAllGlobals()
})

it('粘贴供应商回复后预填原来的跟进表单，仍由人保存', async () => {
  user.value = { roles: ['purchaser'] }
  const line = { id: 101, purchase: 50, purchase_code: 'PO-1', item_name: '气缸', open_quantity: '5', unit: '支', due_date: '2026-12-03' }
  vi.mocked(read).mockImplementation(async url => url === '/business/purchases/read-reply/'
    ? { ready: true }
    : { summary: {}, suppliers: [{ supplier: 42, supplier_name: '甲供应商', total_lines: 1, lines: [line] }] })
  vi.mocked(write).mockResolvedValue({ alerts: [], unmatched: [], rows: [{ ...line, new_date: '2027-01-05', note: '供应商回复：下月初', warnings: [], milestones: [] }] })
  const wrapper = mount(PurchaseExpeditePanel, {
    global: { plugins: [ElementPlus], stubs: { RouterLink: { template: '<a><slot /></a>' }, ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' } } },
  })
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text() === '粘贴供应商回复')!.trigger('click')
  await wrapper.get('textarea[aria-label="供应商回复内容"]').setValue('气缸下月初发')
  await wrapper.findAll('button').find(b => b.text() === '识别')!.trigger('click')
  await flushPromises()
  await wrapper.findAll('button').find(b => b.text() === '填入跟进')!.trigger('click')
  await flushPromises()
  expect((wrapper.get('textarea[aria-label="催货跟进说明"]').element as HTMLTextAreaElement).value).toBe('供应商回复：下月初')
  expect((wrapper.get('input[aria-label="新承诺交期"]').element as HTMLInputElement).value).toBe('2027-01-05')
  expect(write).toHaveBeenCalledTimes(1)
  vi.mocked(write).mockResolvedValue({})
  await wrapper.findAll('button').find(b => b.text() === '保存跟进')!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenLastCalledWith('/business/purchases/50/expedite/', { note: '供应商回复：下月初', line: 101, due_date: '2027-01-05' }, expect.any(String))
  wrapper.unmount()
})
