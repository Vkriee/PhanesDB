// @role: 沉浸空间搜索坞媒体类型循环切换纯函数单测
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  SEARCH_DOCK_MEDIA_OPTIONS,
  getNextSearchDockMediaType,
  getSearchDockMediaCycleTip,
  getSearchDockMediaOption,
  normalizeSearchDockMediaType,
} from '../searchDockMediaType.ts'

test('SEARCH_DOCK_MEDIA_OPTIONS defines all -> image -> video cycle order', () => {
  assert.deepEqual(
    SEARCH_DOCK_MEDIA_OPTIONS.map((item) => ({ value: item.value, label: item.label })),
    [
      { value: 'all', label: '全部' },
      { value: 'image', label: '图片' },
      { value: 'video', label: '视频' },
    ],
  )
})

test('getNextSearchDockMediaType cycles strictly all -> image -> video -> all', () => {
  assert.equal(getNextSearchDockMediaType('all'), 'image')
  assert.equal(getNextSearchDockMediaType('image'), 'video')
  assert.equal(getNextSearchDockMediaType('video'), 'all')
})

test('normalizeSearchDockMediaType and getNextSearchDockMediaType fall back safely on unknown inputs', () => {
  for (const invalid of [undefined, null, '', 'gif', 123]) {
    assert.equal(normalizeSearchDockMediaType(invalid), 'all')
    assert.equal(getNextSearchDockMediaType(invalid), 'image')
    assert.equal(getSearchDockMediaOption(invalid).value, 'all')
  }
})

test('getSearchDockMediaOption returns matching label and iconKey', () => {
  assert.deepEqual(getSearchDockMediaOption('all'), { value: 'all', label: '全部', iconKey: 'tbGrid' })
  assert.deepEqual(getSearchDockMediaOption('image'), { value: 'image', label: '图片', iconKey: 'gallery' })
  assert.deepEqual(getSearchDockMediaOption('video'), { value: 'video', label: '视频', iconKey: 'vidPlay' })
})

test('getSearchDockMediaCycleTip describes current and next media type cleanly', () => {
  assert.equal(getSearchDockMediaCycleTip('all'), '媒体类型：全部（点击切换为图片）')
  assert.equal(getSearchDockMediaCycleTip('image'), '媒体类型：图片（点击切换为视频）')
  assert.equal(getSearchDockMediaCycleTip('video'), '媒体类型：视频（点击切换为全部）')
})
