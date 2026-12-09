import { useAuthStatus } from '../api/hooks/useAuthStatus'
import { useLogout } from '../api/v2'
import { useAuthChallengeStore } from '../stores/useAuthChallengeStore'
import { Button, Chip } from '../ui'
import { COPY } from './copy'

export function SessionChip() {
  const { data } = useAuthStatus()
  const logout = useLogout()
  const prompt = useAuthChallengeStore((s) => s.prompt)
  // Browsing without a session while a key exists: the chip is the way in. With no key set there is nothing to sign in to.
  if (data && data.tier !== 'admin') {
    return data.admin_gated ? (
      <Button variant="ghost" size="sm" onClick={() => prompt()}>
        {COPY.action.signIn}
      </Button>
    ) : null
  }
  if (data?.tier !== 'admin') return null

  return (
    <>
      <Chip>{COPY.label.signedIn}</Chip>
      {logout.isError ? <span role="alert">{String(COPY.text.signOutFailed)}</span> : null}
      <Button variant="ghost" size="sm" pending={logout.isPending} onClick={() => logout.mutate()}>
        {COPY.action.signOut}
      </Button>
    </>
  )
}
