// The 2.0 route contract. "exact" routes are named by the backend slice-1 plan; "proposed" ones are
// this plan's choice (ui build plan, "Route contract"). Each lane reads paths only from here.
const enc = encodeURIComponent

export const V2 = {
  secrets: '/api/secrets',
  secret: (name: string) => `/api/secrets/${enc(name)}`,
  authLogout: '/api/auth/logout',
  agents: '/api/identity/agents', // GET, POST (A, exact: src/hal0/api/routes/agents2.py:112,117)
  hermesProfile: '/api/identity/agents/hermes-profile', // POST (exact: agents2.py create_hermes_profile)
  agentGrants: (name: string) => `/api/identity/agents/${enc(name)}/grants`, // PATCH (A, exact: agents2.py:130)
  agentInstructions: (name: string) => `/api/identity/agents/${enc(name)}/instructions`, // GET { name, text, cap_bytes }, PUT { text } -> { name, bytes } (exact: agents2.py get_instructions, put_instructions)
  installs: (name: string) => `/api/identity/agents/${enc(name)}/installs`, // GET, POST (A, exact: agents2.py:148,157)
  installRevoke: (id: string) => `/api/identity/installs/${enc(id)}/revoke`, // POST (A, exact: agents2.py:177)
  installRotate: (id: string) => `/api/identity/installs/${enc(id)}/rotate`, // POST (A, exact: agents2.py:193)
  memoryAdd: '/api/memory/add', // POST { text, dataset?, tags?, metadata?, document_id? } (memory.py:1444); the operator's write
  memoryDelete: '/api/memory/delete', // POST { ids, dataset? } (memory.py:2033); audited and gated
  memorySave: '/api/memory2/save', // POST { text, project?, private, kind } (exact: memory2.py:193; moves to /api/memory at the flip)
  memoryRecall: '/api/memory2/recall', // POST { query, project?, limit } answers { items } (exact: memory2.py:224)
  memory: (id: string) => `/api/memory2/${enc(id)}`, // GET (exact: memory2.py:250)
  memoryPromote: (id: string) => `/api/memory2/${enc(id)}/promote`, // POST { bank? } copies a private memory to the shared bank (exact: memory2.py promote_memory)
  banks: '/api/memory/banks', // GET (E, proposed)
  projects: '/api/projects', // GET, POST (C, proposed)
  project: (slug: string) => `/api/projects/${enc(slug)}`, // PATCH, DELETE (exact: projects2.py; DELETE only unregisters, the folder stays)
  projectFiles: (slug: string) => `/api/projects/${enc(slug)}/files`, // GET { files: [{path,size}], truncated } (exact: projects2.py)
  runMerge: (slug: string, id: string) => `/api/projects/${enc(slug)}/runs/${enc(id)}/merge-request`, // GET (exact: projects2.py:239)
  runMergeDo: (slug: string, id: string) => `/api/projects/${enc(slug)}/runs/${enc(id)}/merge`, // POST { target } (exact: projects2.py:277)
  runMergeDecline: (slug: string, id: string) => `/api/projects/${enc(slug)}/runs/${enc(id)}/decline`, // POST (exact: projects2.py:257)
  runMergeUndo: (slug: string) => `/api/projects/${enc(slug)}/undo`, // POST { undo_tag } (exact: projects2.py:300)
  runs: '/api/runs', // GET answers { runs: [...] } (exact: runs.py:119), POST (exact: runs.py:104)
  run: (id: string) => `/api/runs/${enc(id)}`, // GET (exact: runs.py:107)
  runTree: (id: string) => `/api/runs/${enc(id)}/tree`, // GET the run plus a flat children list (exact: runs.py:144)
  runEvents: (id: string) => `/api/runs/${enc(id)}/events`, // GET SSE, since / Last-Event-ID, seq in each payload (exact: runs.py:178)
  runSteer: (id: string) => `/api/runs/${enc(id)}/steer`, // POST (exact: runs.py:116)
  runAnswer: (id: string) => `/api/runs/${enc(id)}/answer`, // POST { text, request_id? }: operator or the run's parent; 409 run.no_pending_question
  runStop: (id: string) => `/api/runs/${enc(id)}/stop`, // POST (exact: runs.py:124)
  runApprovals: (rootId: string) => `/api/runs/${enc(rootId)}/approvals`, // GET (exact path, runs.py:139; answers { approvals: [{ id, run_id, agent, summary }] })
  approvalDecide: (id: string) => `/api/runs/approvals/${enc(id)}`, // POST { choice: 'approve' | 'deny', auto?: boolean } (exact: runs.py:154)
  /** The Hermes service the profiles run on; the routes know it as `hermes`. src/hal0/api/agents/personas.py:50 */
  agentRestart: (id: string) => `/api/agents/${enc(id)}/restart`, // POST (exact: src/hal0/api/agents/restart.py:213)
  agentGatewayRestart: (id: string) => `/api/agents/${enc(id)}/gateway/restart`, // POST (exact: restart.py:247)
  agentRepair: (id: string) => `/api/agents/${enc(id)}/repair`, // POST, 202 with a queued job (exact: src/hal0/api/agents/repair.py:229)
  agentOverview: (id: string) => `/api/agents/${enc(id)}/overview`, // GET (exact: src/hal0/api/agents/overview.py:879)
  agentPersonas: (id: string) => `/api/agents/${enc(id)}/personas`, // GET { active, personas } (exact: personas.py:161)
  agentPersona: (id: string, persona: string) => `/api/agents/${enc(id)}/personas/${enc(persona)}`, // GET, PUT { system_prompt } (exact: personas.py:183,249)
  agentCommandApprovals: (id: string) => `/api/agents/${enc(id)}/command-approvals`, // GET, PUT { mode } (exact: command_approvals.py:70,78)
  pluginHealth: (name: string) => `/api/agents/${enc(name)}/plugin-health`, // GET (operator; 404 until the plugin reports)
  sessions: '/api/chat/sessions', // GET answers { sessions: Session[] } (exact: chat_sessions.py)
  session: (id: string) => `/api/chat/sessions/${enc(id)}`, // GET { session, turns }, PATCH { title }, DELETE; id is `<agent>:<hermes id>` or `run:<run id>`
} as const

export type V2Key = keyof typeof V2

/** Methods each route answers; the mock layer must serve every pair. */
export const V2_METHODS: Record<V2Key, readonly string[]> = {
  secrets: ['GET'],
  secret: ['PUT', 'DELETE'],
  authLogout: ['POST'],
  agents: ['GET', 'POST'],
  hermesProfile: ['POST'],
  agentGrants: ['PATCH'],
  agentInstructions: ['GET', 'PUT'],
  installs: ['GET', 'POST'],
  installRevoke: ['POST'],
  installRotate: ['POST'],
  memoryAdd: ['POST'],
  memoryDelete: ['POST'],
  memorySave: ['POST'],
  memoryRecall: ['POST'],
  memory: ['GET'],
  memoryPromote: ['POST'],
  banks: ['GET'],
  projects: ['GET', 'POST'],
  project: ['PATCH', 'DELETE'],
  projectFiles: ['GET'],
  runMerge: ['GET'],
  runMergeDo: ['POST'],
  runMergeDecline: ['POST'],
  runMergeUndo: ['POST'],
  runs: ['GET', 'POST'],
  run: ['GET'],
  runTree: ['GET'],
  runEvents: ['GET'],
  runSteer: ['POST'],
  runAnswer: ['POST'],
  runStop: ['POST'],
  runApprovals: ['GET'],
  approvalDecide: ['POST'],
  agentRestart: ['POST'],
  agentGatewayRestart: ['POST'],
  agentRepair: ['POST'],
  agentCommandApprovals: ['GET', 'PUT'],
  agentOverview: ['GET'],
  agentPersonas: ['GET'],
  agentPersona: ['GET', 'PUT'],
  pluginHealth: ['GET'],
  sessions: ['GET'],
  session: ['GET', 'PATCH', 'DELETE'],
}
