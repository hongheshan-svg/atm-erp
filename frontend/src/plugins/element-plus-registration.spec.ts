import { describe, expect, it } from 'vitest'
import { createApp } from 'vue'
import { installElementPlus } from './elementPlus'

// 组件单测挂完整 ElementPlus，发现不了漏注册；这里直接扫描模板：每个 <el-*> 标签要么全局注册，要么在组件内引入。
const sources = import.meta.glob('../**/*.vue', { query: '?raw', import: 'default', eager: true }) as Record<string, string>

const pascal = (tag: string) => tag.split('-').map(part => part[0].toUpperCase() + part.slice(1)).join('')
// 按真实安装结果判断，而不是看注册表里写没写这个名字：ElRadioGroup、ElTableColumn 等子组件自己的 install
// 是空操作，要由父组件（ElRadio、ElTable）注册，只写子组件名页面上仍是纯文字。
const app = createApp({})
installElementPlus(app)
const registered = (name: string) => Boolean(app.component(name))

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
        if (!registered(name) && !new RegExp(`\\b${name}\\b`).test(script)) missing.push(`${file}: <${tag}>`)
      }
    }
    expect([...new Set(missing)]).toEqual([])
  })
})
