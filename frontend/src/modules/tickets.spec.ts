import { expect, it } from 'vitest'
import { claimFromTickets } from './tickets'

const ticket = (values: object) => ({ kind: '车票', number: '', date: '2026-09-02', seller: '', content: '行程', amount: '10.00', category: 'travel', warnings: [], ...values })

it('几张票合成一张报销单，金额精确相加，取最早日期和金额最大的类别', () => {
  const { initial, warnings } = claimFromTickets([ticket({ amount: '0.10' }), ticket({ amount: '0.20', date: '2026-09-01', category: 'office', content: '打印纸', number: '12345678' })])
  expect(initial).toMatchObject({ amount: '0.30', expense_date: '2026-09-01', category: 'office', title: '打印纸等 2 张票据' })
  expect(initial.detail).toContain('发票号码 12345678')
  expect(warnings).toEqual([])
})

it('报过的、同一张的票不计入金额，读不清的提示核对', () => {
  const { initial, warnings } = claimFromTickets([
    ticket({ number: '11111111' }), ticket({ number: '11111111' }),
    ticket({ number: '22222222', duplicate: 'BX1', warnings: ['这张发票已在报销单 BX1 里报过'] }),
    ticket({ amount: '', warnings: ['没有读出金额，请按原件填写'] }),
  ])
  expect(initial.amount).toBe('10.00')
  expect(warnings).toHaveLength(3)
  expect(warnings.join()).toContain('没有计入金额')
})
