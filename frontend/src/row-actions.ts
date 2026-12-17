// How a list row presents its actions. No imports, so the e2e helpers can share this one registry
// instead of restating where an action lives.

// 销售按流程阶段突出下一步：已报价签约、草稿报价、已签约看交付与回款（签约排在报价前）。
// Business rows highlight their next action; attachment rows highlight opening the file.
export const primaryActions = ['处理反审申请', '处理修改申请', '批准采购', '收货', '提交采购', '登记收付款', '开始任务', '完成任务', '领料', '退料', '验收', '预览附件', '签约', '报价', '交付与回款']

// Long menus (purchases has nine entries) are grouped by what an entry does. Classifying by shape
// rather than by a name registry lets a newly added action land somewhere sensible on its own.
export const actionGroups = [
  { key: 'advance', label: '推进单据' },
  { key: 'warranty', label: '质保' },
  // 取消、作废、撤销、删除都是往回走的纠错动作，和「下一步做什么」混在一起最容易点错。
  { key: 'correct', label: '更正与撤销' },
  { key: 'reference', label: '查看与资料' },
]
const referenceActions = new Set(['处理记录', '变更记录', '关联单据', '补充协议记录', '交付与回款', '附件', '补录凭证'])
const correctionActions = /^(申请反审|申请整单反审|处理反审|申请修改|处理修改申请|整单取消|取消|作废|撤销|删除|冲销|退回修改|反审|更正|重开|变更单价|补充说明|修改需求说明)/
export function actionGroup(name: string) {
  if (name.includes('质保')) return 'warranty'
  if (/^(查看|下载|预览)/.test(name) || referenceActions.has(name)) return 'reference'
  return correctionActions.test(name) ? 'correct' : 'advance'
}
