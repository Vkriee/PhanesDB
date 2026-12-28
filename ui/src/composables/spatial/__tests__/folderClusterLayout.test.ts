// @role: 沉浸空间文件夹聚簇排版、名称截断、视口虚拟化与 cluster 返回闭环单测（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  buildIntraClusterLayout,
  computeNextClusterZoom,
  computeZoomAnchorScrollTop,
  DEFAULT_CLUSTER_INTER_GAP_X,
  DEFAULT_CLUSTER_INTER_GAP_Y,
  DEFAULT_CLUSTER_INTRA_GAP,
  DEFAULT_FOLDER_CLUSTER_ZOOM,
  formatClusterFolderName,
  layoutFolderClusters,
  MAX_FOLDER_CLUSTER_ZOOM,
  MIN_FOLDER_CLUSTER_ZOOM,
  normalizeFolderClusterZoom,
  queryVisibleClusters,
  resolvePreviewAspect,
  type ClusterPreviewInput,
  type FolderClusterInput,
  type PlacedFolderCluster,
} from '../folderClusterLayoutCore.ts'
import {
  CLUSTER_FOLDER_PICKER_SOURCE,
  DEFAULT_FOLDER_PICKER_SOURCE,
  normalizeFolderPickerSource,
  resolveSpatialBackAction,
} from '../spatialStageState.ts'

function assertBoxesSeparated(
  boxes: ReadonlyArray<{ x: number; y: number; width: number; height: number }>,
  gapX: number,
  gapY: number,
  label: string,
): void {
  for (let i = 0; i < boxes.length; i++) {
    const a = boxes[i]
    assert.ok(a.width > 0 && a.height > 0, `${label}: box[${i}] must have positive size`)
    for (let j = i + 1; j < boxes.length; j++) {
      const b = boxes[j]
      const sepX = a.x + a.width + gapX <= b.x + 0.001 || b.x + b.width + gapX <= a.x + 0.001
      const sepY = a.y + a.height + gapY <= b.y + 0.001 || b.y + b.height + gapY <= a.y + 0.001
      assert.ok(
        sepX || sepY,
        `${label}: box[${i}] (${a.x},${a.y},${a.width}x${a.height}) overlaps box[${j}] (${b.x},${b.y},${b.width}x${b.height}) with gap (${gapX},${gapY})`,
      )
    }
  }
}

function makeSampleFolders(count: number): FolderClusterInput[] {
  const aspects: Array<[number, number]> = [
    [1600, 900],
    [900, 1400],
    [1200, 1200],
    [1400, 1000],
    [800, 1100],
    [1920, 1080],
    [0, 0], // missing dimensions fault
  ]
  const sources = ['pixiv', 'twitter', 'ehentai']
  const out: FolderClusterInput[] = []
  for (let i = 0; i < count; i++) {
    const src = sources[i % sources.length]
    const previewCount = i % 7 // 0..6 previews
    const previews: ClusterPreviewInput[] = []
    for (let p = 0; p < previewCount; p++) {
      const [w, h] = aspects[(i + p) % aspects.length]
      previews.push({
        id: i * 10 + p + 1,
        source: src,
        width: w,
        height: h,
        isVideo: (i + p) % 5 === 0,
      })
    }
    out.push({
      key: `${src}:${i + 1}`,
      creatorId: i + 1,
      source: src,
      displayName: i % 2 === 0 ? `画师_${i + 1}（作品备注 ${i}）` : `Artist_${i + 1} (${src}) [extra]`,
      handle: `handle_${i + 1}`,
      workCount: previewCount * 4,
      previews,
    })
  }
  return out
}

test('formatClusterFolderName truncates half-width and full-width parentheses safely', () => {
  assert.equal(formatClusterFolderName('abc (123)'), 'abc')
  assert.equal(formatClusterFolderName('画师名（备注信息）'), '画师名')
  assert.equal(formatClusterFolderName('Artist Name (Twitter) [extra]'), 'Artist Name')
  assert.equal(formatClusterFolderName('no_parens'), 'no_parens')
  assert.equal(formatClusterFolderName('   spaced name   (note)  '), 'spaced name')
  assert.equal(formatClusterFolderName('名前(サブ)（注）'), '名前')
  assert.equal(formatClusterFolderName('名前（全角）(半角)'), '名前')

  // Boundary fallbacks: starts with parenthesis / empty / nullish
  assert.equal(formatClusterFolderName('(only)'), 'only')
  assert.equal(formatClusterFolderName('（仅括号内容）'), '仅括号内容')
  assert.equal(formatClusterFolderName('()', 'fallback_handle (id)'), 'fallback_handle')
  assert.equal(formatClusterFolderName('   ', '  @user  '), '@user')
  assert.equal(formatClusterFolderName('', ''), '未命名')
  assert.equal(formatClusterFolderName(null, undefined), '未命名')
})

test('resolvePreviewAspect clamps extreme ratios and falls back safely on invalid dimensions', () => {
  assert.ok(resolvePreviewAspect(10000, 100) <= 1.9)
  assert.ok(resolvePreviewAspect(100, 10000) >= 0.55)
  assert.equal(resolvePreviewAspect(0, 0, false), 1.0)
  assert.equal(resolvePreviewAspect(null, undefined, true), 1.33)
  assert.equal(resolvePreviewAspect(-200, 300, false), 1.0)
})

test('buildIntraClusterLayout handles 0..6 previews cleanly with zero overlap and bounded width', () => {
  // 0 previews -> graceful placeholder size
  const empty = buildIntraClusterLayout([])
  assert.equal(empty.tiles.length, 0)
  assert.ok(empty.mediaWidth > 0 && empty.mediaHeight > 0)

  // 1 preview
  const one = buildIntraClusterLayout([{ id: 1, source: 'twitter', width: 1600, height: 900 }])
  assert.equal(one.tiles.length, 1)
  assert.equal(one.tiles[0].x, 0)
  assert.equal(one.tiles[0].y, 0)
  assert.equal(one.mediaWidth, one.tiles[0].width)
  assert.equal(one.mediaHeight, one.tiles[0].height)

  // 2 wide previews stack vertically; 2 normal previews sit side-by-side
  const twoWide = buildIntraClusterLayout(
    [
      { id: 1, source: 'pixiv', width: 1920, height: 1080 },
      { id: 2, source: 'pixiv', width: 1600, height: 900 },
    ],
    { intraGap: 4 },
  )
  assert.equal(twoWide.tiles.length, 2)
  assert.equal(twoWide.tiles[0].x, 0)
  assert.equal(twoWide.tiles[1].x, 0)
  assert.equal(twoWide.tiles[1].y, twoWide.tiles[0].height + 4)

  const twoSide = buildIntraClusterLayout(
    [
      { id: 3, source: 'pixiv', width: 900, height: 1200 },
      { id: 4, source: 'pixiv', width: 1000, height: 1000 },
    ],
    { intraGap: 4 },
  )
  assert.equal(twoSide.tiles.length, 2)
  assert.equal(twoSide.tiles[0].y, 0)
  assert.equal(twoSide.tiles[1].y, 0)
  assert.equal(twoSide.tiles[1].x, twoSide.tiles[0].width + 4)

  // 3..6 mixed previews: strict zero overlap, normalized to (0,0), within maxClusterWidth
  for (const count of [3, 4, 5, 6]) {
    const previews: ClusterPreviewInput[] = Array.from({ length: count }, (_, idx) => ({
      id: idx + 1,
      source: 'pixiv',
      width: idx % 2 === 0 ? 1200 : 800,
      height: idx % 3 === 0 ? 1500 : 900,
    }))
    const res = buildIntraClusterLayout(previews, {
      seedKey: `pixiv:cluster-${count}`,
      intraGap: DEFAULT_CLUSTER_INTRA_GAP,
      maxClusterWidth: 340,
    })
    assert.equal(res.tiles.length, count)
    assert.ok(res.mediaWidth <= 340, `count=${count} mediaWidth=${res.mediaWidth} should be <= 340`)
    assert.ok(res.mediaHeight > 0)
    // When scaled down due to maxClusterWidth, integer rounding still keeps zero overlap (gap >= 0)
    const minTileGap = res.mediaWidth < 340 ? DEFAULT_CLUSTER_INTRA_GAP : 0
    assertBoxesSeparated(res.tiles, minTileGap, minTileGap, `intra(count=${count})`)
  }
})

test('layoutFolderClusters enforces zero overlap, inter-cluster gaps, header clearance, and determinism', () => {
  const folders = makeSampleFolders(48)

  for (const containerWidth of [1440, 1024, 600]) {
    const first = layoutFolderClusters(folders, {
      containerWidth,
      interGapX: DEFAULT_CLUSTER_INTER_GAP_X,
      interGapY: DEFAULT_CLUSTER_INTER_GAP_Y,
    })
    const second = layoutFolderClusters(folders, {
      containerWidth,
      interGapX: DEFAULT_CLUSTER_INTER_GAP_X,
      interGapY: DEFAULT_CLUSTER_INTER_GAP_Y,
    })

    // Deterministic output
    assert.deepEqual(first, second)
    assert.equal(first.clusters.length, folders.length)
    assert.ok(first.canvasHeight > 0)

    // Strict zero overlap with full inter-cluster spacing (including title header zone)
    assertBoxesSeparated(
      first.clusters,
      first.interGapX,
      first.interGapY,
      `inter(width=${containerWidth})`,
    )

    // Every cluster stays within outer margins and has truncated label without parentheses
    for (const c of first.clusters) {
      assert.ok(c.x >= 0 && c.x + c.width <= containerWidth, `cluster ${c.key} overflows containerWidth`)
      assert.ok(!c.label.includes('(') && !c.label.includes('（'), `label not truncated: ${c.label}`)
      assert.ok(c.mediaOffsetY > c.headerHeight, 'title zone must have gap before media tiles')
      assert.equal(c.height, c.mediaOffsetY + c.mediaHeight)
    }
  }
})

test('layoutFolderClusters centers small cluster counts with generous outer padding', () => {
  const small = makeSampleFolders(2)
  const res = layoutFolderClusters(small, { containerWidth: 1600 })
  assert.equal(res.clusters.length, 2)
  const minX = Math.min(...res.clusters.map((c) => c.x))
  const maxX = Math.max(...res.clusters.map((c) => c.x + c.width))
  const leftMargin = minX
  const rightMargin = 1600 - maxX
  assert.ok(leftMargin > 200 && rightMargin > 200, 'small cluster count should have generous margins')
  assert.ok(Math.abs(leftMargin - rightMargin) <= 2, 'small cluster group should be horizontally centered')
})

test('layoutFolderClusters and queryVisibleClusters stay fast and bounded for 1,500 folders', () => {
  const largeFolders = makeSampleFolders(1500)
  const t0 = performance.now()
  const res = layoutFolderClusters(largeFolders, { containerWidth: 1440 })
  const elapsedMs = performance.now() - t0

  assert.equal(res.clusters.length, 1500)
  assert.ok(elapsedMs < 1000, `layout for 1,500 folders took ${elapsedMs.toFixed(1)}ms`)

  const topSlice = queryVisibleClusters(res.clusters, 0, 800, 420)
  const midScroll = Math.floor(res.canvasHeight / 2)
  const midSlice = queryVisibleClusters(res.clusters, midScroll, 800, 420)
  const bottomSlice = queryVisibleClusters(res.clusters, Math.max(0, res.canvasHeight - 800), 800, 420)

  assert.ok(topSlice.length > 0 && topSlice.length < 120, `topSlice=${topSlice.length} should be virtualized`)
  assert.ok(midSlice.length > 0 && midSlice.length < 120, `midSlice=${midSlice.length} should be virtualized`)
  assert.ok(bottomSlice.length > 0 && bottomSlice.length < 120, `bottomSlice=${bottomSlice.length} should be virtualized`)

  // Order preservation for stable Vue keying
  const idxMap = new Map<string, number>(res.clusters.map((c, idx) => [c.key, idx]))
  const assertOrdered = (slice: PlacedFolderCluster[]) => {
    for (let i = 1; i < slice.length; i++) {
      assert.ok((idxMap.get(slice[i].key) ?? -1) > (idxMap.get(slice[i - 1].key) ?? -1))
    }
  }
  assertOrdered(topSlice)
  assertOrdered(midSlice)
  assertOrdered(bottomSlice)
})

test('cluster picker source integrates with spatialStageState return-to-picker contract', () => {
  assert.equal(DEFAULT_FOLDER_PICKER_SOURCE, 'mindmap')
  assert.equal(CLUSTER_FOLDER_PICKER_SOURCE, 'cluster')
  assert.equal(normalizeFolderPickerSource('cluster'), 'cluster')
  assert.equal(
    resolveSpatialBackAction({
      detailOpen: false,
      trashOpen: false,
      libraryOpen: false,
      folderReturnPickerSource: CLUSTER_FOLDER_PICKER_SOURCE,
    }),
    'return_to_picker',
  )
})

test('normalizeFolderClusterZoom clamps bounds, rounds to 2 decimals, and rejects invalid inputs', () => {
  assert.equal(normalizeFolderClusterZoom(undefined), DEFAULT_FOLDER_CLUSTER_ZOOM)
  assert.equal(normalizeFolderClusterZoom(null), DEFAULT_FOLDER_CLUSTER_ZOOM)
  assert.equal(normalizeFolderClusterZoom(''), DEFAULT_FOLDER_CLUSTER_ZOOM)
  assert.equal(normalizeFolderClusterZoom('   '), DEFAULT_FOLDER_CLUSTER_ZOOM)
  assert.equal(normalizeFolderClusterZoom('not-a-num'), DEFAULT_FOLDER_CLUSTER_ZOOM)
  assert.equal(normalizeFolderClusterZoom(true), DEFAULT_FOLDER_CLUSTER_ZOOM)
  assert.equal(normalizeFolderClusterZoom(false), DEFAULT_FOLDER_CLUSTER_ZOOM)
  assert.equal(normalizeFolderClusterZoom(Number.NaN), DEFAULT_FOLDER_CLUSTER_ZOOM)
  assert.equal(normalizeFolderClusterZoom(Number.POSITIVE_INFINITY), DEFAULT_FOLDER_CLUSTER_ZOOM)
  assert.equal(normalizeFolderClusterZoom(Number.NEGATIVE_INFINITY), DEFAULT_FOLDER_CLUSTER_ZOOM)

  assert.equal(normalizeFolderClusterZoom(0.1), MIN_FOLDER_CLUSTER_ZOOM)
  assert.equal(normalizeFolderClusterZoom(-5), MIN_FOLDER_CLUSTER_ZOOM)
  assert.equal(normalizeFolderClusterZoom(2.9), MAX_FOLDER_CLUSTER_ZOOM)
  assert.equal(normalizeFolderClusterZoom('1.35'), 1.35)
  assert.equal(normalizeFolderClusterZoom(1.236), 1.24)
})

test('computeNextClusterZoom supports smooth wheel, deltaMode, clamping, and tiny pinch ticks', () => {
  const zoomedIn = computeNextClusterZoom(1.0, -100, 0)
  const zoomedOut = computeNextClusterZoom(1.0, 100, 0)
  assert.ok(zoomedIn > 1.0 && zoomedIn < 1.3)
  assert.ok(zoomedOut < 1.0 && zoomedOut > 0.75)

  // Line deltaMode scales appropriately
  const lineZoomIn = computeNextClusterZoom(1.0, -3, 1)
  assert.ok(lineZoomIn > 1.0)

  // Clamping at limits and huge delta safety
  assert.equal(computeNextClusterZoom(MAX_FOLDER_CLUSTER_ZOOM, -500, 0), MAX_FOLDER_CLUSTER_ZOOM)
  assert.equal(computeNextClusterZoom(MIN_FOLDER_CLUSTER_ZOOM, 500, 0), MIN_FOLDER_CLUSTER_ZOOM)
  assert.equal(computeNextClusterZoom(1.0, 0, 0), 1.0)

  // Consecutive tiny trackpad pinch deltas accumulate smoothly without rounding to zero
  let cur = 1.0
  for (let i = 0; i < 10; i++) cur = computeNextClusterZoom(cur, -3, 0)
  assert.ok(cur > 1.04, `expected accumulated pinch zoom > 1.04, got ${cur}`)
})

test('layoutFolderClusters recomputes cluster geometry, font size, gaps, and keeps zero overlap across zoom levels', () => {
  const folders = makeSampleFolders(60)
  const small = layoutFolderClusters(folders, { containerWidth: 1440, zoom: 0.6 })
  const base = layoutFolderClusters(folders, { containerWidth: 1440, zoom: 1.0 })
  const large = layoutFolderClusters(folders, { containerWidth: 1440, zoom: 1.8 })

  // Invalid zoom safely falls back to 1.0
  const invalidZoom = layoutFolderClusters(folders, { containerWidth: 1440, zoom: Number.NaN })
  assert.deepEqual(invalidZoom, base)

  assert.equal(small.zoom, 0.6)
  assert.equal(base.zoom, 1.0)
  assert.equal(large.zoom, 1.8)

  // Title font size & canvas height & average cluster area scale monotonically
  assert.ok(small.titleFontSize < base.titleFontSize && base.titleFontSize < large.titleFontSize)
  assert.ok(small.canvasHeight < base.canvasHeight && base.canvasHeight < large.canvasHeight)

  const avgArea = (res: typeof base) =>
    res.clusters.reduce((sum, c) => sum + c.mediaWidth * c.mediaHeight, 0) / res.clusters.length
  assert.ok(avgArea(small) < avgArea(base) && avgArea(base) < avgArea(large))

  for (const [label, res] of [
    ['zoom=0.6', small],
    ['zoom=1.0', base],
    ['zoom=1.8', large],
  ] as const) {
    assertBoxesSeparated(res.clusters, res.interGapX, res.interGapY, label)
    for (const c of res.clusters) {
      assert.ok(c.x >= 0 && c.x + c.width <= 1440, `${label}: cluster ${c.key} overflows containerWidth`)
    }
    const vis = queryVisibleClusters(res.clusters, Math.floor(res.canvasHeight * 0.4), 800, 480)
    assert.ok(vis.length > 0 && vis.length <= res.clusters.length, `${label}: virtualized slice valid`)
  }
})

test('computeZoomAnchorScrollTop keeps hovered cluster anchored across zoom reflows and clamps bounds', () => {
  const folders = makeSampleFolders(40)
  const prevLayout = layoutFolderClusters(folders, { containerWidth: 1440, zoom: 1.0 })
  const nextLayout = layoutFolderClusters(folders, { containerWidth: 1440, zoom: 1.4 })

  const targetCluster = prevLayout.clusters[18]
  const nextCluster = nextLayout.clusters.find((c) => c.key === targetCluster.key)!
  assert.ok(nextCluster)

  const anchorX = targetCluster.x + targetCluster.width * 0.5
  const anchorY = 240
  const prevScrollTop = Math.max(0, targetCluster.y + targetCluster.height * 0.35 - anchorY)
  const nextScrollTop = computeZoomAnchorScrollTop({
    prevScrollTop,
    anchorX,
    anchorY,
    prevZoom: 1.0,
    nextZoom: 1.4,
    prevClusters: prevLayout.clusters,
    nextClusters: nextLayout.clusters,
    prevCanvasHeight: prevLayout.canvasHeight,
    nextCanvasHeight: nextLayout.canvasHeight,
    viewportHeight: 800,
  })

  const expectedContentY = nextCluster.y + 0.35 * nextCluster.height
  assert.ok(
    Math.abs(nextScrollTop + anchorY - expectedContentY) <= 2,
    `expected anchor near ${expectedContentY}, got ${nextScrollTop + anchorY}`,
  )

  // Fallback ratio scaling and upper/lower clamping
  assert.equal(
    computeZoomAnchorScrollTop({
      prevScrollTop: 0,
      anchorX: 0,
      anchorY: 0,
      prevZoom: 1.0,
      nextZoom: 0.6,
      prevCanvasHeight: 2000,
      nextCanvasHeight: 1200,
      viewportHeight: 800,
    }),
    0,
  )
  assert.equal(
    computeZoomAnchorScrollTop({
      prevScrollTop: 5000,
      anchorX: 0,
      anchorY: 300,
      prevZoom: 1.0,
      nextZoom: 1.4,
      prevCanvasHeight: 2000,
      nextCanvasHeight: 1000,
      viewportHeight: 800,
    }),
    200,
  )
})

test('Scene A: useFolderClusterGallery preserves deep scrollTop across refreshTick, guards scrollTop=0, and caps auto-paging', async () => {
  const { registerHooks } = await import('node:module')
  const { effectScope, nextTick, ref } = await import('vue')

  const totalCreators = 800
  const calls: Array<{ offset: number; limit: number }> = []
  let mockItems = Array.from({ length: totalCreators }, (_, i) => ({
    id: i + 1,
    source: 'pixiv',
    handle: `artist_${i + 1}`,
    display_name: `Artist ${i + 1}`,
    work_count: 10,
    media_count: 10,
    photo_count: 10,
    video_count: 0,
    total_bytes: 1000,
    updated_at: 1000 + i,
    preview_works: [
      {
        id: i * 10 + 1,
        source: 'pixiv',
        work_id: i * 10 + 1,
        title: `w_${i}`,
        cover_rel_path: '',
        cover_type: 'image',
        cover_width: 1000,
        cover_height: 1000,
        cover_duration_ms: 0,
        media_count: 1,
        has_video: false,
        is_favorite: false,
      },
    ],
  }))

  const apiMockUrl = 'data:text/javascript;base64,' + Buffer.from('export const api = { gallery: (params, signal) => globalThis.__clusterTestApiGallery(params, signal) };').toString('base64')
  const pluginRegMockUrl = 'data:text/javascript;base64,' + Buffer.from('export const getAllSourceMeta = () => ({}); export const getSourceMeta = () => null; export const getSourceSortOrder = () => 0;').toString('base64')

  ;(globalThis as Record<string, unknown>).__clusterTestApiGallery = async (params: {
    offset: number
    limit: number
  }) => {
    calls.push({ offset: params.offset, limit: params.limit })
    const slice = mockItems.slice(params.offset, params.offset + params.limit)
    return { items: slice, total: mockItems.length }
  }

  const hooks = registerHooks({
    resolve(specifier, context, nextResolve) {
      if (context.parentURL?.includes('useFolderClusterGallery.ts')) {
        if (specifier === '../../api') return { url: apiMockUrl, shortCircuit: true }
        if (specifier === '../../utils/pluginRegistry') return { url: pluginRegMockUrl, shortCircuit: true }
        if (specifier.startsWith('./') && !/\.[cm]?[jt]s$/.test(specifier)) {
          return nextResolve(`${specifier}.ts`, context)
        }
      }
      return nextResolve(specifier, context)
    },
  })

  try {
    const mod = await import('../useFolderClusterGallery.ts')
    const { MAX_RESTORE_AUTO_PAGES, resetFolderClusterGallerySession, useFolderClusterGallery } = mod
    const flush = async () => {
      for (let i = 0; i < 6; i++) {
        await Promise.resolve()
        await nextTick()
      }
    }

    resetFolderClusterGallerySession()

    // Session 1：加载 120 项并滚动到深位置 3200
    const refreshTick1 = ref(1)
    const scope1 = effectScope()
    const g1 = scope1.run(() =>
      useFolderClusterGallery({
        plugins: ref([]),
        creatorsTree: ref({}),
        refreshTick: refreshTick1,
        containerWidth: ref(1280),
        viewportHeight: ref(720),
      }),
    )!
    g1.ensureInitialLoaded()
    await flush()
    assert.equal(g1.items.value.length, 48)

    // 滚动触发分页加载到 96 项，再继续到深位置 3200
    g1.loadMoreIfNeeded(g1.layout.value.canvasHeight - 800, 720)
    await flush()
    assert.equal(g1.items.value.length, 96)
    const savedScroll = 3200
    g1.loadMoreIfNeeded(savedScroll, 720)
    await flush()
    assert.equal(g1.scrollTop.value, savedScroll)
    const loadedBeforeLeave = g1.items.value.length
    assert.ok(loadedBeforeLeave >= 96)

    // 卸载前同步 snapshot（在文件夹内 refreshTick 自增到 2）
    scope1.stop()
    calls.length = 0

    // Session 2：模拟在文件夹内触发收藏/删除/WS刷新导致 refreshTick 递增后再回图库
    const refreshTick2 = ref(2)
    const scope2 = effectScope()
    const g2 = scope2.run(() =>
      useFolderClusterGallery({
        plugins: ref([]),
        creatorsTree: ref({}),
        refreshTick: refreshTick2,
        containerWidth: ref(1280),
        viewportHeight: ref(720),
      }),
    )!

    // 初始必须保留深 scrollTop 与恢复保护态（不能清零，也不能丢掉旧列表高度）
    assert.equal(g2.scrollTop.value, savedScroll)
    assert.equal(g2.isRestoringScroll.value, true)
    assert.equal(g2.items.value.length, loadedBeforeLeave)

    // 恢复完成前首帧 scrollTop=0 绝不能覆写 savedScroll
    g2.loadMoreIfNeeded(0, 720)
    assert.equal(g2.scrollTop.value, savedScroll)

    // 静默重拉必须按 preserveCount = loadedBeforeLeave（而非 48）拉取
    g2.ensureInitialLoaded()
    await flush()
    assert.ok(calls.length >= 1)
    assert.ok(calls[0].limit >= loadedBeforeLeave, `expected limit >= ${loadedBeforeLeave}, got ${calls[0].limit}`)
    assert.equal(g2.scrollTop.value, savedScroll)
    assert.ok(g2.items.value.length >= loadedBeforeLeave)

    // 恢复目标远大于当前画布高度时，自动补页受 MAX_RESTORE_AUTO_PAGES 上限保护
    calls.length = 0
    g2.beginScrollRestore(999999)
    assert.equal(g2.isRestoringScroll.value, true)
    for (let i = 0; i < MAX_RESTORE_AUTO_PAGES + 5; i++) {
      const triggered = g2.requestRestoreMorePages(720)
      await flush()
      if (i < MAX_RESTORE_AUTO_PAGES) {
        assert.equal(triggered, true, `auto-page ${i + 1} should trigger`)
      } else {
        assert.equal(triggered, false, 'auto-page must stop at MAX_RESTORE_AUTO_PAGES')
      }
    }
    assert.equal(g2.hasExhaustedRestorePages(), true)
    assert.equal(g2.scrollTop.value, 999999)

    // 用户主动滚动取消恢复后，loadMoreIfNeeded 恢复正常更新 scrollTop
    g2.cancelScrollRestore(450)
    assert.equal(g2.isRestoringScroll.value, false)
    assert.equal(g2.scrollTop.value, 450)
    g2.loadMoreIfNeeded(600, 720)
    assert.equal(g2.scrollTop.value, 600)

    scope2.stop()
    resetFolderClusterGallerySession()
  } finally {
    hooks.deregister()
    delete (globalThis as Record<string, unknown>).__clusterTestApiGallery
  }
})
