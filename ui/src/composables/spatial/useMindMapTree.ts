// @role: 思维导图文件树响应式站点选择与大列表分批渲染状态
import { computed, ref, watch, type Ref } from 'vue'
import type { CreatorItem } from '../../types/media.ts'
import type { PluginItem } from '../../types/plugin.ts'
import {
  buildMindMapSites,
  resolveInitialSelectedSource,
} from './mindMapTreeCore.ts'

export interface UseMindMapTreeOptions {
  creatorsTree: Ref<Record<string, CreatorItem[]>>
  plugins: Ref<PluginItem[]>
  activeCreatorSource: Ref<string | undefined>
  preferredSource?: Ref<string | undefined>
}

const CREATORS_PAGE_SIZE = 120

export function useMindMapTree(options: UseMindMapTreeOptions) {
  const treeData = computed(() =>
    buildMindMapSites(options.creatorsTree.value, options.plugins.value),
  )
  const sites = computed(() => treeData.value.sites)
  const totals = computed(() => treeData.value.totals)

  const selectedSource = ref('')
  const visibleLimit = ref(CREATORS_PAGE_SIZE)

  watch(
    [sites, options.activeCreatorSource],
    ([nextSites, activeSrc]) => {
      if (
        !selectedSource.value ||
        !nextSites.some((site) => site.source === selectedSource.value)
      ) {
        const fallback = options.preferredSource?.value || activeSrc
        selectedSource.value = resolveInitialSelectedSource(nextSites, fallback)
      }
    },
    { immediate: true },
  )

  if (options.preferredSource) {
    watch(
      options.preferredSource,
      (pref) => {
        if (!pref || pref === selectedSource.value) return
        if (sites.value.some((site) => site.source === pref)) {
          selectedSource.value = pref
          visibleLimit.value = CREATORS_PAGE_SIZE
        }
      },
      { immediate: true },
    )
  }

  const activeSite = computed(() => {
    return (
      sites.value.find((site) => site.source === selectedSource.value) ??
      sites.value[0] ??
      null
    )
  })

  const creators = computed(() => activeSite.value?.creators ?? [])

  const visibleCreators = computed(() =>
    creators.value.slice(0, visibleLimit.value),
  )

  const hasMoreCreators = computed(
    () => visibleLimit.value < creators.value.length,
  )

  function selectSource(src: string): void {
    if (!src || src === selectedSource.value) return
    selectedSource.value = src
    visibleLimit.value = CREATORS_PAGE_SIZE
  }

  function loadMoreCreators(): void {
    if (!hasMoreCreators.value) return
    visibleLimit.value += CREATORS_PAGE_SIZE
  }

  return {
    sites,
    totals,
    selectedSource,
    activeSite,
    creators,
    visibleCreators,
    hasMoreCreators,
    selectSource,
    loadMoreCreators,
  }
}
