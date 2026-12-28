import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

// 将所有固定 px 字号转为跟随 --font-scale 变量动态缩放，支持全局一键调大文字且不影响图片与布局坐标
const fontScalePostcssPlugin = {
  postcssPlugin: 'phanesdb-font-scale',
  Declaration(decl: { prop: string; value: string }) {
    if (decl.prop !== 'font-size') return
    const v = decl.value.trim()
    if (!v || v.includes('var(') || v.includes('calc(')) return
    const m = /^([0-9]+(?:\.[0-9]+)?)px$/i.exec(v)
    if (!m) return
    const num = Number(m[1])
    if (!Number.isFinite(num) || num <= 0) return
    decl.value = `calc(${m[1]}px * var(--font-scale, 1))`
  },
}

export default defineConfig({
  plugins: [vue()],
  css: {
    postcss: {
      plugins: [fontScalePostcssPlugin],
    },
  },
  base: './',
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    target: 'esnext',
  },
  server: {
    port: 5173,
  },
})
