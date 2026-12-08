// The project hooks of the chat area.
//
// Lane R owns ui/src/api/v2/projects.ts for the merge hooks and adds the project hooks to that
// file when it merges; until then they live here, so the two lanes never touch one file.
import { V2 } from '../../api/v2/endpoints'
import { unwrapRoute, useAreaMutation, useAreaQuery, type AreaQuery } from '../../api/v2'
import { useMemo } from 'react'
import type { Project } from '../../api/v2/types'
import { useProjectMeta, type ProjectMeta } from './projectMeta'

/** What GET /api/projects returns for one project (projects2.py `_json`): no name, agent or instructions yet. */
export type ProjectRow = Omit<Project, 'name' | 'default_agent' | 'instructions'> &
  Partial<Pick<Project, 'name' | 'default_agent' | 'instructions'>>

/** The folder name of a project path, the name shown until the box stores one. */
export function folderName(path: string): string {
  return path.replace(/\/+$/, '').split('/').pop() || path
}

/** A project as the page uses it: what the box does not store yet comes from this browser (projectMeta.ts). */
export function projectFromRow(row: ProjectRow, meta: ProjectMeta = {}): Project {
  return {
    ...row,
    name: row.name || meta.name || folderName(row.path),
    default_agent: row.default_agent ?? meta.default_agent ?? '',
    instructions: row.instructions ?? meta.instructions ?? '',
  }
}

export function useProjects(): AreaQuery<Project[]> {
  const q = useAreaQuery<ProjectRow[]>(['chat', 'projects'], V2.projects, {
    select: (raw) => (unwrapRoute(V2.projects, raw) as ProjectRow[]) ?? [],
  })
  const meta = useProjectMeta()
  return useMemo(
    () => (q.status === 'ok' ? { status: 'ok', data: q.data.map((r) => projectFromRow(r, meta[r.slug])) } : q),
    [q, meta],
  )
}

/** The files under a project folder, as GET /api/projects/{slug}/files lists them (names and sizes only). */
export interface ProjectFiles {
  files: { path: string; size: number }[]
  truncated: boolean
}

export function useProjectFiles(slug: string | null | undefined): AreaQuery<ProjectFiles> {
  return useAreaQuery<ProjectFiles>(['chat', 'projectFiles', slug ?? ''], V2.projectFiles(slug ?? ''), { enabled: Boolean(slug) })
}

/** Save the changes of a project that already exists. */
export function useSaveProject() {
  return useAreaMutation<Partial<Project> & { slug: string }, Project>('PATCH', (p) => V2.project(p.slug), {
    invalidate: [['chat', 'projects']],
    // The route takes the policy fields only (PolicyBody); the slug is in the path.
    body: ({ merge_mode, judge_slot, protected_paths, test_command, network_lockdown }) => ({
      merge_mode,
      judge_slot,
      protected_paths,
      test_command,
      network_lockdown,
    }),
  })
}

/** Register a project by the folder it lives in; the box derives the slug and keeps the folder. */
export function useCreateProject() {
  return useAreaMutation<{ path: string }, ProjectRow>('POST', () => V2.projects, {
    invalidate: [['chat', 'projects']],
  })
}

/**
 * Forget a project. The box drops the registration only; the folder on disk is never touched, so
 * there is no option to delete it. What happens to the chats is the page's to do (they live in the browser).
 */
export function useDeleteProject() {
  return useAreaMutation<{ slug: string }, unknown>('DELETE', (b) => V2.project(b.slug), {
    invalidate: [['chat', 'projects']],
    body: () => undefined,
  })
}
