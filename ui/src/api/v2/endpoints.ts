// The 2.0 route contract. "exact" routes are named by the backend slice-1 plan; "proposed" ones are
// this plan's choice (ui build plan, "Route contract"). Each lane reads paths only from here.
const enc = encodeURIComponent

export const V2 = {
  agents: '/api/agents', // GET, POST (A, exact)
  agentGrants: (name: string) => `/api/agents/${enc(name)}/grants`, // PATCH (A, exact)
  installs: (name: string) => `/api/agents/${enc(name)}/installs`, // GET, POST (A, exact)
  installRevoke: (id: string) => `/api/installs/${enc(id)}/revoke`, // POST (A)
  installRotate: (id: string) => `/api/installs/${enc(id)}/rotate`, // POST (A)
  memorySave: '/api/memory/save', // POST (E, exact)
  memoryRecall: '/api/memory/recall', // POST (E, exact)
  memory: (id: string) => `/api/memory/${enc(id)}`, // GET (E, exact)
  banks: '/api/memory/banks', // GET (E, proposed)
  bank: (id: string) => `/api/memory/banks/${enc(id)}`, // PATCH { consolidation } (E, proposed)
  projects: '/api/projects', // GET, POST (C, proposed)
  project: (slug: string) => `/api/projects/${enc(slug)}`, // PATCH, DELETE (C, proposed)
  runMerge: (id: string) => `/api/runs/${enc(id)}/merge`, // GET (C, proposed)
  runMergeDo: (id: string) => `/api/runs/${enc(id)}/merge`, // POST (C, proposed)
  runMergeDecline: (id: string) => `/api/runs/${enc(id)}/merge/decline`, // POST
  runMergeUndo: (id: string) => `/api/runs/${enc(id)}/merge/undo`, // POST
  runs: '/api/runs', // GET, POST (D, proposed)
  run: (id: string) => `/api/runs/${enc(id)}`, // GET
  runTree: (id: string) => `/api/runs/${enc(id)}/tree`, // GET
  runEvents: (id: string) => `/api/runs/${enc(id)}/events`, // GET event stream
  runSteer: (id: string) => `/api/runs/${enc(id)}/steer`, // POST
  runAnswer: (id: string) => `/api/runs/${enc(id)}/answer`, // POST
  runStop: (id: string) => `/api/runs/${enc(id)}/stop`, // POST
  runApprovals: (rootId: string) => `/api/runs/${enc(rootId)}/approvals`, // GET (D, proposed)
  approvalDecide: (id: string) => `/api/approvals/${enc(id)}/decide`, // POST { choice }
  pluginHealth: (name: string) => `/api/agents/${enc(name)}/plugin-health`, // GET (F, proposed)
  sessions: '/api/chat/sessions', // GET (no slice-1 lane owns it)
  session: (id: string) => `/api/chat/sessions/${enc(id)}`, // GET, PATCH, DELETE
} as const

export type V2Key = keyof typeof V2

/** Methods each route answers; the mock layer must serve every pair. */
export const V2_METHODS: Record<V2Key, readonly string[]> = {
  agents: ['GET', 'POST'],
  agentGrants: ['PATCH'],
  installs: ['GET', 'POST'],
  installRevoke: ['POST'],
  installRotate: ['POST'],
  memorySave: ['POST'],
  memoryRecall: ['POST'],
  memory: ['GET'],
  banks: ['GET'],
  bank: ['PATCH'],
  projects: ['GET', 'POST'],
  project: ['PATCH', 'DELETE'],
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
  pluginHealth: ['GET'],
  sessions: ['GET'],
  session: ['GET', 'PATCH', 'DELETE'],
}
