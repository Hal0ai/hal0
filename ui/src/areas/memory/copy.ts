import { emptyCopy, type Copy } from '../../ui/copy-type'

/** Sentences that carry a number. Kept here so no visible text lives in a component. */
export const text = {
  crossAgentOff: (n: number) => `Cross-agent learning is off for ${n} ${n === 1 ? 'agent' : 'agents'}.`,
  promoted: (n: number) => `${n} ${n === 1 ? 'memory' : 'memories'} promoted to the shared bank.`,
  count: (on: number, total: number) => `${on} of ${total}`,
  engineVersion: (v: string) => `Engine ${v}`,
}

const base = emptyCopy()

/** The state words. They live in a mark's tip and nowhere else. */
const STATE = {
  on: 'Consolidation on',
  off: 'Consolidation off',
  running: 'Consolidation running',
  failed: 'The last consolidation failed',
  engineOn: 'Memory engine running',
  engineOff: 'Memory engine stopped',
  fresh: 'Fresh',
  stale: 'Out of date',
}

const NOT_PROMOTED = 'Automatic saves here are not promoted.'

export const COPY = {
  ...base,
  label: {
    area: 'Memory',
    banks: 'Banks',
    bank: 'Bank',
    allBanks: 'All banks',
    engine: 'Memory engine',
    runsOn: 'Runs on',
    consolidation: 'Consolidation',
    crossAgent: 'Cross-agent learning',
    promotion: 'Promoted memories',
    graph: 'Graph',
    list: 'List',
    view: 'View',
    how: 'How',
  },
  header: {
    bank: 'Bank',
    memories: 'Memories',
    agent: 'Agent',
    result: 'Result',
    page: 'Page',
    updated: 'Updated',
    name: 'Name',
    refreshed: 'Refreshed',
    when: 'When',
  },
  tab: {
    overview: 'Overview',
    memories: 'Memories',
    knowledge: 'Knowledge',
    models: 'Models',
  },
  action: {
    start: 'Start',
    stop: 'Stop',
    restart: 'Restart',
    more: 'More',
    openMemories: 'Open memories',
    turnOn: 'Turn consolidation on',
    turnOff: 'Turn consolidation off',
    runNow: 'Run consolidation now',
    emptyBank: 'Empty the bank',
    seeThose: 'See those banks',
    seeThem: 'See them',
    open: 'Open',
    cancel: 'Cancel',
  },
  tip: {
    banks: 'A bank is a separate store of memories. The shared bank is read by agents with a shared grant. A private bank belongs to one agent.',
    consolidationOn: 'Consolidation is on for this bank. Its memories are merged into observations.',
    consolidationOff: 'Consolidation is off for this bank. Automatic saves here are not promoted.',
    consolidationRunning: 'Consolidation is running for this bank.',
    allBanks: 'Turning this on turns every bank on. Turning it off leaves each bank to its own setting.',
    count: 'Banks with consolidation on.',
    engine: 'The memory engine. It stores what agents save and recalls it when they ask.',
    runsOn: 'The slot the engine runs on for consolidation.',
    crossAgent: 'Automatic saves from agent sessions and runs stay in each agent’s private bank until consolidation is on for their bank.',
    promotion: 'Memories copied out of a private bank into the shared bank.',
    start: 'Start the memory engine.',
    stop: 'Stop the memory engine. Agents answer without recall.',
    restart: 'Restart the memory engine.',
    bankId: 'The bank id.',
    more: 'More actions for this bank.',
    emptyBank: 'Deletes every memory in this bank. Mental models and directives stay.',
    notPromoted: NOT_PROMOTED,
  },
  state: STATE,
  text: {
    noIssues: 'Memory is working',
    noIssuesTip: 'Nothing needs a look. Memories are stored and recalled.',
    noBanks: 'No banks yet.',
    noMemories: 'No memories in this bank yet.',
    noMemoriesTip: 'Memories appear here as agents with write access chat.',
    engineStopped: 'Memory is stopped',
    engineStoppedTip: () => `${STATE.engineOff}. Agents answer without recall and nothing new is stored. Chats keep working.`,
    bankOnTip: (result: string | null) => (result ? `${STATE.on}. ${result}` : `${STATE.on}.`),
    bankOffTip: (isPrivate: boolean) => (isPrivate ? `${STATE.off}. ${NOT_PROMOTED}` : `${STATE.off}.`),
    crossAgentOff: text.crossAgentOff,
    promoted: text.promoted,
  },
} satisfies Copy
