import { afterEach, expect, it, vi } from 'vitest'
import { defineComponent, h } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import ConsolidatedPurchasePanel from './ConsolidatedPurchasePanel.vue'
import { read, write } from '../api'
import { user } from '../session'

vi.mock('../api', () => ({ read: vi.fn(), write: vi.fn() }))

const RemoteSelect = defineComponent({
  props: { modelValue: [String, Number], label: String },
  emits: ['update:modelValue'],
  setup(props, { emit }) {
    return () =>
      h(
        'select',
        {
          'aria-label': props.label,
          value: props.modelValue ?? '',
          onChange: (e: Event) => emit('update:modelValue', Number((e.target as HTMLSelectElement).value) || ''),
        },
        [h('option', { value: '' }, '请选择'), h('option', { value: 42 }, '合单供应商A')],
      )
  },
})

afterEach(() => {
  user.value = null
  vi.clearAllMocks()
  vi.restoreAllMocks()
})

it('勾选跨项目共享缺料并统一填价后原子提交按项目批量生单并展示合并发单清单', async () => {
  user.value = { roles: ['purchaser'] }
  vi.spyOn(ElMessage, 'success').mockReturnValue({ close: vi.fn() })
  vi.mocked(read).mockImplementation(async path => {
    if (path === '/business/purchases/consolidated-demand/') {
      return {
        project_count: 2,
        item_count: 1,
        multi_project_items: 1,
        items: [
          {
            item: 1,
            item_code: 'M001',
            item_name: '直线导轨',
            specification: 'HGH20',
            brand: 'HIWIN',
            unit: '根',
            total_shortage: '10.000',
            project_count: 2,
            last_price: '95.00',
            last_supplier: '合单供应商A',
            stale_stock: null,
            allocations: [
              { project: 10, project_code: 'P010', project_name: '项目一', bom_line: 101, assembly_unit: '上料', shortage: '4.000', required_date: '2026-12-20' },
              { project: 20, project_code: 'P020', project_name: '项目二', bom_line: 201, assembly_unit: '装配', shortage: '6.000', required_date: '2026-12-22' },
            ],
          },
        ],
      }
    }
    if (path === '/business/partners/42/') return { id: 42, name: '合单供应商A', payment_term: 'month30' }
    return {}
  })
  vi.mocked(write).mockResolvedValueOnce({
    batch_ref: 'HB-20261206-ABC123',
    supplier: { id: 42, name: '合单供应商A' },
    due_date: '2026-12-18',
    order_count: 2,
    grand_total: '900.00',
    orders: [
      { id: 81, code: 'PO000081', project: 10, project_code: 'P010', project_name: '项目一', line_count: 1, total_amount: '360.00' },
      { id: 82, code: 'PO000082', project: 20, project_code: 'P020', project_name: '项目二', line_count: 1, total_amount: '540.00' },
    ],
    consolidated_lines: [
      {
        item_code: 'M001',
        item_name: '直线导轨',
        specification: 'HGH20',
        unit: '根',
        total_quantity: '10.000',
        unit_price: '90.00',
        subtotal: '900.00',
        projects: [
          { project_code: 'P010', purchase_code: 'PO000081', quantity: '4.000' },
          { project_code: 'P020', purchase_code: 'PO000082', quantity: '6.000' },
        ],
      },
    ],
  })

  const wrapper = mount(ConsolidatedPurchasePanel, {
    global: { plugins: [ElementPlus], stubs: { RemoteSelect, RouterLink: { template: '<a><slot /></a>' } } },
  })
  await flushPromises()
  expect(wrapper.text()).toContain('跨 2 个项目')

  await wrapper.get('input[aria-label="全选物料 M001"]').setValue(true)
  await flushPromises()
  await wrapper.get('select[aria-label="合单供应商"]').setValue('42')
  await wrapper.get('input[aria-label="统一计划交期"]').setValue('2026-12-18')
  await wrapper.get('input[aria-label="M001 统一含税单价"]').setValue('90.00')
  expect(wrapper.get('[aria-label="合单含税合计"]').text()).toBe('¥ 900.00')

  await wrapper.get('.c-draft-form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith(
    '/business/purchases/batch-create/',
    expect.objectContaining({
      supplier: 42,
      due_date: '2026-12-18',
      lines: [
        { project: 10, item: 1, bom_line: 101, quantity: '4', unit_price: '90.00' },
        { project: 20, item: 1, bom_line: 201, quantity: '6', unit_price: '90.00' },
      ],
    }),
    expect.any(String),
  )
  expect(wrapper.emitted('saved')).toHaveLength(1)
  expect(wrapper.text()).toContain('HB-20261206-ABC123')
  wrapper.unmount()
})
