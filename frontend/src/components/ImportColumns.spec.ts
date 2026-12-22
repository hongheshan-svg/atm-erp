import { mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { expect, it } from 'vitest'
import ImportColumns from './ImportColumns.vue'

const recognized = {
  by: 'ai', provider: '测试服务商', confirmed: false, sheet: '明细', header_row: 2, defaults: {}, scanned: false,
  headers: [{ index: 0, name: '品名', sample: '气缸' }, { index: 1, name: '型号', sample: 'SC50' }, { index: 2, name: '备用', sample: 'x' }],
  columns: [{ key: 'name', label: '物料名称', required: true, source: [1] }, { key: 'specification', label: '规格', required: false, source: [] }, { key: 'unit', label: '单位', required: true, source: [] }],
  notices: [{ row: 9, message: '第 9 行是“合计”，已跳过' }],
}
const render = (props = {}) => mount(ImportColumns, { props: { recognized, ...props }, global: { plugins: [ElementPlus] } })

it('改正列对应并补填缺少的字段后才重新读取', async () => {
  const wrapper = render()
  expect(wrapper.text()).toContain('由测试服务商识别')
  expect(wrapper.text()).toContain('第 9 行是“合计”')
  expect(wrapper.find('button').exists()).toBe(false)
  await wrapper.get('[aria-label="物料名称对应的列"]').setValue(0)
  await wrapper.get('[aria-label="规格对应的列"]').setValue(1)
  await wrapper.get('[aria-label="单位统一填写"]').setValue('件')
  await wrapper.get('button').trigger('click')
  expect(wrapper.emitted('submit')![0]).toEqual([{ sheet: '明细', header_row: 2, columns: { name: [0], specification: [1] }, defaults: { unit: '件' } }])
})

it('已被其他字段使用的列不能再选', () => {
  const options = render().get('[aria-label="规格对应的列"]').findAll('option')
  expect(options.find(option => option.text() === '型号')!.attributes('disabled')).toBeDefined()
  expect(options.find(option => option.text() === '品名')!.attributes('disabled')).toBeUndefined()
})

it('收件目录里不改也能确认；PDF 发票没有列，只列出核对提示', async () => {
  const wrapper = render({ always: true, submitLabel: '开始处理' })
  await wrapper.get('button').trigger('click')
  expect(wrapper.emitted('submit')![0]![0]).toMatchObject({ columns: { name: [1] } })
  await wrapper.setProps({ recognized: { by: 'ai', provider: '甲', confirmed: true, columns: [], notices: [] } })
  expect(wrapper.text()).toContain('从 PDF 或图片中读出')
})
