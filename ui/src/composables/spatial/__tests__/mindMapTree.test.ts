// @role: 思维导图文件树节点聚合与贝塞尔路径计算单测（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  buildMindMapBezierPath,
  buildMindMapSites,
  clampMindMapPanelHeightToViewport,
  computeDockedMindMapLayout,
  DEFAULT_MIND_MAP_PANEL_HEIGHT,
  DEFAULT_MIND_MAP_SCRIM_OPACITY,
  DOCKED_RAIL_STAGE_PAD_LEFT,
  DOCKED_TREE_BREAKPOINT_PX,
  DOCKED_TREE_METRICS,
  MIND_MAP_PANEL_HEIGHT_BASE,
  MIND_MAP_PANEL_HEIGHT_LIMITS,
  MIND_MAP_SCRIM_OPACITY_LIMITS,
  normalizeMindMapPanelHeight,
  normalizeMindMapScrimOpacity,
  resolveInitialSelectedSource,
  resolveLibraryScrimState,
} from '../mindMapTreeCore.ts'
import type { CreatorItem } from '../../../types/media.ts'
import type { PluginBadgeTone, PluginItem } from '../../../types/plugin.ts'
import type { SourceDisplayMeta } from '../../../types/system.ts'

function makeCreator(
  id: number,
  source: string,
  overrides: Partial<CreatorItem> = {},
): CreatorItem {
  return {
    id,
    source,
    handle: `user_${id}`,
    display_name: `Creator ${id}`,
    avatar_url: '',
    avatar_rel_path: '',
    work_count: 10,
    media_count: 25,
    photo_count: 20,
    video_count: 5,
    total_bytes: 1024,
    library_root: '/lib',
    folder_rel_path: `${source}/user_${id}`,
    updated_at: 1700000000 + id,
    ...overrides,
  }
}

function makePlugin(
  source: string,
  manifestOverrides: Partial<PluginItem['manifest']> = {},
): PluginItem {
  return {
    id: source,
    source,
    manifest: {
      id: source,
      source,
      name: `${source} Name`,
      short_name: `${source} Short`,
      badge: source.slice(0, 1).toUpperCase(),
      version: '1.0.0',
      description: '',
      modes: [],
      ...manifestOverrides,
    },
    schema: { plugin_id: source, title: source, pages: [] },
    config: {},
    status: {
      state: 'stopped',
      mode: 'default',
      round: 0,
      users: 0,
      completed_users: 0,
      active_target: '',
      active_page: 0,
      tweets: 0,
      tags: 0,
      db_works_saved: 0,
      db_tags_saved: 0,
      downloaded: 0,
      copied: 0,
      skipped: 0,
      failed: 0,
      bytes: 0,
      speed_mb_s: 0,
      stubbed_images: 0,
      elapsed: 0,
      single_creator: null,
    },
    env: { ready: true, addr: '', mode: '' },
    logs: [],
  }
}

test('empty and null inputs return safe empty structures', () => {
  const resNull = buildMindMapSites(null, null)
  assert.deepEqual(resNull.sites, [])
  assert.deepEqual(resNull.totals, {
    siteCount: 0,
    creatorCount: 0,
    workCount: 0,
    mediaCount: 0,
  })

  const resEmpty = buildMindMapSites({}, [])
  assert.deepEqual(resEmpty.sites, [])
  assert.equal(resEmpty.totals.siteCount, 0)
  assert.equal(resolveInitialSelectedSource([]), '')
})

test('manifest ordering, metadata mapping, invalid badgeTone fallback, and unknown sources', () => {
  const plugins = [
    makePlugin('beta', {
      library_tree_label: 'Beta Tree',
      badge: 'BT',
      badge_tone: 'purple',
      work_as_folder: true,
    }),
    makePlugin('alpha', {
      short_name: 'Alpha Short',
      badge: 'AL',
      badge_tone: 'invalid_tone' as PluginBadgeTone,
      work_as_folder: false,
    }),
    makePlugin('empty_site', {
      library_tree_label: 'Empty Site',
    }),
  ]

  const creatorsTree: Record<string, CreatorItem[]> = {
    extra_site: [makeCreator(3, 'extra_site', { work_count: 5, media_count: 9 })],
    alpha: [makeCreator(2, 'alpha', { work_count: 7, media_count: 14 })],
    empty_site: [],
    beta: [
      makeCreator(1, 'beta', { work_count: 12, media_count: 30 }),
      makeCreator(4, 'beta', { work_count: 8, media_count: 20 }),
    ],
  }

  const { sites, totals } = buildMindMapSites(creatorsTree, plugins)

  assert.deepEqual(
    sites.map((s) => s.source),
    ['beta', 'alpha', 'extra_site'],
  )

  assert.equal(sites[0].label, 'Beta Tree')
  assert.equal(sites[0].badge, 'BT')
  assert.equal(sites[0].badgeTone, 'purple')
  assert.equal(sites[0].workAsFolder, true)
  assert.equal(sites[0].creatorCount, 2)
  assert.equal(sites[0].workCount, 20)
  assert.equal(sites[0].mediaCount, 50)

  assert.equal(sites[1].label, 'Alpha Short')
  assert.equal(sites[1].badge, 'AL')
  assert.equal(sites[1].badgeTone, 'accent')
  assert.equal(sites[1].workAsFolder, false)

  assert.equal(sites[2].label, 'extra_site')
  assert.equal(sites[2].badge, 'EX')
  assert.equal(sites[2].badgeTone, 'accent')
  assert.equal(sites[2].workAsFolder, false)

  assert.deepEqual(totals, {
    siteCount: 3,
    creatorCount: 4,
    workCount: 32,
    mediaCount: 73,
  })

  // When every site is empty, preserve keys so the UI can show empty structure cleanly
  const allEmpty = buildMindMapSites({ empty_site: [] }, plugins)
  assert.equal(allEmpty.sites.length, 1)
  assert.equal(allEmpty.sites[0].source, 'empty_site')
})

test('resolveInitialSelectedSource respects priority rules', () => {
  const sites = buildMindMapSites(
    {
      empty_first: [],
      alpha: [makeCreator(1, 'alpha')],
      beta: [makeCreator(2, 'beta')],
    },
    [makePlugin('empty_first'), makePlugin('alpha'), makePlugin('beta')],
  ).sites

  assert.equal(resolveInitialSelectedSource(sites, 'beta'), 'beta')
  assert.equal(resolveInitialSelectedSource(sites, 'missing_site'), 'alpha')
  assert.equal(resolveInitialSelectedSource(sites), 'alpha')

  const onlyEmptySites = buildMindMapSites(
    { empty_a: [], empty_b: [] },
    [makePlugin('empty_a'), makePlugin('empty_b')],
  ).sites
  assert.equal(resolveInitialSelectedSource(onlyEmptySites), 'empty_a')
})

test('buildMindMapBezierPath produces symmetric cubic bezier and sanitizes NaN/Infinity', () => {
  assert.equal(
    buildMindMapBezierPath(100, 200, 300, 400),
    'M 100 200 C 200 200, 200 400, 300 400',
  )
  assert.equal(
    buildMindMapBezierPath(10.14, 20.16, 30.24, 40.26),
    'M 10.1 20.2 C 20.2 20.2, 20.2 40.3, 30.2 40.3',
  )
  assert.equal(
    buildMindMapBezierPath(Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY, -0),
    'M 0 0 C 0 0, 0 0, 0 0',
  )
})

test('mind map default panel height is exactly 150% of 560px baseline', () => {
  assert.equal(MIND_MAP_PANEL_HEIGHT_BASE, 560)
  assert.equal(DEFAULT_MIND_MAP_PANEL_HEIGHT, Math.round(560 * 1.5))
  assert.equal(DEFAULT_MIND_MAP_PANEL_HEIGHT, 840)
})

test('normalizeMindMapPanelHeight clamps bounds and handles fault injection inputs', () => {
  assert.equal(normalizeMindMapPanelHeight(undefined), DEFAULT_MIND_MAP_PANEL_HEIGHT)
  assert.equal(normalizeMindMapPanelHeight(null), DEFAULT_MIND_MAP_PANEL_HEIGHT)
  assert.equal(normalizeMindMapPanelHeight(''), DEFAULT_MIND_MAP_PANEL_HEIGHT)
  assert.equal(normalizeMindMapPanelHeight('abc'), DEFAULT_MIND_MAP_PANEL_HEIGHT)
  assert.equal(normalizeMindMapPanelHeight(true), DEFAULT_MIND_MAP_PANEL_HEIGHT)
  assert.equal(normalizeMindMapPanelHeight(false), DEFAULT_MIND_MAP_PANEL_HEIGHT)
  assert.equal(normalizeMindMapPanelHeight(Number.NaN), DEFAULT_MIND_MAP_PANEL_HEIGHT)
  assert.equal(normalizeMindMapPanelHeight(Number.POSITIVE_INFINITY), DEFAULT_MIND_MAP_PANEL_HEIGHT)
  assert.equal(normalizeMindMapPanelHeight(Number.NEGATIVE_INFINITY), DEFAULT_MIND_MAP_PANEL_HEIGHT)

  assert.equal(normalizeMindMapPanelHeight(100), MIND_MAP_PANEL_HEIGHT_LIMITS.min)
  assert.equal(normalizeMindMapPanelHeight(-50), MIND_MAP_PANEL_HEIGHT_LIMITS.min)
  assert.equal(normalizeMindMapPanelHeight(2400), MIND_MAP_PANEL_HEIGHT_LIMITS.max)
  assert.equal(normalizeMindMapPanelHeight(725.6), 726)
  assert.equal(normalizeMindMapPanelHeight('900'), 900)
})

test('clampMindMapPanelHeightToViewport safely clamps to available viewport height', () => {
  assert.equal(clampMindMapPanelHeightToViewport(840, 1000), 840)
  assert.equal(clampMindMapPanelHeightToViewport(840, 680.8), 680)
  assert.equal(clampMindMapPanelHeightToViewport(1100, 728), 728)
  assert.equal(clampMindMapPanelHeightToViewport(840, 80), 120)
  assert.equal(clampMindMapPanelHeightToViewport(840, 0), 840)
  assert.equal(clampMindMapPanelHeightToViewport(840, Number.NaN), 840)
  assert.equal(clampMindMapPanelHeightToViewport('broken', 650), 650)
})

test('computeDockedMindMapLayout builds rootless plugin-only rail with regular and compact metrics', () => {
  const empty = computeDockedMindMapLayout([])
  assert.equal(empty.sites.length, 0)
  assert.equal(empty.compact, false)
  assert.equal(empty.width, DOCKED_RAIL_STAGE_PAD_LEFT.regular)
  assert.equal(
    empty.width,
    DOCKED_TREE_METRICS.regular.padLeft +
      DOCKED_TREE_METRICS.regular.siteWidth +
      DOCKED_TREE_METRICS.regular.padRight,
  )

  const sites = [
    { source: 'alpha' },
    { source: 'beta' },
    { source: 'gamma' },
  ]
  const regular = computeDockedMindMapLayout(sites, {
    activeSource: 'alpha',
    activeCreatorSource: 'gamma',
  })
  assert.equal(regular.compact, false)
  assert.equal(regular.sites.length, 3)
  assert.equal(regular.sites[0].x, DOCKED_TREE_METRICS.regular.padLeft)
  assert.equal(regular.sites[0].width, DOCKED_TREE_METRICS.regular.siteWidth)
  assert.equal(regular.sites[0].height, DOCKED_TREE_METRICS.regular.siteHeight)
  assert.equal(regular.width, 220)
  assert.equal(regular.sites[0].active, true)
  assert.equal(regular.sites[2].isCreatorSite, true)
  assert.equal('root' in regular, false)
  assert.equal('curves' in regular, false)

  // Non-overlapping vertical site separation
  assert.ok(regular.sites[0].y + regular.sites[0].height < regular.sites[1].y)
  assert.ok(regular.sites[1].y + regular.sites[1].height < regular.sites[2].y)

  // Compact layout for narrow viewports stays readable and fits under breakpoint
  assert.equal(DOCKED_TREE_BREAKPOINT_PX, 1100)
  const compact = computeDockedMindMapLayout(sites, {
    activeSource: 'beta',
    compact: true,
  })
  assert.equal(compact.compact, true)
  assert.equal(compact.width, DOCKED_RAIL_STAGE_PAD_LEFT.compact)
  assert.equal(compact.width, 176)
  assert.ok(compact.width < regular.width)
  assert.equal(compact.sites.filter((s) => s.active).length, 1)
  assert.equal(compact.sites.find((s) => s.active)?.source, 'beta')

  // Single site layout keeps clean padding bounds
  const single = computeDockedMindMapLayout([{ source: 'solo' }], {
    activeSource: 'solo',
    activeCreatorSource: 'solo',
  })
  assert.equal(
    single.height,
    DOCKED_TREE_METRICS.regular.padTop +
      DOCKED_TREE_METRICS.regular.siteHeight +
      DOCKED_TREE_METRICS.regular.padBottom,
  )
  assert.equal(single.sites[0].active, true)
  assert.equal(single.sites[0].isCreatorSite, true)
})

test('normalizeMindMapScrimOpacity clamps bounds and rejects fault inputs', () => {
  assert.equal(DEFAULT_MIND_MAP_SCRIM_OPACITY, 0.72)
  assert.equal(MIND_MAP_SCRIM_OPACITY_LIMITS.min, 0)
  assert.equal(MIND_MAP_SCRIM_OPACITY_LIMITS.max, 0.95)
  assert.equal(normalizeMindMapScrimOpacity(undefined), 0.72)
  assert.equal(normalizeMindMapScrimOpacity(null), 0.72)
  assert.equal(normalizeMindMapScrimOpacity(''), 0.72)
  assert.equal(normalizeMindMapScrimOpacity('invalid'), 0.72)
  assert.equal(normalizeMindMapScrimOpacity(true), 0.72)
  assert.equal(normalizeMindMapScrimOpacity(false), 0.72)
  assert.equal(normalizeMindMapScrimOpacity(Number.NaN), 0.72)
  assert.equal(normalizeMindMapScrimOpacity(Number.POSITIVE_INFINITY), 0.72)
  assert.equal(normalizeMindMapScrimOpacity(-0.2), 0)
  assert.equal(normalizeMindMapScrimOpacity(1.5), 0.95)
  assert.equal(normalizeMindMapScrimOpacity(0.456), 0.46)
  assert.equal(normalizeMindMapScrimOpacity('0.3'), 0.3)
})

test('resolveLibraryScrimState handles expanded, docked, hidden, and blank dismiss states', () => {
  const expanded = resolveLibraryScrimState({
    ready: true,
    isMindMapStage: true,
    isFolderStage: false,
    isDetailOpen: false,
    trashOpen: false,
    scrimOpacity: 0.65,
  })
  assert.deepEqual(expanded, {
    visible: true,
    variant: 'expanded',
    opacity: 0.65,
    blankDismissVisible: true,
  })

  const docked = resolveLibraryScrimState({
    ready: true,
    isMindMapStage: false,
    isFolderStage: true,
    isDetailOpen: false,
    trashOpen: false,
    scrimOpacity: 0.5,
  })
  assert.deepEqual(docked, {
    visible: true,
    variant: 'docked',
    opacity: 0.5,
    blankDismissVisible: false,
  })

  const home = resolveLibraryScrimState({
    ready: true,
    isMindMapStage: false,
    isFolderStage: false,
    isDetailOpen: false,
    trashOpen: false,
    scrimOpacity: 0.72,
  })
  assert.deepEqual(home, {
    visible: false,
    variant: 'hidden',
    opacity: 0.72,
    blankDismissVisible: false,
  })

  const inTrash = resolveLibraryScrimState({
    ready: true,
    isMindMapStage: false,
    isFolderStage: true,
    isDetailOpen: false,
    trashOpen: true,
    scrimOpacity: 0.72,
  })
  assert.equal(inTrash.visible, false)
  assert.equal(inTrash.blankDismissVisible, false)

  const inDetail = resolveLibraryScrimState({
    ready: true,
    isMindMapStage: true,
    isFolderStage: false,
    isDetailOpen: true,
    trashOpen: false,
    scrimOpacity: 0.72,
  })
  assert.equal(inDetail.visible, false)
  assert.equal(inDetail.blankDismissVisible, false)

  const notReady = resolveLibraryScrimState({
    ready: false,
    isMindMapStage: true,
    isFolderStage: false,
    isDetailOpen: false,
    trashOpen: false,
    scrimOpacity: 'bad',
  })
  assert.deepEqual(notReady, {
    visible: false,
    variant: 'hidden',
    opacity: 0.72,
    blankDismissVisible: false,
  })
})

test('buildMindMapSites renders non-plugin sourceMeta with label, badge, badgeTone, and isLocalFolder', () => {
  const plugins = [makePlugin('alpha', { short_name: 'Alpha', badge: 'AL' })]
  const sourceMeta: Record<string, SourceDisplayMeta> = {
    disk_dirs: {
      label: '本地文件夹',
      short_name: '本地文件夹',
      badge: 'svg:folder',
      badge_tone: 'info',
      sort_order: 999,
      is_local_folder: true,
    },
    early_custom: {
      label: '自定义来源',
      short_name: '自定义',
      badge: 'CU',
      badge_tone: 'purple',
      sort_order: 500,
    },
  }
  const creatorsTree: Record<string, CreatorItem[]> = {
    alpha: [makeCreator(1, 'alpha', { work_count: 6, media_count: 10 })],
    disk_dirs: [makeCreator(2, 'disk_dirs', { work_count: 4, media_count: 8 })],
    early_custom: [makeCreator(3, 'early_custom', { work_count: 2, media_count: 5 })],
  }

  const { sites, totals } = buildMindMapSites(creatorsTree, plugins, sourceMeta)

  assert.deepEqual(
    sites.map((s) => s.source),
    ['alpha', 'early_custom', 'disk_dirs'],
  )
  assert.equal(sites[1].label, '自定义来源')
  assert.equal(sites[1].badge, 'CU')
  assert.equal(sites[1].badgeTone, 'purple')
  assert.equal(sites[1].isLocalFolder, false)

  assert.equal(sites[2].label, '本地文件夹')
  assert.equal(sites[2].badge, 'svg:folder')
  assert.equal(sites[2].badgeTone, 'info')
  assert.equal(sites[2].isLocalFolder, true)
  assert.equal(sites[2].creatorCount, 1)
  assert.equal(sites[2].workCount, 4)
  assert.equal(totals.siteCount, 3)
  assert.equal(totals.creatorCount, 3)
})

test('buildMindMapSites always keeps empty local-folder group while excluding ordinary empty non-plugin sources', () => {
  const plugins = [makePlugin('alpha', { short_name: 'Alpha' })]
  const sourceMeta: Record<string, SourceDisplayMeta> = {
    fs_bucket: {
      label: '本地文件夹',
      short_name: '本地文件夹',
      badge: 'svg:folder',
      badge_tone: 'info',
      sort_order: 999,
      is_local_folder: true,
    },
    plain_empty_meta_only: {
      label: '空非本地元数据源',
      short_name: '空源',
      badge: 'EM',
      badge_tone: 'warning',
      sort_order: 100,
    },
    plain_empty_in_tree: {
      label: '树中空非本地源',
      short_name: '树空源',
      badge: 'TE',
      badge_tone: 'warning',
      sort_order: 200,
    },
  }

  // Case 1: Alongside a non-empty plugin, empty local-folder group is kept, ordinary empty sources excluded
  const withPlugin = buildMindMapSites(
    {
      alpha: [makeCreator(1, 'alpha', { work_count: 3, media_count: 9 })],
      plain_empty_in_tree: [],
      unregistered_empty: [],
    },
    plugins,
    sourceMeta,
  )
  assert.deepEqual(
    withPlugin.sites.map((s) => s.source),
    ['alpha', 'fs_bucket'],
  )
  assert.equal(withPlugin.sites[1].creatorCount, 0)
  assert.equal(withPlugin.sites[1].isLocalFolder, true)
  assert.equal(withPlugin.sites[1].label, '本地文件夹')

  // Case 2: Even when creatorsTree is completely empty, local-folder group is still returned
  const freshEmpty = buildMindMapSites({}, [], sourceMeta)
  assert.deepEqual(
    freshEmpty.sites.map((s) => s.source),
    ['fs_bucket'],
  )
  assert.equal(freshEmpty.sites[0].creatorCount, 0)
  assert.equal(freshEmpty.sites[0].isLocalFolder, true)
  assert.equal(resolveInitialSelectedSource(freshEmpty.sites), 'fs_bucket')
})
