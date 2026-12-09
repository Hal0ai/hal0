import { readFileSync, existsSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, test } from 'vitest'
import { SRC, bannedIn, checkCopy, checkJsxText, checkStateRefs, fmt, isTestPath, rel, walk } from './lint-rules'
import { COPY as APP } from '../../app/copy'
import { COPY as RUNS } from '../../features/runs/copy'
import { COPY as CHAT } from '../../areas/chat/copy'
import { COPY as AGENTS } from '../../areas/agents/copy'
import { COPY as SLOTS } from '../../areas/slots/copy'
import { COPY as IMAGE } from '../../areas/image/copy'
import { COPY as MEMORY } from '../../areas/memory/copy'
import { COPY as ACTIVITY } from '../../areas/activity/copy'
import { COPY as SETTINGS } from '../../areas/settings/copy'

const ALL = { 'app/copy.ts': APP, 'features/runs/copy.ts': RUNS, 'areas/chat/copy.ts': CHAT, 'areas/agents/copy.ts': AGENTS, 'areas/slots/copy.ts': SLOTS, 'areas/image/copy.ts': IMAGE, 'areas/memory/copy.ts': MEMORY, 'areas/activity/copy.ts': ACTIVITY, 'areas/settings/copy.ts': SETTINGS }

const screens = () =>
  ['app', 'areas', 'features'].flatMap((d) => (existsSync(join(SRC, d)) ? walk(join(SRC, d), ['.tsx']).filter((f) => !isTestPath(f)) : []))

const offs = (pick: (c: (typeof APP)) => Parameters<typeof checkCopy>[0]) =>
  Object.entries(ALL).flatMap(([f, c]) => checkCopy(pick(c), f))

describe('copy lint', () => {
  test('test_labels_are_short', () => {
    expect(fmt(offs((c) => ({ ...c, header: {}, tip: {}, text: {}, sub: {} })).filter((o) => o.rule === 'short'))).toEqual([])
  })
  test('test_headers_one_word', () => {
    expect(fmt(offs((c) => c).filter((o) => o.rule === 'header-one-word'))).toEqual([])
  })
  test('test_tips_within_limit', () => {
    expect(fmt(offs((c) => c).filter((o) => o.rule === 'tip-length' || o.rule === 'sub-length' || o.rule === 'text-length'))).toEqual([])
  })
  test('test_no_banned_words', () => {
    expect(fmt(offs((c) => c).filter((o) => o.rule.startsWith('banned')))).toEqual([])
  })
  test('test_no_jsx_text_or_literal_label_props', () => {
    expect(fmt(screens().flatMap((f) => checkJsxText(readFileSync(f, 'utf8'), rel(f))))).toEqual([])
  })
  test('test_state_words_only_reach_state_marks', () => {
    expect(fmt(screens().flatMap((f) => checkStateRefs(readFileSync(f, 'utf8'), rel(f))))).toEqual([])
  })
  test('test_lint_catches_planted_offenders', () => {
    expect(bannedIn('Used by')).toBeTruthy()
    expect(bannedIn('llama.cpp:vulkan')).toBeTruthy()
    expect(bannedIn('Model Hub')).toBeTruthy()
    expect(bannedIn('llama.cpp · Vulkan')).toBeNull()
    expect(checkJsxText('<span>Loaded</span>', 'x.tsx')).toHaveLength(1)
    expect(checkJsxText('<Button label="Delete slot" />', 'x.tsx')).toHaveLength(1)
    expect(checkJsxText('<span>{COPY.label.chat}</span>', 'x.tsx')).toHaveLength(0)
    expect(checkStateRefs('<b>{COPY.state.loaded}</b>', 'x.tsx')).toHaveLength(1)
    expect(checkStateRefs('<StateMark tone="ok" tip={COPY.state.loaded} />', 'x.tsx')).toHaveLength(0)
  })
  test('test_nav_labels_are_the_six_areas', () => {
    expect(APP.label.chat).toBe('Chat')
    expect(APP.label.slotsShort).toBe('Slots')
  })
})
