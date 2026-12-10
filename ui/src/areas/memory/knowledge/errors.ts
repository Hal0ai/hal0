// A failed request in one short sentence. Ported from v1.9.0 knowledge-pure.ts (shortError).

const UNEXPLAINED = 'The engine did not say why.'

function messageIn(value: unknown, depth = 0): string | null {
  if (typeof value === 'string') return value.trim() || null
  if (!value || typeof value !== 'object' || depth > 3) return null
  const fields = value as Record<string, unknown>
  for (const key of ['message', 'detail', 'error', 'error_message', 'reason']) {
    const found = messageIn(fields[key], depth + 1)
    if (found) return found
  }
  return null
}

/**
 * An error as one short sentence. An `Error` gives its message; a JSON body gives the message
 * inside it; anything longer than one sentence is cut to its first, and to `max` characters.
 * Never JSON, never empty.
 */
export function shortError(input: unknown, max = 160): string {
  let message = input instanceof Error ? input.message : messageIn(input)
  if (!message) return UNEXPLAINED
  const trimmed = message.trim()
  if (/^[[{]/.test(trimmed)) {
    try {
      message = messageIn(JSON.parse(trimmed))
    } catch {
      message = null
    }
    if (!message) return UNEXPLAINED
  }
  const flat = message.replace(/\s+/g, ' ').trim()
  const sentence = /^.*?[.!?](?=\s|$)/.exec(flat)?.[0] ?? flat
  if (sentence.length <= max) return sentence
  return `${sentence.slice(0, max - 1).trimEnd()}…`
}
