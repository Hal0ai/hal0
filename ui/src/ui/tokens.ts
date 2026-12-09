// Token names mirror ui/src/ui/tokens.css (tokens.test.ts keeps them equal).
export const TOKEN_NAMES = [
  'accent', 'accent-hover', 'accent-soft', 'accent-line', 'accent-bg',
  'bg', 'bg-1', 'bg-2', 'bg-3', 'bg-4', 'scrim',
  'fg', 'fg-2', 'fg-3', 'fg-4', 'fg-5',
  'line', 'line-soft', 'line-strong',
  'ok', 'ok-soft', 'ok-line', 'warn', 'warn-soft', 'warn-line',
  'err', 'err-soft', 'err-line', 'info', 'info-soft', 'info-line',
  'mem', 'mem-soft', 'mem-line',
  'se-nav-w', 'se-ic', 'se-ctl-h', 'se-inp-w', 'se-row-x', 'se-radio', 'se-bar-w', 'se-bar-x', 'se-use-h', 'se-legend-w', 'se-kind-w', 'se-hw-ic', 'se-gl', 'se-pad-main', 'se-pad-bottom', 'se-pad-bottom-phone', 'se-search-h', 'sessions-w', 'thread-w', 'head-h', 'title-max', 'lede-max', 'text-hero', 'text-brand', 'text-base', 'ctrl-h', 'ctrl-h-sm', 'radius-board', 'radius-card', 'radius-ctl', 'board-glow', 'cord-w', 'input-min', 'dot-size', 'rail-h', 'starter-w', 'home-top', 'tracking-tight', 'tracking-snug', 'list-w', 'list-w-narrow', 'page-max', 'pick-min', 'files-max', 'ctrl-h-md', 'jack-h', 'radius-tile', 'sess-pad', 'sess-pad-end', 'thread-pad', 'thread-top', 'starter-gap', 'home-lede-gap',
  'font-sans', 'font-mono',
  'text-xs', 'text-sm', 'text-md', 'text-lg', 'text-xl',
  'weight-normal', 'weight-medium', 'weight-bold',
  'leading-tight', 'leading-normal',
  'space-1', 'space-2', 'space-3', 'space-4', 'space-5', 'space-6', 'space-7', 'space-8',
  'rail-w', 'bar-h', 'drawer-w', 'drawer-w-wide', 'modal-w', 'dialog-w-sm', 'dialog-w-md', 'dialog-w-lg', 'row-h', 'row-h-tall', 'plug-h', 'pill-w', 'ag-size', 'mark-size', 'mono-size',
  'icon-size', 'icon-size-sm', 'tip-max-w', 'toast-w', 'caret-w', 'caret-h', 'meter-h', 'spark-h', 'spark-w', 'col-w', 'log-h',
  'focus-w', 'border-w', 'chip-w-sm', 'chip-w-md', 'chip-w-lg',
  'rt-who', 'rt-slot', 'rt-state', 'rt-time', 'rt-mark', 'rt-car', 'rt-state-phone', 'rt-time-phone', 'rt-car-phone', 'rt-slot-phone', 'rt-jack-h',
  'radius-sm', 'radius-md', 'radius-pill',
  'shadow-pop', 'shadow-drawer',
  'z-rail', 'z-drawer', 'z-modal', 'z-menu', 'z-tip', 'z-toast',
  'dur-fast', 'rot-folded', 'rot-full', 'dur-base', 'dur-blink', 'ease-out',
  'bp-phone', 'bp-narrow',
  'lane-agent', 'lane-code', 'lane-img', 'lane-memory', 'lane-fast', 'lane-scratch', 'lane-stt', 'lane-tts', 'lane-embed', 'lane-rerank', 'lane-other', 'lane-agent-line', 'lane-code-line', 'lane-img-line', 'lane-memory-line', 'lane-fast-line', 'lane-scratch-line', 'lane-stt-line', 'lane-tts-line', 'lane-embed-line', 'lane-rerank-line', 'lane-other-line', 'lane-agent-soft', 'lane-code-soft', 'lane-img-soft', 'lane-memory-soft', 'lane-fast-soft', 'lane-scratch-soft', 'lane-stt-soft', 'lane-tts-soft', 'lane-embed-soft', 'lane-rerank-soft', 'lane-other-soft',
  'cord-w', 'where-w', 'num-w', 'state-w', 'membar-h',
] as const

export type TokenName = (typeof TOKEN_NAMES)[number]

/** Computed value of a token, for canvas and SVG charts. */
export function token(name: TokenName): string {
  return getComputedStyle(document.documentElement).getPropertyValue(`--${name}`).trim()
}
