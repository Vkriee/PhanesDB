// @role: AI 标签展示格式化与分组纯函数单测（node --test）

import assert from 'node:assert/strict'
import test from 'node:test'
import {
  formatAiTagChip,
  groupAiTagsByCategory,
  resolveActiveAiTags,
  resolveActiveAiTagsWithScope,
} from '../aiTagFormat.ts'
import type { TagItem } from '../../types/media.ts'

test('resolveActiveAiTags prefers non-empty currentMedia.ai_tags and falls back to detail.ai_tags', () => {
  const workTags: TagItem[] = [{ name: '1girl', translated_name: '一个女孩', score: 0.98 }]
  const pageTags: TagItem[] = [{ name: 'hatsune_miku', translated_name: '初音未来', score: 0.99 }]

  assert.deepEqual(
    resolveActiveAiTags({ ai_tags: workTags }, { ai_tags: pageTags }),
    pageTags,
  )
  assert.deepEqual(
    resolveActiveAiTags({ ai_tags: workTags }, { ai_tags: [] }),
    workTags,
  )
  assert.deepEqual(
    resolveActiveAiTags({ ai_tags: workTags }, null),
    workTags,
  )
  assert.deepEqual(
    resolveActiveAiTags({}, undefined),
    [],
  )
})

test('resolveActiveAiTagsWithScope honors preferWorkTags and falls back cleanly', () => {
  const workTags: TagItem[] = [{ name: '1girl', translated_name: '一个女孩', score: 0.98 }]
  const pageTags: TagItem[] = [{ name: 'hatsune_miku', translated_name: '初音未来', score: 0.99 }]

  // preferWorkTags: true returns work-level tags with scope 'work' even when currentMedia has tags
  assert.deepEqual(
    resolveActiveAiTagsWithScope(
      { ai_tags: workTags },
      { ai_tags: pageTags },
      { preferWorkTags: true },
    ),
    { tags: workTags, scope: 'work' },
  )
  assert.deepEqual(
    resolveActiveAiTags({ ai_tags: workTags }, { ai_tags: pageTags }, { preferWorkTags: true }),
    workTags,
  )

  // Fallback to media tags when detail.ai_tags is empty even with preferWorkTags: true
  assert.deepEqual(
    resolveActiveAiTagsWithScope(
      { ai_tags: [] },
      { ai_tags: pageTags },
      { preferWorkTags: true },
    ),
    { tags: pageTags, scope: 'media' },
  )

  // Default behavior when options is omitted keeps media-first resolution
  assert.deepEqual(
    resolveActiveAiTagsWithScope({ ai_tags: workTags }, { ai_tags: pageTags }),
    { tags: pageTags, scope: 'media' },
  )
  assert.deepEqual(
    resolveActiveAiTagsWithScope({ ai_tags: workTags }, { ai_tags: [] }),
    { tags: workTags, scope: 'work' },
  )
  assert.deepEqual(
    resolveActiveAiTagsWithScope({}, undefined),
    { tags: [], scope: 'work' },
  )
})

test('formatAiTagChip handles all 8 combinations of language, subcategory, and confidence', () => {
  const plainTag: TagItem = {
    name: '1girl',
    translated_name: '一个女孩',
    score: 0.9912,
  }
  const subTag: TagItem = {
    name: 'hatsune_miku',
    translated_name: '初音未来',
    ai_subcategory: 'vocaloid_and_synths',
    ai_zh_subcategory: 'VOCALOID与语音合成角色',
    score: 0.99,
  }

  // zh / no sub / confidence off & on
  assert.equal(formatAiTagChip(plainTag, 'zh', false), '#一个女孩')
  assert.equal(formatAiTagChip(plainTag, 'zh', true), '#一个女孩:0.99')

  // en / no sub / confidence off & on
  assert.equal(formatAiTagChip(plainTag, 'en', false), '#1girl')
  assert.equal(formatAiTagChip(plainTag, 'en', true), '#1girl:0.99')

  // zh / with sub / confidence off & on
  assert.equal(formatAiTagChip(subTag, 'zh', false), '#VOCALOID与语音合成角色:初音未来')
  assert.equal(formatAiTagChip(subTag, 'zh', true), '#VOCALOID与语音合成角色:初音未来:0.99')

  // en / with sub / confidence off & on
  assert.equal(formatAiTagChip(subTag, 'en', false), '#vocaloid_and_synths:hatsune_miku')
  assert.equal(formatAiTagChip(subTag, 'en', true), '#vocaloid_and_synths:hatsune_miku:0.99')

  // Fallback when score is missing or non-finite
  assert.equal(formatAiTagChip({ name: 'solo', translated_name: '单人' }, 'zh', true), '#单人')
  assert.equal(
    formatAiTagChip({ name: 'solo', translated_name: '单人', score: Number.NaN }, 'zh', true),
    '#单人',
  )
})

test('groupAiTagsByCategory orders groups by ai_category_order, sorts items by score desc, and keeps clean searchValue', () => {
  const tags: TagItem[] = [
    {
      name: 'hatsune_miku',
      translated_name: '初音未来',
      ai_category: 'character',
      ai_zh_category: '角色',
      ai_subcategory: 'vocaloid_and_synths',
      ai_zh_subcategory: 'VOCALOID与语音合成角色',
      ai_category_order: 2,
      score: 0.99,
      note: '歌姬',
    },
    {
      name: 'solo',
      translated_name: '单人',
      ai_category: 'subject',
      ai_zh_category: '人数与主体',
      ai_category_order: 1,
      score: 0.85,
    },
    {
      name: '1girl',
      translated_name: '一个女孩',
      ai_category: 'subject',
      ai_zh_category: '人数与主体',
      ai_category_order: 1,
      score: 0.99,
    },
    {
      name: 'unknown_misc_tag',
      translated_name: '未分类标签',
      score: 0.5,
    },
  ]

  const zhRows = groupAiTagsByCategory(tags, 'zh', true)
  assert.deepEqual(
    zhRows.map((r) => r.title),
    ['人数与主体', '角色', '其他'],
  )
  assert.deepEqual(
    zhRows[0].items.map((it) => it.label),
    ['#一个女孩:0.99', '#单人:0.85'],
  )
  assert.deepEqual(
    zhRows[0].items.map((it) => it.searchValue),
    ['1girl', 'solo'],
  )
  assert.equal(zhRows[1].items[0].label, '#VOCALOID与语音合成角色:初音未来:0.99')
  assert.equal(zhRows[1].items[0].searchValue, 'hatsune_miku')
  assert.match(zhRows[1].items[0].tooltip, /hatsune_miku/)
  assert.match(zhRows[1].items[0].tooltip, /歌姬/)
  assert.match(zhRows[1].items[0].tooltip, /0\.9900/)

  const enRows = groupAiTagsByCategory(tags, 'en', false)
  assert.deepEqual(
    enRows.map((r) => r.title),
    ['subject', 'character', 'other'],
  )
  assert.equal(enRows[1].items[0].label, '#vocaloid_and_synths:hatsune_miku')
  assert.equal(enRows[1].items[0].searchValue, 'hatsune_miku')
  assert.match(enRows[1].items[0].tooltip, /初音未来/)
})
