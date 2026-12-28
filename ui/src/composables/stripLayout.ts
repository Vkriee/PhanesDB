// @role: 条漫纯函数：前缀和、二分、飞行判定、加载调度
// 条漫纯函数：占位盒前缀和、二分定位、滚动速度判定、加载优先级（无 Vue 依赖，可由 node 直接自检）

export type StripMediaType = 'image' | 'video' | 'gif'

export interface StripPageMeta {
  width: number
  height: number
  type: StripMediaType
}

/** 无宽高元数据时的兜底比例（高/宽），漫画竖页典型值 */
export const FALLBACK_RATIO = 1.42

/** 由页元数据解析高/宽比例；缺失宽高的页使用已知比例中位数兜底 */
export function resolveRatios(pages: ReadonlyArray<StripPageMeta>): number[] {
  const known: number[] = []
  for (const p of pages) {
    if (p.width > 0 && p.height > 0) known.push(p.height / p.width)
  }
  let fallback = FALLBACK_RATIO
  if (known.length > 0) {
    const sorted = [...known].sort((a, b) => a - b)
    fallback = sorted[Math.floor(sorted.length / 2)]
  }
  return pages.map((p) => (p.width > 0 && p.height > 0 ? p.height / p.width : fallback))
}

/** offsets[i] = 第 i 页顶部 y；offsets[n] = 总高度。O(n) */
export function buildOffsets(ratios: ReadonlyArray<number>, width: number): Float64Array {
  const out = new Float64Array(ratios.length + 1)
  let acc = 0
  for (let i = 0; i < ratios.length; i++) {
    out[i] = acc
    acc += Math.max(1, Math.round(width * ratios[i]))
  }
  out[ratios.length] = acc
  return out
}

/** 二分：返回满足 offsets[i] <= y 的最大页下标（夹在 [0, n-1]） */
export function findPageAt(offsets: Float64Array, y: number): number {
  const n = offsets.length - 1
  if (n <= 0) return 0
  let lo = 0
  let hi = n - 1
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1
    if (offsets[mid] <= y) lo = mid
    else hi = mid - 1
  }
  return lo
}

/** 在 [top, bottom] 内与视口相交的页下标闭区间；无页时返回 null */
export function pagesInRange(offsets: Float64Array, top: number, bottom: number): [number, number] | null {
  const n = offsets.length - 1
  if (n <= 0) return null
  if (top >= offsets[n] || bottom < 0) return null
  const first = findPageAt(offsets, Math.max(0, top))
  const last = Math.max(first, findPageAt(offsets, Math.max(0, bottom)))
  return [first, last]
}

/** 飞行态：最近窗口内位移折算到 100ms 后超过 1.5 个视口高 */
export function isFlying(deltaPx: number, dtMs: number, viewportH: number): boolean {
  if (dtMs < 8 || viewportH <= 0) return false
  return (Math.abs(deltaPx) / dtMs) * 100 > viewportH * 1.5
}

/** 按「页中心到视口中心距离」升序排列候选页 */
export function sortByDistance(
  candidates: ReadonlyArray<number>,
  offsets: Float64Array,
  viewportCenter: number,
): number[] {
  const dist = (i: number) => Math.abs((offsets[i] + offsets[i + 1]) / 2 - viewportCenter)
  return [...candidates].sort((a, b) => dist(a) - dist(b))
}

export interface LoadPlan {
  grant: number[]
  revoke: number[]
}

/**
 * 加载调度：窗口内未完成的页按距离入队；在途（已授权未完成）且已离开窗口者撤销；
 * 同时在途不超过 maxInflight，视口内页优先于预取页。
 */
export function planLoads(args: {
  windowPages: ReadonlyArray<number>
  visiblePages: ReadonlySet<number>
  granted: ReadonlySet<number>
  done: ReadonlySet<number>
  offsets: Float64Array
  viewportCenter: number
  maxInflight: number
}): LoadPlan {
  const win = new Set(args.windowPages)
  const revoke: number[] = []
  let inflight = 0
  for (const i of args.granted) {
    if (args.done.has(i)) continue
    if (!win.has(i)) revoke.push(i)
    else inflight++
  }
  // 已完成页始终保留在 granted 中；任何不在 granted 内的窗口页都允许重新授权，杜绝 done && !granted 永久空白
  const waiting = args.windowPages.filter((i) => !args.granted.has(i))
  const sorted = sortByDistance(waiting, args.offsets, args.viewportCenter)
  const vis = sorted.filter((i) => args.visiblePages.has(i))
  const pre = sorted.filter((i) => !args.visiblePages.has(i))
  const grant: number[] = []
  for (const i of [...vis, ...pre]) {
    if (inflight >= args.maxInflight) break
    grant.push(i)
    inflight++
  }
  return { grant, revoke }
}
