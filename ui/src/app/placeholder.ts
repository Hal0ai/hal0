import { createElement, type ComponentType } from 'react'
import { EmptyState } from '../ui'
import type { Route } from './route'

/** The View an area ships until its lane lands. */
export const placeholderView = (title: string): ComponentType<{ route: Route }> =>
  function Placeholder() {
    return createElement(EmptyState, { title })
  }
