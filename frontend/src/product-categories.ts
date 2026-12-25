export const productCategories: Record<string, string> = {
  '11': '有图·机加', '12': '有图·钣金', '13': '有图·特殊工艺', '19': '有图·其它',
  '21': '无图·标准件', '22': '无图·耗材辅料', '23': '无图·办公用品', '29': '无图·其它',
}
// 物料类别（part_type）：标准件为外购选型件，非标件为按图加工件；未填写显示「未分类」。
export const partTypes: Record<string, string> = { standard: '标准件', custom: '非标件' }
/** 归标准采购员还是非标采购员，与后端 buy_kinds.item_kind 同一规则：先看物料类别，没填的看编码类别，再看有没有图号。 */
export const itemKind = (item: { part_type?: unknown; product_category?: unknown; drawing_number?: unknown }) =>
  item.part_type ? String(item.part_type)
    : item.product_category ? (String(item.product_category).startsWith('1') ? 'custom' : 'standard')
      : item.drawing_number ? 'custom' : 'standard'
export const partTypeLabel = (value: unknown) => partTypes[String(value)] || '未分类'
