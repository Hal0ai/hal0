import { Component, type ReactNode } from 'react'
import { ToastHost, Unavailable } from '../ui'
import { AREAS } from './areas'
import { COPY } from './copy'
import { Rail } from './Rail'
import { TopBar } from './TopBar'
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

export function Shell() {
  const [route, go] = useRoute()
  const area = AREAS.find((a) => a.id === route.area) ?? AREAS[0]
  return (
    <div className="app-shell">
      <Rail active={area.id} onGo={(id) => go({ area: id, params: {} })} />
      <div className="app-content">
        <TopBar />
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
