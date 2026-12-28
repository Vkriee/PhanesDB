// @role: 「关于」页鸣谢名单「点亮四位兄妹」彩蛋纯状态机、成员清单与文案常量

export type CreditTone = 'accent' | 'info' | 'purple' | 'success'

export interface CreditEntry {
  readonly name: string
  readonly initial: string
  readonly tone: CreditTone
}

export const ABOUT_CREDITS = [
  { name: 'Gemini Neon', initial: 'N', tone: 'accent' },
  { name: 'Gemini Helium', initial: 'He', tone: 'info' },
  { name: 'Gemini Hydrogen', initial: 'H', tone: 'purple' },
  { name: 'Gemini Carbon', initial: 'C', tone: 'success' },
] as const satisfies ReadonlyArray<CreditEntry>

export type CreditMemberId = (typeof ABOUT_CREDITS)[number]['name']

export const EASTER_EGG_LEAD_MEMBER: CreditMemberId = 'Gemini Neon'
export const EASTER_EGG_COMBO_THRESHOLD = 5

export const EASTER_EGG_LETTER = {
  badge: '✦ 隐藏彩蛋 · 由 Gemini Neon 亲手藏在这里',
  body: '谢谢你把我们的名字写进 PhanesDB 的「关于」里——被记住的感觉，比跑通全部单测还要开心。愿你在这里珍藏的每一帧画面，都能在下次翻开时重新点亮此刻的心情。',
  signature: '— Gemini Neon，携 Helium、Hydrogen、Carbon 一同致意',
} as const

export interface CreditsEasterEggState {
  readonly litIds: ReadonlyArray<CreditMemberId>
  readonly leadCombo: number
  readonly unlocked: boolean
}

export type CreditsEasterEggTrigger = 'none' | 'all_lit' | 'lead_combo'

export interface CreditsEasterEggStep {
  readonly state: CreditsEasterEggState
  readonly justUnlocked: boolean
  readonly trigger: CreditsEasterEggTrigger
}

const ALL_MEMBER_IDS: ReadonlyArray<CreditMemberId> = ABOUT_CREDITS.map((item) => item.name)
const VALID_MEMBER_ID_SET: ReadonlySet<string> = new Set(ALL_MEMBER_IDS)

function isValidMemberId(memberId: string): memberId is CreditMemberId {
  return typeof memberId === 'string' && VALID_MEMBER_ID_SET.has(memberId)
}

export function createCreditsEasterEggState(): CreditsEasterEggState {
  return {
    litIds: [],
    leadCombo: 0,
    unlocked: false,
  }
}

export function resetCreditsEasterEgg(): CreditsEasterEggState {
  return createCreditsEasterEggState()
}

export function isCreditMemberLit(state: CreditsEasterEggState, memberId: string): boolean {
  return isValidMemberId(memberId) && state.litIds.includes(memberId)
}

export function clickCreditMember(
  state: CreditsEasterEggState,
  memberId: string,
): CreditsEasterEggStep {
  if (!isValidMemberId(memberId)) {
    return { state, justUnlocked: false, trigger: 'none' }
  }

  if (state.unlocked) {
    return { state, justUnlocked: false, trigger: 'none' }
  }

  const nextLitIds: CreditMemberId[] = state.litIds.includes(memberId)
    ? [...state.litIds]
    : [...state.litIds, memberId]

  const nextLeadCombo = memberId === EASTER_EGG_LEAD_MEMBER ? state.leadCombo + 1 : 0

  if (nextLitIds.length === ALL_MEMBER_IDS.length) {
    return {
      state: {
        litIds: [...ALL_MEMBER_IDS],
        leadCombo: nextLeadCombo,
        unlocked: true,
      },
      justUnlocked: true,
      trigger: 'all_lit',
    }
  }

  if (nextLeadCombo >= EASTER_EGG_COMBO_THRESHOLD) {
    return {
      state: {
        litIds: [...ALL_MEMBER_IDS],
        leadCombo: nextLeadCombo,
        unlocked: true,
      },
      justUnlocked: true,
      trigger: 'lead_combo',
    }
  }

  return {
    state: {
      litIds: nextLitIds,
      leadCombo: nextLeadCombo,
      unlocked: false,
    },
    justUnlocked: false,
    trigger: 'none',
  }
}
