// @role: 沉浸空间文件夹聚簇自由不规整二维凹凸嵌合、宽画布、右侧填充与防传送单测（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import { buildIntraClusterLayout, computeClusterTitleTopClearance, layoutFolderClusters,
  type ClusterPreviewInput, type ClusterShapeVariant, type FolderClusterInput } from '../folderClusterLayoutCore.ts'
import { clampNumber } from '../folderClusterIntraPack.ts'
import { packFreeformIrregularClusters, type FreePackItemSpec } from '../folderClusterFreePack.ts'
import { assertBoxesSeparated, assertClusterSilhouettesSeparated, clusterTileRects,
  type RectBox } from './folderClusterTestHelpers.ts'

function makeMixedFolders(count: number): FolderClusterInput[] {
  const aspects: Array<[number, number]> = [[1600, 900], [900, 1400], [1200, 1200], [1400, 1000], [800, 1100], [1920, 1080], [0, 0]]
  const sources = ['pixiv', 'twitter', 'ehentai']
  return Array.from({ length: count }, (_, i) => {
    const src = sources[i % sources.length]
    const pc = i % 7
    const previews: ClusterPreviewInput[] = Array.from({ length: pc }, (__, p) => {
      const [w, h] = aspects[(i + p) % aspects.length]
      return { id: i * 10 + p + 1, source: src, width: w, height: h, isVideo: (i + p) % 5 === 0 }
    })
    return { key: `${src}:${i + 1}`, creatorId: i + 1, source: src, displayName: `Artist_${i + 1}`, workCount: pc * 4, previews }
  })
}

function makeAllPortraitFolders(count: number): FolderClusterInput[] {
  const sources = ['pixiv', 'twitter', 'ehentai']
  return Array.from({ length: count }, (_, i) => {
    const src = sources[i % sources.length]
    const previews: ClusterPreviewInput[] = Array.from({ length: 6 }, (__, p) => ({
      id: i * 10 + p + 1, source: src, width: 900, height: 1400, isVideo: false,
    }))
    return { key: `${src}:portrait-${i + 1}`, creatorId: i + 1, source: src, displayName: `Portrait_${i + 1}`, workCount: 24, previews }
  })
}

function measureRightThirdMetrics(res: ReturnType<typeof layoutFolderClusters>) {
  const rightStart = res.contentLeft + res.contentWidth * 0.68
  const rightEnd = res.contentLeft + res.contentWidth
  let minY = Number.POSITIVE_INFINITY
  let maxY = 0
  let tileAreaSum = 0
  const tileRects: RectBox[] = []
  for (const c of res.clusters) {
    if (c.y < minY) minY = c.y
    if (c.y + c.height > maxY) maxY = c.y + c.height
    for (const r of clusterTileRects(c)) { tileRects.push(r); tileAreaSum += r.width * r.height }
  }
  const usedHeight = Math.max(1, maxY - minY)
  const bandHeight = Math.max(120, Math.round(160 * res.zoom))
  const bandCount = Math.max(1, Math.floor(usedHeight / bandHeight))
  let occupiedBands = 0
  for (let b = 0; b < bandCount; b++) {
    const by0 = minY + b * bandHeight
    const by1 = by0 + bandHeight
    if (tileRects.some((r) => r.x + r.width > rightStart && r.x < rightEnd && r.y + r.height > by0 && r.y < by1)) {
      occupiedBands++
    }
  }
  return { rightBandCoverage: occupiedBands / bandCount, occupiedBands, bandCount, tileDensity: tileAreaSum / Math.max(1, res.contentWidth * usedHeight) }
}

test('layoutFolderClusters honors wideCanvas default and expands cleanly when enabled', () => {
  const folders = makeMixedFolders(24)
  const omitted = layoutFolderClusters(folders, { containerWidth: 2200 })
  const narrow = layoutFolderClusters(folders, { containerWidth: 2200, wideCanvas: false })
  const wide = layoutFolderClusters(folders, { containerWidth: 2200, wideCanvas: true })

  assert.deepEqual(omitted, narrow)
  assert.equal(narrow.contentWidth, 1440)
  assert.equal(narrow.contentLeft, Math.floor((2200 - 1440) / 2))
  assert.ok(wide.contentWidth > 1900, `wide.contentWidth=${wide.contentWidth} should be > 1900`)
  assert.ok(wide.contentLeft >= 20 && wide.contentLeft <= 48, `wide.contentLeft=${wide.contentLeft} should be 20..48`)
  assertClusterSilhouettesSeparated(wide.clusters, 2200, wide.interGapX, wide.interGapY,
    computeClusterTitleTopClearance(wide.interGapY, wide.zoom), 'wide-2200')

  const small = makeMixedFolders(2)
  for (const wideCanvas of [false, true]) {
    const res = layoutFolderClusters(small, { containerWidth: 2200, wideCanvas })
    const leftMargin = Math.min(...res.clusters.map((c) => c.x))
    const rightMargin = 2200 - Math.max(...res.clusters.map((c) => c.x + c.width))
    assert.ok(leftMargin > 400 && rightMargin > 400, `wideCanvas=${wideCanvas}: generous margins expected`)
    assert.ok(Math.abs(leftMargin - rightMargin) <= 2, `wideCanvas=${wideCanvas}: centered small group expected`)
  }
})

test('layoutFolderClusters eliminates right-side dead strip with 6-portrait folders at zoom 1.35', () => {
  const portraits = makeAllPortraitFolders(48)
  const cases = [
    { label: 'narrow-1600-z1.35', containerWidth: 1600, wideCanvas: false },
    { label: 'wide-2200-z1.35', containerWidth: 2200, wideCanvas: true },
  ] as const

  for (const tc of cases) {
    const res = layoutFolderClusters(portraits, { containerWidth: tc.containerWidth, zoom: 1.35, wideCanvas: tc.wideCanvas })
    assertClusterSilhouettesSeparated(res.clusters, tc.containerWidth, res.interGapX, res.interGapY,
      computeClusterTitleTopClearance(res.interGapY, res.zoom), tc.label)
    const m = measureRightThirdMetrics(res)
    assert.ok(m.rightBandCoverage >= 0.65,
      `${tc.label}: right-third coverage ${(m.rightBandCoverage * 100).toFixed(1)}% (${m.occupiedBands}/${m.bandCount}) must be >= 65%`)
    assert.ok(m.tileDensity >= 0.42, `${tc.label}: tileDensity=${m.tileDensity.toFixed(3)} must be >= 0.42`)
  }
})

test('layoutFolderClusters produces organic non-aligned horizontal offsets', () => {
  const res = layoutFolderClusters(makeMixedFolders(48), { containerWidth: 1440 })
  const buckets = new Set(res.clusters.map((c) => Math.round(c.x / 12)))
  assert.ok(buckets.size > 6, `expected > 6 quantized x buckets, got ${buckets.size}`)
  const nearLeft = res.clusters.filter((c) => c.x - res.contentLeft <= 44)
  assert.ok(nearLeft.length >= 3, `expected >= 3 clusters near left edge, got ${nearLeft.length}`)
  const distinctLeftXs = new Set(nearLeft.map((c) => c.x))
  assert.ok(distinctLeftXs.size >= 2, `left-edge clusters should vary rather than sharing x=${[...distinctLeftXs].join(',')}`)
})

test('layoutFolderClusters bounds sort drift so trailing small folders never teleport to top', () => {
  const folders: FolderClusterInput[] = []
  for (let i = 0; i < 80; i++) {
    const previews: ClusterPreviewInput[] = Array.from({ length: 6 }, (_, p) => ({
      id: i * 10 + p + 1, source: 'pixiv', width: p % 2 === 0 ? 1400 : 900, height: p % 2 === 0 ? 1000 : 1400,
    }))
    folders.push({ key: `pixiv:large-${i}`, creatorId: i + 1, source: 'pixiv', displayName: `Large ${i}`, workCount: 20, previews })
  }
  for (let i = 80; i < 100; i++) {
    folders.push({ key: `pixiv:small-${i}`, creatorId: i + 1, source: 'pixiv', displayName: `Small ${i}`, workCount: 1,
      previews: [{ id: i * 10 + 1, source: 'pixiv', width: 900, height: 900 }] })
  }
  const res = layoutFolderClusters(folders, { containerWidth: 1440 })
  assert.equal(res.clusters.length, folders.length)
  for (let i = 0; i < folders.length; i++) assert.equal(res.clusters[i].key, folders[i].key)
  const earlyYs = res.clusters.slice(0, 60).map((c) => c.y).sort((a, b) => a - b)
  const medianEarlyY = earlyYs[Math.floor(earlyYs.length / 2)]
  for (let i = 80; i < 100; i++) {
    assert.ok(res.clusters[i].y > medianEarlyY, `trailing small folder[${i}] y=${res.clusters[i].y} <= ${medianEarlyY}`)
  }
  assertClusterSilhouettesSeparated(res.clusters, 1440, res.interGapX, res.interGapY,
    computeClusterTitleTopClearance(res.interGapY, res.zoom), 'sort-drift-100')
})

test('layoutFolderClusters keeps pruning safe around an extreme tall anchor cluster', () => {
  const folders: FolderClusterInput[] = [
    { key: 'pixiv:tower', creatorId: 1, source: 'pixiv', displayName: 'Tower', workCount: 6,
      previews: Array.from({ length: 6 }, (_, p) => ({ id: p + 1, source: 'pixiv', width: 600, height: 1800 })) },
    ...makeMixedFolders(90),
  ]
  const res = layoutFolderClusters(folders, { containerWidth: 1440, zoom: 1.0 })
  assertClusterSilhouettesSeparated(res.clusters, 1440, res.interGapX, res.interGapY,
    computeClusterTitleTopClearance(res.interGapY, res.zoom), 'tall-anchor-pruning')
})

function mulberry32(seed: number): () => number {
  let s = seed >>> 0
  return () => {
    s = (s + 0x6d2b79f5) >>> 0
    let t = Math.imul(s ^ (s >>> 15), 1 | s)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

test('layoutFolderClusters keeps pruning monotonic across short-to-tall transitions and synthetic titleTopClearance < interGapY', () => {
  const shorts: FolderClusterInput[] = Array.from({ length: 36 }, (_, i) => ({
    key: `pixiv:short-${i}`, creatorId: i + 1, source: 'pixiv', displayName: `Short_${i}`, workCount: 1,
    previews: [{ id: i + 1, source: 'pixiv', width: 1800, height: 900 }],
  }))
  const talls: FolderClusterInput[] = Array.from({ length: 24 }, (_, i) => ({
    key: `twitter:tall-${i}`, creatorId: 100 + i, source: 'twitter', displayName: `Tall_${i}`, workCount: 6,
    previews: Array.from({ length: 6 }, (__, p) => ({ id: 1000 + i * 10 + p, source: 'twitter', width: 600, height: 1800 })),
  }))
  const mixedTransition = [...shorts, ...talls]
  for (const zoom of [0.6, 1.0, 1.35, 1.8]) {
    const res = layoutFolderClusters(mixedTransition, { containerWidth: 1440, zoom })
    assertClusterSilhouettesSeparated(res.clusters, 1440, res.interGapX, res.interGapY,
      computeClusterTitleTopClearance(res.interGapY, res.zoom), `short-to-tall(z=${zoom})`)
  }

  // Direct packer check where titleTopClearance < interGapY: pruning & AABB skip must still honor max(interGapY, titleTopClearance)
  const gapX = 28
  const gapY = 48
  const smallTitleClear = 12
  const specs: FreePackItemSpec[] = Array.from({ length: 50 }, (_, i) => {
    const isShort = i < 30
    const w = isShort ? 180 : 140
    const h = isShort ? 80 : 420
    return {
      index: i, key: `syn:${i}`, seed: (i + 1) * 2654435761,
      buildVariant: () => ({
        clusterW: w, clusterH: h + 24, mediaOffsetY: 24, titleOffsetX: 0, titleWidth: 100,
        intra: { tiles: [{ previewIndex: 0, id: i, source: 'syn', x: 0, y: 0, width: w, height: h, aspect: w / h, isVideo: false }],
          mediaWidth: w, mediaHeight: h, titleOffsetX: 0, titleAnchorSpan: w },
      }),
    }
  })
  const packed = packFreeformIrregularClusters(specs, {
    usableWidth: 900, interGapX: gapX, interGapY: gapY, titleTopClearance: smallTitleClear, minClusterTitleWidth: 100, zoom: 1,
  })
  for (let i = 0; i < packed.placements.length; i++) {
    const a = packed.placements[i]
    const ta = { x: a.x, y: a.y + a.candidate.mediaOffsetY, width: a.candidate.intra.mediaWidth, height: a.candidate.intra.mediaHeight }
    for (let j = i + 1; j < packed.placements.length; j++) {
      const b = packed.placements[j]
      const tb = { x: b.x, y: b.y + b.candidate.mediaOffsetY, width: b.candidate.intra.mediaWidth, height: b.candidate.intra.mediaHeight }
      const sepX = ta.x + ta.width + gapX <= tb.x + 0.001 || tb.x + tb.width + gapX <= ta.x + 0.001
      const sepY = ta.y + ta.height + gapY <= tb.y + 0.001 || tb.y + tb.height + gapY <= ta.y + 0.001
      assert.ok(sepX || sepY, `synthetic tile ${i} overlaps ${j} when titleTopClearance < interGapY`)
    }
  }
})

test('layoutFolderClusters guarantees zero silhouette violations across seeded random mixtures, narrow 320px, and all zooms', () => {
  const sources = ['pixiv', 'twitter', 'ehentai']
  const widths = [320, 600, 1024, 1440, 2200]
  const zooms = [0.6, 1.0, 1.35, 1.8]
  for (const seed of [7, 42, 2026]) {
    const rng = mulberry32(seed)
    const folders: FolderClusterInput[] = Array.from({ length: 72 }, (_, i) => {
      const src = sources[Math.floor(rng() * sources.length)]
      const count = Math.floor(rng() * 7)
      const previews: ClusterPreviewInput[] = Array.from({ length: count }, (__, p) => {
        const w = 500 + Math.floor(rng() * 1500)
        const h = 500 + Math.floor(rng() * 1500)
        return { id: i * 10 + p + 1, source: src, width: w, height: h, isVideo: rng() < 0.2 }
      })
      return { key: `${src}:rnd-${seed}-${i}`, creatorId: i + 1, source: src, displayName: `Rnd_${seed}_${i}`, workCount: count, previews }
    })
    for (const containerWidth of widths) {
      for (const zoom of zooms) {
        const res = layoutFolderClusters(folders, { containerWidth, zoom })
        assertClusterSilhouettesSeparated(res.clusters, containerWidth, res.interGapX, res.interGapY,
          computeClusterTitleTopClearance(res.interGapY, res.zoom), `seed=${seed},w=${containerWidth},z=${zoom}`)
      }
    }
  }
})

test('narrow widths prevent 6-portrait 1x6 strips, overlaps, and mediaWidth overflow across zooms', () => {
  const portraits = makeAllPortraitFolders(20)
  for (const containerWidth of [320, 400]) {
    for (const zoom of [1.0, 1.35, 1.8]) {
      const res = layoutFolderClusters(portraits, { containerWidth, zoom })
      assertClusterSilhouettesSeparated(res.clusters, containerWidth, res.interGapX, res.interGapY,
        computeClusterTitleTopClearance(res.interGapY, res.zoom), `narrow-p6(w=${containerWidth},z=${zoom})`)
      for (const c of res.clusters) {
        const maxTileY = Math.max(...c.tiles.map((t) => t.y))
        assert.ok(maxTileY > 0, `w=${containerWidth},z=${zoom} ${c.key}: collapsed into 1x6 strip`)
        const ratio = c.mediaWidth / Math.max(1, c.mediaHeight)
        assert.ok(ratio <= 2.2, `w=${containerWidth},z=${zoom} ${c.key}: ratio=${ratio.toFixed(2)} > 2.2`)
      }
    }
  }
})

test('split-screen widths prevent 6-landscape 1-column vertical needles across natural and tall variants', () => {
  const landscapes: ClusterPreviewInput[] = Array.from({ length: 6 }, (_, p) => ({
    id: 900 + p, source: 'pixiv', width: 1600, height: 900, isVideo: false,
  }))
  const variants: ClusterShapeVariant[] = ['natural', 'tall']
  for (const containerWidth of [400, 600, 800]) {
    for (const zoom of [1.0, 1.35]) {
      const outerPaddingX = Math.max(16, Math.round(clampNumber(containerWidth * 0.06, 28, 96)))
      const usableWidth = Math.max(220, Math.min(containerWidth - outerPaddingX * 2, 1440))
      const maxSingleClusterWidth = Math.min(usableWidth,
        Math.max(Math.min(usableWidth, Math.round(240 * zoom)),
          Math.min(Math.round(370 * zoom), Math.floor(usableWidth * Math.max(0.44, 0.38 * zoom)))))
      for (const variant of variants) {
        for (let i = 0; i < 20; i++) {
          const seedKey = `pixiv:split-l6-${containerWidth}-${zoom}-${variant}-${i}`
          const intra = buildIntraClusterLayout(landscapes, { seedKey, zoom, maxClusterWidth: maxSingleClusterWidth, shapeVariant: variant })
          assert.ok(intra.mediaWidth <= maxSingleClusterWidth, `${seedKey}: mediaWidth=${intra.mediaWidth} > ${maxSingleClusterWidth}`)
          assertBoxesSeparated(intra.tiles, 0, 0, seedKey)
          const maxTileX = Math.max(...intra.tiles.map((t) => t.x))
          assert.ok(maxTileX > 0, `${seedKey}: collapsed into 1-column vertical needle (${intra.mediaWidth}x${intra.mediaHeight})`)
          const ratio = intra.mediaWidth / Math.max(1, intra.mediaHeight)
          assert.ok(ratio >= 0.42, `${seedKey}: ratio=${ratio.toFixed(2)} < 0.42 (${intra.mediaWidth}x${intra.mediaHeight})`)
        }
      }
    }
  }
})

test('title start sits directly above its own cluster tile within <= 8px gap across 200 mixed folders at zoom 1.0 and 1.8', () => {
  const folders = makeMixedFolders(200)
  for (const zoom of [1.0, 1.8]) {
    const res = layoutFolderClusters(folders, { containerWidth: 1440, zoom })
    let maxGap = 0
    for (const c of res.clusters) {
      if (c.tiles.length === 0) continue
      const spanStart = c.titleOffsetX
      const spanEnd = c.titleOffsetX + Math.min(c.titleWidth, 40)
      const underneath = c.tiles.filter((t) => t.x + t.width > spanStart && t.x < spanEnd)
      assert.ok(underneath.length > 0, `zoom=${zoom} ${c.key}: no tile directly beneath [${spanStart}, ${spanEnd}]`)
      const nearestY = Math.min(...underneath.map((t) => t.y))
      if (nearestY > maxGap) maxGap = nearestY
      assert.ok(nearestY <= 8,
        `zoom=${zoom} ${c.key}: nearest tile under title start [${spanStart}, ${spanEnd}] is at y=${nearestY}px (> 8px)`)
    }
    assert.ok(maxGap <= 8)
  }
})
