import { createElement, type ComponentType } from 'react'
import { V2, useAreaQuery } from '../api/v2'
import { EmptyState, Unavailable } from '../ui'
import type { Route } from './route'

/** The View an area ships until its lane lands. It probes one route so the Unavailable path is exercised end to end. */
export const placeholderView = (title: string): ComponentType<{ route: Route }> =>
  function Placeholder() {
    const probe = useAreaQuery<unknown>(['placeholder', title], V2.agents)
    if (probe.status === 'unavailable') return createElement(Unavailable, { reason: probe.reason, retry: probe.retry })
    return createElement(EmptyState, { title })
  }
