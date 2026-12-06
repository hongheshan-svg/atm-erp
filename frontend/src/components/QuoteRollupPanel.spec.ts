import { afterEach, expect, it, vi } from 'vitest'
import { defineComponent, h } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessage } from 'element-plus'
import QuoteRollupPanel from './QuoteRollupPanel.vue'
import { read, write } from '../api'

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
        [h('option', { value: '' }, '请选择'), h('option', { value: 99 }, 'SO-099 报价单')],
      )
  },
})

afterEach(() => {
  vi.clearAllMocks()
  vi.restoreAllMocks()
})

it('选择标准单元模板一键卷算成本，补充待询价单价后实时更新建议报价并写入销售单', async () => {
  vi.spyOn(ElMessage, 'success').mockReturnValue({ close: vi.fn() })
  vi.mocked(read).mockResolvedValueOnce({
    count: 1,
    results: [{ id: 5, code: 'UT-0001', name: '标准视觉模组', line_count: 2 }],
  })
  vi.mocked(write)
    .mockResolvedValueOnce({
      line_count: 2,
      priced_count: 1,
      unpriced_count: 1,
      materials_total: '500.00',
      labor_cost: '0.00',
      expense_cost: '0.00',
      total_cost: '500.00',
      target_margin_pct: '20.0',
      suggested_quote: '625.00',
      lines: [
        { item: 1, item_code: 'M1', item_name: '工业相机', assembly_unit: '标准视觉模组', quantity: '1.000', unit: '台', unit_price: '500.00', line_cost: '500.00', price_source: 'agreement', price_source_label: '协议价' },
        { item: 2, item_code: 'M2', item_name: '定制光源支架', assembly_unit: '标准视觉模组', quantity: '2.000', unit: '件', unit_price: null, line_cost: '0.00', price_source: 'unpriced', price_source_label: '待询价' },
      ],
    })
    .mockResolvedValueOnce({ id: 99, line_count: 2, estimate_materials: '800.00' })

  const wrapper = mount(QuoteRollupPanel, {
    global: { plugins: [ElementPlus], stubs: { RemoteSelect } },
  })
  await flushPromises()
  await wrapper.findAll('.rollup-chip').find(b => b.text().includes('标准视觉模组'))!.trigger('click')
  await wrapper.get('input[aria-label="目标毛利率"]').setValue('20')
  await wrapper.findAll('button').find(b => b.text() === '一键卷算成本')!.trigger('click')
  await flushPromises()

  expect(wrapper.get('[aria-label="卷算汇总"]').text()).toContain('待询价 1 行')
  await wrapper.get('input[aria-label="M2 估算单价"]').setValue('150')
  expect(wrapper.get('[aria-label="卷算汇总"]').text()).toContain('800.00')
  expect(wrapper.get('[aria-label="卷算汇总"]').text()).toContain('1,000.00')

  await wrapper.get('select[aria-label="目标销售单"]').setValue('99')
  await wrapper.findAll('button').find(b => b.text() === '写入销售报价测算与估算 BOM')!.trigger('click')
  await flushPromises()
  expect(write).toHaveBeenLastCalledWith(
    '/business/sales/99/save-estimate-bom/',
    expect.objectContaining({
      lines: expect.arrayContaining([expect.objectContaining({ item: 2, unit_price: '150' })]),
    }),
    expect.any(String),
  )
  expect(wrapper.emitted('saved')).toHaveLength(1)
  wrapper.unmount()
})
