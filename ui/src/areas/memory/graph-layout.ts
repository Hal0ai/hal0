import {
  forceCenter,
  forceLink,
  forceManyBody,
  forceSimulation,
  type SimulationLinkDatum,
  type SimulationNodeDatum,
} from 'd3-force'

export interface GraphNode {
  id: string
}

export interface GraphLink {
  a: string
  b: string
}

/** A node the simulation knows by name. */
interface SimNode extends SimulationNodeDatum {
  id: string
}

export interface Placed {
  id: string
  x: number
  y: number
}

/** The margin the layout keeps around the canvas, in the graph's own coordinate space. */
const PAD = 24

/** A fixed random source, so the same input always draws the same picture. */
function seeded(seed: number): () => number {
  let s = seed >>> 0
  return () => {
    s = (s * 1664525 + 1013904223) >>> 0
    return s / 4294967296
  }
}

/**
 * The graph layout: a fixed seed and a fixed tick count, so it never flickers
 * between two renders of the same memories.
 */
export function layout(nodes: GraphNode[], links: GraphLink[], size: { w: number; h: number }, ticks: number): Placed[] {
  const simNodes: SimNode[] = nodes.map((n) => ({ id: n.id }))
  const simLinks: SimulationLinkDatum<SimNode>[] = links.map((l) => ({ source: l.a, target: l.b }))
  const sim = forceSimulation<SimNode>(simNodes)
    .randomSource(seeded(42))
    .force(
      'link',
      forceLink<SimNode, SimulationLinkDatum<SimNode>>(simLinks)
        .id((d) => d.id)
        .distance(130)
        .strength(0.15),
    )
    .force('charge', forceManyBody().strength(-520))
    .force('center', forceCenter(size.w / 2, size.h / 2))
    .stop()
  sim.tick(Math.max(0, Math.floor(ticks)))
  return simNodes.map((n) => ({
    id: String(n.id),
    x: Math.min(size.w - PAD, Math.max(PAD, n.x ?? size.w / 2)),
    y: Math.min(size.h - PAD, Math.max(PAD, n.y ?? size.h / 2)),
  }))
}
