/** The secrets hal0 knows by name: what each is for, and what its value starts with. */
export interface SecretPreset {
  id: string
  /** Key of the copy line saying what it is for. */
  about: string
  prefix: string
  /** The usual length of a value; a shorter one only earns a warning. */
  length: number
}

export const CUSTOM = 'CUSTOM'

export const SECRET_PRESETS: SecretPreset[] = [
  { id: 'HF_TOKEN', about: 'presetHf', prefix: 'hf_', length: 37 },
  { id: 'OPENAI_API_KEY', about: 'presetOpenai', prefix: 'sk-', length: 51 },
  { id: 'ANTHROPIC_API_KEY', about: 'presetAnthropic', prefix: 'sk-ant-', length: 95 },
  { id: 'GOOGLE_API_KEY', about: 'presetGoogle', prefix: 'AIza', length: 39 },
  { id: 'GROQ_API_KEY', about: 'presetGroq', prefix: 'gsk_', length: 56 },
  { id: CUSTOM, about: 'presetCustom', prefix: '', length: 0 },
]

export const NAME_SHAPE = /^[A-Z][A-Z0-9_]{2,39}$/

export type Shape = 'empty' | 'wrong' | 'short' | 'ok'

/** How a value looks against a preset. The value itself is never kept. */
export function shapeOf(preset: SecretPreset, value: string): Shape {
  if (value === '') return 'empty'
  if (preset.prefix && !value.startsWith(preset.prefix)) return 'wrong'
  if (preset.length && value.length < preset.length) return 'short'
  return 'ok'
}

/** The preset whose prefix the value starts with; the longest prefix wins ("sk-ant-" over "sk-"). */
export function presetFor(value: string): SecretPreset | undefined {
  return [...SECRET_PRESETS].filter((p) => p.prefix).sort((a, b) => b.prefix.length - a.prefix.length).find((p) => value.startsWith(p.prefix))
}
