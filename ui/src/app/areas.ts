import type { ComponentType } from 'react'
import { COPY } from './copy'
import type { IconName } from '../ui'
import type { AreaId, Route } from './route'
import { View as activity } from '../areas/activity'
import { View as agents } from '../areas/agents'
import { View as board } from '../areas/board'
import { View as chat } from '../areas/chat'
import { View as image } from '../areas/image'
import { View as memory } from '../areas/memory'
import { View as settings } from '../areas/settings'
import { View as slots } from '../areas/slots'

export interface AreaDef {
  id: AreaId
  icon: IconName
  label: string // full name, shown as the tip
  short: string // rail label
  View: ComponentType<{ route: Route }>
}

const l = COPY.label

/** The seven areas, in rail order. Chat is home. */
export const AREAS: readonly AreaDef[] = [
  { id: 'chat', icon: 'chat', label: l.chat, short: l.chat, View: chat },
  { id: 'agents', icon: 'agents', label: l.agents, short: l.agents, View: agents },
  { id: 'slots', icon: 'slots', label: l.slots, short: l.slotsShort, View: slots },
  { id: 'image', icon: 'image', label: l.image, short: l.image, View: image },
  { id: 'memory', icon: 'memory', label: l.memory, short: l.memory, View: memory },
  { id: 'board', icon: 'board', label: l.board, short: l.board, View: board },
  { id: 'activity', icon: 'activity', label: l.activity, short: l.activity, View: activity },
  { id: 'settings', icon: 'settings', label: l.settings, short: l.settings, View: settings },
]
