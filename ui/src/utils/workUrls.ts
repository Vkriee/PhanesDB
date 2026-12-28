/**
 * 跨站点创作者主页、作品原网页与作者主页外链解析工具。
 * 优先读取各插件 manifest.json 声明的 urls 模板，保留多图站聚合源（如 hunter）兜底。
 */
import type { CreatorItem, WorkDetail, WorkItem } from '../types'
import { getPluginManifest } from './pluginRegistry'

function renderUrlTemplate(
  template: string,
  vars: Record<string, string | number | null | undefined>,
): string {
  const tpl = String(template || '').trim()
  if (!tpl) return ''
  let missing = false
  const rendered = tpl.replace(/\{([a-zA-Z0-9_]+)\}/g, (_match, key: string) => {
    const val = vars[key]
    const str = val === null || val === undefined ? '' : String(val).trim()
    if (!str) {
      missing = true
      return ''
    }
    return encodeURIComponent(str)
  })
  return missing ? '' : rendered
}

export function isFavoritesHandle(handle?: string | null): boolean {
  const h = String(handle || '').trim().toLowerCase()
  return h === 'favorites' || h.startsWith('favorites_')
}

export const isDouyinFavoritesHandle = isFavoritesHandle

export function isFavoritesFolderCreator(creator?: Partial<CreatorItem> | null): boolean {
  if (!creator) return false
  const manifest = getPluginManifest(creator.source)
  const supportsFolderFav = Boolean(
    manifest?.match_favorites_by_folder || manifest?.urls?.favorites_url,
  )
  const groupType = String(creator.group_type || '').trim().toLowerCase()
  if (groupType === 'favorites') return true
  if (!supportsFolderFav) return false

  const subdir = String(manifest?.favorites_subdir_name || '').trim()
  const groupName = String(creator.group_name || '').trim()
  const folderRel = String(creator.folder_rel_path || '')
    .replace(/\\/g, '/')
    .replace(/^\/+|\/+$/g, '')
  return Boolean(
    isFavoritesHandle(creator.handle) ||
      (subdir && (groupName === subdir || folderRel.startsWith(`${subdir}/`))),
  )
}

export const isDouyinFavoritesCreator = isFavoritesFolderCreator

export function resolveCreatorProfileUrl(creator: CreatorItem): string {
  const manifest = getPluginManifest(creator.source)
  const urls = manifest?.urls
  if (urls?.prefer_creator_external_url && creator.external_urls?.length) {
    const ext = String(creator.external_urls[0]?.expanded_url || '').trim()
    if (ext) return ext
  }
  if (urls?.favorites_url && isFavoritesFolderCreator(creator)) {
    return urls.favorites_url
  }
  if (!urls?.creator_url) return ''

  const handle = String(creator.handle || '').trim()
  const externalId = String(creator.external_id || '').trim()
  const creatorId = externalId || handle
  const favcat =
    creator.favcat !== undefined && creator.favcat >= 0 ? String(creator.favcat) : ''

  return renderUrlTemplate(urls.creator_url, {
    handle,
    external_id: externalId,
    creator_id: creatorId,
    favcat,
  })
}

export function resolveWorkWebUrl(item: WorkItem, detail?: WorkDetail | null): string {
  const direct = (detail?.source_url || '').trim()
  if (direct) return direct

  const wid = (item.work_id || '').trim()
  if (!wid) return ''

  const urls = getPluginManifest(item.source)?.urls
  if (!urls) return ''

  const extra = (detail?.extra_metadata || {}) as Record<string, unknown>
  const kind = String(extra.post_type || extra.work_kind || '').trim().toLowerCase()
  const tpl = (kind && urls.work_url_by_kind?.[kind]) || urls.work_url || ''
  if (!tpl) return ''

  const author = String(
    detail?.author_handle || item.author_handle || item.creator_handle || '',
  )
    .trim()
    .replace(/^@/, '')

  return renderUrlTemplate(tpl, {
    work_id: wid,
    author,
    author_handle: author,
  })
}

export function resolveWorkAuthorUrl(
  item: WorkItem,
  detail: WorkDetail | null,
  isLikesFolder: boolean,
): string {
  const urls = getPluginManifest(item.source)?.urls

  if (urls?.author_tag_search) {
    const cfg = urls.author_tag_search
    const allowedNs = new Set(cfg.namespaces.map((n) => n.trim().toLowerCase()).filter(Boolean))
    const tags = (detail?.tags && detail.tags.length > 0 ? detail.tags : item.tags) || []
    const seen = new Set<string>()
    const terms: string[] = []
    for (const tg of tags) {
      const ns = (tg.namespace || '').trim().toLowerCase()
      if (!allowedNs.has(ns)) continue
      const name = (tg.name || '').trim()
      if (!name) continue
      const key = `${ns}:${name.toLowerCase()}`
      if (seen.has(key)) continue
      seen.add(key)
      const safeName = name.replace(/"/g, '')
      terms.push(`${ns}:"${safeName}"$`)
    }
    if (terms.length === 0) return ''
    const srcLower = (detail?.source_url || '').toLowerCase()
    let host = cfg.default_host
    for (const alt of cfg.alt_hosts || []) {
      const cleanAlt = alt.trim().toLowerCase()
      if (cleanAlt && srcLower.includes(cleanAlt)) {
        host = cleanAlt.startsWith('http') ? cleanAlt : `https://${cleanAlt}/`
        break
      }
    }
    return `${host}?f_search=${encodeURIComponent(terms.join(' '))}`
  }

  if (urls?.author_url) {
    const rawCandidate =
      urls.author_id_field === 'external_id'
        ? detail?.author_external_id || (!isLikesFolder ? item.creator_handle || '' : '')
        : detail?.author_handle ||
          item.author_handle ||
          (!isLikesFolder ? item.creator_handle || '' : '')
    const candidate = String(rawCandidate || '')
      .trim()
      .replace(/^@/, '')
    if (!candidate) return ''
    if (urls.favorites_url && isFavoritesHandle(candidate)) return ''
    if (urls.author_numeric_only && !/^\d+$/.test(candidate)) return ''
    if (urls.author_reject_numeric && /^\d+$/.test(candidate)) return ''
    return renderUrlTemplate(urls.author_url, {
      author: candidate,
      handle: candidate,
      author_handle: candidate,
      external_id: candidate,
    })
  }

  // hunter 等多源聚合插件基于 detail.source_url 兜底
  const srcUrl = (detail?.source_url || '').toLowerCase()
  if (srcUrl.includes('pixiv.net')) {
    const uid = (detail?.author_external_id || '').trim()
    if (/^\d+$/.test(uid)) return `https://www.pixiv.net/users/${uid}`
  }
  if (srcUrl.includes('danbooru.donmai.us')) {
    const artist = (detail?.author_handle || item.author_handle || '').trim()
    if (artist) return `https://danbooru.donmai.us/posts?tags=${encodeURIComponent(artist)}`
  }
  return ''
}
