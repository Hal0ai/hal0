// The chat's view of a running turn: the run kit's stream, unchanged. The turn falls back to plain
// text inside the kit when the rich view cannot be trusted.
export { EMPTY_RICH } from '../../features/runs/events'
export { useRunStream as useChatStream } from '../../features/runs/useRunStream'
