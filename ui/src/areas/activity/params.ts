import type { Route } from '../../app/route'

/** Change one filter of the route and keep the rest. An empty value drops the filter. */
export function withParam(route: Route, key: string, value: string | null): Route {
  const params = { ...route.params }
  if (value === null || value === '') delete params[key]
  else params[key] = value
  return { ...route, params }
}
