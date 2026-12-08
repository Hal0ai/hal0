// What a project holds that the box does not store yet: its name, the agent that starts its chats
// and the instructions it adds. The box keeps the folder and the merge policy only (a migration
// would add the rest), so these are kept in this browser, by project slug.
import { useSyncExternalStore } from 'react'

export interface ProjectMeta {
  name?: string
  default_agent?: string
  instructions?: string
}

export type ProjectMetaMap = Record<string, ProjectMeta>

const KEY = 'hal0.chat.projectMeta'

function load(): ProjectMetaMap {
  try {
    const raw = JSON.parse(globalThis.localStorage?.getItem(KEY) ?? 'null') as ProjectMetaMap | null
    return raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {}
  } catch {
    return {}
  }
}

let state: ProjectMetaMap = load()
const listeners = new Set<() => void>()

function set(next: ProjectMetaMap): void {
  state = next
  try {
    globalThis.localStorage?.setItem(KEY, JSON.stringify(next))
  } catch {
    // The browser refused to store it: the choice holds for this visit.
  }
  listeners.forEach((l) => l())
}

export function useProjectMeta(): ProjectMetaMap {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l)
      return () => listeners.delete(l)
    },
    () => state,
  )
}

/** Keep the name, agent and instructions of one project. */
export function setProjectMeta(slug: string, meta: ProjectMeta): void {
  set({ ...state, [slug]: { ...state[slug], ...meta } })
}

/** Forget what was kept for a project that is gone. */
export function dropProjectMeta(slug: string): void {
  if (!(slug in state)) return
  const { [slug]: _gone, ...rest } = state
  set(rest)
}

/** Tests start from nothing kept. */
export function resetProjectMeta(): void {
  set({})
}
