// @role: 沉浸空间文件夹聚簇单测共享几何断言辅助函数
import assert from 'node:assert/strict'
import type { PlacedFolderCluster } from '../folderClusterLayoutCore.ts'

export interface RectBox { x: number; y: number; width: number; height: number }

export function clusterTileRects(c: PlacedFolderCluster): RectBox[] {
  if (c.tiles.length === 0) {
    return [{ x: c.x, y: c.y + c.mediaOffsetY, width: c.mediaWidth, height: c.mediaHeight }]
  }
  return c.tiles.map((t) => ({ x: c.x + t.x, y: c.y + c.mediaOffsetY + t.y, width: t.width, height: t.height }))
}

export function assertBoxesSeparated(boxes: ReadonlyArray<RectBox>, gapX: number, gapY: number, label: string): void {
  for (let i = 0; i < boxes.length; i++) {
    const a = boxes[i]
    assert.ok(a.width > 0 && a.height > 0, `${label}: box[${i}] must have positive size`)
    for (let j = i + 1; j < boxes.length; j++) {
      const b = boxes[j]
      const sepX = a.x + a.width + gapX <= b.x + 0.001 || b.x + b.width + gapX <= a.x + 0.001
      const sepY = a.y + a.height + gapY <= b.y + 0.001 || b.y + b.height + gapY <= a.y + 0.001
      assert.ok(sepX || sepY,
        `${label}: box[${i}] (${a.x},${a.y},${a.width}x${a.height}) overlaps box[${j}] (${b.x},${b.y},${b.width}x${b.height}) with gap (${gapX},${gapY})`)
    }
  }
}

export function assertTitleProtectedAgainstRect(title: RectBox, other: RectBox, gapX: number, gapY: number,
  titleTopClearance: number, msg: string): void {
  const sepX = title.x + title.width + gapX <= other.x + 0.001 || other.x + other.width + gapX <= title.x + 0.001
  if (sepX) return
  const otherAbove = other.y + other.height + titleTopClearance <= title.y + 0.001
  const otherBelow = title.y + title.height + gapY <= other.y + 0.001
  assert.ok(otherAbove || otherBelow, msg)
}

export function assertClusterSilhouettesSeparated(clusters: ReadonlyArray<PlacedFolderCluster>, containerWidth: number,
  interGapX: number, interGapY: number, titleTopClearance: number, label: string): void {
  assert.ok(titleTopClearance >= interGapY + 10,
    `${label}: titleTopClearance=${titleTopClearance} must be >= interGapY+10 (${interGapY + 10})`)
  const bridges = clusters.map((c) => ({
    x: c.x + c.titleOffsetX, y: c.y, width: c.titleWidth, height: c.mediaOffsetY + Math.min(8, c.mediaHeight),
  }))
  const tileGroups = clusters.map(clusterTileRects)

  for (let i = 0; i < clusters.length; i++) {
    const a = clusters[i]
    assert.ok(a.mediaWidth <= a.width + 0.001,
      `${label}: ${a.key} mediaWidth=${a.mediaWidth} exceeds width=${a.width}`)
    assert.ok(a.titleOffsetX >= 0 && a.titleWidth > 0 && a.titleOffsetX + a.titleWidth <= a.width + 0.001,
      `${label}: ${a.key} title ${a.titleOffsetX}+${a.titleWidth} > width ${a.width}`)
    assert.ok(a.x >= 0 && a.x + a.width <= containerWidth + 0.001,
      `${label}: ${a.key} x=${a.x},w=${a.width} overflows containerWidth=${containerWidth}`)
    if (a.tiles.length > 0) {
      for (let ti = 0; ti < a.tiles.length; ti++) {
        const t = a.tiles[ti]
        assert.ok(t.x >= 0 && t.y >= 0 && t.x + t.width <= a.mediaWidth + 0.001 && t.y + t.height <= a.mediaHeight + 0.001,
          `${label}: ${a.key}[${ti}] (${t.x},${t.y},${t.width}x${t.height}) escapes media ${a.mediaWidth}x${a.mediaHeight}`)
      }
      assertBoxesSeparated(a.tiles, 0, 0, `${label}: intra(${a.key})`)
    }

    for (let j = i + 1; j < clusters.length; j++) {
      const b = clusters[j]
      for (let ti = 0; ti < tileGroups[i].length; ti++) {
        const ta = tileGroups[i][ti]
        for (let tj = 0; tj < tileGroups[j].length; tj++) {
          const tb = tileGroups[j][tj]
          const sepX = ta.x + ta.width + interGapX <= tb.x + 0.001 || tb.x + tb.width + interGapX <= ta.x + 0.001
          const sepY = ta.y + ta.height + interGapY <= tb.y + 0.001 || tb.y + tb.height + interGapY <= ta.y + 0.001
          assert.ok(sepX || sepY, `${label}: tile ${a.key}[${ti}] overlaps ${b.key}[${tj}]`)
        }
        assertTitleProtectedAgainstRect(bridges[j], ta, interGapX, interGapY, titleTopClearance,
          `${label}: tile ${a.key}[${ti}] violates titleBridge of ${b.key}`)
      }
      for (let tj = 0; tj < tileGroups[j].length; tj++) {
        assertTitleProtectedAgainstRect(bridges[i], tileGroups[j][tj], interGapX, interGapY, titleTopClearance,
          `${label}: tile ${b.key}[${tj}] violates titleBridge of ${a.key}`)
      }
      const sepTitleX = bridges[i].x + bridges[i].width + interGapX <= bridges[j].x + 0.001
        || bridges[j].x + bridges[j].width + interGapX <= bridges[i].x + 0.001
      if (!sepTitleX) {
        const aAbove = bridges[i].y + bridges[i].height + titleTopClearance <= bridges[j].y + 0.001
        const bAbove = bridges[j].y + bridges[j].height + titleTopClearance <= bridges[i].y + 0.001
        assert.ok(aAbove || bAbove, `${label}: titleBridge ${a.key} vs ${b.key} violates titleTopClearance`)
      }
    }
  }
}
