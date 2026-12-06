import { describe, expect, it } from 'vitest'
import registry from './elementPlus.ts?raw'

// 组件单测挂完整 ElementPlus，发现不了漏注册；这里直接扫描模板：每个 <el-*> 标签要么全局注册，要么在组件内引入。
const sources = import.meta.glob('../**/*.vue', { query: '?raw', import: 'default', eager: true }) as Record<string, string>

const pascal = (tag: string) => tag.split('-').map(part => part[0].toUpperCase() + part.slice(1)).join('')
const registered = new Set(registry.match(/\bEl[A-Z]\w*/g) || [])

describe('Element Plus registration', () => {
  it('scans the application templates', () => {
    expect(Object.keys(sources).length).toBeGreaterThan(20)
  })

  it('registers or imports every <el-*> tag used in a template', () => {
    const missing: string[] = []
    for (const [file, source] of Object.entries(sources)) {
      const template = source.replace(/<script[\s\S]*?<\/script>/g, '').replace(/<style[\s\S]*?<\/style>/g, '')
      const script = (source.match(/<script[\s\S]*?<\/script>/g) || []).join('\n')
      for (const [, tag] of template.matchAll(/<(el-[a-z-]+)/g)) {
        const name = pascal(tag)
        if (!registered.has(name) && !new RegExp(`\\b${name}\\b`).test(script)) missing.push(`${file}: <${tag}>`)
      }
    }
    expect([...new Set(missing)]).toEqual([])
  })
})
