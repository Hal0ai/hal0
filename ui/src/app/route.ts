import { useCallback, useEffect, useState } from 'react'

export type AreaId = 'chat' | 'agents' | 'slots' | 'image' | 'memory' | 'board' | 'activity' | 'settings'

export interface Route {
  area: AreaId
  tab?: string
  id?: string
  params: Record<string, string>
}

export const AREA_IDS: readonly AreaId[] = ['chat', 'agents', 'slots', 'image', 'memory', 'board', 'activity', 'settings']

const isArea = (s: string | undefined): s is AreaId => s !== undefined && (AREA_IDS as readonly string[]).includes(s)

/** `#area/tab/id?key=value`. An empty or unknown area is the chat home. */
export function parseHash(hash: string): Route {
  const raw = hash.replace(/^#\/?/, '')
  const [pathPart, query = ''] = raw.split('?', 2)
  const [area, tab, id] = pathPart.split('/')
  const params: Record<string, string> = {}
  new URLSearchParams(query).forEach((v, k) => {
    params[k] = v
  })
  if (!isArea(area)) return { area: 'chat', params: {} }
  const dec = (s?: string) => (s ? decodeURIComponent(s) : undefined)
  return { area, tab: dec(tab), id: dec(id), params }
}

export function toHash(route: Route): string {
  const parts: string[] = [route.area]
  if (route.tab !== undefined) parts.push(encodeURIComponent(route.tab))
  if (route.id !== undefined) {
    if (route.tab === undefined) parts.push('')
    parts.push(encodeURIComponent(route.id))
  }
  const q = new URLSearchParams(route.params).toString()
  return `#${parts.join('/')}${q ? `?${q}` : ''}`
}

export function useRoute(): [Route, (next: Route) => void] {
  const [route, setRoute] = useState<Route>(() => parseHash(window.location.hash))
  useEffect(() => {
    const on = () => setRoute(parseHash(window.location.hash))
    window.addEventListener('hashchange', on)
    return () => window.removeEventListener('hashchange', on)
  }, [])
  const go = useCallback((next: Route) => {
    window.location.hash = toHash(next)
  }, [])
  return [route, go]
}
