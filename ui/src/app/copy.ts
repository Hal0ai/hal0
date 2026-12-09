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
    keyPlaceholder: 'admin key',
    challengeEyebrow: 'Sign-in required',
    signedIn: 'Admin',
  },
  action: { retry: 'Retry', close: 'Close', signIn: 'Sign in', signInRetry: 'Sign in, retry', signOut: 'Sign out' },
  tip: {
    challengeTitle: 'This box is reachable from your network',
    challengeRetry: 'Other devices on your network can reach this box, so changes need the admin key. Sign in once and the action you just tried will retry automatically.',
    challengePlain: 'Other devices on your network can reach this box, so it needs the admin key. Sign in once to manage it from this browser.',
  },
  text: {
    slotCount: 'Slots holding a model, out of all slots',
    notBuilt: 'This part is not built yet.',
    noMemoryEngine: 'The memory engine is not available on this box.',
    areaFailed: 'This area failed to load.',
    signOutFailed: 'Could not sign out. Try again.',
    signInFailed: 'Sign in failed.',
  },
}
