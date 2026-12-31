// @role: 作品分级筛选下拉选项与值归一化共享工具
import type { WorkRatingLevel } from '../types'

export interface WorkRatingFilterOption {
  label: string
  value: WorkRatingLevel | ''
}

export const WORK_RATING_FILTER_OPTIONS: WorkRatingFilterOption[] = [
  { label: '全部分级', value: '' },
  { label: '全年龄', value: 'all_ages' },
  { label: 'R15', value: 'r15' },
  { label: 'R18', value: 'r18' },
  { label: 'R18G', value: 'r18g' },
  { label: '未分级', value: 'unrated' },
]

const VALID_WORK_RATINGS: ReadonlySet<string> = new Set([
  'all_ages',
  'r15',
  'r18',
  'r18g',
  'unrated',
])

export function normalizeWorkRatingFilter(raw: unknown): WorkRatingLevel | '' {
  if (typeof raw !== 'string') return ''
  const norm = raw.trim().toLowerCase()
  return VALID_WORK_RATINGS.has(norm) ? (norm as WorkRatingLevel) : ''
}
