import { money } from './utils/money'
import { divideHalfUp, fromScaled, MONEY_SCALE, QUANTITY_SCALE, UNIT_PRICE_SCALE, toScaled } from './utils/decimal'

/** Quantity in thousandths, matching the server's Decimal(18, 3) input. */
export function quantityValue(value: unknown): bigint | null {
  return toScaled(value, QUANTITY_SCALE, { signed: false, integerDigits: 15 })
}

/** Round each purchase line to cents using ROUND_HALF_UP before summing lines. */
export function purchaseLineCents(quantity: unknown, price: unknown): bigint | null {
  const thousandths = quantityValue(quantity)
  const priceUnits = toScaled(price, UNIT_PRICE_SCALE, { signed: false, integerDigits: 16 })
  if (thousandths == null || thousandths <= 0n || priceUnits == null) return null
  const divisor = 10n ** BigInt(QUANTITY_SCALE + UNIT_PRICE_SCALE - MONEY_SCALE)
  return divideHalfUp(thousandths * priceUnits, divisor)
}

export function formatPurchaseAmount(cents: bigint | null): string {
  return cents == null ? '待填写' : money(fromScaled(cents, MONEY_SCALE))
}
