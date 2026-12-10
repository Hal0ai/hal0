// The layout of the tag map: one bubble per tag, sized by how many memories carry it.
// Pure, so it is tested without drawing.
import type { BankTag } from '../../api/v2/memory'

export const MAP_W = 372
export const MAP_H = 240
/** A bubble this big is wide enough to carry its name. */
export const LABEL_MIN_R = 18

export interface Bubble extends BankTag {
  x: number
  y: number
  r: number
  /** Which of the map's colours it takes, 0 to 4. */
  tone: number
}

/**
 * The tag without its `namespace:` prefix, cut to 16 letters. The full tag stays in the tip and is what filters.
 * A tag that is only a prefix keeps the whole tag.
 */
export function shortTagLabel(tag: string): string {
  const stripped = tag.replace(/^[a-z0-9_]+:/i, '')
  const base = stripped || tag
  return base.length > 16 ? `${base.slice(0, 15)}…` : base
}

/** Place the bubbles, biggest first, on a spiral from the centre, none touching another. */
export function layoutBubbles(tags: BankTag[]): Bubble[] {
  const maxN = Math.max(1, ...tags.map((t) => t.count))
  const wide = (c: number) => 11 + Math.sqrt(c / maxN) * 31
  // A bank with many tags gets smaller bubbles: together they take a third of the map at most.
  const area = tags.reduce((sum, t) => sum + Math.PI * wide(t.count) ** 2, 0)
  const scale = area > 0 ? Math.min(1, Math.sqrt((MAP_W * MAP_H * 0.33) / area)) : 1
  const sized = tags
    .map((t, i) => ({ ...t, tone: i % 5, r: Math.max(3, wide(t.count) * scale) }))
    .sort((a, b) => b.r - a.r)
  const placed: Bubble[] = []
  for (const t of sized) {
    let spot: { x: number; y: number } | null = placed.length === 0 ? { x: MAP_W / 2, y: MAP_H / 2 } : null
    for (let a = 0, d = 30; spot === null && d <= MAP_W; a += 0.3, d += 0.5) {
      const x = MAP_W / 2 + d * Math.cos(a)
      const y = MAP_H / 2 + d * Math.sin(a) * 0.72
      const clear = placed.every((p) => Math.hypot(p.x - x, p.y - y) > p.r + t.r + 4)
      if (clear && x - t.r > 4 && x + t.r < MAP_W - 4 && y - t.r > 4 && y + t.r < MAP_H - 4) spot = { x, y }
    }
    // A bubble with no room left is not drawn; the list below the map still names its tag.
    if (spot) placed.push({ ...t, ...spot })
  }
  return placed
}
