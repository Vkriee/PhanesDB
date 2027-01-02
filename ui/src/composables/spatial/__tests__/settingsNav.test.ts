// @role: 设置弹窗导航分组、搜索过滤与回退逻辑单元测试
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { buildSettingsNavGroups, filterSettingsNavGroups, getSettingsSectionHeader, resolveActiveSettingsSection,
  resolveMatchedSubPage } from '../settingsNavCore.ts'
import type { PluginBadgeTone, PluginItem } from '../../../types/plugin.ts'

function makePlugin(
  id: string,
  overrides: {
    name?: string
    short_name?: string
    description?: string
    badge?: string
    badge_tone?: PluginBadgeTone
    running?: boolean
    pageTitles?: string[]
  } = {},
): PluginItem {
  return {
    id,
    source: id,
    manifest: { id, source: id, name: overrides.name ?? `${id} Full`, short_name: overrides.short_name ?? '',
      badge: overrides.badge ?? id.slice(0, 2).toUpperCase(), badge_tone: overrides.badge_tone, version: '1.0.0',
      description: overrides.description ?? '', modes: [] },
    schema: { plugin_id: id, title: overrides.name ?? id,
      pages: (overrides.pageTitles ?? []).map((title, idx) => ({ id: `page_${idx}`, title, sections: [] })) },
    config: {},
    status: { state: overrides.running ? 'running' : 'stopped', mode: 'default', round: 0, users: 0, completed_users: 0,
      active_target: '', active_page: 0, tweets: 0, tags: 0, db_works_saved: 0, db_tags_saved: 0, downloaded: 0,
      copied: 0, skipped: 0, failed: 0, bytes: 0, speed_mb_s: 0, stubbed_images: 0, elapsed: 0, single_creator: null },
    env: { ready: true, addr: '', mode: '' },
    logs: [],
  }
}

test('buildSettingsNavGroups builds 4 groups and maps plugins dynamically', () => {
  const plugins = [
    makePlugin('site_alpha', { name: 'Alpha Archive', short_name: 'Alpha', description: 'Alpha media sync plugin',
      badge: 'AA', badge_tone: 'purple', running: true, pageTitles: ['凭据管理', '抓取规则'] }),
    makePlugin('site_beta', { name: 'Beta Library', badge_tone: 'invalid' as PluginBadgeTone }),
  ]

  const groups = buildSettingsNavGroups(plugins)
  assert.deepEqual(groups.map((g) => g.id), ['preferences', 'intelligence', 'system', 'plugins'])
  assert.deepEqual(groups[0].items.map((i) => i.id), ['general', 'appearance', 'wallpaper', 'detail'])
  assert.deepEqual(groups[1].items.map((i) => i.id), ['models', 'nl_search', 'ai_tagging'])
  assert.equal(groups[1].items[0].label, '全局语言模型')
  assert.equal(groups[1].items[1].label, '搜图设置')
  assert.deepEqual(groups[2].items.map((i) => i.id), ['plugins_env', 'storage', 'about'])

  assert.equal(groups[2].items[0].label, '插件全局设置')

  const pluginItems = groups[3].items
  assert.equal(pluginItems.length, 2)
  assert.equal(pluginItems[0].id, 'plugin:site_alpha')
  assert.equal(pluginItems[0].label, 'Alpha')
  assert.equal(pluginItems[0].subtitle, 'Alpha media sync plugin')
  assert.equal(pluginItems[0].badge, 'AA')
  assert.equal(pluginItems[0].badgeTone, 'purple')
  assert.equal(pluginItems[0].running, true)
  assert.ok(pluginItems[0].keywords.includes('凭据管理'))
  assert.ok(pluginItems[0].keywords.includes('抓取规则'))

  assert.equal(pluginItems[1].id, 'plugin:site_beta')
  assert.equal(pluginItems[1].label, 'Beta Library')
  assert.equal(pluginItems[1].subtitle, 'Beta Library')
  assert.equal(pluginItems[1].badgeTone, 'accent')
  assert.equal(pluginItems[1].running, false)
})

test('filterSettingsNavGroups handles empty/whitespace queries and strips empty groups', () => {
  const emptyPluginGroups = buildSettingsNavGroups([])
  assert.equal(emptyPluginGroups.length, 4)
  assert.equal(emptyPluginGroups[3].items.length, 0)

  const filtered = filterSettingsNavGroups(emptyPluginGroups, '   ')
  assert.deepEqual(filtered.map((g) => g.id), ['preferences', 'intelligence', 'system'])
  assert.notEqual(filtered, emptyPluginGroups)
})

test('filterSettingsNavGroups matches Chinese and English keywords case-insensitively', () => {
  const groups = buildSettingsNavGroups([
    makePlugin('site_gamma', { name: 'Gamma Collector', short_name: 'Gamma', pageTitles: ['登录 Cookie', '下载队列'] })])

  const byZh = filterSettingsNavGroups(groups, '极光')
  assert.deepEqual(byZh.flatMap((g) => g.items.map((i) => i.id)), ['wallpaper'])

  for (const favQuery of ['主页收藏夹透明度', '收藏夹透明度', 'home_favorites_opacity', '主页收藏夹布局', '收藏夹布局', '布局范围', 'home_favorites_edges', 'home_favorites_edge_span']) {
    assert.deepEqual(filterSettingsNavGroups(groups, favQuery).flatMap((g) => g.items.map((i) => i.id)),
      ['wallpaper'], `expected query "${favQuery}" to match only "wallpaper"`)
  }

  for (const detailQuery of ['详情页', '长视频', '点击切换', 'edge_nav_enabled', '两侧']) {
    assert.deepEqual(filterSettingsNavGroups(groups, detailQuery).flatMap((g) => g.items.map((i) => i.id)),
      ['detail'], `expected query "${detailQuery}" to match only "detail"`)
  }

  const byZh2 = filterSettingsNavGroups(groups, '条漫')
  assert.deepEqual(byZh2.flatMap((g) => g.items.map((i) => i.id)), ['general'])

  for (const browseQuery of ['可见信息', '精简', '详细', '悬停预览']) {
    assert.deepEqual(filterSettingsNavGroups(groups, browseQuery).flatMap((g) => g.items.map((i) => i.id)), ['general'],
      `expected query "${browseQuery}" to match only "general"`)
  }

  for (const teenQuery of ['青少年模式', '内容过滤', '全年龄', 'R15', 'R18', 'R18G', '未分级', '未标注', '分级筛选',
    'content_filter_ratings']) {
    assert.deepEqual(filterSettingsNavGroups(groups, teenQuery).flatMap((g) => g.items.map((i) => i.id)), ['general'],
      `expected query "${teenQuery}" to match only "general"`)
  }

  const byZh3 = filterSettingsNavGroups(groups, '列表高度')
  assert.deepEqual(byZh3.flatMap((g) => g.items.map((i) => i.id)), ['appearance'])

  const byZh4 = filterSettingsNavGroups(groups, '蒙版暗度')
  assert.deepEqual(byZh4.flatMap((g) => g.items.map((i) => i.id)), ['appearance'])

  const byZh5 = filterSettingsNavGroups(groups, '图片排列')
  assert.deepEqual(byZh5.flatMap((g) => g.items.map((i) => i.id)), ['appearance'])

  const byZh6 = filterSettingsNavGroups(groups, '分组列表')
  assert.deepEqual(byZh6.flatMap((g) => g.items.map((i) => i.id)), ['appearance'])

  for (const clusterQuery of ['图库聚簇', '宽屏铺开', 'folder_cluster_wide_canvas']) {
    assert.deepEqual(filterSettingsNavGroups(groups, clusterQuery).flatMap((g) => g.items.map((i) => i.id)),
      ['appearance'], `expected query "${clusterQuery}" to match only "appearance"`)
  }

  const byEn = filterSettingsNavGroups(groups, 'ONNX')
  assert.deepEqual(byEn.flatMap((g) => g.items.map((i) => i.id)), ['ai_tagging'])

  const byEnLower = filterSettingsNavGroups(groups, 'llm')
  assert.deepEqual(byEnLower.flatMap((g) => g.items.map((i) => i.id)), ['models', 'nl_search'])

  for (const llmOnlyQuery of ['全局模型', '全局语言模型', 'openai']) {
    assert.deepEqual(filterSettingsNavGroups(groups, llmOnlyQuery).flatMap((g) => g.items.map((i) => i.id)), ['models'],
      `expected query "${llmOnlyQuery}" to match only "models"`)
  }

  for (const nlQuery of ['搜图', '搜图设置', '搜索模型', 'nl_search', '关闭搜索框切换模型', '隐藏', '搜索框']) {
    assert.deepEqual(filterSettingsNavGroups(groups, nlQuery).flatMap((g) => g.items.map((i) => i.id)), ['nl_search'],
      `expected query "${nlQuery}" to match only "nl_search"`)
  }

  const byPluginName = filterSettingsNavGroups(groups, 'collector')
  assert.deepEqual(byPluginName.flatMap((g) => g.items.map((i) => i.id)), ['plugin:site_gamma'])

  const bySchemaPage = filterSettingsNavGroups(groups, '下载队列')
  assert.deepEqual(bySchemaPage.flatMap((g) => g.items.map((i) => i.id)), ['plugin:site_gamma'])

  const byGroupTitle = filterSettingsNavGroups(groups, '系统与环境')
  assert.deepEqual(byGroupTitle.flatMap((g) => g.items.map((i) => i.id)), ['plugins_env', 'storage', 'about'])

  for (const aboutQuery of ['关于', '检查更新', '更新', '版本', '鸣谢', 'gemini']) {
    assert.deepEqual(filterSettingsNavGroups(groups, aboutQuery).flatMap((g) => g.items.map((i) => i.id)), ['about'],
      `expected query "${aboutQuery}" to match only "about"`)
  }

  assert.deepEqual(filterSettingsNavGroups(groups, 'no_such_setting_xyz'), [])
})

test('resolveActiveSettingsSection validates static and plugin ids with fallback', () => {
  const plugins = [makePlugin('site_alpha'), makePlugin('site_beta')]

  assert.equal(resolveActiveSettingsSection('general', plugins), 'general')
  assert.equal(resolveActiveSettingsSection('appearance', plugins), 'appearance')
  assert.equal(resolveActiveSettingsSection('wallpaper', plugins), 'wallpaper')
  assert.equal(resolveActiveSettingsSection('detail', plugins), 'detail')
  assert.equal(resolveActiveSettingsSection('models', plugins), 'models')
  assert.equal(resolveActiveSettingsSection('nl_search', plugins), 'nl_search')
  assert.equal(resolveActiveSettingsSection('ai_tagging', plugins), 'ai_tagging')
  assert.equal(resolveActiveSettingsSection('plugins_env', plugins), 'plugins_env')
  assert.equal(resolveActiveSettingsSection('storage', plugins), 'storage')
  assert.equal(resolveActiveSettingsSection('about', plugins), 'about')

  assert.equal(resolveActiveSettingsSection('plugin:site_alpha', plugins), 'plugin:site_alpha')
  assert.equal(resolveActiveSettingsSection('plugin:missing', plugins), 'general')
  assert.equal(resolveActiveSettingsSection('plugin:', plugins), 'general')
  assert.equal(resolveActiveSettingsSection('unknown_tab', plugins), 'general')
})

test('getSettingsSectionHeader returns static, plugin, and fallback headers', () => {
  const plugins = [
    makePlugin('site_alpha', { name: 'Alpha Archive', short_name: 'Alpha', description: 'Alpha description' })]

  assert.deepEqual(getSettingsSectionHeader('wallpaper', plugins), { title: '动态壁纸', subtitle: '内置深邃极光画布与本地视频/图片背景' })
  assert.deepEqual(getSettingsSectionHeader('detail', plugins), { title: '详情页', subtitle: '长视频播放与详情页交互偏好' })

  assert.deepEqual(getSettingsSectionHeader('plugin:site_alpha', plugins), { title: 'Alpha',
    subtitle: 'Alpha description' })

  assert.deepEqual(getSettingsSectionHeader('models', plugins), { title: '全局语言模型', subtitle: '全局默认语言模型接口、密钥与思考深度' })

  assert.deepEqual(getSettingsSectionHeader('nl_search', plugins), { title: '搜图设置',
    subtitle: '底部搜索框模型快切入口与自然语言搜图专用模型' })

  assert.deepEqual(getSettingsSectionHeader('plugins_env', plugins), { title: '插件全局设置',
    subtitle: '插件显隐、悬浮球顺序、媒体库目录、Chrome 与网络代理' })

  assert.deepEqual(getSettingsSectionHeader('about', plugins), { title: '关于', subtitle: '应用信息、版本更新与鸣谢名单' })

  assert.deepEqual(getSettingsSectionHeader('plugin:missing', plugins), { title: '通用', subtitle: '界面布局、浏览交互与启动' })
})

test('resolveMatchedSubPage and filterSettingsNavGroups populate matchedSubPage for subpage keywords', () => {
  assert.equal(resolveMatchedSubPage('models', 'nl_search'), undefined)
  assert.equal(resolveMatchedSubPage('models', 'LLM'), undefined)
  assert.equal(resolveMatchedSubPage('plugins_env', '代理'), 'network')
  assert.equal(resolveMatchedSubPage('plugins_env', 'proxy'), 'network')
  assert.equal(resolveMatchedSubPage('plugins_env', 'Chrome'), 'chrome')
  assert.equal(resolveMatchedSubPage('plugins_env', 'CDP'), 'chrome')
  assert.equal(resolveMatchedSubPage('plugins_env', '目录'), 'paths')
  assert.equal(resolveMatchedSubPage('plugins_env', 'paths'), 'paths')
  assert.equal(resolveMatchedSubPage('plugins_env', '悬浮球'), 'plugins')
  assert.equal(resolveMatchedSubPage('plugins_env', '   '), undefined)
  assert.equal(resolveMatchedSubPage('plugins_env', 'no_match_xyz'), undefined)
  assert.equal(resolveMatchedSubPage('general', 'layout'), undefined)

  const groups = buildSettingsNavGroups([makePlugin('site_delta', { name: 'Delta Sync', pageTitles: ['认证配置'] })])
  groups[3].items[0].keywords.push('自定义字段标题')

  const cases: Array<{ query: string; id: string; subPage?: string }> = [
    { query: 'nl_search', id: 'nl_search', subPage: undefined }, { query: 'LLM', id: 'models', subPage: undefined },
    { query: '代理', id: 'plugins_env', subPage: 'network' }, { query: 'Chrome', id: 'plugins_env', subPage: 'chrome' },
    { query: '目录', id: 'plugins_env', subPage: 'paths' }, { query: '悬浮球', id: 'plugins_env', subPage: 'plugins' },
    { query: '系统与环境', id: 'plugins_env', subPage: undefined },
    { query: '自定义字段标题', id: 'plugin:site_delta', subPage: undefined }]

  for (const c of cases) {
    const hits = filterSettingsNavGroups(groups, c.query).flatMap((g) => g.items)
    const found = hits.find((item) => item.id === c.id)
    assert.ok(found, `expected query "${c.query}" to match "${c.id}"`)
    assert.equal(found.matchedSubPage, c.subPage, `query "${c.query}" subPage mismatch`)
  }

  // Empty query must clear any stale matchedSubPage
  const matched = filterSettingsNavGroups(groups, '代理')
  const cleared = filterSettingsNavGroups(matched, '')
  assert.equal(cleared[0].items[0].matchedSubPage, undefined)
})

test('buildSettingsNavGroups indexes plugin schema section titles and field labels/keys', () => {
  const plugin = makePlugin('site_epsilon', { name: 'Epsilon' })
  plugin.schema.pages = [
    { id: 'auth', title: '凭据',
      sections: [{ id: 'sec_1', title: '令牌设置', fields: [{ key: 'auth.session_token', label: '会话令牌', type: 'secret_text' }] }] },
  ]

  const groups = buildSettingsNavGroups([plugin])
  assert.deepEqual(filterSettingsNavGroups(groups, '令牌设置').flatMap((g) => g.items.map((i) => i.id)),
    ['plugin:site_epsilon'])
  assert.deepEqual(filterSettingsNavGroups(groups, '会话令牌').flatMap((g) => g.items.map((i) => i.id)),
    ['plugin:site_epsilon'])
  assert.deepEqual(filterSettingsNavGroups(groups, 'session_token').flatMap((g) => g.items.map((i) => i.id)),
    ['plugin:site_epsilon'])
})

test('LayoutModeCards uses concise labels without parenthetical suffixes', () => {
  const source = readFileSync(new URL('../../../components/spatial/LayoutModeCards.vue', import.meta.url), 'utf8')
  assert.ok(source.includes("title: '沉浸空间'"))
  assert.ok(source.includes("title: '经典工作台'"))
  assert.ok(!/沉浸空间[（(]/.test(source))
  assert.ok(!/经典工作台[（(]/.test(source))
})
