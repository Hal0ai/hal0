import { COPY } from './copy'

export const NONE = ''

/** The assignee picker's options, labelled by what the dispatcher does with each (#4589). */
export function assigneeOptions(names: string[], current?: string | null): { value: string; label: string }[] {
  const all = current && !names.includes(current) ? [...names, current] : names
  return [
    { value: NONE, label: String(COPY.text.assigneeNobody) },
    ...all.map((n) => ({ value: n, label: n === 'default' ? String(COPY.text.assigneeDefault) : n })),
  ]
}
