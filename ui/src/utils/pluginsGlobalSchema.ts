import type { PluginSchemaField, PluginSchemaPage, PluginsGlobalConfig } from '../types'

/** Cats 全局配置页六子页定义（插件管理 → 本地路径 → Chrome → 网络配置 → AI 模型 → 搜索模型） */
export const PLUGINS_GLOBAL_PAGES: PluginSchemaPage[] = [
  { id: 'plugins', title: '插件管理', sections: [] },
  {
    id: 'paths',
    title: '本地路径',
    sections: [
      {
        id: 'global_paths',
        title: '媒体库路径',
        fields: [
          {
            key: 'paths.library_root',
            label: '默认作品保存根目录',
            hint: '未单独指定保存位置的插件，会把作品存到「根目录/插件名」下；留空则默认存到 PhanesDBDB',
            placeholder: '默认：PhanesDBDB',
            type: 'folder_path',
          },
        ],
      },
    ],
  },
  {
    id: 'chrome',
    title: 'Chrome',
    sections: [
      {
        id: 'global_chrome_addr',
        title: '浏览器连接',
        fields: [
          {
            key: 'chrome.chrome_debug_addr',
            label: '默认 Chrome 连接地址',
            hint: '未单独配置的插件会默认使用此地址；只有在开始抓取或同步登录时才会连接',
            placeholder: '127.0.0.1:9222',
            type: 'text',
          },
          {
            key: 'chrome.chrome_profile',
            label: '指定 Chrome 账号窗口',
            hint: '当 Chrome 同时登录了多个账号时，指定要连接的账号（仅记录配置名，不保存隐私）',
            type: 'select',
            options: [{ label: '自动（当前打开的窗口）', value: '' }],
          },
        ],
      },
      {
        id: 'global_chrome_saving',
        title: '浏览器省流加速',
        fields: [
          {
            key: 'chrome.stub_browser_images',
            label: '抓取时跳过网页图片加载',
            hint: '在浏览器翻页收集列表时跳过图片加载，减少流量消耗并加快速度（不影响实际下载原图）',
            type: 'boolean',
          },
          {
            key: 'chrome.block_browser_videos',
            label: '抓取时跳过网页视频加载',
            hint: '阻止浏览器自动播放或预载视频，由下载器直接下载原画视频，更省流量',
            type: 'boolean',
          },
        ],
      },
    ],
  },
  {
    id: 'network',
    title: '网络配置',
    sections: [
      {
        id: 'global_network_dl',
        title: '默认下载设置',
        fields: [
          {
            key: 'network.concurrency_per_host',
            label: '同网站同时下载数',
            hint: '同一个网站最多同时下载几个文件，过高容易被限制访问',
            type: 'number',
            min: 1,
            max: 32,
            step: 1,
          },
          {
            key: 'network.connect_timeout',
            label: '连接超时',
            hint: '连接服务器最多等待多少秒',
            unit: 's',
            type: 'number',
            min: 2,
            max: 60,
            step: 1,
          },
          {
            key: 'network.read_timeout',
            label: '下载等待超时',
            hint: '等待服务器传回数据的最长时间',
            unit: 's',
            type: 'number',
            min: 5,
            max: 180,
            step: 5,
          },
          {
            key: 'network.retry_times',
            label: '失败自动重试次数',
            hint: '遇到网络波动或临时限流时，自动重试的最大次数',
            unit: '次',
            type: 'number',
            min: 0,
            max: 10,
            step: 1,
          },
        ],
      },
      {
        id: 'global_network_proxy',
        title: '网络代理',
        fields: [
          {
            key: 'network.use_system_proxy',
            label: '跟随系统代理',
            hint: '下方自定义代理留空时，是否自动使用 Windows 系统代理；关闭则直接连接（单个插件可单独调整）',
            type: 'boolean',
          },
          {
            key: 'network.proxy',
            label: '自定义 HTTP 代理',
            hint: '填写后会优先走此代理；留空则按上方开关决定是否跟随系统代理（单个插件可单独调整）',
            placeholder: '例如 http://127.0.0.1:7890',
            type: 'nullable_text',
          },
        ],
      },
    ],
  },
  {
    id: 'llm',
    title: 'AI 模型',
    sections: [
      {
        id: 'global_llm_api',
        title: '默认 AI 模型配置',
        fields: [
          {
            key: 'llm.api_base',
            label: '接口地址 (API Base URL)',
            hint: '兼容 OpenAI 格式的接口地址，未单独配置的插件会默认使用',
            placeholder: 'https://api.openai.com/v1',
            type: 'text',
          },
          {
            key: 'llm.api_key',
            label: '密钥 (API Key)',
            hint: '密钥仅在本地加密保存，不会明文显示，未单独配置的插件会默认使用',
            placeholder: '留空表示未配置',
            type: 'secret_text',
          },
          {
            key: 'llm.model',
            label: '默认模型名称',
            hint: '默认使用的 AI 模型，支持从接口自动获取或直接输入任意模型名',
            placeholder: 'gpt-4o-mini',
            type: 'model_select',
          },
          {
            key: 'llm.timeout_sec',
            label: '响应超时',
            hint: '单次调用 AI 最长等待时间',
            unit: 's',
            type: 'number',
            min: 10,
            max: 180,
            step: 5,
          },
          {
            key: 'llm.reasoning_effort',
            label: '思考深度',
            hint: '控制 AI 的思考强度（默认低强度；如果所选模型不支持会自动忽略）',
            type: 'select',
            options: [
              { value: 'low', label: '低强度思考（默认）' },
              { value: 'medium', label: '中强度思考' },
              { value: 'off', label: '关闭思考' },
              { value: 'high', label: '高强度思考' },
              { value: 'max', label: '最高强度思考' },
            ],
          },
          {
            key: 'llm.use_system_proxy',
            label: 'AI 请求跟随系统代理',
            hint: '与下载代理分开控制：下方代理留空时，AI 请求是否跟随系统代理（本机地址始终直连）',
            type: 'boolean',
          },
          {
            key: 'llm.proxy',
            label: 'AI 专用代理地址',
            hint: '仅用于 AI 请求，填写后优先使用；留空则按上方开关决定',
            placeholder: '例如 http://127.0.0.1:7890',
            type: 'nullable_text',
          },
        ],
      },
    ],
  },
  {
    id: 'nl_search',
    title: '搜索模型',
    sections: [
      {
        id: 'global_nl_search_api',
        title: 'AI 自然语言搜图模型',
        fields: [
          {
            key: 'nl_search.api_base',
            global_key: 'llm.api_base',
            label: '接口地址 (API Base URL)',
            hint: '留空自动复用「AI 模型」配置；可单独指向本地 Ollama / llama.cpp / vLLM（如 http://127.0.0.1:11434/v1）',
            placeholder: '跟随全局 AI 模型',
            type: 'text',
          },
          {
            key: 'nl_search.api_key',
            global_key: 'llm.api_key',
            label: '密钥 (API Key)',
            hint: '仅在本地脱敏保存；若接口地址与全局相同则留空自动复用全局密钥，本机回环服务可留空',
            placeholder: '跟随全局 AI 模型',
            type: 'secret_text',
          },
          {
            key: 'nl_search.model',
            global_key: 'llm.model',
            label: '搜索模型名称',
            hint: '留空自动复用「AI 模型」配置；建议选择支持 Tool Calling 的轻量快速模型',
            placeholder: '跟随全局 AI 模型',
            type: 'model_select',
          },
          {
            key: 'nl_search.timeout_sec',
            global_key: 'llm.timeout_sec',
            label: '响应超时',
            hint: '单轮 AI 标签检索最长等待时间；留空跟随全局设置',
            unit: 's',
            type: 'number',
            min: 5,
            max: 180,
            step: 5,
          },
          {
            key: 'nl_search.reasoning_effort',
            global_key: 'llm.reasoning_effort',
            label: '思考深度',
            hint: '控制自然语言转标签时的思考强度；建议关闭思考以显著降低搜图延迟',
            type: 'select',
            options: [
              { value: '', label: '跟随全局 AI 模型' },
              { value: 'off', label: '关闭思考（推荐搜图）' },
              { value: 'low', label: '低强度思考' },
              { value: 'medium', label: '中强度思考' },
              { value: 'high', label: '高强度思考' },
              { value: 'max', label: '最高强度思考' },
            ],
          },
          {
            key: 'nl_search.extra_body',
            label: '请求扩展参数 (JSON)',
            hint: '可选透传至 OpenAI 兼容请求体顶层（如本地模型关闭思考：{"enable_thinking": false} 或 {"chat_template_kwargs": {"enable_thinking": false}}）',
            placeholder: '例如 {"enable_thinking": false}',
            type: 'text',
          },
          {
            key: 'nl_search.use_system_proxy',
            global_key: 'llm.use_system_proxy',
            label: '跟随系统代理',
            hint: '仅作用于远端接口，本机回环地址始终直连；留空跟随全局设置',
            type: 'boolean',
          },
          {
            key: 'nl_search.proxy',
            global_key: 'llm.proxy',
            label: '专用代理地址',
            hint: '留空跟随全局 AI 模型代理设置',
            placeholder: '例如 http://127.0.0.1:7890',
            type: 'nullable_text',
          },
        ],
      },
    ],
  },
]

export function getDottedValue(obj: Record<string, any> | null | undefined, dottedKey: string): any {
  let cur: any = obj
  for (const part of dottedKey.split('.')) {
    if (cur == null || typeof cur !== 'object') return undefined
    cur = cur[part]
  }
  return cur
}

export function buildDottedPatch(dottedKey: string, value: any): Record<string, any> {
  const parts = dottedKey.split('.')
  const root: Record<string, any> = {}
  let cur = root
  for (let i = 0; i < parts.length - 1; i++) {
    cur[parts[i]] = {}
    cur = cur[parts[i]]
  }
  cur[parts[parts.length - 1]] = value
  return root
}

/** 按方案 A 计算单插件某可继承字段的全局回退展示值 */
export function resolvePluginGlobalFallback(
  field: PluginSchemaField,
  pluginId: string,
  pluginsGlobal: PluginsGlobalConfig | null | undefined,
): any {
  if (!field.global_key || !pluginsGlobal) return undefined
  if (field.global_key === 'paths.library_root') {
    const root = String(pluginsGlobal.paths?.library_root || '').trim()
    if (!root) return undefined
    const sep = root.includes('\\') ? '\\' : '/'
    return `${root.replace(/[\\/]+$/, '')}${sep}${pluginId}`
  }
  return getDottedValue(pluginsGlobal, field.global_key)
}

/** 计算配置项当前是否处于继承全局态、生效展示值与占位提示 */
export function computeFieldInheritance(
  field: Record<string, any>,
  value: any,
  inheritable: boolean,
  globalFallback: any,
): { isInheriting: boolean; effectiveValue: any; effectivePlaceholder: string } {
  const isTextLike = ['text', 'nullable_text', 'folder_path', 'secret_text', 'select', 'model_select'].includes(field.type)
  const isInheriting = inheritable
    ? isTextLike
      ? value === null || value === undefined || String(value).trim() === ''
      : value === null || value === undefined
    : false
  const effectiveValue =
    inheritable && isInheriting && ['boolean', 'number'].includes(field.type)
      ? globalFallback
      : value
  let effectivePlaceholder = field.placeholder || ''
  if (inheritable) {
    if (field.type === 'secret_text') {
      const hasGlobalSecret =
        globalFallback !== undefined && globalFallback !== null && String(globalFallback).trim() !== ''
      effectivePlaceholder = hasGlobalSecret ? '跟随全局（已配置）' : '跟随全局（未配置）'
    } else if (
      globalFallback !== undefined &&
      globalFallback !== null &&
      String(globalFallback).trim() !== ''
    ) {
      effectivePlaceholder = `跟随全局：${globalFallback}`
    } else if (field.global_key === 'network.proxy' || field.global_key === 'llm.proxy') {
      effectivePlaceholder = '跟随全局（未指定代理）'
    }
  }
  return { isInheriting, effectiveValue, effectivePlaceholder }
}
