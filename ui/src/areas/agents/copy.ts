import { emptyCopy, type Copy } from '../../ui/copy-type'
import type { AgentKind } from '../../api/v2/types'

/** Fill a template with values: `fill(COPY.tip.installKey, { fp, id })`. */
export const fill = (tpl: string, values: Record<string, string | number>): string =>
  Object.entries(values).reduce((s, [k, v]) => s.replaceAll(`{${k}}`, String(v)), tpl)

export const COPY: Copy = {
  ...emptyCopy(),
  label: {
    agents: 'Agents',
    hermes: 'Hermes profiles',
    outside: 'Outside agents',
    kindHermes: 'Hermes profile',
    kindClaude: 'Claude Code',
    kindCodex: 'Codex',
    kindOmp: 'oh-my-pi',
    kindMcp: 'Generic MCP',
    default: 'Default',
    kind: 'Kind',
    installLabel: 'Label',
    slot: 'Slot',
    shared: 'Shared bank',
    private: 'Private bank',
    read: 'Read',
    write: 'Write',
    none: 'None',
    name: 'Name',
    detail: 'Detail',
    key: 'Key',
    auto: 'Auto',
    memoryTools: 'Tools',
    transcribe: 'Transcribe',
    speak: 'Speak',
    embed: 'Embed',
    rerank: 'Rerank',
    toolAdmin: 'Control hal0',
    toolMemory: 'Recall and save',
    toolAgents: 'Manage the agents',
    viaPlugin: 'Plugin',
    viaSignin: 'Signed in',
    viaKey: 'Key',
  },
  header: {
    agents: 'Agents',
    installs: 'Installs',
    grants: 'Grants',
    slots: 'Slots',
    tools: 'Tools',
    memory: 'Memory',
    voice: 'Voice',
    utility: 'Utility',
    delegates: 'Delegates',
    label: 'Label',
    via: 'Via',
    key: 'Key',
    seen: 'Seen',
    name: 'Name',
    detail: 'Detail',
  },
  tab: {},
  action: {
    new: 'New agent',
    grants: 'Grants',
    add: 'Add install',
    rotate: 'Rotate',
    revoke: 'Revoke',
    signInAgain: 'Sign in again',
    turnOn: 'Turn on',
    more: 'More',
    copy: 'Copy',
    skip: 'Skip',
    allow: 'Allow',
    deny: 'Deny',
    showKey: 'Show key',
    copied: 'Copied',
    done: 'Done',
    ask: 'Ask the agent',
    cancel: 'Cancel',
    close: 'Close',
    pickKind: 'Pick a kind',
    cantSignIn: 'Cannot sign in',
    confirm: 'Confirm',
    continue: 'Continue',
    signedIn: 'I signed in',
  },
  tip: {
    agent: 'One identity. Each install has its own key. All installs share these grants.',
    kind: 'A Hermes profile runs on this box. An outside agent reaches hal0 over MCP.',
    defaultSlot: 'The slot this agent talks to.',
    installKey: 'Key ····{fp}, install {id}',
    installSeen: 'Last seen {seen}',
    installRevokedSeen: 'Last seen before it was revoked',
    installVia: 'Via {via}',
    viaPlugin: 'Connected through the Hermes plugin on this box.',
    viaSignin: 'Connected by signing in.',
    viaKey: 'The key was shown one time and is not refreshed. Prefer signing in.',
    modelKey: 'This install also holds a model key for hal0 slots. It is revoked with this row.',
    memoryAuto: 'Automatic memory: hooks in the agent recall before each prompt and save at the end.',
    memoryTools: 'Memory tools only: the agent can recall and save when it asks.',
    stale: 'Unused 90 days. Flagged, not removed.',
    slotReady: 'Slot {slot} is ready',
    slotOff: 'Slot {slot} is off',
    slotModel: 'Slot {slot}. {model}.',
    tool: '{tool}: {does}',
    toolNoDetail: 'Tool server {tool}.',
    delegate: '{name}: {kind}. Hand a task over to it.',
    degraded: 'The {piece} piece is degraded.',
    sharedBank: 'The bank every agent reads and writes.',
    privateBank: 'One bank for this agent only.',
    none: 'No access to the shared bank.',
    read: 'Read the shared bank.',
    write: 'Read and write the shared bank.',
    privateRead: 'Read the private bank.',
    privateWrite: 'Read and write the private bank.',
    transcribe: 'Turns speech into text',
    speak: 'Turns text into speech',
    embed: 'Turns text into numbers for search',
    rerank: 'Puts search results in order',
    job: '{job}. {does}',
    default: 'The slot this agent talks to. It cannot be turned off.',
    installs: 'One row per place the agent runs.',
    installCount: '{n} installs',
    slotGrant: '{agent} can call slot {slot}',
    toolGrant: '{agent} can use {tool}',
    delegateGrant: '{agent} can hand work to {name}',
    jobGrant: '{agent} can use the {job} slot',
    kindPick: 'Which agent is it?',
    nameHint: 'Lower case letters, digits and dashes. It starts with a letter.',
    labelHint: 'Names the place the agent runs, such as the laptop.',
    rotated: 'The new key is shown one time.',
    revokeInstall: 'Revoke {label}',
    rotateInstall: 'Rotate the key of {label}',
    signInInstall: 'Sign {label} in again',
    turnOnInstall: 'Turn on automatic memory for {label}',
  },
  state: {
    active: 'Active',
    stale: 'Unused 90 days',
    revoked: 'Revoked',
  },
  text: {
    loading: 'Loading the agents.',
    noAgents: 'No agents yet. Add one to let an agent work on this box.',
    noInstalls: 'No installs. Add one to sign this agent in.',
    noDelegates: 'No other agent to hand work to.',
    noSlots: 'No slots on this box yet.',
    keyShown: 'The key is shown one time. It is not refreshed.',
    grantFailed: 'The grants did not change.',
    cmdNote: 'Run this in the agent. It opens the browser so you can allow it.',
    keyNote: 'For an agent that cannot sign in. The key is shown one time.',
    memoryNote: 'Paste this in the agent to turn on automatic memory.',
    nameInvalid: 'Use lower case letters, digits and dashes.',
    labelRequired: 'Give the install a label.',
    addFailed: 'The install was not added.',
    revokeBody: 'The agent loses this install at once. Its model key goes with it.',
    actionFailed: 'The change did not go through.',
  },
}

/** The kind of an agent, as one word or two. */
export const KIND_LABEL: Record<AgentKind, string> = {
  'hermes-profile': COPY.label.kindHermes,
  'claude-code': COPY.label.kindClaude,
  codex: COPY.label.kindCodex,
  'oh-my-pi': COPY.label.kindOmp,
  'generic-mcp': COPY.label.kindMcp,
}

/** The tool servers hal0 bundles (src/hal0/mcp/installed.py:56). */
export const BUNDLED_TOOLS = ['hal0-admin', 'hal0-memory', 'hal0-agents']

/** What a bundled tool server does. */
export const TOOL_DETAIL: Record<string, string> = {
  'hal0-admin': COPY.label.toolAdmin,
  'hal0-memory': COPY.label.toolMemory,
  'hal0-agents': COPY.label.toolAgents,
}

/** The job a utility slot does, by slot type. */
export const UTILITY_JOB: Record<string, string> = {
  transcription: COPY.label.transcribe,
  tts: COPY.label.speak,
  embedding: COPY.label.embed,
  reranking: COPY.label.rerank,
}

/** What a utility slot does, in words. */
export const UTILITY_DETAIL: Record<string, string> = {
  transcription: COPY.tip.transcribe,
  tts: COPY.tip.speak,
  embedding: COPY.tip.embed,
  reranking: COPY.tip.rerank,
}

/** What the agent runs to add hal0 as an MCP server. `{url}` is the address the agent reaches. */
export const MCP_COMMAND: Partial<Record<AgentKind, string>> = {
  'claude-code': 'claude mcp add --transport http hal0 {url}/mcp',
  codex: 'codex mcp add hal0 --url {url}/mcp',
  'oh-my-pi': 'omp mcp add hal0 {url}/mcp',
}

/** What the agent runs to turn on automatic memory. A generic MCP client has no hook system. */
export const HOOK_COMMAND: Partial<Record<AgentKind, string>> = {
  'claude-code': 'hal0-hooks install --kind claude-code --server {url}/mcp',
  codex: 'hal0-hooks install --kind codex --server {url}/mcp',
  'oh-my-pi': 'hal0-hooks install --kind omp --server {url}/mcp',
}
