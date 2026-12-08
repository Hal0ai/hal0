import { emptyCopy, type Copy } from '../ui/copy-type'

export const COPY: Copy = {
  ...emptyCopy(),
  label: {
    chat: 'Chat',
    agents: 'Agents',
    slots: 'Slots and models',
    slotsShort: 'Slots',
    memory: 'Memory',
    activity: 'Activity',
    settings: 'Settings',
  },
  action: { retry: 'Retry', close: 'Close' },
  text: {
    notBuilt: 'This part is not built yet.',
    areaFailed: 'This area failed to load.',
  },
}
