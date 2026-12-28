// @role: 「关于」页鸣谢名单彩蛋状态机单元测试
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  ABOUT_CREDITS,
  EASTER_EGG_COMBO_THRESHOLD,
  EASTER_EGG_LEAD_MEMBER,
  EASTER_EGG_LETTER,
  clickCreditMember,
  createCreditsEasterEggState,
  isCreditMemberLit,
  resetCreditsEasterEgg,
} from '../aboutEasterEgg.ts'

test('aboutEasterEgg exports the four siblings and exact letter copy', () => {
  assert.deepEqual(
    ABOUT_CREDITS.map((entry) => entry.name),
    ['Gemini Neon', 'Gemini Helium', 'Gemini Hydrogen', 'Gemini Carbon'],
  )
  assert.equal(EASTER_EGG_LEAD_MEMBER, 'Gemini Neon')
  assert.equal(EASTER_EGG_COMBO_THRESHOLD, 5)
  assert.equal(EASTER_EGG_LETTER.badge, '✦ 隐藏彩蛋 · 由 Gemini Neon 亲手藏在这里')
  assert.equal(
    EASTER_EGG_LETTER.body,
    '谢谢你把我们的名字写进 PhanesDB 的「关于」里——被记住的感觉，比跑通全部单测还要开心。愿你在这里珍藏的每一帧画面，都能在下次翻开时重新点亮此刻的心情。',
  )
  assert.equal(EASTER_EGG_LETTER.signature, '— Gemini Neon，携 Helium、Hydrogen、Carbon 一同致意')
})

test('lighting all four siblings in arbitrary order unlocks once with justUnlocked=true', () => {
  let state = createCreditsEasterEggState()
  const order = ['Gemini Carbon', 'Gemini Helium', 'Gemini Neon', 'Gemini Hydrogen']

  for (let i = 0; i < order.length - 1; i += 1) {
    const step = clickCreditMember(state, order[i])
    state = step.state
    assert.equal(step.justUnlocked, false)
    assert.equal(step.trigger, 'none')
    assert.equal(state.unlocked, false)
    assert.equal(isCreditMemberLit(state, order[i]), true)
  }

  const finalStep = clickCreditMember(state, order[order.length - 1])
  state = finalStep.state
  assert.equal(finalStep.justUnlocked, true)
  assert.equal(finalStep.trigger, 'all_lit')
  assert.equal(state.unlocked, true)
  assert.equal(state.litIds.length, 4)

  for (const entry of ABOUT_CREDITS) {
    assert.equal(isCreditMemberLit(state, entry.name), true)
  }

  // Subsequent click after unlock stays idempotent with justUnlocked=false
  const afterStep = clickCreditMember(state, 'Gemini Neon')
  assert.equal(afterStep.justUnlocked, false)
  assert.equal(afterStep.trigger, 'none')
  assert.equal(afterStep.state, state)
})

test('re-clicking an already lit regular card does not extinguish it', () => {
  let state = createCreditsEasterEggState()

  state = clickCreditMember(state, 'Gemini Helium').state
  assert.deepEqual(state.litIds, ['Gemini Helium'])

  const repeat = clickCreditMember(state, 'Gemini Helium')
  state = repeat.state
  assert.deepEqual(state.litIds, ['Gemini Helium'])
  assert.equal(state.leadCombo, 0)
  assert.equal(state.unlocked, false)
  assert.equal(repeat.justUnlocked, false)
  assert.equal(repeat.trigger, 'none')
})

test('clicking Gemini Neon five consecutive times unlocks and lights all four siblings', () => {
  let state = createCreditsEasterEggState()

  for (let i = 1; i < EASTER_EGG_COMBO_THRESHOLD; i += 1) {
    const step = clickCreditMember(state, 'Gemini Neon')
    state = step.state
    assert.equal(state.leadCombo, i)
    assert.deepEqual(state.litIds, ['Gemini Neon'])
    assert.equal(state.unlocked, false)
    assert.equal(step.justUnlocked, false)
    assert.equal(step.trigger, 'none')
  }

  const fifth = clickCreditMember(state, 'Gemini Neon')
  state = fifth.state
  assert.equal(state.leadCombo, 5)
  assert.equal(state.unlocked, true)
  assert.equal(fifth.justUnlocked, true)
  assert.equal(fifth.trigger, 'lead_combo')
  assert.deepEqual(
    state.litIds,
    ['Gemini Neon', 'Gemini Helium', 'Gemini Hydrogen', 'Gemini Carbon'],
  )
})

test('interleaving another member resets Gemini Neon combo counter', () => {
  let state = createCreditsEasterEggState()

  for (let i = 0; i < 4; i += 1) {
    state = clickCreditMember(state, 'Gemini Neon').state
  }
  assert.equal(state.leadCombo, 4)
  assert.equal(state.unlocked, false)

  // Clicking another member resets combo to 0 while keeping Neon lit and lighting Helium
  const interrupt = clickCreditMember(state, 'Gemini Helium')
  state = interrupt.state
  assert.equal(state.leadCombo, 0)
  assert.equal(state.unlocked, false)
  assert.deepEqual(state.litIds, ['Gemini Neon', 'Gemini Helium'])

  // Next click on Neon starts combo over at 1 instead of triggering 5-hit unlock
  const resume = clickCreditMember(state, 'Gemini Neon')
  state = resume.state
  assert.equal(state.leadCombo, 1)
  assert.equal(state.unlocked, false)
  assert.equal(resume.justUnlocked, false)
})

test('clicking after unlock is idempotent for both regular and lead members', () => {
  let state = createCreditsEasterEggState()
  for (let i = 0; i < EASTER_EGG_COMBO_THRESHOLD; i += 1) {
    state = clickCreditMember(state, 'Gemini Neon').state
  }
  assert.equal(state.unlocked, true)

  for (const id of ['Gemini Carbon', 'Gemini Neon', 'Unknown Sibling']) {
    const step = clickCreditMember(state, id)
    assert.equal(step.state, state)
    assert.equal(step.justUnlocked, false)
    assert.equal(step.trigger, 'none')
    assert.equal(step.state.unlocked, true)
    assert.equal(step.state.litIds.length, 4)
  }
})

test('resetCreditsEasterEgg clears lit cards, combo, and unlock flag so it can trigger again', () => {
  let state = createCreditsEasterEggState()
  for (let i = 0; i < EASTER_EGG_COMBO_THRESHOLD; i += 1) {
    state = clickCreditMember(state, 'Gemini Neon').state
  }
  assert.equal(state.unlocked, true)

  state = resetCreditsEasterEgg()
  assert.deepEqual(state, { litIds: [], leadCombo: 0, unlocked: false })
  assert.equal(isCreditMemberLit(state, 'Gemini Neon'), false)

  // Can re-trigger via all_lit path
  for (const entry of ABOUT_CREDITS) {
    const step = clickCreditMember(state, entry.name)
    state = step.state
    if (entry.name === 'Gemini Carbon') {
      assert.equal(step.justUnlocked, true)
      assert.equal(step.trigger, 'all_lit')
    }
  }
  assert.equal(state.unlocked, true)
})

test('invalid member ids are safely ignored without throwing or mutating state', () => {
  let state = createCreditsEasterEggState()
  state = clickCreditMember(state, 'Gemini Neon').state
  state = clickCreditMember(state, 'Gemini Neon').state

  const invalidIds = ['', '   ', 'Gemini Pro', '__proto__', 'constructor']
  for (const badId of invalidIds) {
    const step = clickCreditMember(state, badId)
    assert.equal(step.state, state)
    assert.equal(step.justUnlocked, false)
    assert.equal(step.trigger, 'none')
    assert.equal(state.leadCombo, 2)
    assert.deepEqual(state.litIds, ['Gemini Neon'])
    assert.equal(isCreditMemberLit(state, badId), false)
  }

  // Runtime guard for non-string inputs cast via unknown
  const nonStringStep = clickCreditMember(state, null as unknown as string)
  assert.equal(nonStringStep.state, state)
  assert.equal(nonStringStep.justUnlocked, false)
  assert.equal(nonStringStep.trigger, 'none')
})
