import { emptyCopy, type Copy } from '../ui/copy-type'

export const COPY: Copy = {
  ...emptyCopy(),
  label: {
    chat: 'Chat',
    agents: 'Agents',
    slots: 'Slots and models',
    slotsShort: 'Slots',
    image: 'Image',
    memory: 'Memory',
    board: 'Board',
    activity: 'Activity',
    settings: 'Settings',
    nav: 'Areas',
    key: 'Admin key',
    signedIn: 'Admin',
  },
  action: { retry: 'Retry', close: 'Close', signIn: 'Sign in', signOut: 'Sign out' },
  text: {
    slotCount: 'Slots holding a model, out of all slots',
    notBuilt: 'This part is not built yet.',
    noMemoryEngine: 'The memory engine is not available on this box.',
    areaFailed: 'This area failed to load.',
    signOutFailed: 'Could not sign out. Try again.',
    signInFailed: 'Sign in failed.',
  },
}
