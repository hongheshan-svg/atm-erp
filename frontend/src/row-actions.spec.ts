import { describe, expect, it } from 'vitest'
import { actionGroup, actionHint, COLLAPSE_THRESHOLD, collapsibleGroupKeys, isDangerAction, recordGuidance } from './row-actions'

describe('row-actions 操作分组、白话说明与单据引导', () => {
  it('按使用意图将高频推进、资料打印、质保与异常纠错清晰分层', () => {
    expect(actionGroup('更新到货计划')).toBe('advance')
    expect(actionGroup('发起供应商对账')).toBe('advance')
    expect(actionGroup('打印入库单')).toBe('reference')
    expect(actionGroup('预览采购合同')).toBe('reference')
    expect(actionGroup('登记采购质保')).toBe('warranty')
    expect(actionGroup('反审入库')).toBe('correct')
    expect(actionGroup('变更单价')).toBe('correct')
    expect(actionGroup('补录开始日期')).toBe('correct')
    expect(isDangerAction('反审')).toBe(true)
    expect(isDangerAction('收货')).toBe(false)
    expect(COLLAPSE_THRESHOLD).toBe(6)
    expect(collapsibleGroupKeys.has('advance')).toBe(false)
    expect(collapsibleGroupKeys.has('correct')).toBe(true)
  })

  it('易混淆动作均提供清晰白话说明，区分部分取消/整单取消与入库反审/整单反审', () => {
    expect(actionHint('取消未收余量')).toContain('按行')
    expect(actionHint('整单取消未收余量')).toContain('全部')
    expect(actionHint('反审入库')).toContain('保持已批准')
    expect(actionHint('反审')).toContain('退回草稿')
    expect(actionHint('更正合同')).toContain('客户')
    expect(actionHint('撤销签约')).toContain('整份合同作废')
  })

  it('单据详情页按状态与角色给出下一步操作引导', () => {
    const revGuide = recordGuidance('purchases', { status: 'partial', reversal_request: { id: 1 } }, ['处理反审申请'], '处理反审申请')
    expect(revGuide?.tone).toBe('warning')
    expect(revGuide?.headline).toContain('反审申请')

    const whGuide = recordGuidance('purchases', { status: 'approved' }, ['收货', '更新到货计划'], '收货')
    expect(whGuide?.detail).toContain('收货')

    const saleGuide = recordGuidance('sales', { status: 'signed' }, ['交付与回款', '调整工期', '更正合同'], '交付与回款')
    expect(saleGuide?.tone).toBe('success')
    expect(saleGuide?.detail).toContain('异常与纠错')
  })
})
