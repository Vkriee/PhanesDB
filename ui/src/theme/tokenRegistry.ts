// @role: 主题四层 Token 单一真相源注册表（供派生引擎、设置面板、门禁共用）

import type { ThemeMode, TokenDef, TokenGroup, TokenGroupMeta } from './types.ts'

export const TOKEN_GROUPS: readonly TokenGroupMeta[] = [
  { id: 'surface', label: '表面与背景', description: '透明表面、弹窗面板、侧栏、卡片与菜单底色' },
  { id: 'text', label: '文本与链接', description: '正文、次级文字、弱化文字、链接与反色文字' },
  { id: 'border', label: '边框与分隔', description: '无边框透明、弱边框、强边框、弹窗边界与控件描边' },
  { id: 'accent', label: '主色与交互态', description: '主强调色及其柔和底色、边框与悬停态' },
  { id: 'status', label: '状态与标签', description: '成功、警告、危险、信息、收藏红心、书签与扩展紫' },
  { id: 'overlay', label: '遮罩与媒体覆层', description: '单层弹窗/大图遮罩、视频/缩略图暗底与骨架屏渐变' },
  { id: 'shadow', label: '阴影与高光', description: '卡片、菜单、弹窗投影及顶部内高光' },
  { id: 'scrollbar', label: '滚动条', description: '全局与局部窄滚动条滑块颜色' },
  { id: 'detail', label: '大图查看器与标尺', description: '详情页舞台、浮层按钮与时间轴标尺指示线' },
  { id: 'neutral', label: '调色板基元 (L1)', description: '底层墨色、画布与中性阶梯调色板' },
]

export const TOKEN_REGISTRY: readonly TokenDef[] = [
  // L1 调色板层（14 个派生基元）
  { name: '--pal-ink', layer: 'palette', group: 'neutral', label: '墨色锚点', derive: '#ffffff', deriveLight: '#111827', overridable: false },
  { name: '--pal-canvas', layer: 'palette', group: 'neutral', label: '画布锚点', derive: '#000000', deriveLight: '#ffffff', overridable: false },
  { name: '--pal-neutral-deep', layer: 'palette', group: 'neutral', label: '中性极深底', derive: 'color-mix(in srgb, var(--seed-neutral) 65%, var(--pal-canvas))', deriveLight: 'var(--pal-canvas)', overridable: false },
  { name: '--pal-neutral-base', layer: 'palette', group: 'neutral', label: '中性主底', derive: 'var(--seed-neutral)', overridable: false },
  { name: '--pal-neutral-surface', layer: 'palette', group: 'neutral', label: '中性容器底', derive: 'color-mix(in srgb, var(--seed-neutral) 98%, var(--pal-ink))', deriveLight: 'color-mix(in srgb, var(--seed-neutral) 97%, var(--pal-ink))', overridable: false },
  { name: '--pal-neutral-elevated', layer: 'palette', group: 'neutral', label: '中性浮起底', derive: 'color-mix(in srgb, var(--seed-neutral) 96%, var(--pal-ink))', deriveLight: 'var(--pal-canvas)', overridable: false },
  { name: '--pal-accent-base', layer: 'palette', group: 'accent', label: '主色标准档', derive: 'var(--seed-accent)', overridable: false },
  { name: '--pal-accent-light', layer: 'palette', group: 'accent', label: '主色高光档', derive: 'color-mix(in srgb, var(--seed-accent) 72%, var(--pal-ink))', deriveLight: 'color-mix(in srgb, var(--seed-accent) 72%, var(--pal-canvas))', overridable: false },
  { name: '--pal-accent-deep', layer: 'palette', group: 'accent', label: '主色深暗档', derive: 'color-mix(in srgb, var(--seed-accent) 70%, var(--pal-canvas))', overridable: false },
  { name: '--pal-success', layer: 'palette', group: 'status', label: '成功色基元', derive: '#34d399', deriveLight: '#059669', overridable: false },
  { name: '--pal-warning', layer: 'palette', group: 'status', label: '警告色基元', derive: '#f59e0b', deriveLight: '#d97706', overridable: false },
  { name: '--pal-danger', layer: 'palette', group: 'status', label: '危险色基元', derive: '#ef4444', deriveLight: '#dc2626', overridable: false },
  { name: '--pal-favorite', layer: 'palette', group: 'status', label: '收藏红心基元', derive: '#f07197', deriveLight: '#e11d48', overridable: false },
  { name: '--pal-purple', layer: 'palette', group: 'status', label: '扩展紫基元', derive: '#a855f7', deriveLight: '#7c3aed', overridable: false },

  // L2 语义层 — surface（含纯透明与弹窗/设置面板层级）
  { name: '--surface-transparent', layer: 'semantic', group: 'surface', label: '非弹窗纯透明表面', derive: 'transparent', overridable: false },
  { name: '--bg-window-solid', layer: 'semantic', group: 'surface', label: '窗口实体底色', derive: 'var(--pal-neutral-deep)', overridable: true },
  { name: '--bg-shell', layer: 'semantic', group: 'surface', label: '应用外壳底色', derive: 'var(--pal-neutral-deep)', overridable: true, needsAlpha: true },
  { name: '--bg-pane', layer: 'semantic', group: 'surface', label: '侧栏面板底色', derive: 'var(--surface-transparent)', overridable: true, needsAlpha: true },
  { name: '--bg-app', layer: 'semantic', group: 'surface', label: '主画布底色', derive: 'var(--pal-neutral-base)', overridable: true, needsAlpha: true },
  { name: '--bg-surface', layer: 'semantic', group: 'surface', label: '内容面板底色', derive: 'var(--pal-neutral-surface)', overridable: true, needsAlpha: true },
  { name: '--bg-surface-subtle', layer: 'semantic', group: 'surface', label: '柔和次级底色', derive: 'color-mix(in srgb, var(--pal-ink) 3%, transparent)', deriveLight: 'color-mix(in srgb, var(--pal-ink) 4%, transparent)', overridable: true, needsAlpha: true },
  { name: '--bg-card', layer: 'semantic', group: 'surface', label: '卡片底色', derive: 'var(--dialog-card-bg)', overridable: true, needsAlpha: true },
  { name: '--bg-elevated', layer: 'semantic', group: 'surface', label: '浮起控件底色', derive: 'var(--pal-neutral-elevated)', overridable: true, needsAlpha: true },
  { name: '--bg-input', layer: 'semantic', group: 'surface', label: '输入框底色', derive: 'var(--dialog-seg-track-bg)', overridable: true, needsAlpha: true },
  { name: '--bg-active', layer: 'semantic', group: 'surface', label: '激活选中底色', derive: 'color-mix(in srgb, var(--pal-ink) 8%, transparent)', deriveLight: 'color-mix(in srgb, var(--pal-ink) 10%, transparent)', overridable: true, needsAlpha: true },
  { name: '--bg-hover', layer: 'semantic', group: 'surface', label: '悬停高亮底色', derive: 'color-mix(in srgb, var(--pal-ink) 5%, transparent)', deriveLight: 'color-mix(in srgb, var(--pal-ink) 6%, transparent)', overridable: true, needsAlpha: true },
  { name: '--bg-modal', layer: 'semantic', group: 'surface', label: '弹窗底色', derive: 'var(--dialog-panel-bg)', overridable: true, needsAlpha: true },
  { name: '--bg-menu', layer: 'semantic', group: 'surface', label: '浮层菜单底色', derive: 'var(--pal-neutral-base)', deriveLight: 'var(--pal-canvas)', overridable: true, needsAlpha: true },
  { name: '--dialog-panel-bg', layer: 'semantic', group: 'surface', label: '对话框主面板底色', derive: 'var(--pal-neutral-base)', deriveLight: 'var(--pal-canvas)', overridable: true },
  { name: '--dialog-sidebar-bg', layer: 'semantic', group: 'surface', label: '对话框侧栏底色', derive: 'var(--pal-neutral-deep)', deriveLight: 'color-mix(in srgb, var(--seed-neutral) 95%, var(--pal-ink))', overridable: true },
  { name: '--dialog-card-bg', layer: 'semantic', group: 'surface', label: '对话框内嵌卡片底色', derive: 'var(--pal-neutral-surface)', deriveLight: 'color-mix(in srgb, var(--seed-neutral) 97%, var(--pal-ink))', overridable: true },
  { name: '--dialog-nav-active-bg', layer: 'semantic', group: 'surface', label: '对话框导航选中胶囊', derive: '#16161b', deriveLight: 'color-mix(in srgb, var(--pal-ink) 8%, transparent)', overridable: true },
  { name: '--dialog-seg-track-bg', layer: 'semantic', group: 'surface', label: '对话框分段控件槽', derive: 'var(--pal-neutral-deep)', deriveLight: 'color-mix(in srgb, var(--pal-ink) 6%, transparent)', overridable: true },
  { name: '--dialog-seg-active-bg', layer: 'semantic', group: 'surface', label: '对话框分段控件激活态', derive: '#1a1a20', deriveLight: '#ffffff', overridable: true },

  // L2 语义层 — text
  { name: '--text-primary', layer: 'semantic', group: 'text', label: '主文本颜色', derive: 'color-mix(in srgb, var(--pal-ink) 95%, var(--pal-neutral-base))', deriveLight: '#000000', overridable: true },
  { name: '--text-secondary', layer: 'semantic', group: 'text', label: '次级文本颜色', derive: 'color-mix(in srgb, var(--pal-ink) 56%, var(--pal-neutral-base))', deriveLight: 'color-mix(in srgb, var(--pal-ink) 68%, var(--pal-neutral-base))', overridable: true },
  { name: '--text-muted', layer: 'semantic', group: 'text', label: '弱化提示文本', derive: 'color-mix(in srgb, var(--pal-ink) 49%, var(--pal-neutral-base))', deriveLight: 'color-mix(in srgb, var(--pal-ink) 56%, var(--pal-neutral-base))', overridable: true },
  { name: '--text-link', layer: 'semantic', group: 'text', label: '链接文本颜色', derive: 'var(--pal-accent-light)', deriveLight: 'var(--accent)', overridable: true },
  { name: '--text-on-accent', layer: 'semantic', group: 'text', label: '主色按钮文字', derive: '#09090b', deriveLight: '#ffffff', overridable: true },

  // L2 语义层 — border
  { name: '--border-transparent', layer: 'semantic', group: 'border', label: '非弹窗无边框', derive: 'transparent', overridable: false },
  { name: '--border-subtle', layer: 'semantic', group: 'border', label: '弱分隔边框', derive: 'color-mix(in srgb, var(--pal-ink) 7%, transparent)', deriveLight: 'color-mix(in srgb, var(--pal-ink) 8%, transparent)', overridable: true, needsAlpha: true },
  { name: '--border-strong', layer: 'semantic', group: 'border', label: '强调边框', derive: 'color-mix(in srgb, var(--pal-ink) 12%, transparent)', deriveLight: 'color-mix(in srgb, var(--pal-ink) 14%, transparent)', overridable: true, needsAlpha: true },
  { name: '--border-menu', layer: 'semantic', group: 'border', label: '浮层菜单边框', derive: 'var(--dialog-border)', overridable: true, needsAlpha: true },
  { name: '--border-control', layer: 'semantic', group: 'border', label: '开关控件边框', derive: 'color-mix(in srgb, var(--pal-ink) 18%, transparent)', deriveLight: 'color-mix(in srgb, var(--pal-ink) 22%, transparent)', overridable: true, needsAlpha: true },
  { name: '--dialog-border', layer: 'semantic', group: 'border', label: '对话框极细中性边框', derive: 'color-mix(in srgb, #ffffff 8%, transparent)', deriveLight: 'color-mix(in srgb, var(--pal-ink) 10%, transparent)', overridable: true, needsAlpha: true },
  { name: '--dialog-divider', layer: 'semantic', group: 'border', label: '对话框内部分割线', derive: 'color-mix(in srgb, #ffffff 6%, transparent)', deriveLight: 'color-mix(in srgb, var(--pal-ink) 7%, transparent)', overridable: true, needsAlpha: true },

  // L2 语义层 — accent
  { name: '--accent', layer: 'semantic', group: 'accent', label: '主强调色', derive: 'var(--pal-accent-base)', overridable: true },
  { name: '--accent-soft', layer: 'semantic', group: 'accent', label: '主色柔和底', derive: 'color-mix(in srgb, var(--accent) 16%, transparent)', overridable: true, needsAlpha: true },
  { name: '--accent-border', layer: 'semantic', group: 'accent', label: '主色边框', derive: 'color-mix(in srgb, var(--accent) 36%, transparent)', overridable: true, needsAlpha: true },
  { name: '--accent-hover', layer: 'semantic', group: 'accent', label: '主色悬停底', derive: 'color-mix(in srgb, var(--accent) 24%, transparent)', overridable: true, needsAlpha: true },

  // L2 语义层 — status
  { name: '--status-success', layer: 'semantic', group: 'status', label: '成功前景色', derive: 'var(--pal-success)', overridable: true },
  { name: '--status-success-bg', layer: 'semantic', group: 'status', label: '成功底色', derive: 'color-mix(in srgb, var(--status-success) 14%, transparent)', overridable: true, needsAlpha: true },
  { name: '--status-success-border', layer: 'semantic', group: 'status', label: '成功边框', derive: 'color-mix(in srgb, var(--status-success) 35%, transparent)', overridable: true, needsAlpha: true },
  { name: '--status-warning', layer: 'semantic', group: 'status', label: '警告前景色', derive: 'var(--pal-warning)', overridable: true },
  { name: '--status-warning-bg', layer: 'semantic', group: 'status', label: '警告底色', derive: 'color-mix(in srgb, var(--status-warning) 14%, transparent)', overridable: true, needsAlpha: true },
  { name: '--status-warning-border', layer: 'semantic', group: 'status', label: '警告边框', derive: 'color-mix(in srgb, var(--status-warning) 35%, transparent)', overridable: true, needsAlpha: true },
  { name: '--status-danger', layer: 'semantic', group: 'status', label: '危险前景色', derive: 'var(--pal-danger)', overridable: true },
  { name: '--status-danger-bg', layer: 'semantic', group: 'status', label: '危险底色', derive: 'color-mix(in srgb, var(--status-danger) 14%, transparent)', overridable: true, needsAlpha: true },
  { name: '--status-danger-border', layer: 'semantic', group: 'status', label: '危险边框', derive: 'color-mix(in srgb, var(--status-danger) 38%, transparent)', overridable: true, needsAlpha: true },
  { name: '--status-danger-hover', layer: 'semantic', group: 'status', label: '危险悬停底', derive: 'color-mix(in srgb, var(--status-danger) 26%, transparent)', overridable: true, needsAlpha: true },
  { name: '--status-info', layer: 'semantic', group: 'status', label: '信息前景色', derive: 'var(--pal-accent-light)', deriveLight: 'var(--accent)', overridable: true },
  { name: '--status-info-bg', layer: 'semantic', group: 'status', label: '信息底色', derive: 'color-mix(in srgb, var(--status-info) 15%, transparent)', overridable: true, needsAlpha: true },
  { name: '--status-info-border', layer: 'semantic', group: 'status', label: '信息边框', derive: 'color-mix(in srgb, var(--status-info) 32%, transparent)', overridable: true, needsAlpha: true },
  { name: '--status-favorite', layer: 'semantic', group: 'status', label: '收藏红心色', derive: 'var(--pal-favorite)', overridable: true },
  { name: '--status-bookmark', layer: 'semantic', group: 'status', label: '书签高亮色', derive: 'var(--status-warning)', overridable: true },
  { name: '--status-purple', layer: 'semantic', group: 'status', label: '扩展分类紫', derive: 'var(--pal-purple)', overridable: true },
  { name: '--status-purple-bg', layer: 'semantic', group: 'status', label: '扩展紫底色', derive: 'color-mix(in srgb, var(--status-purple) 15%, transparent)', overridable: true, needsAlpha: true },
  { name: '--status-purple-border', layer: 'semantic', group: 'status', label: '扩展紫边框', derive: 'color-mix(in srgb, var(--status-purple) 32%, transparent)', overridable: true, needsAlpha: true },

  // L2 语义层 — overlay
  { name: '--overlay-backdrop', layer: 'semantic', group: 'overlay', label: '弹窗单层背板遮罩', derive: 'color-mix(in srgb, var(--pal-canvas) 54%, transparent)', deriveLight: 'color-mix(in srgb, #111827 28%, transparent)', overridable: true, needsAlpha: true },
  { name: '--detail-backdrop-scrim', layer: 'semantic', group: 'overlay', label: '大图页单层遮罩背景', derive: 'color-mix(in srgb, #000000 64%, transparent)', deriveLight: 'color-mix(in srgb, #ffffff 82%, transparent)', overridable: true, needsAlpha: true },
  { name: '--media-scrim', layer: 'semantic', group: 'overlay', label: '媒体角标暗底', derive: 'color-mix(in srgb, #000000 58%, transparent)', overridable: true, needsAlpha: true },
  { name: '--media-scrim-strong', layer: 'semantic', group: 'overlay', label: '媒体强对比暗底', derive: 'color-mix(in srgb, #000000 84%, transparent)', overridable: true, needsAlpha: true },
  { name: '--media-fg', layer: 'semantic', group: 'overlay', label: '媒体暗底前景色', derive: '#ffffff', overridable: true },
  { name: '--media-track', layer: 'semantic', group: 'overlay', label: '媒体进度轨道底色', derive: 'color-mix(in srgb, var(--media-fg) 28%, transparent)', overridable: true, needsAlpha: true },
  { name: '--skeleton-base', layer: 'semantic', group: 'overlay', label: '骨架屏底色', derive: 'color-mix(in srgb, var(--pal-ink) 4%, transparent)', overridable: true, needsAlpha: true },
  { name: '--skeleton-highlight', layer: 'semantic', group: 'overlay', label: '骨架屏扫光色', derive: 'color-mix(in srgb, var(--pal-ink) 10%, transparent)', overridable: true, needsAlpha: true },

  // L2 语义层 — shadow
  { name: '--shadow-sm', layer: 'semantic', group: 'shadow', label: '轻量阴影', derive: '0 2px 6px color-mix(in srgb, var(--pal-canvas) 24%, transparent)', overridable: true, isShadow: true },
  { name: '--shadow-card', layer: 'semantic', group: 'shadow', label: '卡片投影', derive: '0 8px 22px color-mix(in srgb, var(--pal-canvas) 32%, transparent)', overridable: true, isShadow: true },
  { name: '--shadow-menu', layer: 'semantic', group: 'shadow', label: '浮层菜单投影', derive: '0 12px 32px color-mix(in srgb, var(--pal-canvas) 44%, transparent)', overridable: true, isShadow: true },
  { name: '--shadow-modal', layer: 'semantic', group: 'shadow', label: '模态弹窗投影', derive: '0 20px 56px color-mix(in srgb, var(--pal-canvas) 62%, transparent)', overridable: true, isShadow: true },
  { name: '--shadow-media', layer: 'semantic', group: 'shadow', label: '媒体浮标阴影', derive: '0 1px 4px color-mix(in srgb, #000000 72%, transparent)', overridable: true, isShadow: true },
  { name: '--shadow-inset-highlight', layer: 'semantic', group: 'shadow', label: '容器顶部内高光', derive: 'inset 0 1px 0 color-mix(in srgb, var(--pal-ink) 6%, transparent)', overridable: true, isShadow: true },

  // L2 语义层 — scrollbar
  { name: '--scrollbar-thumb', layer: 'semantic', group: 'scrollbar', label: '滚动条滑块', derive: 'color-mix(in srgb, var(--pal-ink) 18%, transparent)', overridable: true, needsAlpha: true },
  { name: '--scrollbar-thumb-hover', layer: 'semantic', group: 'scrollbar', label: '滚动条滑块悬停', derive: 'color-mix(in srgb, var(--pal-ink) 32%, transparent)', overridable: true, needsAlpha: true },

  // L3 组件层
  { name: '--detail-root-bg', layer: 'component', group: 'detail', label: '大图页根背景', derive: 'var(--surface-transparent)', overridable: true, needsAlpha: true },
  { name: '--detail-stage-bg', layer: 'component', group: 'detail', label: '大图页舞台底色', derive: 'var(--surface-transparent)', overridable: true, needsAlpha: true },
  { name: '--detail-viewport-bg', layer: 'component', group: 'detail', label: '大图视口底色', derive: 'var(--surface-transparent)', overridable: true, needsAlpha: true },
  { name: '--detail-float-bg', layer: 'component', group: 'detail', label: '大图悬浮按钮底色', derive: 'var(--surface-transparent)', overridable: true, needsAlpha: true },
  { name: '--detail-float-hover', layer: 'component', group: 'detail', label: '大图悬浮按钮悬停', derive: 'var(--bg-hover)', overridable: true, needsAlpha: true },
  { name: '--glass-tint-surface', layer: 'component', group: 'surface', label: '透明主题表面染色', derive: 'var(--surface-transparent)', overridable: true },
  { name: '--glass-glow-color', layer: 'component', group: 'accent', label: '氛围光色', derive: 'color-mix(in srgb, var(--accent) 42%, var(--pal-canvas))', overridable: true },
  { name: '--switch-track-bg', layer: 'component', group: 'surface', label: '开关轨道关闭底色', derive: '#1a1a20', deriveLight: 'color-mix(in srgb, var(--pal-ink) 16%, transparent)', overridable: true },
  { name: '--switch-thumb-bg', layer: 'component', group: 'text', label: '开关滑块色', derive: '#f3f4f6', deriveLight: '#ffffff', overridable: true },
  { name: '--win-close-hover-bg', layer: 'component', group: 'status', label: '窗口关闭悬停底色', derive: 'var(--status-danger)', overridable: true },
  { name: '--ruler-indicator', layer: 'component', group: 'detail', label: '标尺当前位线', derive: 'var(--accent)', overridable: true },
  { name: '--spatial-aurora-primary', layer: 'component', group: 'accent', label: '空间极光主辉光', derive: 'color-mix(in srgb, var(--accent) 82%, var(--pal-canvas))', deriveLight: 'color-mix(in srgb, var(--accent) 52%, var(--pal-canvas))', overridable: true },
  { name: '--spatial-aurora-secondary', layer: 'component', group: 'accent', label: '空间极光次辉光', derive: 'color-mix(in srgb, var(--pal-purple) 74%, var(--pal-canvas))', deriveLight: 'color-mix(in srgb, var(--pal-purple) 46%, var(--pal-canvas))', overridable: true },
  { name: '--spatial-aurora-cool', layer: 'component', group: 'accent', label: '空间极光冰青辉光', derive: 'var(--search-halo-3)', deriveLight: '#72d8ff', overridable: true },
  { name: '--spatial-surface-float', layer: 'component', group: 'surface', label: '空间非弹窗纯透明层', derive: 'var(--surface-transparent)', overridable: true, needsAlpha: true },
  { name: '--spatial-dock-bg', layer: 'component', group: 'surface', label: '底部对话坞纯透明底色', derive: 'var(--surface-transparent)', overridable: true, needsAlpha: true },
  { name: '--spatial-library-scrim', layer: 'component', group: 'overlay', label: '图库侧栏通栏蒙版底色', derive: 'color-mix(in srgb, var(--pal-neutral-deep) 72%, transparent)', deriveLight: 'color-mix(in srgb, var(--pal-canvas) 82%, transparent)', overridable: true, needsAlpha: true },
  { name: '--spatial-library-divider', layer: 'component', group: 'border', label: '图库侧栏右缘分隔线', derive: 'color-mix(in srgb, var(--pal-ink) 8%, transparent)', deriveLight: 'color-mix(in srgb, var(--pal-ink) 10%, transparent)', overridable: true, needsAlpha: true },
  { name: '--wallpaper-dim-color', layer: 'component', group: 'overlay', label: '壁纸暗化遮罩基色（仅深色）', derive: '#000000', deriveLight: 'transparent', overridable: true, needsAlpha: true },
  { name: '--wallpaper-vignette', layer: 'component', group: 'overlay', label: '壁纸暗角晕染色', derive: 'color-mix(in srgb, #000000 56%, transparent)', deriveLight: 'transparent', overridable: true, needsAlpha: true },
  { name: '--spatial-legibility-halo', layer: 'component', group: 'overlay', label: '空间无盒轮廓投影色', derive: 'color-mix(in srgb, var(--pal-canvas) 0%, transparent)', deriveLight: 'color-mix(in srgb, var(--pal-canvas) 0%, transparent)', overridable: true, needsAlpha: true },
  { name: '--search-halo-1', layer: 'component', group: 'accent', label: '搜索幻彩光圈色标 1（玫粉）', derive: '#f45c95', deriveLight: '#db2777', overridable: true },
  { name: '--search-halo-2', layer: 'component', group: 'accent', label: '搜索幻彩光圈色标 2（紫）', derive: '#a855f7', deriveLight: '#7c3aed', overridable: true },
  { name: '--search-halo-3', layer: 'component', group: 'accent', label: '搜索幻彩光圈色标 3（青蓝）', derive: '#38bdf8', deriveLight: '#0284c7', overridable: true },
  { name: '--search-halo-4', layer: 'component', group: 'accent', label: '搜索幻彩光圈色标 4（珊瑚橙）', derive: '#ff7a59', deriveLight: '#ea580c', overridable: true },
  { name: '--search-halo-5', layer: 'component', group: 'accent', label: '搜索幻彩光圈色标 5（暖金）', derive: '#facc15', deriveLight: '#ca8a04', overridable: true },
]

export const TOKEN_REGISTRY_MAP: Readonly<Record<string, TokenDef>> = Object.fromEntries(
  TOKEN_REGISTRY.map((t) => [t.name, t]),
)

export const OVERRIDABLE_TOKENS: readonly TokenDef[] = TOKEN_REGISTRY.filter((t) => t.overridable)

export const OVERRIDABLE_TOKENS_BY_GROUP: Readonly<Record<TokenGroup, readonly TokenDef[]>> =
  TOKEN_GROUPS.reduce(
    (acc, g) => {
      acc[g.id] = OVERRIDABLE_TOKENS.filter((t) => t.group === g.id)
      return acc
    },
    {} as Record<TokenGroup, readonly TokenDef[]>,
  )

export function getTokenDeriveExpr(def: TokenDef, mode: ThemeMode): string {
  if (mode === 'light' && def.deriveLight) {
    return def.deriveLight
  }
  return def.derive
}
