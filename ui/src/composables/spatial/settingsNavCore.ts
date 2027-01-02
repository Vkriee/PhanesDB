// @role: 沉浸空间设置弹窗导航分组、搜索过滤与激活项解析纯函数
import type { PluginBadgeTone, PluginItem } from '../../types/plugin.ts'

export type SpatialSettingsSectionId =
  | 'general'
  | 'appearance'
  | 'wallpaper'
  | 'detail'
  | 'models'
  | 'nl_search'
  | 'ai_tagging'
  | 'plugins_env'
  | 'storage'
  | 'about'
  | `plugin:${string}`

export type SettingsNavGroupId = 'preferences' | 'intelligence' | 'system' | 'plugins'

export interface SettingsNavSubPage {
  id: string
  label: string
  keywords: string[]
}

export interface SettingsNavItem {
  id: SpatialSettingsSectionId
  label: string
  subtitle: string
  icon?: string
  badge?: string
  badgeTone?: PluginBadgeTone
  running?: boolean
  keywords: string[]
  subPages?: SettingsNavSubPage[]
  matchedSubPage?: string
}

export interface SettingsNavGroup {
  id: SettingsNavGroupId
  title: string
  items: SettingsNavItem[]
}

const VALID_BADGE_TONES: ReadonlySet<PluginBadgeTone> = new Set(['accent', 'info', 'warning', 'danger', 'purple'])

const STATIC_NAV_GROUPS: ReadonlyArray<SettingsNavGroup> = [
  {
    id: 'preferences',
    title: '首选项',
    items: [
      { id: 'general', label: '通用', icon: 'gear', subtitle: '界面布局、浏览交互与启动',
        keywords: ['布局', '全屏', '经典', '沉浸', '自启', '静默', '条漫', '可见信息', '精简', '详细', '悬停预览', '界面动效', '动效', '记住', '浏览', '启动', '青少年模式', '全年龄', 'R15', 'R18', 'R18G', '未分级', '未标注', '分级筛选', '内容过滤', 'teen_mode', 'content_filter_ratings', 'layout', 'startup', 'general', 'spatial', 'classic'] },
      { id: 'appearance', label: '外观', icon: 'palette', subtitle: '主题预设、种子色、材质透明度、图片排列、图库聚簇、分组列表与高级 Token',
        keywords: ['主题', '配色', '深空', '种子色', '透明', '模糊', '字体', '材质', '预设', 'token', 'theme', 'appearance', 'font', 'accent', '图片排列', '排列方式', '行数', '间距', '行间距', '列间距', '留白', '边距', '嵌合', '分离', 'interlocked', 'separated', 'rail', '图库聚簇', '宽屏铺开', '宽屏铺开图库画布', '聚簇边距', '画布宽度', 'folder_cluster_wide_canvas', '分组列表', '列表高度', '文件夹高度', '导图高度', '左侧分组蒙版', '分组蒙版', '蒙版暗度', '蒙版', '暗度', '遮罩', 'scrim', 'mindmap', 'mind_map'] },
      { id: 'wallpaper', label: '动态壁纸', icon: 'gallery', subtitle: '内置深邃极光画布与本地视频/图片背景',
        keywords: ['壁纸', '极光', '视频', '图片', '遮罩', '模糊', '静音', '倍速', '省电', '主页收藏夹透明度', '收藏夹透明度', '透明度', 'home_favorites_opacity', '主页收藏夹布局', '收藏夹布局', '贴边', '避让壁纸', '布局范围', '双侧避中', 'home_favorites_edges', 'home_favorites_edge_span', 'aurora', 'media', 'wallpaper'] },
      { id: 'detail', label: '详情页', icon: 'tbSlide', subtitle: '长视频播放与详情页交互偏好',
        keywords: ['详情页', '详情', '大图', '播放页', '长视频', '两侧', '左右', '边缘', '区域', '点击切换', '切换作品', '上一个', '下一个', 'edge_nav_enabled', 'detail', 'long_video'] },
    ],
  },
  {
    id: 'intelligence',
    title: '智能与搜索',
    items: [
      { id: 'models', label: '全局语言模型', icon: 'sparkle', subtitle: '全局默认语言模型接口、密钥与思考深度',
        keywords: ['大模型', '语言模型', 'LLM', 'AI 模型', 'AI模型', '全局模型', 'API', 'api_base', 'api_key', 'key', 'model', 'openai', '思考深度'] },
      { id: 'nl_search', label: '搜图设置', icon: 'search', subtitle: '底部搜索框模型快切入口与自然语言搜图专用模型',
        keywords: ['搜图', '搜图设置', '搜索模型', '自然语言', '找图', 'nl_search', '模型', '切换', '关闭搜索框切换模型', '隐藏', '搜索框', 'hide_search_dock_model_switcher', 'model', 'extra_body', '扩展参数', 'ollama', 'llama.cpp', 'vllm', 'tool calling'] },
      { id: 'ai_tagging', label: '本地 AI 标注', icon: 'target', subtitle: '运行环境、模型下载、分级与标签阈值',
        keywords: ['标注', 'WD14', 'ONNX', '阈值', '分级', '重算', '历史分级', '0 GPU', 'recompute', 'GPU', '模型', '下载', 'tagger', 'rating'] },
    ],
  },
  {
    id: 'system',
    title: '系统与环境',
    items: [
      {
        id: 'plugins_env',
        label: '插件全局设置',
        icon: 'plug',
        subtitle: '插件显隐、悬浮球顺序、媒体库目录、Chrome 与网络代理',
        keywords: ['插件', '悬浮球', '排序', '显隐', '目录', 'Chrome', 'CDP', '网络', '代理', 'proxy', 'paths', 'network'],
        subPages: [
          { id: 'plugins', label: '插件管理', keywords: ['插件', '悬浮球', '排序', '显隐', '启用', '禁用', 'plugins'] },
          { id: 'paths', label: '本地路径', keywords: ['目录', '路径', '本地路径', '保存位置', '根目录', 'library_root', 'paths'] },
          { id: 'chrome', label: 'Chrome',
            keywords: ['Chrome', 'CDP', '浏览器', '账号窗口', '调试端口', '9222', '省流', 'chrome_profile', 'chrome_debug_addr'] },
          { id: 'network', label: '网络配置',
            keywords: ['网络', '代理', 'proxy', '系统代理', 'HTTP 代理', '超时', '重试', '并发', '下载设置', 'network'] },
        ],
      },
      { id: 'storage', label: '存储与缓存', icon: 'db', subtitle: '分库体积、本地扫描、缩略图缓存与配置重置',
        keywords: ['存储', '数据库', '扫描', '缓存', '备份', '数据库备份', '清理备份', '重置', '分库', '体积', 'cache', 'backup', 'scan', 'reset', 'storage'] },
      { id: 'about', label: '关于', icon: 'compass', subtitle: '应用信息、版本更新与鸣谢名单',
        keywords: ['关于', '检查更新', '更新', '版本', '升级', '分支', '提交', '鸣谢', '鸣谢名单', '致谢', '贡献', 'Gemini', 'Neon', 'Helium', 'Hydrogen', 'Carbon', 'about', 'update', 'version', 'credits'] },
    ],
  },
]

const STATIC_ITEM_MAP: ReadonlyMap<string, SettingsNavItem> = new Map(
  STATIC_NAV_GROUPS.flatMap((group) => group.items.map((item) => [item.id, item])))

function resolveBadgeTone(tone?: string | null): PluginBadgeTone {
  if (tone && VALID_BADGE_TONES.has(tone as PluginBadgeTone)) {
    return tone as PluginBadgeTone
  }
  return 'accent'
}

function matchSubPageInList(subPages: SettingsNavSubPage[] | undefined, normalizedQuery: string): string | undefined {
  if (!normalizedQuery || !subPages?.length) return undefined
  const exact = subPages.find(
    (sp) =>
      sp.id.toLowerCase() === normalizedQuery ||
      sp.label.toLowerCase() === normalizedQuery ||
      sp.keywords.some((kw) => kw.toLowerCase() === normalizedQuery),
  )
  if (exact) return exact.id
  const partial = subPages.find(
    (sp) =>
      sp.id.toLowerCase().includes(normalizedQuery) ||
      sp.label.toLowerCase().includes(normalizedQuery) ||
      sp.keywords.some((kw) => kw.toLowerCase().includes(normalizedQuery)),
  )
  return partial?.id
}

export function resolveMatchedSubPage(sectionId: SpatialSettingsSectionId, query: string): string | undefined {
  const q = (query || '').trim().toLowerCase()
  if (!q) return undefined
  return matchSubPageInList(STATIC_ITEM_MAP.get(sectionId)?.subPages, q)
}

export function buildSettingsNavGroups(plugins: PluginItem[]): SettingsNavGroup[] {
  const safePlugins = Array.isArray(plugins) ? plugins : []
  const staticGroups: SettingsNavGroup[] = STATIC_NAV_GROUPS.map((group) => ({
    id: group.id,
    title: group.title,
    items: group.items.map((item) => ({ ...item, keywords: [...item.keywords],
      ...(item.subPages ? { subPages: item.subPages.map((sp) => ({ ...sp, keywords: [...sp.keywords] })) } : {}) })),
  }))

  const pluginItems: SettingsNavItem[] = safePlugins.map((p) => ({
    id: `plugin:${p.id}`,
    label: p.manifest.short_name || p.manifest.name,
    subtitle: p.manifest.description || p.manifest.name,
    badge: p.manifest.badge,
    badgeTone: resolveBadgeTone(p.manifest.badge_tone),
    running: p.status?.state === 'running',
    keywords: [p.id, p.manifest.name, p.manifest.short_name,
      ...(p.schema?.pages?.flatMap((pg) => [pg.title, ...(pg.sections?.flatMap((sec) => [sec.title, ...(sec.fields?.flatMap((f) => [f.label, f.key]) || [])]) || [])]) || [])].filter((kw): kw is string => typeof kw === 'string' && kw.length > 0),
  }))

  return [...staticGroups, { id: 'plugins', title: '站点插件', items: pluginItems }]
}

export function filterSettingsNavGroups(groups: SettingsNavGroup[], query: string): SettingsNavGroup[] {
  const q = (query || '').trim().toLowerCase()
  if (!q) {
    return groups
      .filter((group) => group.items.length > 0)
      .map((group) => ({ ...group, items: group.items.map(({ matchedSubPage: _prev, ...base }) => base) }))
  }

  const matched: SettingsNavGroup[] = []
  for (const group of groups) {
    if (group.items.length === 0) continue
    const groupMatched = group.title.toLowerCase().includes(q)
    const items: SettingsNavItem[] = []
    for (const item of group.items) {
      const { matchedSubPage: _prev, ...base } = item
      const matchedSubPage =
        matchSubPageInList(item.subPages, q) ?? resolveMatchedSubPage(item.id, q)
      const itemMatched =
        groupMatched ||
        Boolean(matchedSubPage) ||
        base.label.toLowerCase().includes(q) ||
        base.subtitle.toLowerCase().includes(q) ||
        Boolean(base.badge && !base.badge.startsWith('svg:') && base.badge.toLowerCase().includes(q)) ||
        base.keywords.some((kw) => kw.toLowerCase().includes(q))
      if (itemMatched) {
        items.push(matchedSubPage ? { ...base, matchedSubPage } : base)
      }
    }
    if (items.length > 0) {
      matched.push({ ...group, items })
    }
  }
  return matched
}

export function resolveActiveSettingsSection(requested: string, plugins: PluginItem[]): SpatialSettingsSectionId {
  if (STATIC_ITEM_MAP.has(requested)) {
    return requested as SpatialSettingsSectionId
  }
  if (requested.startsWith('plugin:')) {
    const pluginId = requested.slice('plugin:'.length)
    const safePlugins = Array.isArray(plugins) ? plugins : []
    if (pluginId && safePlugins.some((p) => p.id === pluginId)) {
      return `plugin:${pluginId}`
    }
  }
  return 'general'
}

export function getSettingsSectionHeader(sectionId: SpatialSettingsSectionId,
  plugins: PluginItem[]): { title: string; subtitle: string } {
  const staticItem = STATIC_ITEM_MAP.get(sectionId)
  if (staticItem) {
    return { title: staticItem.label, subtitle: staticItem.subtitle }
  }
  if (sectionId.startsWith('plugin:')) {
    const pluginId = sectionId.slice('plugin:'.length)
    const safePlugins = Array.isArray(plugins) ? plugins : []
    const plugin = safePlugins.find((p) => p.id === pluginId)
    if (plugin) {
      return { title: plugin.manifest.short_name || plugin.manifest.name,
        subtitle: plugin.manifest.description || plugin.manifest.name }
    }
  }
  const fallback = STATIC_ITEM_MAP.get('general')!
  return { title: fallback.label, subtitle: fallback.subtitle }
}
