// @role: 文件夹聚簇图库会话重置防回写、epoch 竞态、delta 局部合并与 (source, id) 隔离单测（node --test）
import test from 'node:test'
import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import { pathToFileURL } from 'node:url'
import path from 'node:path'

interface MockRef<T> {
  value: T
}

const unmountCallbacks: Array<() => void> = []
const watchers: Array<{ getter: () => unknown; cb: (val: unknown, oldVal: unknown) => void; last: unknown }> = []

let mockGalleryHandler: (params: Record<string, unknown>, signal?: AbortSignal) => Promise<Record<string, unknown>> =
  async () => ({ items: [], total: 0, offset: 0, limit: 48 })
let mockApiGetHandler: (url: string, signal?: AbortSignal) => Promise<Record<string, unknown>> =
  async () => ({ items: [], total: 0, offset: 0, limit: 48 })

function makeRef<T>(initial: T): MockRef<T> {
  return { value: initial }
}

const STUB_MODULES: Record<string, string> = {
  vue: `
    export function ref(v) { return { value: v } }
    export function computed(fn) { return { get value() { return fn() } } }
    export function watch(source, cb) {
      const getter = typeof source === 'function' ? source : () => source.value
      const entry = { getter, cb, last: getter() }
      globalThis.__fcgTestWatchers.push(entry)
      return () => {
        const idx = globalThis.__fcgTestWatchers.indexOf(entry)
        if (idx >= 0) globalThis.__fcgTestWatchers.splice(idx, 1)
      }
    }
    export function onBeforeUnmount(cb) { globalThis.__fcgTestUnmounts.push(cb) }
  `,
  '../../api': `
    export const api = {
      gallery: (params, signal) => globalThis.__fcgTestGallery(params, signal),
    }
    export const apiGet = (url, signal) => globalThis.__fcgTestApiGet(url, signal)
  `,
  '../../utils/pluginRegistry': `
    export const getAllSourceMeta = () => ({})
    export const getSourceMeta = () => undefined
    export const getSourceSortOrder = () => 999
  `,
  './folderClusterLayoutCore': `
    export const DEFAULT_CLUSTER_MAX_PREVIEWS = 6
    export const DEFAULT_FOLDER_CLUSTER_ZOOM = 1
    export const layoutFolderClusters = (inputs, options) => {
      globalThis.__fcgTestLayoutOptions.push(options)
      return {
        clusters: inputs.map((x, i) => ({
          key: x.key, creatorId: x.creatorId, source: x.source, rawName: x.displayName, label: x.displayName,
          workCount: x.workCount || 0, x: 0, y: i * 100, width: 200, height: 90,
          headerHeight: 22, mediaOffsetY: 28, mediaWidth: 200, mediaHeight: 62, titleOffsetX: 0, titleWidth: 200, tiles: [],
        })),
        canvasWidth: 1200, canvasHeight: inputs.length * 100, contentLeft: 0, contentWidth: 1200,
        interGapX: 50, interGapY: 56, titleFontSize: 12, zoom: 1,
      }
    }
    export const queryVisibleClusters = (clusters) => clusters
  `,
}

const layoutOptionsLog: Array<Record<string, unknown>> = []
const g = globalThis as Record<string, unknown>
g.__fcgTestWatchers = watchers
g.__fcgTestUnmounts = unmountCallbacks
g.__fcgTestLayoutOptions = layoutOptionsLog
g.__fcgTestGallery = (params: Record<string, unknown>, signal?: AbortSignal) => mockGalleryHandler(params, signal)
g.__fcgTestApiGet = (url: string, signal?: AbortSignal) => mockApiGetHandler(url, signal)

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier in STUB_MODULES) {
      return { url: `data:text/javascript,${encodeURIComponent(STUB_MODULES[specifier])}`, shortCircuit: true }
    }
    if (specifier === '../libraryDeltaBus' && context.parentURL?.includes('useFolderClusterGallery')) {
      const target = path.resolve(path.dirname(new URL(context.parentURL).pathname.replace(/^\/([A-Za-z]:)/, '$1')), '../libraryDeltaBus.ts')
      return { url: pathToFileURL(target).href, shortCircuit: true }
    }
    return nextResolve(specifier, context)
  },
})

const mod = await import('../useFolderClusterGallery.ts')
const helpersMod = await import('../folderClusterGalleryHelpers.ts')
const bus = await import('../../libraryDeltaBus.ts')

const { resolveFolderSortFromGallerySort } = helpersMod

const {
  useFolderClusterGallery,
  resetFolderClusterGallerySession,
  getFolderClusterThumbCacheBustVersion,
  splitDeltaCreatorIds,
  mergeTargetedClusterCreators,
  mergeHeadClusterCreators,
} = mod

type TestCreator = Record<string, unknown>

function makeCreator(source: string, id: number, overrides: TestCreator = {}): TestCreator {
  return {
    id,
    source,
    handle: `${source}_${id}`,
    display_name: `${source} ${id}`,
    avatar_url: '',
    avatar_rel_path: '',
    work_count: 1,
    media_count: 1,
    photo_count: 1,
    video_count: 0,
    total_bytes: 100,
    updated_at: 1000,
    latest_published_at: 1000,
    latest_updated_at: 1000,
    preview_works: [
      { id: id * 10, source, work_id: `w_${id}`, title: `t_${id}`, cover_rel_path: `${source}/${id}.jpg`,
        cover_type: 'photo', cover_width: 800, cover_height: 600, cover_duration_ms: 0, media_count: 1,
        has_video: false, is_favorite: false, rating_level: 'safe' },
    ],
    ...overrides,
  }
}

interface CreateInstanceOpts {
  plugins?: MockRef<Array<Record<string, unknown>>>
  creatorsTree?: MockRef<Record<string, TestCreator[]>>
  refreshTick?: MockRef<number>
  wideCanvas?: MockRef<boolean>
  initialSource?: MockRef<string>
  initialSortBy?: MockRef<string>
  onPersistPrefs?: (patch: { source?: string; sortBy?: string }) => void
}

function flushWatchers(): void {
  for (const w of Array.from(watchers)) {
    const next = w.getter()
    if (!Object.is(next, w.last)) {
      const prev = w.last
      w.last = next
      w.cb(next, prev)
    }
  }
}

function createInstance(refreshTickOrOpts: MockRef<number> | CreateInstanceOpts = makeRef(0)) {
  const isRef = 'value' in refreshTickOrOpts
  const opts: CreateInstanceOpts = isRef ? { refreshTick: refreshTickOrOpts } : refreshTickOrOpts
  const refreshTick = opts.refreshTick ?? makeRef(0)
  const startUnmountIdx = unmountCallbacks.length
  const startWatcherIdx = watchers.length
  const inst = useFolderClusterGallery({ plugins: opts.plugins ?? makeRef([]),
    creatorsTree: opts.creatorsTree ?? makeRef({}), refreshTick, containerWidth: makeRef(1280),
    viewportHeight: makeRef(800), wideCanvas: opts.wideCanvas, initialSource: opts.initialSource,
    initialSortBy: opts.initialSortBy, onPersistPrefs: opts.onPersistPrefs } as never)
  const unmount = () => {
    const cbs = unmountCallbacks.splice(startUnmountIdx)
    for (const cb of cbs) cb()
    watchers.splice(startWatcherIdx)
  }
  return { inst, unmount, refreshTick }
}

const flushMicrotasks = () => new Promise<void>((r) => setTimeout(r, 15))
const waitMs = (ms: number) => new Promise<void>((r) => setTimeout(r, ms))

test('resetFolderClusterGallerySession blocks stale unmount snapshot write-back and bumps thumb version', async () => {
  resetFolderClusterGallerySession()
  const vBefore = getFolderClusterThumbCacheBustVersion()
  const adultItems = [makeCreator('pixiv', 1), makeCreator('twitter', 1)]
  mockGalleryHandler = async () => ({ items: adultItems, total: 2, offset: 0, limit: 48 })

  const a = createInstance()
  a.inst.ensureInitialLoaded()
  await flushMicrotasks()
  assert.equal(a.inst.items.value.length, 2)

  // Simulate teen mode reset followed immediately by SpatialFolderClusterStage unmount
  resetFolderClusterGallerySession()
  assert.equal(getFolderClusterThumbCacheBustVersion(), vBefore + 1)
  assert.equal(a.inst.items.value.length, 0)
  a.unmount()

  // New mount must NOT receive stale items from unmount write-back
  mockGalleryHandler = async () => ({ items: [], total: 0, offset: 0, limit: 48 })
  const b = createInstance()
  assert.equal(b.inst.items.value.length, 0)
  assert.equal(b.inst.total.value, 0)
  b.unmount()
})

test('stale in-flight fetchPage result is discarded after session reset', async () => {
  resetFolderClusterGallerySession()
  let resolveOld!: (v: Record<string, unknown>) => void
  mockGalleryHandler = () => new Promise((r) => { resolveOld = r })

  const a = createInstance()
  a.inst.ensureInitialLoaded()
  assert.equal(a.inst.loading.value, true)

  resetFolderClusterGallerySession()
  assert.equal(a.inst.loading.value, false)

  resolveOld({ items: [makeCreator('twitter', 42)], total: 1, offset: 0, limit: 48 })
  await flushMicrotasks()

  assert.equal(a.inst.items.value.length, 0)
  a.unmount()

  const b = createInstance()
  assert.equal(b.inst.items.value.length, 0)
  b.unmount()
})

test('splitDeltaCreatorIds deduplicates, isolates by (source, id), and chunks known IDs by 100', () => {
  const known = Array.from({ length: 205 }, (_, i) => makeCreator('pixiv', i + 1))
  known.push(makeCreator('twitter', 999))
  const ids = [...Array.from({ length: 205 }, (_, i) => i + 1), 1, 2, 0, -3, 999]
  const res = splitDeltaCreatorIds(known as never, 'pixiv', ids)
  assert.deepEqual(res.knownBatches.map((b) => b.length), [100, 100, 5])
  assert.deepEqual(res.unknownIds, [999])
})

test('mergeTargetedClusterCreators updates strictly by (source, id) and respects forceBumpThumb', () => {
  const initial = [makeCreator('pixiv', 1, { work_count: 2 }), makeCreator('twitter', 1, { work_count: 5 })]
  const incoming = [
    makeCreator('pixiv', 1, { work_count: 3, folder_role: 'favorite_folder', folder_role_label: '收藏夹' }),
    makeCreator('twitter', 1, { work_count: 99 }), // mismatched source must be ignored
  ]
  const merged = mergeTargetedClusterCreators(initial as never, 'pixiv', incoming as never, false)
  assert.equal(merged.changed, true)
  assert.deepEqual(merged.updatedKeys, ['pixiv:1'])
  assert.equal(merged.items[0].work_count, 3)
  assert.equal(merged.items[0].folder_role_label, '收藏夹')
  assert.equal(merged.items[1].work_count, 5)

  // Unchanged metadata with forceBumpThumb=true still bumps updatedKeys for file_saved_work_ids
  const same = mergeTargetedClusterCreators(merged.items, 'pixiv', [incoming[0]] as never, true)
  assert.equal(same.changed, false)
  assert.deepEqual(same.updatedKeys, ['pixiv:1'])
})

test('mergeHeadClusterCreators prepends new creators without duplicates', () => {
  const current = [makeCreator('pixiv', 1), makeCreator('pixiv', 2)]
  const head = [makeCreator('pixiv', 3), makeCreator('pixiv', 1)]
  const res = mergeHeadClusterCreators(current as never, head as never)
  assert.equal(res.changed, true)
  assert.deepEqual(res.items.map((x) => x.id), [3, 1, 2])
})

test('library_delta debounces, batches targeted GET, updates in-place, and bumps only affected cluster cb version', async () => {
  resetFolderClusterGallerySession()
  const initial = [makeCreator('pixiv', 10), makeCreator('pixiv', 20), makeCreator('pixiv', 30)]
  mockGalleryHandler = async () => ({ items: initial, total: 3, offset: 0, limit: 48 })
  const apiGetCalls: string[] = []
  mockApiGetHandler = async (url) => {
    apiGetCalls.push(url)
    return {
      items: [makeCreator('pixiv', 10, { work_count: 7 }), makeCreator('pixiv', 20, { work_count: 8, folder_role: 'target_list', folder_role_label: '同步目标' })],
      total: 2, targeted: true }
  }

  const a = createInstance()
  a.inst.ensureInitialLoaded()
  await flushMicrotasks()
  const v30Before = a.inst.getClusterThumbVersion('pixiv:30')
  const v10Before = a.inst.getClusterThumbVersion('pixiv:10')

  bus.emitLibraryDelta({ source: 'pixiv', creator_ids: [10], work_ids: [100], file_saved_work_ids: [] })
  bus.emitLibraryDelta({ source: 'pixiv', creator_ids: [10, 20], work_ids: [101], file_saved_work_ids: [101] })
  await waitMs(280)

  assert.equal(apiGetCalls.length, 1)
  assert.match(apiGetCalls[0], /^\/api\/gallery\?/)
  assert.match(apiGetCalls[0], /source=pixiv/)
  assert.match(apiGetCalls[0], /creator_ids=10%2C20|creator_ids=10,20/)
  assert.match(apiGetCalls[0], /preview_limit=6/)
  assert.equal(a.inst.items.value[0].work_count, 7)
  assert.equal(a.inst.items.value[1].work_count, 8)
  assert.equal(a.inst.items.value[1].folder_role_label, '同步目标')
  assert.ok(a.inst.getClusterThumbVersion('pixiv:10') > v10Before)
  assert.equal(a.inst.getClusterThumbVersion('pixiv:30'), v30Before)
  a.unmount()
})

test('unknown creator_ids in library_delta trigger throttled single-page head merge', async () => {
  resetFolderClusterGallerySession()
  const calls: Array<Record<string, unknown>> = []
  mockGalleryHandler = async (params) => {
    calls.push(params)
    if (calls.length === 1) {
      return { items: [makeCreator('pixiv', 1)], total: 1, offset: 0, limit: 48 }
    }
    return { items: [makeCreator('pixiv', 99), makeCreator('pixiv', 1)], total: 2, offset: 0, limit: 48 }
  }
  mockApiGetHandler = async () => ({ items: [], total: 0, targeted: true })

  const a = createInstance()
  a.inst.setSortBy('updated_desc')
  await flushMicrotasks()
  assert.equal(calls.length, 1)

  bus.emitLibraryDelta({ source: 'pixiv', creator_ids: [99], work_ids: [990], file_saved_work_ids: [] })
  await waitMs(280)
  assert.equal(calls.length, 2)
  assert.deepEqual(a.inst.items.value.map((x) => x.id), [99, 1])

  // Immediate second unknown creator is throttled within 1500ms
  bus.emitLibraryDelta({ source: 'pixiv', creator_ids: [100], work_ids: [1000], file_saved_work_ids: [] })
  await waitMs(280)
  assert.equal(calls.length, 2)
  a.unmount()
})

test('hydrates persisted source and legacy updated_desc sort without calling onPersistPrefs', async () => {
  resetFolderClusterGallerySession()
  const persistCalls: Array<{ source?: string; sortBy?: string }> = []
  const galleryCalls: Array<Record<string, unknown>> = []
  mockGalleryHandler = async (params) => {
    galleryCalls.push(params)
    return { items: [makeCreator('pixiv', 1)], total: 1, offset: 0, limit: 48 }
  }

  const a = createInstance({ initialSource: makeRef('pixiv'), initialSortBy: makeRef('updated_desc'),
    onPersistPrefs: (patch) => persistCalls.push(patch) })
  assert.equal(a.inst.selectedSource.value, 'pixiv')
  assert.equal(a.inst.sortBy.value, 'crawled_desc')
  a.inst.ensureInitialLoaded()
  await flushMicrotasks()

  assert.equal(persistCalls.length, 0)
  assert.equal(galleryCalls[0]?.source, 'pixiv')
  assert.equal(galleryCalls[0]?.sort_by, 'crawled_desc')
  a.unmount()
})

test('setSource and setSortBy persist preferences only on explicit user actions', async () => {
  resetFolderClusterGallerySession()
  const persistCalls: Array<{ source?: string; sortBy?: string }> = []
  mockGalleryHandler = async () => ({ items: [], total: 0, offset: 0, limit: 48 })

  const a = createInstance({ initialSource: makeRef(''), initialSortBy: makeRef('works_desc'),
    onPersistPrefs: (patch) => persistCalls.push(patch) })
  a.inst.setSource('twitter')
  a.inst.setSortBy('published_desc')
  await flushMicrotasks()

  assert.deepEqual(persistCalls, [{ source: 'twitter' }, { sortBy: 'published_desc' }])
  a.unmount()
})

test('empty siteTabs keeps persisted source; non-empty siteTabs missing source falls back in-memory without persisting', async () => {
  resetFolderClusterGallerySession()
  const persistCalls: Array<{ source?: string; sortBy?: string }> = []
  const creatorsTree = makeRef<Record<string, TestCreator[]>>({})
  mockGalleryHandler = async () => ({ items: [], total: 0, offset: 0, limit: 48 })

  const a = createInstance({ creatorsTree, initialSource: makeRef('pixiv'), initialSortBy: makeRef('works_desc'),
    onPersistPrefs: (patch) => persistCalls.push(patch) })
  flushWatchers()
  assert.equal(a.inst.selectedSource.value, 'pixiv')
  assert.equal(persistCalls.length, 0)

  creatorsTree.value = { twitter: [makeCreator('twitter', 1)] }
  flushWatchers()
  await flushMicrotasks()
  assert.equal(a.inst.selectedSource.value, '')
  assert.equal(persistCalls.length, 0)
  a.unmount()
})

test('persisted source missing from already-loaded non-empty siteTabs falls back to all immediately on mount without persisting', async () => {
  resetFolderClusterGallerySession()
  const persistCalls: Array<{ source?: string; sortBy?: string }> = []
  const galleryCalls: Array<Record<string, unknown>> = []
  const plugins = makeRef([
    { id: 'site_a', source: 'site_a', manifest: { name: 'Site A', short_name: 'A' } },
    { id: 'site_b', source: 'site_b', manifest: { name: 'Site B', short_name: 'B' } },
    { id: 'site_c', source: 'site_c', manifest: { name: 'Site C', short_name: 'C' } },
  ])
  const creatorsTree = makeRef<Record<string, TestCreator[]>>({
    site_b: [makeCreator('site_b', 1)],
    site_c: [makeCreator('site_c', 2)],
  })
  mockGalleryHandler = async (params) => {
    galleryCalls.push(params)
    return { items: [makeCreator('site_b', 1), makeCreator('site_c', 2)], total: 2, offset: 0, limit: 48 }
  }

  const a = createInstance({ plugins, creatorsTree, initialSource: makeRef('site_a'),
    initialSortBy: makeRef('works_desc'), onPersistPrefs: (patch) => persistCalls.push(patch) })
  assert.equal(a.inst.selectedSource.value, '')
  a.inst.ensureInitialLoaded()
  await flushMicrotasks()

  assert.equal(galleryCalls.length, 1)
  assert.equal(galleryCalls[0]?.source, undefined)
  assert.equal(a.inst.items.value.length, 2)
  assert.equal(persistCalls.length, 0)
  a.unmount()
})

test('stale sessionSnapshot for empty source is discarded when remounting with non-empty siteTabs missing that source', async () => {
  resetFolderClusterGallerySession()
  const persistCalls: Array<{ source?: string; sortBy?: string }> = []
  const galleryCalls: Array<Record<string, unknown>> = []
  const creatorsTree = makeRef<Record<string, TestCreator[]>>({
    site_a: [makeCreator('site_a', 10)],
    site_b: [makeCreator('site_b', 1)],
  })
  mockGalleryHandler = async (params) => {
    galleryCalls.push(params)
    return { items: params.source === 'site_a' ? [makeCreator('site_a', 10)] : [makeCreator('site_b', 1)],
      total: 1, offset: 0, limit: 48 }
  }

  const a = createInstance({ creatorsTree, initialSource: makeRef('site_a'),
    initialSortBy: makeRef('works_desc'), onPersistPrefs: (patch) => persistCalls.push(patch) })
  a.inst.ensureInitialLoaded()
  await flushMicrotasks()
  a.inst.loadMoreIfNeeded(320, 800)
  assert.equal(a.inst.selectedSource.value, 'site_a')
  a.unmount()

  // Simulate source becoming empty (only remaining site is site_b) before remount
  creatorsTree.value = { site_b: [makeCreator('site_b', 1)] }
  const b = createInstance({ creatorsTree, initialSource: makeRef('site_a'),
    initialSortBy: makeRef('works_desc'), onPersistPrefs: (patch) => persistCalls.push(patch) })
  assert.equal(b.inst.selectedSource.value, '')
  assert.equal(b.inst.items.value.length, 0)
  assert.equal(b.inst.scrollTop.value, 0)
  b.inst.ensureInitialLoaded()
  await flushMicrotasks()

  assert.equal(galleryCalls[galleryCalls.length - 1]?.source, undefined)
  assert.equal(b.inst.items.value[0]?.source, 'site_b')
  assert.equal(persistCalls.length, 0)
  b.unmount()
})

test('HTTP 404 on persisted source falls back in-memory to all, retries once, and does not persist', async () => {
  resetFolderClusterGallerySession()
  const persistCalls: Array<{ source?: string; sortBy?: string }> = []
  const galleryCalls: Array<Record<string, unknown>> = []
  mockGalleryHandler = async (params) => {
    galleryCalls.push(params)
    if (params.source === 'gone') {
      throw Object.assign(new Error('未知数据源: gone'), { status: 404 })
    }
    return { items: [makeCreator('twitter', 7)], total: 1, offset: 0, limit: 48 }
  }

  const a = createInstance({ initialSource: makeRef('gone'), initialSortBy: makeRef('published_desc'),
    onPersistPrefs: (patch) => persistCalls.push(patch) })
  a.inst.ensureInitialLoaded()
  await flushMicrotasks()

  assert.equal(a.inst.selectedSource.value, '')
  assert.equal(galleryCalls.length, 2)
  assert.equal(galleryCalls[0]?.source, 'gone')
  assert.equal(galleryCalls[1]?.source, undefined)
  assert.equal(a.inst.items.value.length, 1)
  assert.equal(a.inst.errorMessage.value, '')
  assert.equal(persistCalls.length, 0)
  a.unmount()
})

test('resetFolderClusterGallerySession clears items and scrollTop while preserving selectedSource and sortBy', async () => {
  resetFolderClusterGallerySession()
  const galleryCalls: Array<Record<string, unknown>> = []
  mockGalleryHandler = async (params) => {
    galleryCalls.push(params)
    return { items: [makeCreator('pixiv', 1)], total: 1, offset: 0, limit: 48 }
  }

  const a = createInstance({ initialSource: makeRef('pixiv'), initialSortBy: makeRef('published_desc') })
  a.inst.ensureInitialLoaded()
  await flushMicrotasks()
  a.inst.loadMoreIfNeeded(420, 800)
  assert.equal(a.inst.items.value.length, 1)
  assert.equal(a.inst.scrollTop.value, 420)

  resetFolderClusterGallerySession()
  assert.equal(a.inst.items.value.length, 0)
  assert.equal(a.inst.scrollTop.value, 0)
  assert.equal(a.inst.selectedSource.value, 'pixiv')
  assert.equal(a.inst.sortBy.value, 'published_desc')

  a.inst.reload()
  await flushMicrotasks()
  assert.equal(galleryCalls[galleryCalls.length - 1]?.source, 'pixiv')
  assert.equal(galleryCalls[galleryCalls.length - 1]?.sort_by, 'published_desc')
  assert.equal(a.inst.items.value.length, 1)
  a.unmount()
})

test('forwards reactive wideCanvas option into layoutFolderClusters defaulting to false', () => {
  resetFolderClusterGallerySession()
  layoutOptionsLog.length = 0

  const omitted = createInstance({})
  void omitted.inst.layout.value
  assert.equal(layoutOptionsLog[layoutOptionsLog.length - 1]?.wideCanvas, false)
  omitted.unmount()

  const wideCanvas = makeRef(false)
  const reactive = createInstance({ wideCanvas })
  void reactive.inst.layout.value
  assert.equal(layoutOptionsLog[layoutOptionsLog.length - 1]?.wideCanvas, false)

  wideCanvas.value = true
  void reactive.inst.layout.value
  assert.equal(layoutOptionsLog[layoutOptionsLog.length - 1]?.wideCanvas, true)
  reactive.unmount()
})

test('resolveFolderSortFromGallerySort maps published_desc and crawled_desc (including legacy updated_desc) only', () => {
  assert.equal(resolveFolderSortFromGallerySort('published_desc'), 'published_desc')
  assert.equal(resolveFolderSortFromGallerySort('crawled_desc'), 'crawled_desc')
  assert.equal(resolveFolderSortFromGallerySort('updated_desc'), 'crawled_desc')
  assert.equal(resolveFolderSortFromGallerySort('works_desc'), null)
  assert.equal(resolveFolderSortFromGallerySort('name_asc'), null)
  assert.equal(resolveFolderSortFromGallerySort(''), null)
  assert.equal(resolveFolderSortFromGallerySort(null), null)
  assert.equal(resolveFolderSortFromGallerySort('unknown'), null)
})
