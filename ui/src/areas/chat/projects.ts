// The project hooks of the chat area.
//
// Lane R owns ui/src/api/v2/projects.ts for the merge hooks and adds the project hooks to that
// file when it merges; until then they live here, so the two lanes never touch one file.
import { V2 } from '../../api/v2/endpoints'
import { unwrapRoute, useAreaMutation, useAreaQuery, type AreaQuery } from '../../api/v2'
import type { Project } from '../../api/v2/types'

/** What GET /api/projects returns for one project (projects2.py `_json`): no name, agent or instructions yet. */
export type ProjectRow = Omit<Project, 'name' | 'default_agent' | 'instructions'> &
  Partial<Pick<Project, 'name' | 'default_agent' | 'instructions'>>

/** The folder name of a project path, the name shown until the box stores one. */
export function folderName(path: string): string {
  return path.replace(/\/+$/, '').split('/').pop() || path
}

/** A project as the page uses it: the fields the box does not store yet are filled in. */
export function projectFromRow(row: ProjectRow): Project {
  return { ...row, name: row.name || folderName(row.path), default_agent: row.default_agent ?? '', instructions: row.instructions ?? '' }
}

export function useProjects(): AreaQuery<Project[]> {
  return useAreaQuery<Project[]>(['chat', 'projects'], V2.projects, {
    select: (raw) => ((unwrapRoute(V2.projects, raw) as ProjectRow[]) ?? []).map(projectFromRow),
  })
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

/** Register a project by the folder it lives in; the box derives the rest. */
export function useCreateProject() {
  return useAreaMutation<{ path: string }, Project>('POST', () => V2.projects, {
    invalidate: [['chat', 'projects']],
  })
}

/** Delete a project. The chats and the folder are kept or gone by the body. */
export function useDeleteProject() {
  return useAreaMutation<{ slug: string; keep_chats: boolean; delete_folder: boolean }, unknown>('DELETE', (b) => V2.project(b.slug), {
    invalidate: [['chat', 'projects']],
  })
}
