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
        [
          h('option', { value: '' }, '请选择'),
          h('option', { value: 42 }, '合单供应商A'),
          h('option', { value: 43 }, '合单供应商B'),
        ],
      )
  },
})

afterEach(() => {
  user.value = null
  vi.resetAllMocks()
  vi.restoreAllMocks()
})

it('默认不合单时同型号各行可分别指定不同供应商独立建单，且尝试开启合单会被拦截', async () => {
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
            item_name: '快插接头',
            specification: 'PG12-10',
            brand: '亚德客',
            unit: 'PCS',
            total_shortage: '130.000',
            project_count: 2,
            last_price: '3.30',
            last_supplier: '合单供应商B',
            last_supplier_id: 43,
            multi_supplier: true,
            history_suppliers: [
              { supplier: 43, supplier_name: '合单供应商B', unit_price: '3.30', last_order_date: '2026-09-22' },
              { supplier: 42, supplier_name: '合单供应商A', unit_price: '2.00', last_order_date: '2025-12-15' },
            ],
            agreements: [],
            stale_stock: null,
            allocations: [
              { project: 10, project_code: 'P010', project_name: '项目一', bom_line: 101, assembly_unit: '上料', shortage: '30.000', required_date: '2026-12-20' },
              { project: 20, project_code: 'P020', project_name: '项目二', bom_line: 201, assembly_unit: '装配', shortage: '100.000', required_date: '2026-12-22' },
            ],
          },
        ],
      }
    }
    return {}
  })
  vi.mocked(write).mockResolvedValueOnce({
    consolidated: false,
    batch_ref: '',
    supplier: null,
    suppliers: [
      { id: 42, name: '合单供应商A' },
      { id: 43, name: '合单供应商B' },
    ],
    due_date: '2026-12-18',
    order_count: 2,
    grand_total: '390.00',
    orders: [
      { id: 81, code: 'PO000081', project: 10, project_code: 'P010', project_name: '项目一', supplier: 42, supplier_name: '合单供应商A', line_count: 1, total_amount: '60.00' },
      { id: 82, code: 'PO000082', project: 20, project_code: 'P020', project_name: '项目二', supplier: 43, supplier_name: '合单供应商B', line_count: 1, total_amount: '330.00' },
    ],
    consolidated_lines: [],
  })

  const wrapper = mount(ConsolidatedPurchasePanel, {
    global: { plugins: [ElementPlus], stubs: { RemoteSelect, RouterLink: { template: '<a><slot /></a>' } } },
  })
  await flushPromises()
  expect(wrapper.text()).toContain('多供应商型号')
  expect(wrapper.text()).toContain('合单供应商B ¥3.30')
  expect(wrapper.text()).toContain('合单供应商A ¥2.00')

  // 默认未勾选合单
  const toggle = wrapper.get('input[aria-label="合并为同一合单"]')
  expect((toggle.element as HTMLInputElement).checked).toBe(false)

  await wrapper.get('input[aria-label="全选物料 M001"]').setValue(true)
  await flushPromises()
  // 多供应商型号不自动带入供应商，逐行分别选定不同供应商并自动带出各自历史价
  await wrapper.get('select[aria-label="P010 M001 供应商"]').setValue('42')
  await wrapper.get('select[aria-label="P020 M001 供应商"]').setValue('43')
  await flushPromises()
  expect((wrapper.get('input[aria-label="P010 M001 含税单价"]').element as HTMLInputElement).value).toBe('2.00')
  expect((wrapper.get('input[aria-label="P020 M001 含税单价"]').element as HTMLInputElement).value).toBe('3.30')
  expect(wrapper.get('[aria-label="合单含税合计"]').text()).toBe('¥ 390.00')

  // 尝试开启合单：同型号不同供应商必须被拦截
  await toggle.setValue(true)
  await flushPromises()
  expect(wrapper.text()).toContain('同型号物料选择了不同供应商，不能合单')
  expect((wrapper.get('.c-draft-form button[type="submit"]').element as HTMLButtonElement).disabled).toBe(true)

  // 关闭合单，独立建单提交成功
  await toggle.setValue(false)
  await wrapper.get('input[aria-label="统一计划交期"]').setValue('2026-12-18')
  await wrapper.get('.c-draft-form').trigger('submit')
  await flushPromises()
  expect(write).toHaveBeenCalledWith(
    '/business/purchases/batch-create/',
    expect.objectContaining({
      consolidate: false,
      due_date: '2026-12-18',
      lines: [
        { project: 10, item: 1, bom_line: 101, quantity: '30', unit_price: '2.00', supplier: 42 },
        { project: 20, item: 1, bom_line: 201, quantity: '100', unit_price: '3.30', supplier: 43 },
      ],
    }),
    expect.any(String),
  )
  expect(wrapper.emitted('saved')).toHaveLength(1)
  expect(wrapper.text()).toContain('未合单')
  wrapper.unmount()
})

it('主动勾选合单并选择同一供应商后原子提交生成合单批次与合并发单清单', async () => {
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
            last_supplier_id: 42,
            multi_supplier: false,
            history_suppliers: [{ supplier: 42, supplier_name: '合单供应商A', unit_price: '95.00', last_order_date: '2026-12-01' }],
            agreements: [],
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
    consolidated: true,
    batch_ref: 'HB-20261206-ABC123',
    supplier: { id: 42, name: '合单供应商A' },
    suppliers: [{ id: 42, name: '合单供应商A' }],
    due_date: '2026-12-18',
    order_count: 2,
    grand_total: '900.00',
    orders: [
      { id: 81, code: 'PO000081', project: 10, project_code: 'P010', project_name: '项目一', supplier: 42, supplier_name: '合单供应商A', line_count: 1, total_amount: '360.00' },
      { id: 82, code: 'PO000082', project: 20, project_code: 'P020', project_name: '项目二', supplier: 42, supplier_name: '合单供应商A', line_count: 1, total_amount: '540.00' },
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

  await wrapper.get('input[aria-label="合并为同一合单"]').setValue(true)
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
      consolidate: true,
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
