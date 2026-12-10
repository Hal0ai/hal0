import { describe, expect, test } from 'vitest'
import type { KnowledgeNode } from '../../../api/v2/memory'
import { pageBody, pagesOf, stripFrontMatter, treeKeyAction, treeRows, watchOutcome, lastSuccessAt, WATCH_LIMIT_MS } from '../knowledge/tree'
import { shortError } from '../knowledge/errors'

const node = (id: string, kind: 'folder' | 'page', children: KnowledgeNode[] = []): KnowledgeNode => ({ id, kind, name: id, children, modelId: null, stale: false, failed: false })
const tree = [node('b-page', 'page'), node('docs', 'folder', [node('z', 'page'), node('inner', 'folder', [node('deep', 'page')]), node('a', 'page')])]

describe('tree rows', () => {
  test('test_folders_come_first_then_pages_by_name_and_closed_folders_hide_their_rows', () => {
    expect(treeRows(tree, new Set()).map((r) => r.id)).toEqual(['docs', 'inner', 'deep', 'a', 'z', 'b-page'])
    expect(treeRows(tree, new Set(['docs'])).map((r) => r.id)).toEqual(['docs', 'b-page'])
    const docs = treeRows(tree, new Set())[0]
    expect(docs).toMatchObject({ level: 1, pageCount: 3, posInSet: 1, setSize: 2, expanded: true })
    expect(pagesOf(tree).map((p) => p.id)).toEqual(['deep', 'a', 'z', 'b-page'])
  })

  test('test_keys_move_open_close_and_step_like_a_tree', () => {
    const open = treeRows(tree, new Set())
    expect(treeKeyAction(open, 'docs', 'ArrowDown')).toEqual({ type: 'focus', id: 'inner' })
    expect(treeKeyAction(open, 'docs', 'ArrowRight')).toEqual({ type: 'focus', id: 'inner' })
    expect(treeKeyAction(open, 'docs', 'ArrowLeft')).toEqual({ type: 'toggle', id: 'docs' })
    expect(treeKeyAction(open, 'a', 'ArrowLeft')).toEqual({ type: 'focus', id: 'docs' })
    expect(treeKeyAction(open, 'a', 'Enter')).toEqual({ type: 'open', id: 'a' })
    expect(treeKeyAction(open, 'docs', ' ')).toEqual({ type: 'toggle', id: 'docs' })
    expect(treeKeyAction(open, 'a', 'Home')).toEqual({ type: 'focus', id: 'docs' })
    expect(treeKeyAction(open, 'a', 'End')).toEqual({ type: 'focus', id: 'b-page' })
    expect(treeKeyAction(open, 'b-page', 'ArrowDown')).toBeNull()
    expect(treeKeyAction(open, 'a', 'x')).toBeNull()
    const shut = treeRows(tree, new Set(['docs']))
    expect(treeKeyAction(shut, 'docs', 'ArrowRight')).toEqual({ type: 'toggle', id: 'docs' })
  })
})

describe('a page text', () => {
  test('test_body_wins_and_front_matter_is_stripped_from_markdown', () => {
    expect(pageBody({ body: '## A', markdown: '---\nid: 1\n---\n\n## B' })).toBe('## A')
    expect(pageBody({ markdown: '---\nid: 1\n---\n\n## B' })).toBe('## B')
    expect(pageBody({ body: '', markdown: 'No content yet.' })).toBeNull()
    expect(stripFrontMatter('plain')).toBe('plain')
  })
})

describe('refresh watch', () => {
  const was = { refreshedAt: '2026-12-08T09:00:00Z', stale: true, failed: false, since: 1000 }
  test('test_done_failed_overdue_and_running', () => {
    expect(watchOutcome(was, { refreshedAt: '2026-12-08T09:00:00Z', stale: true, failed: false }, 2000)).toBe('running')
    expect(watchOutcome(was, { refreshedAt: '2026-12-08T10:00:00Z', stale: false, failed: false }, 2000)).toBe('done')
    expect(watchOutcome(was, { refreshedAt: '2026-12-08T09:00:00Z', stale: false, failed: false }, 2000)).toBe('done')
    expect(watchOutcome(was, { refreshedAt: '2026-12-08T09:00:00Z', stale: true, failed: true }, 2000)).toBe('failed')
    expect(watchOutcome(was, null, 1000 + WATCH_LIMIT_MS + 1)).toBe('overdue')
  })
  test('test_last_success_is_the_newest_stamp', () => {
    expect(lastSuccessAt([{ refreshedAt: '2026-12-01T00:00:00Z' }, { refreshedAt: '2026-12-05T00:00:00Z' }, { refreshedAt: null }])).toBe('2026-12-05T00:00:00Z')
    expect(lastSuccessAt([])).toBeNull()
  })
})

describe('short errors', () => {
  test('test_one_sentence_never_json_never_empty', () => {
    expect(shortError(new Error('Bad rule. More words follow.'))).toBe('Bad rule.')
    expect(shortError(new Error('{"detail":"Nope"}'))).toBe('Nope')
    expect(shortError(new Error(''))).toBe('The engine did not say why.')
  })
})
