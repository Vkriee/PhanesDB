import type { TagItem, WorkDetail } from '../types'

export interface ContentSegment {
  text: string
  isUrl: boolean
}

export interface ResolvedDetailMetaText {
  title: string
  contentText: string
  contentSegments: ContentSegment[]
}

const URL_SPLIT_RE = /(https?:\/\/[^\s]+)/g
const TRAILING_TAG_BOUNDARY_SOURCE = '(?=$|[\\s\\u3000#＃,，.。!！?？;；:：、)）\\]】」』~～—\\-/\\\\|])'

function escapeRegExp(str: string): string {
  return str.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

function normCompact(str: string): string {
  return str.replace(/\s+/g, ' ').trim()
}

function cleanupStrippedText(raw: string): string {
  return raw
    .split(/\r?\n/)
    .map((line) => line.replace(/[ \t\u3000]{2,}/g, ' ').trim())
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
}

/**
 * 从非 URL 文本片段中剔除已在 tags 列表中展示的重复内联 `#标签`，避免与底部标签区重复渲染。
 */
export function stripDuplicateInlineTags(text: string, tags: TagItem[] | undefined): string {
  const src = (text || '').trim()
  if (!src || !tags || tags.length === 0) return src

  const uniqueTagNames = Array.from(
    new Set(
      tags
        .map((t) => String(t?.name || '').trim().replace(/^[#＃]+/, ''))
        .filter(Boolean),
    ),
  )
  if (uniqueTagNames.length === 0) return src

  // 长标签优先匹配，避免短前缀误切长标签
  uniqueTagNames.sort((a, b) => b.length - a.length)
  const tagPattern = uniqueTagNames.map(escapeRegExp).join('|')
  const inlineTagRe = new RegExp(`[#＃](?:${tagPattern})${TRAILING_TAG_BOUNDARY_SOURCE}`, 'gi')

  const parts: string[] = []
  let lastIdx = 0
  URL_SPLIT_RE.lastIndex = 0
  let m: RegExpExecArray | null
  while ((m = URL_SPLIT_RE.exec(src)) !== null) {
    if (m.index > lastIdx) {
      parts.push(src.slice(lastIdx, m.index).replace(inlineTagRe, ' '))
    }
    parts.push(m[1])
    lastIdx = m.index + m[1].length
  }
  if (lastIdx < src.length) {
    parts.push(src.slice(lastIdx).replace(inlineTagRe, ' '))
  }

  return cleanupStrippedText(parts.join(''))
}

export function splitContentUrlSegments(text: string): ContentSegment[] {
  if (!text) return []
  const parts: ContentSegment[] = []
  let lastIdx = 0
  URL_SPLIT_RE.lastIndex = 0
  let m: RegExpExecArray | null
  while ((m = URL_SPLIT_RE.exec(text)) !== null) {
    if (m.index > lastIdx) {
      parts.push({ text: text.slice(lastIdx, m.index), isUrl: false })
    }
    parts.push({ text: m[1], isUrl: true })
    lastIdx = m.index + m[1].length
  }
  if (lastIdx < text.length) {
    parts.push({ text: text.slice(lastIdx), isUrl: false })
  }
  return parts
}

/**
 * 统一解析详情页文案与标题：
 * 1. 当 title 为 content_text 的副本或首行截取前缀（如 Twitter / Douyin 入库默认行为）时不再重复显示标题；
 * 2. 当底部标签区已存在 tags 时，剔除正文/标题中重复出现的内联 `#标签`，确保文案与标签各仅展示一次。
 */
export function resolveDetailMetaText(detail: WorkDetail): ResolvedDetailMetaText {
  const rawTitle = String(detail.title || '').trim()
  const rawContent = String(detail.content_text || '').trim()
  const tags = detail.tags || []
  const hasTags = tags.length > 0

  const shouldStripInlineTags =
    hasTags && (detail.source === 'twitter' || detail.source === 'douyin')

  const cleanContent = shouldStripInlineTags
    ? stripDuplicateInlineTags(rawContent, tags)
    : rawContent
  const cleanTitle = shouldStripInlineTags
    ? stripDuplicateInlineTags(rawTitle, tags)
    : rawTitle

  let title = cleanTitle
  let contentText = cleanContent

  if (rawContent) {
    const normRawTitle = normCompact(rawTitle)
    const normRawContent = normCompact(rawContent)
    const firstRawLine = rawContent.split(/\r?\n/)[0].trim()

    const normCleanTitle = normCompact(cleanTitle)
    const normCleanContent = normCompact(cleanContent)

    const isTitleDuplicateOfContent =
      !rawTitle ||
      normRawContent === normRawTitle ||
      rawTitle === firstRawLine ||
      (rawTitle.length >= 60 && firstRawLine.startsWith(rawTitle)) ||
      ((detail.source === 'twitter' || detail.source === 'douyin') &&
        (normRawContent.startsWith(normRawTitle) || normRawTitle.startsWith(normRawContent))) ||
      (normCleanTitle !== '' &&
        (normCleanContent === normCleanTitle ||
          ((detail.source === 'twitter' || detail.source === 'douyin') &&
            normCleanContent.startsWith(normCleanTitle))))

    if (isTitleDuplicateOfContent) {
      title = ''
    }
  } else if (!title && !hasTags) {
    const author = detail.author_name || detail.creator_display_name || detail.creator_handle
    title = `${author} 的作品 (${detail.work_id})`
  }

  // 若清理重复标签后标题与正文均为空，且无标签，则回退展示作品标识
  if (!title && !contentText && !hasTags) {
    const author = detail.author_name || detail.creator_display_name || detail.creator_handle
    title = `${author} 的作品 (${detail.work_id})`
  }

  return {
    title,
    contentText,
    contentSegments: splitContentUrlSegments(contentText),
  }
}
