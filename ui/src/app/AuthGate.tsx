import { useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { apiPost } from '../api/client'
import { ENDPOINTS } from '../api/endpoints'
import { useAuthStatus, type AuthStatus } from '../api/hooks/useAuthStatus'
import { useAuthChallengeStore } from '../stores/useAuthChallengeStore'
import { Banner, Button, Field, TextInput } from '../ui'
import { COPY } from './copy'

/** Sign-in is asked for when this session is anonymous and the box refuses it, or a request was refused. */
export function needsSignIn(s: AuthStatus | undefined, challenged: boolean): boolean {
  if (challenged) return true
  if (!s) return false
  if (s.tier === 'admin' || s.tier === 'client') return false
  return Boolean(s.auth_required || s.admin_sign_in_required)
}

function SignIn() {
  const qc = useQueryClient()
  const dismiss = useAuthChallengeStore((s) => s.dismiss)
  const [key, setKey] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)
  const submit = async () => {
    setPending(true)
    setError(null)
    try {
      await apiPost(ENDPOINTS.authLogin, { key })
      setKey('')
      dismiss()
      await qc.invalidateQueries()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(COPY.text.signInFailed))
    } finally {
      setPending(false)
    }
  }
  return (
    <div className="app-gate" data-testid="sign-in">
      <form
        className="app-gate-form"
        onSubmit={(e) => {
          e.preventDefault()
          void submit()
        }}
      >
        <Field label={COPY.label.key}>
          <TextInput value={key} onChange={setKey} mono invalid={error !== null} label={COPY.label.key} />
        </Field>
        {error ? <Banner tone="err" title={error} /> : null}
        <Button variant="primary" pending={pending} disabled={key === ''} onClick={() => void submit()}>
          {COPY.action.signIn}
        </Button>
      </form>
    </div>
  )
}

export function AuthGate({ children }: { children: ReactNode }) {
  const q = useAuthStatus()
  const challenged = useAuthChallengeStore((s) => s.open)
  if (needsSignIn(q.data, challenged)) return <SignIn />
  return <>{children}</>
}
