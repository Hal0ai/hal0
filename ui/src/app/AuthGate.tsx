import { useEffect, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { apiPost } from '../api/client'
import { ENDPOINTS } from '../api/endpoints'
import { useAuthStatus, type AuthStatus } from '../api/hooks/useAuthStatus'
import { useAuthChallengeStore } from '../stores/useAuthChallengeStore'
import { Banner, Button, Field, Modal, TextInput } from '../ui'
import { COPY } from './copy'

/** Sign-in is asked for when this session is anonymous and the box refuses it, or a request was refused. */
export function needsSignIn(s: AuthStatus | undefined, challenged: boolean): boolean {
  if (challenged) return true
  if (!s) return false
  if (s.tier === 'admin' || s.tier === 'client') return false
  return Boolean(s.auth_required || s.admin_sign_in_required)
}

/** Full page: this session is anonymous and the box refuses it, so there is no app to show yet. */
function SignIn() {
  const qc = useQueryClient()
  const [key, setKey] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)
  const submit = async () => {
    setPending(true)
    setError(null)
    try {
      await apiPost(ENDPOINTS.authLogin, { key })
      setKey('')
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
          <KeyInput value={key} onChange={setKey} invalid={error !== null} />
        </Field>
        {error ? <Banner tone="err" title={error} /> : null}
        <Button variant="primary" pending={pending} disabled={key === ''} onClick={() => void submit()}>
          {COPY.action.signIn}
        </Button>
      </form>
    </div>
  )
}

function KeyInput({ value, onChange, invalid, disabled }: { value: string; onChange: (v: string) => void; invalid: boolean; disabled?: boolean }) {
  return (
    <TextInput
      secret
      autoFocus
      autoComplete="current-password"
      value={value}
      onChange={onChange}
      mono
      invalid={invalid}
      disabled={disabled}
      placeholder={COPY.label.keyPlaceholder}
      label={COPY.label.key}
    />
  )
}

/**
 * A refused action, or the operator's own sign-in: a modal over the app, so the app and any half-filled form stay
 * mounted. After sign-in the refused action runs again; closing it leaves that action failed.
 */
function SignInChallenge() {
  const qc = useQueryClient()
  const open = useAuthChallengeStore((s) => s.open)
  const dismiss = useAuthChallengeStore((s) => s.dismiss)
  const retry = useAuthChallengeStore((s) => s.retry)
  const hasPending = useAuthChallengeStore((s) => s.pending !== null)
  const [key, setKey] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)
  useEffect(() => {
    if (!open) {
      setKey('')
      setError(null)
    }
  }, [open])
  const submit = async () => {
    if (key === '' || pending) return
    setPending(true)
    setError(null)
    try {
      await apiPost(ENDPOINTS.authLogin, { key })
      setKey('')
      await qc.invalidateQueries({ queryKey: ['auth-status'] })
      // Panels that were refused while signed out sit on a cached error: refetch them, without waiting on the page.
      void qc.invalidateQueries()
      await retry()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(COPY.text.signInFailed))
    } finally {
      setPending(false)
    }
  }
  return (
    <Modal
      open={open}
      onClose={dismiss}
      size="sm"
      title={COPY.tip.challengeTitle}
      purpose={hasPending ? COPY.tip.challengeRetry : COPY.tip.challengePlain}
      pending={pending}
      notice={error ? <Banner tone="err" title={error} /> : null}
      onSubmit={() => void submit()}
      footer={
        <>
          <Button variant="ghost" onClick={dismiss} disabled={pending}>
            {COPY.action.close}
          </Button>
          <Button variant="primary" pending={pending} disabled={key === ''} onClick={() => void submit()}>
            {hasPending ? COPY.action.signInRetry : COPY.action.signIn}
          </Button>
        </>
      }
    >
      <div data-testid="sign-in-challenge">
        <Field label={COPY.label.key}>
          <KeyInput value={key} onChange={setKey} invalid={error !== null} />
        </Field>
      </div>
    </Modal>
  )
}

export function AuthGate({ children }: { children: ReactNode }) {
  const q = useAuthStatus()
  // While the dialog is up the app stays mounted under it, even when a background read learns the session is gone.
  const challenged = useAuthChallengeStore((s) => s.open)
  if (!challenged && needsSignIn(q.data, false)) return <SignIn />
  return (
    <>
      {children}
      <SignInChallenge />
    </>
  )
}
