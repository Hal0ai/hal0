// @vitest-environment happy-dom
import { describe, expect, test } from 'vitest'
import { folderName, projectFromRow } from '../projects'

describe('a project as the box returns it', () => {
  test('has no name, so the page names it after its folder', () => {
    const row = {
      slug: 'website',
      path: '/srv/work/website/',
      merge_mode: 'smart' as const,
      judge_slot: null,
      protected_paths: [],
      test_command: null,
      network_lockdown: false,
    }
    const project = projectFromRow(row)
    expect(project.name).toBe('website')
    expect(project.default_agent).toBe('')
    expect(project.instructions).toBe('')
  })

  test('keeps a name the box does send', () => {
    expect(folderName('/a/b')).toBe('b')
  })
})
