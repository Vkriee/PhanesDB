// @role: 长视频播放器、弹幕与字幕偏好配置类型定义

export interface LongVideoPreferences {
  volume: number
  muted: boolean
  playback_rate: number
  loop: boolean
  danmaku_enabled: boolean
  danmaku_opacity: number
  danmaku_font_size: number
  danmaku_area: number
  danmaku_speed: number
  danmaku_block_top: boolean
  danmaku_block_bottom: boolean
  danmaku_block_scroll: boolean
  danmaku_block_color: boolean
  subtitle_enabled: boolean
  subtitle_preferred_lan: string
  edge_nav_enabled: boolean
}
