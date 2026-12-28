// @role: 居中有机紧密聚簇矩形装箱的碰撞检测、锚点贴合与向心收紧纯函数内核

export interface ClusterCardSpec {
  aspect: number
  weight: number
  preferredItemKey?: string
}

export interface ClusterPlacedRect {
  x: number
  y: number
  width: number
  height: number
  aspect: number
  preferredItemKey?: string
}

export interface ClusterBounds {
  minX: number
  minY: number
  maxX: number
  maxY: number
  width: number
  height: number
}

export interface ClusterSafeBox {
  left: number
  top: number
  right: number
  bottom: number
  width: number
  height: number
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value))
}

function computeOverlapLen(a0: number, a1: number, b0: number, b1: number): number {
  const start = a0 > b0 ? a0 : b0
  const end = a1 < b1 ? a1 : b1
  return end > start ? end - start : 0
}

export function overlapsWithGap(
  x: number,
  y: number,
  w: number,
  h: number,
  placed: ReadonlyArray<ClusterPlacedRect>,
  gapX: number,
  gapY: number,
): boolean {
  const right = x + w
  const bottom = y + h
  for (let i = 0; i < placed.length; i++) {
    const p = placed[i]
    const separatedX = right + gapX <= p.x || p.x + p.width + gapX <= x
    const separatedY = bottom + gapY <= p.y || p.y + p.height + gapY <= y
    if (!separatedX && !separatedY) return true
  }
  return false
}

export function measureClusterBounds(rects: ReadonlyArray<ClusterPlacedRect>): ClusterBounds {
  if (rects.length === 0) {
    return { minX: 0, minY: 0, maxX: 0, maxY: 0, width: 0, height: 0 }
  }
  let minX = rects[0].x
  let minY = rects[0].y
  let maxX = rects[0].x + rects[0].width
  let maxY = rects[0].y + rects[0].height
  for (let i = 1; i < rects.length; i++) {
    const r = rects[i]
    if (r.x < minX) minX = r.x
    if (r.y < minY) minY = r.y
    if (r.x + r.width > maxX) maxX = r.x + r.width
    if (r.y + r.height > maxY) maxY = r.y + r.height
  }
  return { minX, minY, maxX, maxY, width: maxX - minX, height: maxY - minY }
}

export function measureContact(
  x: number,
  y: number,
  w: number,
  h: number,
  placed: ReadonlyArray<ClusterPlacedRect>,
  gapX: number,
  gapY: number,
): { contactLength: number; sidesTouched: number } {
  const right = x + w
  const bottom = y + h
  let contactLength = 0
  let sidesMask = 0
  const tol = 1

  for (let i = 0; i < placed.length; i++) {
    const p = placed[i]
    const pRight = p.x + p.width
    const pBottom = p.y + p.height
    if (Math.abs(x - (pRight + gapX)) <= tol) {
      const len = computeOverlapLen(y, bottom, p.y, pBottom)
      if (len > 0) { contactLength += len; sidesMask |= 1 }
    } else if (Math.abs(p.x - (right + gapX)) <= tol) {
      const len = computeOverlapLen(y, bottom, p.y, pBottom)
      if (len > 0) { contactLength += len; sidesMask |= 2 }
    }
    if (Math.abs(y - (pBottom + gapY)) <= tol) {
      const len = computeOverlapLen(x, right, p.x, pRight)
      if (len > 0) { contactLength += len; sidesMask |= 4 }
    } else if (Math.abs(p.y - (bottom + gapY)) <= tol) {
      const len = computeOverlapLen(x, right, p.x, pRight)
      if (len > 0) { contactLength += len; sidesMask |= 8 }
    }
  }

  let sidesTouched = 0
  if (sidesMask & 1) sidesTouched++
  if (sidesMask & 2) sidesTouched++
  if (sidesMask & 4) sidesTouched++
  if (sidesMask & 8) sidesTouched++
  return { contactLength, sidesTouched }
}

/** 轻量向心收紧 pass：逐块尝试朝聚簇中心紧贴最近邻居，消除微小空隙 */
function compactClusterTowardCenter(
  rects: ClusterPlacedRect[],
  gapX: number,
  gapY: number,
): ClusterPlacedRect[] {
  if (rects.length < 3) return rects
  const bounds = measureClusterBounds(rects)
  const centerX = (bounds.minX + bounds.maxX) / 2
  const centerY = (bounds.minY + bounds.maxY) / 2

  const order = rects
    .map((r, i) => ({
      i,
      dist: Math.hypot(r.x + r.width / 2 - centerX, r.y + r.height / 2 - centerY),
    }))
    .sort((a, b) => b.dist - a.dist)

  for (let k = 0; k < order.length; k++) {
    const idx = order[k].i
    const rect = rects[idx]
    const others = rects.filter((_, j) => j !== idx)
    const rcx = rect.x + rect.width / 2
    const rcy = rect.y + rect.height / 2
    let bestX = rect.x
    let bestY = rect.y
    let bestDist = Math.hypot(rcx - centerX, rcy - centerY)
    let bestContact = measureContact(rect.x, rect.y, rect.width, rect.height, others, gapX, gapY).contactLength

    const tryShift = (nx: number, ny: number) => {
      if (nx === rect.x && ny === rect.y) return
      if (overlapsWithGap(nx, ny, rect.width, rect.height, others, gapX, gapY)) return
      const contact = measureContact(nx, ny, rect.width, rect.height, others, gapX, gapY).contactLength
      if (contact <= 0) return
      const dist = Math.hypot(nx + rect.width / 2 - centerX, ny + rect.height / 2 - centerY)
      if (dist + 0.5 < bestDist && contact >= bestContact * 0.92) {
        bestX = nx; bestY = ny; bestDist = dist; bestContact = contact
      }
    }

    if (rcx > centerX + 1) {
      let targetX = Math.round(centerX - rect.width / 2)
      for (let j = 0; j < others.length; j++) {
        const o = others[j]
        if (computeOverlapLen(rect.y, rect.y + rect.height, o.y - gapY + 1, o.y + o.height + gapY - 1) <= 0) continue
        const stop = o.x + o.width + gapX
        if (stop <= rect.x && stop > targetX) targetX = stop
      }
      if (targetX < rect.x) tryShift(targetX, rect.y)
    } else if (rcx < centerX - 1) {
      let targetX = Math.round(centerX - rect.width / 2)
      for (let j = 0; j < others.length; j++) {
        const o = others[j]
        if (computeOverlapLen(rect.y, rect.y + rect.height, o.y - gapY + 1, o.y + o.height + gapY - 1) <= 0) continue
        const stop = o.x - gapX - rect.width
        if (stop >= rect.x && stop < targetX) targetX = stop
      }
      if (targetX > rect.x) tryShift(targetX, rect.y)
    }

    if (rcy > centerY + 1) {
      let targetY = Math.round(centerY - rect.height / 2)
      for (let j = 0; j < others.length; j++) {
        const o = others[j]
        if (computeOverlapLen(rect.x, rect.x + rect.width, o.x - gapX + 1, o.x + o.width + gapX - 1) <= 0) continue
        const stop = o.y + o.height + gapY
        if (stop <= rect.y && stop > targetY) targetY = stop
      }
      if (targetY < rect.y) tryShift(rect.x, targetY)
    } else if (rcy < centerY - 1) {
      let targetY = Math.round(centerY - rect.height / 2)
      for (let j = 0; j < others.length; j++) {
        const o = others[j]
        if (computeOverlapLen(rect.x, rect.x + rect.width, o.x - gapX + 1, o.x + o.width + gapX - 1) <= 0) continue
        const stop = o.y - gapY - rect.height
        if (stop >= rect.y && stop < targetY) targetY = stop
      }
      if (targetY > rect.y) tryShift(rect.x, targetY)
    }

    rect.x = bestX
    rect.y = bestY
  }

  return rects
}

/** 围绕中心种子卡片进行单次碰撞感知贴边聚簇装箱 */
export function packClusterOnce(
  specs: ReadonlyArray<ClusterCardSpec>,
  unitArea: number,
  gapX: number,
  gapY: number,
  targetAspect: number,
  minDimX: number,
  minDimY: number,
  rng: () => number,
): ClusterPlacedRect[] {
  const placed: ClusterPlacedRect[] = []
  if (specs.length === 0) return placed
  const safeTargetAspect = clamp(targetAspect, 0.82, 1.32)
  const sqrtTarget = Math.sqrt(safeTargetAspect)

  for (let i = 0; i < specs.length; i++) {
    const spec = specs[i]
    const cardArea = Math.max(minDimX * minDimY, unitArea * spec.weight)
    const w = Math.max(minDimX, Math.round(Math.sqrt(cardArea * spec.aspect)))
    const h = Math.max(minDimY, Math.round(w / spec.aspect))

    if (i === 0) {
      placed.push({
        x: -Math.round(w / 2),
        y: -Math.round(h / 2),
        width: w,
        height: h,
        aspect: w / Math.max(1, h),
        preferredItemKey: spec.preferredItemKey,
      })
      continue
    }

    const curBounds = measureClusterBounds(placed)
    const curArea = Math.max(1, curBounds.width * curBounds.height)
    const curAspect = curBounds.width / Math.max(1, curBounds.height)
    const curAspectLogErr = Math.abs(Math.log(curAspect / safeTargetAspect))
    const centerX = (curBounds.minX + curBounds.maxX) / 2
    const centerY = (curBounds.minY + curBounds.maxY) / 2
    const seen = new Set<string>()
    const candidates: Array<{ x: number; y: number }> = []
    const push = (cx: number, cy: number) => {
      const ix = Math.round(cx)
      const iy = Math.round(cy)
      const key = `${ix},${iy}`
      if (!seen.has(key)) { seen.add(key); candidates.push({ x: ix, y: iy }) }
    }

    for (let j = 0; j < placed.length; j++) {
      const p = placed[j]
      const rx = p.x + p.width + gapX
      const lx = p.x - gapX - w
      const by = p.y + p.height + gapY
      const ay = p.y - gapY - h
      push(rx, p.y); push(rx, p.y + p.height - h); push(rx, p.y + (p.height - h) / 2)
      push(lx, p.y); push(lx, p.y + p.height - h); push(lx, p.y + (p.height - h) / 2)
      push(p.x, by); push(p.x + p.width - w, by); push(p.x + (p.width - w) / 2, by)
      push(p.x, ay); push(p.x + p.width - w, ay); push(p.x + (p.width - w) / 2, ay)
    }

    let bestX = 0
    let bestY = 0
    let bestScore = Number.POSITIVE_INFINITY
    const selfArea = Math.max(1, w * h)
    const perimeter = Math.max(1, 2 * (w + h))
    // 各向同性参考尺度（仅按目标比例缩放，不随当前已偏移的外接框拉长而失真，避免单行/单列正反馈）
    const radialNormBase = Math.max(1, Math.sqrt(curArea) * 0.5)

    for (let c = 0; c < candidates.length; c++) {
      const cand = candidates[c]
      if (overlapsWithGap(cand.x, cand.y, w, h, placed, gapX, gapY)) continue
      const { contactLength, sidesTouched } = measureContact(cand.x, cand.y, w, h, placed, gapX, gapY)
      if (contactLength <= 0) continue

      const nextW = Math.max(1, Math.max(curBounds.maxX, cand.x + w) - Math.min(curBounds.minX, cand.x))
      const nextH = Math.max(1, Math.max(curBounds.maxY, cand.y + h) - Math.min(curBounds.minY, cand.y))
      const expands = nextW > curBounds.width || nextH > curBounds.height
      // 封顶扩张代价：防止在已有 N 张的宽行下方开启第 2 行时承受 O(N) 惩罚而被逼成单排，同时保留凹槽 0 代价优势
      const expandPenalty = expands ? Math.min(2.4, (nextW * nextH - curArea) / selfArea) * 1.15 : 0
      const dx = (cand.x + w / 2 - centerX) / (radialNormBase * sqrtTarget)
      const dy = ((cand.y + h / 2 - centerY) / radialNormBase) * sqrtTarget
      const distNorm = Math.hypot(dx, dy)
      const nextAspect = nextW / nextH
      const aspectLogErr = Math.abs(Math.log(nextAspect / safeTargetAspect))
      const aspectPenalty =
        aspectLogErr * 2.2 +
        aspectLogErr * aspectLogErr * 3.8 +
        (aspectLogErr - curAspectLogErr) * 2.4
      const contactRatio = contactLength / perimeter
      const pocketBonus = Math.min(sidesTouched, 3) * 0.45
      const score =
        expandPenalty +
        distNorm * 0.92 +
        aspectPenalty -
        contactRatio * 2.2 -
        pocketBonus +
        rng() * 0.03

      if (score < bestScore) { bestScore = score; bestX = cand.x; bestY = cand.y }
    }

    if (!Number.isFinite(bestScore)) {
      if (curBounds.width / Math.max(1, curBounds.height) > safeTargetAspect) {
        bestX = Math.round(centerX - w / 2)
        bestY = curBounds.maxY + gapY
      } else {
        bestX = curBounds.maxX + gapX
        bestY = Math.round(centerY - h / 2)
      }
    }

    placed.push({
      x: bestX,
      y: bestY,
      width: w,
      height: h,
      aspect: w / Math.max(1, h),
      preferredItemKey: spec.preferredItemKey,
    })
  }

  return compactClusterTowardCenter(placed, gapX, gapY)
}

/** 极小容器保底：安全缩放并按容器比例均衡行列平铺在 safeBox 内，保证零越界、零负尺寸、零重叠 */
export function buildTinyFallbackCluster(
  specs: ReadonlyArray<ClusterCardSpec>,
  safeBox: ClusterSafeBox,
  gapX: number,
  gapY = gapX,
): ClusterPlacedRect[] {
  const count = Math.max(1, specs.length)
  const usableW = Math.max(1, safeBox.width)
  const usableH = Math.max(1, safeBox.height)
  const targetRatio = clamp(usableW / usableH, 0.5, 1.8)
  const idealCols = Math.round(Math.sqrt(count * targetRatio))
  const cols = clamp(idealCols, 1, Math.min(count, usableW))
  const rows = Math.ceil(count / cols)
  const safeGapX = Math.min(gapX, Math.max(0, Math.floor((usableW - cols) / Math.max(1, cols - 1))))
  const safeGapY = Math.min(gapY, Math.max(0, Math.floor((usableH - rows) / Math.max(1, rows - 1))))
  const cellW = Math.max(1, Math.floor((usableW - safeGapX * (cols - 1)) / cols))
  const cellH = Math.max(1, Math.floor((usableH - safeGapY * (rows - 1)) / rows))
  const out: ClusterPlacedRect[] = []
  for (let i = 0; i < count; i++) {
    const col = i % cols
    const row = Math.floor(i / cols)
    const spec = specs[i]
    const w = Math.max(1, Math.min(cellW, Math.round(cellH * spec.aspect)))
    const h = Math.max(1, Math.min(cellH, Math.round(w / spec.aspect)))
    out.push({
      x: safeBox.left + col * (cellW + safeGapX) + Math.floor((cellW - w) / 2),
      y: safeBox.top + row * (cellH + safeGapY) + Math.floor((cellH - h) / 2),
      width: w,
      height: h,
      aspect: w / Math.max(1, h),
      preferredItemKey: spec.preferredItemKey,
    })
  }
  return out
}
