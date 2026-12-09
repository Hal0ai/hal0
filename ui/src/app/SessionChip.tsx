import { useAuthStatus } from '../api/hooks/useAuthStatus'
import { useLogout } from '../api/v2'
import { Button, Chip } from '../ui'
import { COPY } from './copy'

export function SessionChip() {
  const { data } = useAuthStatus()
  const logout = useLogout()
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
