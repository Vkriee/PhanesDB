// @role: 垂直时间轴标尺排布与图库/分组标记构建内核单测（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  buildFolderClusterRulerMarkers,
  buildMindMapCreatorRulerMarkers,
  computeVerticalRulerLayout,
  normalizeRulerTimestampMs,
  resolveNearestRulerDetail,
  type VerticalRulerMarker,
} from '../verticalRulerCore.ts'

test('computeVerticalRulerLayout returns fallback dots when markers are empty or sparse', () => {
  const empty = computeVerticalRulerLayout([], 400)
  assert.equal(empty.majors.length, 0)
  assert.ok(empty.dots.length >= 3, 'expected fallback dots for empty markers')
  for (let i = 1; i < empty.dots.length; i++) {
    assert.ok(empty.dots[i].yPx - empty.dots[i - 1].yPx >= 12)
  }

  const sparse = computeVerticalRulerLayout(
    [{ key: 'only', ratio: 0.5, label: '2026', isMajor: true }],
    420,
    { dotMajorClearPx: 14, dotMinGapPx: 12 },
  )
  assert.equal(sparse.majors.length, 1)
  assert.ok(sparse.dots.length >= 3, 'expected fallback dots to fill sparse ruler')
  for (const dot of sparse.dots) {
    assert.ok(Math.abs(dot.yPx - sparse.majors[0].yPx) >= 14)
  }

  assert.deepEqual(computeVerticalRulerLayout(sparse.majors.map((m) => ({
    key: m.key,
    ratio: m.ratio,
    label: m.label,
    isMajor: true,
  })), 0), { majors: [], dots: [] })
})

test('computeVerticalRulerLayout enforces major gap, deduplication, dot clearance, and showLabels=false', () => {
  const markers: VerticalRulerMarker[] = [
    { key: 'a', ratio: -0.2, label: '2026', isMajor: true },
    { key: 'b', ratio: 0.05, label: '2025', isMajor: true }, // too close to 2026 (20px < 40px)
    { key: 'c', ratio: 0.06, label: '2026', isMajor: true }, // duplicate label
    { key: 'd', ratio: 0.25, label: '2024', isMajor: true }, // 100px >= 40px
    { key: 'e', ratio: 0.27, label: '', isMajor: false }, // within 14px of 2024
    { key: 'f', ratio: 0.5, label: '', isMajor: false },
    { key: 'g', ratio: 0.51, label: '', isMajor: false }, // within 12px of f
    { key: 'h', ratio: 0.94, label: '2022', isMajor: true },
    { key: 'i', ratio: 1.4, label: '2021', isMajor: true }, // last marker near h
  ]

  const layout = computeVerticalRulerLayout(markers, 400, {
    majorMinGapPx: 40,
    dotMinGapPx: 12,
    dotMajorClearPx: 14,
  })

  assert.deepEqual(layout.majors.map((m) => m.label), ['2026', '2024', '2021'])
  assert.equal(layout.majors[0].ratio, 0)
  assert.equal(layout.majors[2].ratio, 1)
  for (let i = 1; i < layout.majors.length; i++) {
    assert.ok(layout.majors[i].yPx - layout.majors[i - 1].yPx >= 40)
  }
  for (const dot of layout.dots) {
    assert.ok(dot.ratio >= 0 && dot.ratio <= 1)
    for (const major of layout.majors) {
      assert.ok(Math.abs(dot.yPx - major.yPx) >= 14)
    }
  }
  for (let i = 1; i < layout.dots.length; i++) {
    assert.ok(layout.dots[i].yPx - layout.dots[i - 1].yPx >= 12)
  }

  const compactLayout = computeVerticalRulerLayout(markers, 400, { showLabels: false })
  assert.equal(compactLayout.majors.length, 0)
  assert.ok(compactLayout.dots.length > 0)
})

test('buildFolderClusterRulerMarkers handles works_desc, updated_desc (sec & ms), and name_asc', () => {
  assert.deepEqual(buildFolderClusterRulerMarkers([], 1000, 'works_desc'), [])

  // works_desc bands
  const worksMarkers = buildFolderClusterRulerMarkers(
    [
      { key: '1', label: 'Alpha', workCount: 1500, y: 0 },
      { key: '2', label: 'Beta', workCount: 1100, y: 200 },
      { key: '3', label: 'Gamma', workCount: 520, y: 400 },
      { key: '4', label: 'Delta', workCount: 180, y: 600 },
      { key: '5', label: 'Epsilon', workCount: 65, y: 800 },
      { key: '6', label: 'Zeta', workCount: 25, y: 950 },
      { key: '7', label: 'Eta', workCount: 12, y: 1200 }, // clamped to 1
    ],
    1000,
    'works_desc',
  )
  assert.deepEqual(
    worksMarkers.map((m) => [m.label, m.isMajor, m.ratio]),
    [
      ['1000+', true, 0],
      ['1000+', false, 0.2],
      ['500+', true, 0.4],
      ['100+', true, 0.6],
      ['50+', true, 0.8],
      ['20+', true, 0.95],
      ['10+', true, 1],
    ],
  )
  assert.equal(worksMarkers[0].detail, 'Alpha · 1500 作品')

  // updated_desc normalizing Unix seconds and milliseconds
  const sec2026 = Math.floor(Date.UTC(2026, 2, 15) / 1000)
  const ms2025 = Date.UTC(2025, 10, 10)
  const sec2024 = Math.floor(Date.UTC(2024, 0, 15) / 1000)
  assert.equal(normalizeRulerTimestampMs(sec2026), sec2026 * 1000)
  assert.equal(normalizeRulerTimestampMs(ms2025), ms2025)
  assert.equal(normalizeRulerTimestampMs(0), 0)

  const updatedMarkers = buildFolderClusterRulerMarkers(
    [
      { key: 'u1', label: 'Latest', workCount: 10, y: 0, updatedAt: sec2026 },
      { key: 'u2', label: 'SameYear', workCount: 8, y: 250, updatedAt: Date.UTC(2026, 0, 15) },
      { key: 'u3', label: 'LastYear', workCount: 5, y: 500, updatedAt: ms2025 },
      { key: 'u4', label: 'NoDate', workCount: 3, y: 750, updatedAt: 0 },
      { key: 'u5', label: 'Older', workCount: 1, y: 1000, updatedAt: sec2024 },
    ],
    1000,
    'updated_desc',
  )
  assert.deepEqual(
    updatedMarkers.map((m) => [m.label, m.isMajor]),
    [
      ['2026', true],
      ['2026', false],
      ['2025', true],
      ['', false],
      ['2024', true],
    ],
  )
  assert.equal(updatedMarkers[0].detail, '2026-03 · Latest')
  assert.equal(updatedMarkers[2].detail, '2025-11 · LastYear')
  assert.equal(updatedMarkers[4].detail, '2024-01 · Older')

  // name_asc initials (ASCII, digits, CJK)
  const nameMarkers = buildFolderClusterRulerMarkers(
    [
      { key: 'n1', label: '123Studio', workCount: 9, y: 0 },
      { key: 'n2', label: 'alice', workCount: 4, y: 200 },
      { key: 'n3', label: 'ArtBox', workCount: 7, y: 400 },
      { key: 'n4', label: 'mika', workCount: 11, y: 600 },
      { key: 'n5', label: '白露画室', workCount: 22, y: 800 },
    ],
    800,
    'name_asc',
  )
  assert.deepEqual(
    nameMarkers.map((m) => [m.label, m.isMajor]),
    [
      ['#', true],
      ['A', true],
      ['A', false],
      ['M', true],
      ['白', true],
    ],
  )
  assert.equal(nameMarkers[4].detail, '白露画室 · 22 作品')
})

test('buildMindMapCreatorRulerMarkers preserves order, emits short labels, and handles boundaries', () => {
  assert.deepEqual(buildMindMapCreatorRulerMarkers([]), [])

  const single = buildMindMapCreatorRulerMarkers([
    { id: 1, source: 'pixiv', display_name: 'SoloArtist', work_count: 14 },
  ])
  assert.equal(single.length, 1)
  assert.equal(single[0].ratio, 0)
  assert.equal(single[0].label, 'Solo')
  assert.equal(single[0].detail, 'SoloArtist · 14 作品')

  const list = buildMindMapCreatorRulerMarkers([
    { id: 10, source: 'twitter', display_name: 'Zelda', work_count: 42 },
    { id: 11, source: 'twitter', display_name: '阿白画师工作室', work_count: 88 },
    { id: 12, source: 'twitter', handle: 'ab', work_count: 3 },
  ])
  assert.deepEqual(list.map((m) => m.ratio), [0, 0.5, 1])
  assert.deepEqual(list.map((m) => m.label), ['Zeld', '阿白', 'ab'])
  assert.equal(list[1].detail, '阿白画师工作室 · 88 作品')
  assert.equal(list[2].detail, 'ab · 3 作品')
  for (const m of list) {
    const len = Array.from(m.label).length
    assert.ok(len >= 1 && len <= 4, `expected label length 1-4, got ${m.label}`)
  }

  assert.equal(resolveNearestRulerDetail(list, 0.48), '阿白画师工作室 · 88 作品')
  assert.equal(resolveNearestRulerDetail([], 0.5), '')
})

test('buildFolderClusterRulerMarkers separates published_desc and crawled_desc timestamps', () => {
  const pub2023 = Math.floor(Date.UTC(2023, 4, 10) / 1000)
  const crawl2026 = Math.floor(Date.UTC(2026, 1, 20) / 1000)
  const pub2025 = Date.UTC(2025, 6, 1)
  const crawl2024 = Date.UTC(2024, 11, 31)

  const publishedMarkers = buildFolderClusterRulerMarkers(
    [
      { key: 'p1', label: 'OlderPub', workCount: 5, y: 0, publishedAt: pub2025, crawledAt: crawl2024 },
      { key: 'p2', label: 'NewCrawlOldPub', workCount: 3, y: 500, publishedAt: pub2023, crawledAt: crawl2026 },
      { key: 'p3', label: 'NoPub', workCount: 1, y: 1000, publishedAt: 0, crawledAt: crawl2026 },
    ],
    1000,
    'published_desc',
  )
  assert.deepEqual(
    publishedMarkers.map((m) => [m.label, m.isMajor]),
    [
      ['2025', true],
      ['2023', true],
      ['', false],
    ],
  )
  assert.equal(publishedMarkers[0].detail, '2025-07 · OlderPub')
  assert.equal(publishedMarkers[1].detail, '2023-05 · NewCrawlOldPub')
  assert.equal(publishedMarkers[2].detail, 'NoPub · 1 作品')

  const crawledMarkers = buildFolderClusterRulerMarkers(
    [
      { key: 'c1', label: 'FreshCrawl', workCount: 2, y: 0, publishedAt: pub2023, crawledAt: crawl2026 },
      { key: 'c2', label: 'LegacyFallback', workCount: 4, y: 500, updatedAt: pub2025 },
      { key: 'c3', label: 'OlderCrawl', workCount: 1, y: 1000, publishedAt: pub2025, crawledAt: crawl2024 },
    ],
    1000,
    'crawled_desc',
  )
  assert.deepEqual(
    crawledMarkers.map((m) => [m.label, m.isMajor]),
    [
      ['2026', true],
      ['2025', true],
      ['2024', true],
    ],
  )
  assert.equal(crawledMarkers[0].detail, '2026-02 · FreshCrawl')
  assert.equal(crawledMarkers[1].detail, '2025-07 · LegacyFallback')
  assert.equal(crawledMarkers[2].detail, '2024-12 · OlderCrawl')
})
