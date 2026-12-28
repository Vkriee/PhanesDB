// @role: AI 标签展示格式化、分类分组与当前页数据源解析纯函数

import type { AiTagLanguage, MediaFileItem, TagItem, WorkDetail } from '../types'

export interface AiTagChipItem {
  key: string
  label: string
  searchValue: string
  tooltip: string
  score: number
}

export interface AiTagCategoryRow {
  key: string
  title: string
  order: number
  items: AiTagChipItem[]
}

const DEFAULT_CATEGORY_ORDER = 999

export type ActiveAiTagsScope = 'work' | 'media'

export interface ResolveActiveAiTagsOptions {
  preferWorkTags?: boolean
}

export interface ResolvedActiveAiTags {
  tags: TagItem[]
  scope: ActiveAiTagsScope
}

export function resolveActiveAiTagsWithScope(
  detail: Pick<WorkDetail, 'ai_tags'>,
  currentMedia?: Pick<MediaFileItem, 'ai_tags'> | null,
  options?: ResolveActiveAiTagsOptions,
): ResolvedActiveAiTags {
  const workTags = detail?.ai_tags || []
  const mediaTags = currentMedia?.ai_tags || []
  if (options?.preferWorkTags === true && workTags.length > 0) {
    return { tags: workTags, scope: 'work' }
  }
  if (mediaTags.length > 0) {
    return { tags: mediaTags, scope: 'media' }
  }
  return { tags: workTags, scope: 'work' }
}

export function resolveActiveAiTags(
  detail: Pick<WorkDetail, 'ai_tags'>,
  currentMedia?: Pick<MediaFileItem, 'ai_tags'> | null,
  options?: ResolveActiveAiTagsOptions,
): TagItem[] {
  return resolveActiveAiTagsWithScope(detail, currentMedia, options).tags
}

export function formatAiTagChip(
  tag: TagItem,
  language: AiTagLanguage,
  showConfidence: boolean,
): string {
  const translated = (tag.translated_name || '').trim()
  const label = language === 'zh' ? (translated || tag.name) : tag.name
  const sub =
    language === 'zh'
      ? (tag.ai_zh_subcategory || tag.ai_subcategory || '').trim()
      : (tag.ai_subcategory || '').trim()
  const base = sub ? `#${sub}:${label}` : `#${label}`
  if (showConfidence && typeof tag.score === 'number' && Number.isFinite(tag.score)) {
    return `${base}:${tag.score.toFixed(2)}`
  }
  return base
}

function buildAiTagTooltip(tag: TagItem, language: AiTagLanguage): string {
  const parts: string[] = []
  const translated = (tag.translated_name || '').trim()
  const canonical = (tag.name || '').trim()
  if (language === 'zh') {
    if (canonical && canonical !== translated) {
      parts.push(canonical)
    }
  } else if (translated && translated !== canonical) {
    parts.push(translated)
  }
  const note = (tag.note || '').trim()
  if (note) {
    parts.push(note)
  }
  if (typeof tag.score === 'number' && Number.isFinite(tag.score)) {
    parts.push(`置信度 ${tag.score.toFixed(4)}`)
  }
  return parts.join(' · ')
}

export function groupAiTagsByCategory(
  tags: TagItem[],
  language: AiTagLanguage,
  showConfidence: boolean,
): AiTagCategoryRow[] {
  const fallbackTitle = language === 'zh' ? '其他' : 'other'
  const buckets = new Map<string, { title: string; order: number; items: AiTagChipItem[] }>()

  tags.forEach((tag, idx) => {
    const rawTitle =
      language === 'zh'
        ? (tag.ai_zh_category || tag.ai_category || '').trim()
        : (tag.ai_category || '').trim()
    const title = rawTitle || fallbackTitle
    const order =
      typeof tag.ai_category_order === 'number' && Number.isFinite(tag.ai_category_order)
        ? tag.ai_category_order
        : DEFAULT_CATEGORY_ORDER
    const score =
      typeof tag.score === 'number' && Number.isFinite(tag.score) ? tag.score : 0

    let bucket = buckets.get(title)
    if (!bucket) {
      bucket = { title, order, items: [] }
      buckets.set(title, bucket)
    } else if (order < bucket.order) {
      bucket.order = order
    }

    const searchValue = (tag.name || '').trim()
    bucket.items.push({
      key: `${title}:${idx}:${searchValue}`,
      label: formatAiTagChip(tag, language, showConfidence),
      searchValue,
      tooltip: buildAiTagTooltip(tag, language),
      score,
    })
  })

  const rows: AiTagCategoryRow[] = Array.from(buckets.entries()).map(([title, bucket]) => {
    bucket.items.sort((a, b) => {
      if (b.score !== a.score) return b.score - a.score
      return a.searchValue.localeCompare(b.searchValue)
    })
    return {
      key: `${language}:${title}`,
      title,
      order: bucket.order,
      items: bucket.items,
    }
  })

  rows.sort((a, b) => {
    if (a.order !== b.order) return a.order - b.order
    return a.title.localeCompare(b.title)
  })

  return rows
}
