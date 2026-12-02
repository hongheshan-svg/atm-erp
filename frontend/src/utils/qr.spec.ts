import { describe, expect, it } from 'vitest'
import { qrMatrix } from './qr'

describe('qrMatrix', () => {
  it('generates a valid Version 1 square matrix with finder patterns for short payloads', () => {
    const m = qrMatrix('ERP|M-001|A-01')
    expect(m.length).toBe(21)
    expect(m.every(row => row.length === 21)).toBe(true)
    // Top-left 7x7 finder outer border is dark
    for (let i = 0; i < 7; i++) {
      expect(m[0][i]).toBe(true)
      expect(m[6][i]).toBe(true)
      expect(m[i][0]).toBe(true)
      expect(m[i][6]).toBe(true)
    }
    // Center 3x3 of finder is dark
    expect(m[3][3]).toBe(true)
    // Top-right and bottom-left finders exist
    expect(m[3][21 - 4]).toBe(true)
    expect(m[21 - 4][3]).toBe(true)
  })

  it('scales cleanly for longer UTF-8 warehouse payloads without throwing', () => {
    const m = qrMatrix('ERP|M-2026-000123|东区精密机加货架-B区-02层-03号位')
    expect(m.length).toBeGreaterThanOrEqual(25)
    expect(m.length).toBeLessThanOrEqual(41)
    expect(m.every(row => row.length === m.length)).toBe(true)
  })
})
