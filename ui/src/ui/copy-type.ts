/** Every `copy.ts` exports a `COPY` of this shape. Short text rules: ui/__tests__/copy-lint.test.ts. */
export interface Copy {
  label: Record<string, string>
  header: Record<string, string>
  tab: Record<string, string>
  action: Record<string, string>
  tip: Record<string, string>
  /** State words; they may appear only as a StateMark tip. */
  state: Record<string, string>
  /** The few full sentences an area needs (an error, an empty state); at most 90 characters each. */
  text: Record<string, string | ((...a: never[]) => string)>
}

export const emptyCopy = (): Copy => ({ label: {}, header: {}, tab: {}, action: {}, tip: {}, state: {}, text: {} })
