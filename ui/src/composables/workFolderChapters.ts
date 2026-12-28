// @role: 图集/系列章节提取、页面与章节投影及比例尺分桶纯函数
import type {
  MediaFileItem,
  TimelineBucket,
  WorkChapterGroup,
  WorkDetail,
  WorkItem,
  WorkSeriesDetail,
} from '../types'

export type { WorkChapterGroup }

export type WorkFolderSortBy = 'page_asc' | 'page_desc'


interface RawChapterMeta {
  index?: number
  photo_id?: string
  title?: string
  dir_name?: string
  page_count?: number
  completed?: boolean
}

const CHAPTER_PREFIX_RE = /^(\d+)(?:[_\-\s]+(.*))?$/

function normalizeRelPath(raw?: string | null): string {
  return String(raw || '')
    .replace(/\\/g, '/')
    .replace(/^\/+|\/+$/g, '')
}

function parseChapterDirTitle(dirName: string): string {
  const clean = dirName.trim()
  const m = CHAPTER_PREFIX_RE.exec(clean)
  if (m) {
    const rest = (m[2] || '').trim()
    if (rest) return rest
  }
  return clean || '未命名章节'
}

function chapterNaturalOrder(dirName: string): [number, number, string] {
  const clean = dirName.trim()
  const m = CHAPTER_PREFIX_RE.exec(clean)
  if (m) {
    return [0, Number.parseInt(m[1], 10) || 0, clean.toLowerCase()]
  }
  return [1, 0, clean.toLowerCase()]
}

function compareChapterOrder(
  a: { metaIndex: number | null; dirName: string; firstMediaIndex: number },
  b: { metaIndex: number | null; dirName: string; firstMediaIndex: number },
): number {
  if (a.metaIndex !== null && b.metaIndex !== null && a.metaIndex !== b.metaIndex) {
    return a.metaIndex - b.metaIndex
  }
  const [aKind, aNum, aName] = chapterNaturalOrder(a.dirName)
  const [bKind, bNum, bName] = chapterNaturalOrder(b.dirName)
  if (aKind !== bKind) return aKind - bKind
  if (aNum !== bNum) return aNum - bNum
  if (aName !== bName) return aName.localeCompare(bName)
  return a.firstMediaIndex - b.firstMediaIndex
}

function extractChapterDirFromMedia(
  mf: MediaFileItem,
  creatorPrefixLower: string,
  creatorPrefixLen: number,
  galleryFolderLower: string,
): string {
  const norm = normalizeRelPath(mf.rel_path)
  if (!norm) return ''
  const parts = norm.split('/').filter(Boolean)
  if (parts.length < 3) return ''

  // 1. 优先依据 creator_folder_rel_path 剥离收藏夹前缀：
  //    单话：[workDir, file] (len=2)；多话：[workDir, chapterDir, file] (len>=3)
  if (creatorPrefixLower) {
    const normLower = norm.toLowerCase()
    if (normLower.startsWith(`${creatorPrefixLower}/`)) {
      const rest = norm.slice(creatorPrefixLen + 1).split('/').filter(Boolean)
      if (rest.length >= 3) {
        return rest.slice(1, -1).join('/')
      }
      return ''
    }
  }

  // 2. 次选依据 extra_metadata.gallery_folder 定位本子目录
  if (galleryFolderLower) {
    for (let i = 0; i < parts.length - 1; i++) {
      if (parts[i].toLowerCase() === galleryFolderLower) {
        if (i + 2 < parts.length) {
          return parts.slice(i + 1, -1).join('/')
        }
        return ''
      }
    }
  }

  // 3. 兜底按标准路径深度推断：fav/work/chapter/file (len>=4)
  if (parts.length >= 4) {
    return parts[parts.length - 2]
  }
  return ''
}

function parseRawChaptersMeta(detail: WorkDetail): RawChapterMeta[] {
  const raw = detail.extra_metadata?.chapters
  if (!Array.isArray(raw)) return []
  return raw.filter((item): item is RawChapterMeta => Boolean(item) && typeof item === 'object')
}

export function extractWorkChapters(detail: WorkDetail): WorkChapterGroup[] {
  const medias = Array.isArray(detail.media_files) ? detail.media_files : []
  if (medias.length === 0) return []

  const rawChapters = parseRawChaptersMeta(detail)
  const metaByDir = new Map<string, RawChapterMeta>()
  for (const ch of rawChapters) {
    const dname = String(ch.dir_name || '').trim()
    if (dname) {
      metaByDir.set(dname, ch)
      metaByDir.set(dname.toLowerCase(), ch)
    }
  }

  const creatorPrefix = normalizeRelPath(detail.creator_folder_rel_path)
  const creatorPrefixLower = creatorPrefix.toLowerCase()
  const galleryFolder = String(detail.extra_metadata?.gallery_folder || '').trim()
  const galleryFolderLower = galleryFolder.toLowerCase()

  const grouped = new Map<string, MediaFileItem[]>()
  const rootFiles: MediaFileItem[] = []
  let hasAnySubdir = false

  for (const mf of medias) {
    const chapterDir = extractChapterDirFromMedia(
      mf,
      creatorPrefixLower,
      creatorPrefix.length,
      galleryFolderLower,
    )
    if (chapterDir) {
      hasAnySubdir = true
      let bucket = grouped.get(chapterDir)
      if (!bucket) {
        bucket = []
        grouped.set(chapterDir, bucket)
      }
      bucket.push(mf)
    } else {
      rootFiles.push(mf)
    }
  }

  // 场景 A：rel_path 识别出 >= 2 个章节子目录（或 1 个子目录 + 散落根文件）
  if (hasAnySubdir) {
    const entries: Array<{
      dirName: string
      mediaFiles: MediaFileItem[]
      meta: RawChapterMeta | undefined
      metaIndex: number | null
      firstMediaIndex: number
    }> = []

    for (const [dirName, files] of grouped.entries()) {
      const meta = metaByDir.get(dirName) || metaByDir.get(dirName.toLowerCase())
      const parsedIdx = Number(meta?.index)
      entries.push({
        dirName,
        mediaFiles: files,
        meta,
        metaIndex: Number.isFinite(parsedIdx) && parsedIdx > 0 ? parsedIdx : null,
        firstMediaIndex: files[0]?.media_index ?? 0,
      })
    }

    entries.sort(compareChapterOrder)

    if (entries.length >= 2 && rootFiles.length > 0) {
      entries.push({
        dirName: '__root__',
        mediaFiles: rootFiles,
        meta: undefined,
        metaIndex: null,
        firstMediaIndex: rootFiles[0]?.media_index ?? Number.MAX_SAFE_INTEGER,
      })
    }

    if (entries.length < 2) return []

    return entries.map((entry, idx) => {
      let bytes = 0
      for (const mf of entry.mediaFiles) bytes += Number(mf.file_size || 0)
      const isRootFallback = entry.dirName === '__root__'
      const title = isRootFallback
        ? '未分话页面'
        : String(entry.meta?.title || '').trim() || parseChapterDirTitle(entry.dirName)
      return {
        key: entry.dirName,
        index: idx + 1,
        title,
        dirName: isRootFallback ? '' : entry.dirName,
        photoId: entry.meta?.photo_id ? String(entry.meta.photo_id) : undefined,
        pageCount: entry.mediaFiles.length,
        totalBytes: bytes,
        completed: typeof entry.meta?.completed === 'boolean' ? entry.meta.completed : undefined,
        coverMedia: entry.mediaFiles[0],
        mediaFiles: entry.mediaFiles,
      }
    })
  }

  // 场景 B：路径未分层但 extra_metadata.chapters 显式声明了 >= 2 话且页数总和与 media_files 严格匹配
  if (rawChapters.length >= 2) {
    const sortedMeta = [...rawChapters].sort((a, b) => Number(a.index || 0) - Number(b.index || 0))
    const counts = sortedMeta.map((c) => Number(c.page_count || 0))
    const totalExpected = counts.reduce((acc, n) => acc + (n > 0 ? n : 0), 0)
    if (counts.every((n) => n > 0) && totalExpected === medias.length) {
      const out: WorkChapterGroup[] = []
      let offset = 0
      for (let i = 0; i < sortedMeta.length; i++) {
        const ch = sortedMeta[i]
        const cnt = counts[i]
        const slice = medias.slice(offset, offset + cnt)
        offset += cnt
        if (slice.length === 0) continue
        let bytes = 0
        for (const mf of slice) bytes += Number(mf.file_size || 0)
        const dirName = String(ch.dir_name || '').trim()
        const key = dirName || (ch.photo_id ? `photo_${ch.photo_id}` : `chapter_${i + 1}`)
        const title = String(ch.title || '').trim() || (dirName ? parseChapterDirTitle(dirName) : `第${i + 1}话`)
        out.push({
          key,
          index: i + 1,
          title,
          dirName,
          photoId: ch.photo_id ? String(ch.photo_id) : undefined,
          pageCount: slice.length,
          totalBytes: bytes,
          completed: typeof ch.completed === 'boolean' ? ch.completed : undefined,
          coverMedia: slice[0],
          mediaFiles: slice,
        })
      }
      if (out.length >= 2) return out
    }
  }

  return []
}


export function seriesChapterAsDetail(base: WorkDetail, ch: WorkChapterGroup): WorkDetail {
  return {
    ...base,
    id: ch.workRowId ?? base.id,
    work_id: ch.workExternalId || base.work_id,
    title: ch.workTitle || base.title,
    source_url: ch.sourceUrl ?? base.source_url,
  }
}

function chapterPageTitle(ch: WorkChapterGroup, groupTitle: string): string {
  return ch.dirName ? `${ch.workTitle || groupTitle} · ${ch.title}` : ch.title || groupTitle
}

export function projectSeriesChapterPages(
  base: WorkDetail,
  ch: WorkChapterGroup,
  sortBy: WorkFolderSortBy,
  groupTitle: string,
): WorkItem[] {
  return projectMediaListToPageItems(
    seriesChapterAsDetail(base, ch),
    ch.mediaFiles,
    sortBy,
    chapterPageTitle(ch, groupTitle),
  )
}

export function seriesToChapterGroups(series: WorkSeriesDetail): WorkChapterGroup[] {
  const out: WorkChapterGroup[] = []
  for (const sc of series.chapters || []) {
    const medias = Array.isArray(sc.media_files) ? sc.media_files : []
    if (medias.length === 0) continue
    out.push({
      key: sc.key,
      index: out.length + 1,
      title: sc.title || `第 ${out.length + 1} 话`,
      dirName: String(sc.dir_name || ''),
      photoId: sc.photo_id ? String(sc.photo_id) : undefined,
      pageCount: medias.length,
      totalBytes: Number(sc.total_bytes || 0),
      completed: typeof sc.completed === 'boolean' ? sc.completed : undefined,
      coverMedia: sc.cover_media || medias[0],
      mediaFiles: medias,
      workRowId: sc.work_row_id,
      workExternalId: sc.work_id,
      memberIndex: sc.member_index,
      workTitle: sc.work_title,
      sourceUrl: sc.source_url,
      fullFolderPath: sc.full_folder_path,
    })
  }
  return out
}

export function projectMediaListToPageItems(
  detail: WorkDetail,
  medias: MediaFileItem[],
  sortBy: WorkFolderSortBy,
  titleOverride?: string,
): WorkItem[] {
  const ordered = sortBy === 'page_desc' ? [...medias].reverse() : medias
  const displayTitle = titleOverride || detail.title
  return ordered.map((mf) => ({
    id: detail.id,
    source: detail.source,
    work_id: detail.work_id,
    creator_id: detail.creator_id,
    title: displayTitle,
    content_text: detail.content_text,
    is_favorite: detail.is_favorite,
    favorited_at: detail.favorited_at,
    published_at: detail.published_at,
    crawled_at: detail.crawled_at,
    media_count: 1,
    has_video: mf.media_type === 'video' ? 1 : 0,
    has_audio: false,
    cover_rel_path: mf.rel_path,
    cover_type: mf.media_type,
    cover_width: mf.width || 1000,
    cover_height: mf.height || 1000,
    cover_duration_ms: mf.duration_ms || 0,
    tags: detail.tags || [],
    author_handle: detail.author_handle,
    author_name: detail.author_name,
    like_count: detail.like_count,
    retweet_count: detail.retweet_count,
    view_count: detail.view_count,
    creator_handle: detail.creator_handle,
    creator_name: detail.creator_display_name,
    media_index: mf.media_index,
  }))
}

export function projectChaptersToWorkItems(
  detail: WorkDetail,
  chapters: WorkChapterGroup[],
  sortBy: WorkFolderSortBy,
): { items: WorkItem[]; orderedChapters: WorkChapterGroup[] } {
  const orderedChapters = sortBy === 'page_desc' ? [...chapters].reverse() : chapters
  const items: WorkItem[] = orderedChapters.map((ch) => ({
    id: ch.workRowId ?? detail.id,
    source: detail.source,
    work_id: ch.workExternalId || detail.work_id,
    creator_id: detail.creator_id,
    title: ch.title,
    content_text: ch.workTitle || detail.title,
    is_favorite: detail.is_favorite,
    favorited_at: detail.favorited_at,
    published_at: detail.published_at,
    crawled_at: detail.crawled_at,
    media_count: ch.pageCount,
    has_video: ch.coverMedia.media_type === 'video' ? 1 : 0,
    has_audio: false,
    cover_rel_path: ch.coverMedia.rel_path,
    cover_type: ch.coverMedia.media_type,
    cover_width: ch.coverMedia.width || 1000,
    cover_height: ch.coverMedia.height || 1000,
    cover_duration_ms: ch.coverMedia.duration_ms || 0,
    tags: detail.tags || [],
    author_handle: detail.author_handle,
    author_name: detail.author_name,
    like_count: detail.like_count,
    retweet_count: detail.retweet_count,
    view_count: detail.view_count,
    creator_handle: detail.creator_handle,
    creator_name: detail.creator_display_name,
    media_index: ch.coverMedia.media_index,
  }))
  return { items, orderedChapters }
}

export function buildPageTimeline(total: number, desc: boolean): TimelineBucket[] {
  if (total <= 0) return []
  const step = total <= 30 ? 5 : Math.max(10, Math.ceil(total / 24 / 10) * 10)
  const buckets: TimelineBucket[] = []
  for (let i = 0; i < total; i += step) {
    const pageNo = desc ? Math.max(1, total - i) : i + 1
    buckets.push({
      key: `page:${desc ? 'desc' : 'asc'}:${pageNo}`,
      label: `第 ${pageNo} 页`,
      major_label: `P${pageNo}`,
      mode: 'page',
      year: 0,
      month: 0,
      first_index: i,
      count: Math.min(step, total - i),
    })
  }
  return buckets
}

export function buildChapterTimeline(orderedChapters: WorkChapterGroup[], desc: boolean): TimelineBucket[] {
  const total = orderedChapters.length
  if (total <= 10) return []
  const step = total <= 30 ? 5 : Math.max(10, Math.ceil(total / 24 / 10) * 10)
  const buckets: TimelineBucket[] = []
  for (let i = 0; i < total; i += step) {
    const ch = orderedChapters[i]
    const num = ch?.index ?? (desc ? Math.max(1, total - i) : i + 1)
    buckets.push({
      key: `chapter:${desc ? 'desc' : 'asc'}:${num}`,
      label: ch?.title || `第 ${num} 话`,
      major_label: `C${num}`,
      mode: 'page',
      year: 0,
      month: 0,
      first_index: i,
      count: Math.min(step, total - i),
    })
  }
  return buckets
}

