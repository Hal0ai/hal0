import { Component, type ReactNode } from 'react'
import { useAuthStatus } from '../api/hooks/useAuthStatus'
import { useLogout } from '../api/v2'
import { Button, Chip, ToastHost, Unavailable } from '../ui'
import { AREAS } from './areas'
import { COPY } from './copy'
import { Rail } from './Rail'
import { useRoute } from './route'
import './app.css'

interface BoundaryProps {
  children: ReactNode
}

/** One boundary per area: a throwing View shows Unavailable and the rail keeps working. */
class AreaBoundary extends Component<BoundaryProps, { failed: boolean }> {
  state = { failed: false }
  static getDerivedStateFromError() {
    return { failed: true }
  }
  render() {
    if (this.state.failed) {
      return <Unavailable reason={String(COPY.text.areaFailed)} retry={() => this.setState({ failed: false })} />
    }
    return this.props.children
  }
}

function SessionChip() {
  const { data } = useAuthStatus()
  const logout = useLogout()
  if (data?.tier !== 'admin') return null

  return (
    <div className="app-session">
      <Chip>{COPY.label.signedIn}</Chip>
      {logout.isError ? <span role="alert">{String(COPY.text.signOutFailed)}</span> : null}
      <Button
        variant="ghost"
        size="sm"
        pending={logout.isPending}
        onClick={() => logout.mutate()}
      >
        {COPY.action.signOut}
      </Button>
    </div>
  )
}

export function Shell() {
  const [route, go] = useRoute()
  const area = AREAS.find((a) => a.id === route.area) ?? AREAS[0]
  return (
    <div className="app-shell">
      <Rail active={area.id} onGo={(id) => go({ area: id, params: {} })} />
      <div className="app-content">
        <SessionChip />
        <main className="app-main" data-area={area.id}>
          <AreaBoundary key={area.id}>
            <area.View route={route} />
          </AreaBoundary>
        </main>
      </div>
      <ToastHost />
    </div>
  )
}
