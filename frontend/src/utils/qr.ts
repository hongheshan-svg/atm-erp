// Zero-dependency ISO/IEC 18004 QR Code matrix generator (Versions 1-6, ECC Level L, Byte mode).
// Used for warehouse bin/material sticker labels rendered cleanly as pure SVG <rect> elements.

const GF_EXP = new Uint8Array(512)
const GF_LOG = new Uint8Array(256)
{
  let x = 1
  for (let i = 0; i < 255; i++) {
    GF_EXP[i] = x
    GF_LOG[x] = i
    x <<= 1
    if (x & 0x100) x ^= 0x11d
  }
  for (let i = 255; i < 512; i++) GF_EXP[i] = GF_EXP[i - 255]
}

function gfMul(a: number, b: number): number {
  if (a === 0 || b === 0) return 0
  return GF_EXP[GF_LOG[a] + GF_LOG[b]]
}

function rsGenerator(ecLen: number): Uint8Array {
  let poly = new Uint8Array([1])
  for (let i = 0; i < ecLen; i++) {
    const next = new Uint8Array(poly.length + 1)
    const root = GF_EXP[i]
    for (let j = 0; j < poly.length; j++) {
      next[j] ^= poly[j]
      next[j + 1] ^= gfMul(poly[j], root)
    }
    poly = next
  }
  return poly
}

function rsEncode(data: Uint8Array, ecLen: number): Uint8Array {
  const gen = rsGenerator(ecLen)
  const msg = new Uint8Array(data.length + ecLen)
  msg.set(data)
  for (let i = 0; i < data.length; i++) {
    const factor = msg[i]
    if (factor !== 0) {
      for (let j = 0; j < gen.length; j++) {
        msg[i + j] ^= gfMul(gen[j], factor)
      }
    }
  }
  return msg.slice(data.length)
}

interface VersionSpec {
  version: number
  size: number
  dataCodewords: number
  blocks: number
  ecPerBlock: number
  align: number[]
}

const SPECS: VersionSpec[] = [
  { version: 1, size: 21, dataCodewords: 19, blocks: 1, ecPerBlock: 7, align: [] },
  { version: 2, size: 25, dataCodewords: 34, blocks: 1, ecPerBlock: 10, align: [6, 18] },
  { version: 3, size: 29, dataCodewords: 55, blocks: 1, ecPerBlock: 15, align: [6, 22] },
  { version: 4, size: 33, dataCodewords: 80, blocks: 1, ecPerBlock: 20, align: [6, 26] },
  { version: 5, size: 37, dataCodewords: 108, blocks: 1, ecPerBlock: 26, align: [6, 30] },
  { version: 6, size: 41, dataCodewords: 136, blocks: 2, ecPerBlock: 18, align: [6, 34] },
]

function encodeBytes(text: string): Uint8Array {
  return new TextEncoder().encode(text)
}

function buildCodewords(bytes: Uint8Array, spec: VersionSpec): Uint8Array {
  const bits: number[] = []
  const push = (val: number, len: number) => {
    for (let i = len - 1; i >= 0; i--) bits.push((val >> i) & 1)
  }
  push(0b0100, 4) // Byte mode
  push(bytes.length, 8) // Char count (versions 1..9)
  for (const b of bytes) push(b, 8)
  const capBits = spec.dataCodewords * 8
  for (let i = 0; i < 4 && bits.length < capBits; i++) bits.push(0)
  while (bits.length % 8 !== 0) bits.push(0)
  const data = new Uint8Array(spec.dataCodewords)
  for (let i = 0; i < bits.length / 8; i++) {
    let byte = 0
    for (let b = 0; b < 8; b++) byte = (byte << 1) | bits[i * 8 + b]
    data[i] = byte
  }
  const pads = [0xec, 0x11]
  let p = 0
  for (let i = bits.length / 8; i < spec.dataCodewords; i++) {
    data[i] = pads[p++ & 1]
  }
  const blockSize = spec.dataCodewords / spec.blocks
  const dataBlocks: Uint8Array[] = []
  const ecBlocks: Uint8Array[] = []
  for (let b = 0; b < spec.blocks; b++) {
    const slice = data.slice(b * blockSize, (b + 1) * blockSize)
    dataBlocks.push(slice)
    ecBlocks.push(rsEncode(slice, spec.ecPerBlock))
  }
  const out: number[] = []
  for (let i = 0; i < blockSize; i++) {
    for (const blk of dataBlocks) out.push(blk[i])
  }
  for (let i = 0; i < spec.ecPerBlock; i++) {
    for (const blk of ecBlocks) out.push(blk[i])
  }
  return new Uint8Array(out)
}

function formatBits(mask: number): number {
  // ECC Level L = 01
  const data = (0b01 << 3) | mask
  let rem = data << 10
  const poly = 0x537
  for (let i = 14; i >= 10; i--) {
    if ((rem >> i) & 1) rem ^= poly << (i - 10)
  }
  return ((data << 10) | rem) ^ 0x5412
}

const MASKS: Array<(r: number, c: number) => boolean> = [
  (r, c) => (r + c) % 2 === 0,
  (r) => r % 2 === 0,
  (_r, c) => c % 3 === 0,
  (r, c) => (r + c) % 3 === 0,
  (r, c) => (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0,
  (r, c) => ((r * c) % 2) + ((r * c) % 3) === 0,
  (r, c) => (((r * c) % 2) + ((r * c) % 3)) % 2 === 0,
  (r, c) => (((r + c) % 2) + ((r * c) % 3)) % 2 === 0,
]

function penalty(grid: boolean[][]): number {
  const n = grid.length
  let score = 0
  let dark = 0
  for (let r = 0; r < n; r++) {
    let run = 1
    for (let c = 0; c < n; c++) {
      if (grid[r][c]) dark++
      if (c > 0) {
        if (grid[r][c] === grid[r][c - 1]) run++
        else {
          if (run >= 5) score += run - 2
          run = 1
        }
      }
      if (r < n - 1 && c < n - 1) {
        const v = grid[r][c]
        if (grid[r][c + 1] === v && grid[r + 1][c] === v && grid[r + 1][c + 1] === v) score += 3
      }
    }
    if (run >= 5) score += run - 2
  }
  for (let c = 0; c < n; c++) {
    let run = 1
    for (let r = 1; r < n; r++) {
      if (grid[r][c] === grid[r - 1][c]) run++
      else {
        if (run >= 5) score += run - 2
        run = 1
      }
    }
    if (run >= 5) score += run - 2
  }
  const pct = (dark * 100) / (n * n)
  score += Math.floor(Math.abs(pct - 50) / 5) * 10
  return score
}

export function qrMatrix(text: string): boolean[][] {
  let bytes = encodeBytes(text || ' ')
  if (bytes.length > 134) bytes = bytes.slice(0, 134)
  const spec = SPECS.find(s => bytes.length + 2 <= s.dataCodewords) || SPECS[SPECS.length - 1]
  const n = spec.size
  const codewords = buildCodewords(bytes, spec)

  const base: boolean[][] = Array.from({ length: n }, () => Array<boolean>(n).fill(false))
  const reserved: boolean[][] = Array.from({ length: n }, () => Array<boolean>(n).fill(false))

  const setFn = (r: number, c: number, dark: boolean) => {
    if (r < 0 || c < 0 || r >= n || c >= n) return
    base[r][c] = dark
    reserved[r][c] = true
  }

  const drawFinder = (top: number, left: number) => {
    for (let r = -1; r <= 7; r++) {
      for (let c = -1; c <= 7; c++) {
        const inside = r >= 0 && r <= 6 && c >= 0 && c <= 6
        const dark = inside && (r === 0 || r === 6 || c === 0 || c === 6 || (r >= 2 && r <= 4 && c >= 2 && c <= 4))
        setFn(top + r, left + c, dark)
      }
    }
  }
  drawFinder(0, 0)
  drawFinder(0, n - 7)
  drawFinder(n - 7, 0)

  for (let i = 8; i < n - 8; i++) {
    setFn(6, i, i % 2 === 0)
    setFn(i, 6, i % 2 === 0)
  }

  for (const r of spec.align) {
    for (const c of spec.align) {
      if (reserved[r][c]) continue
      for (let dr = -2; dr <= 2; dr++) {
        for (let dc = -2; dc <= 2; dc++) {
          const dist = Math.max(Math.abs(dr), Math.abs(dc))
          setFn(r + dr, c + dc, dist === 0 || dist === 2)
        }
      }
    }
  }

  // Reserve format info areas and dark module
  for (let i = 0; i < 9; i++) {
    if (!reserved[8][i]) reserved[8][i] = true
    if (!reserved[i][8]) reserved[i][8] = true
  }
  for (let i = 0; i < 8; i++) {
    reserved[8][n - 1 - i] = true
    reserved[n - 1 - i][8] = true
  }
  setFn(n - 8, 8, true)

  // Place data bits
  const dataBits: boolean[] = []
  for (const cw of codewords) {
    for (let b = 7; b >= 0; b--) dataBits.push(Boolean((cw >> b) & 1))
  }
  let bitIdx = 0
  let up = true
  for (let col = n - 1; col >= 1; col -= 2) {
    if (col === 6) col = 5
    for (let step = 0; step < n; step++) {
      const r = up ? n - 1 - step : step
      for (let dc = 0; dc < 2; dc++) {
        const c = col - dc
        if (!reserved[r][c]) {
          base[r][c] = bitIdx < dataBits.length ? dataBits[bitIdx++] : false
        }
      }
    }
    up = !up
  }

  let bestGrid = base
  let bestScore = Infinity
  for (let m = 0; m < 8; m++) {
    const maskFn = MASKS[m]
    const grid = base.map((row, r) => row.map((v, c) => (reserved[r][c] ? v : maskFn(r, c) ? !v : v)))
    const fmt = formatBits(m)
    const bit = (i: number) => Boolean((fmt >> i) & 1)
    for (let i = 0; i <= 5; i++) grid[8][i] = bit(14 - i)
    grid[8][7] = bit(8)
    grid[8][8] = bit(7)
    grid[7][8] = bit(6)
    for (let i = 0; i <= 5; i++) grid[5 - i][8] = bit(5 - i)
    for (let i = 0; i <= 7; i++) grid[8][n - 1 - i] = bit(i)
    for (let i = 0; i <= 6; i++) grid[n - 1 - i][8] = bit(14 - i)
    const sc = penalty(grid)
    if (sc < bestScore) {
      bestScore = sc
      bestGrid = grid
    }
  }
  return bestGrid
}
