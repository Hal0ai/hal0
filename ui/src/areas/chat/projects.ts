// The project hooks of the chat area.
//
// Lane R owns ui/src/api/v2/projects.ts for the merge hooks and adds the project hooks to that
// file when it merges; until then they live here, so the two lanes never touch one file.
import { V2 } from '../../api/v2/endpoints'
import { useAreaMutation, useAreaQuery, type AreaQuery } from '../../api/v2'
import type { Project } from '../../api/v2/types'

export function useProjects(): AreaQuery<Project[]> {
  return useAreaQuery<Project[]>(['chat', 'projects'], V2.projects)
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
