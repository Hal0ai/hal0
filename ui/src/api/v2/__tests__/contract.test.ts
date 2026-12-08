import { readFileSync } from 'node:fs'
import { describe, expect, test } from 'vitest'

/**
 * Constants whose backend lane has merged into the integration branch, with the route files that
 * prove it. A row for one of these must say "exact" or "differs"; a bare "proposed" means nobody
 * read the backend after it landed. Sources: agents2.py, runs.py, projects2.py under
 * src/hal0/api/routes. The memory, chat-session and plugin-health lanes have not merged.
 */
const MERGED = ['agents', 'agentGrants', 'installs', 'installRevoke', 'installRotate', 'projects', 'project', 'runMerge', 'run', 'runSteer', 'runStop', 'runs', 'runApprovals', 'approvalDecide']

const rows = readFileSync('CONTRACTS.md', 'utf8')
  .split('\n')
  .filter((l) => l.startsWith('| `'))
  .map((l) => l.split('|').map((c) => c.trim()))
  .map(([, names, route, status]) => ({ names: [...names.matchAll(/`(\w+)`/g)].map((m) => m[1]), route, status }))

describe('route contract', () => {
  test('test_contract_table_has_no_proposed_row_for_a_merged_lane', () => {
    const bad = rows.filter((r) => r.names.some((n) => MERGED.includes(n)) && /^proposed\b/.test(r.status))
    expect(bad.map((r) => r.names.join(','))).toEqual([])
  })

  test('test_every_exact_row_cites_its_source', () => {
    const bad = rows.filter((r) => /^exact\b/.test(r.status) && !/\.py:\d+/.test(r.status) && r.names.some((n) => MERGED.includes(n)))
    expect(bad.map((r) => r.names.join(','))).toEqual([])
  })
})
