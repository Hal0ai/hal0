// A turn that throws while it renders falls back to the plain text of the same reply, so the
// words are never lost to a broken renderer.
import { Component, type ReactNode } from 'react'

export interface TurnBoundaryProps {
  text: string
  fallback(text: string): ReactNode
  children: ReactNode
}

interface BoundaryState {
  failed: boolean
}

class Boundary extends Component<TurnBoundaryProps, BoundaryState> {
  state: BoundaryState = { failed: false }

  static getDerivedStateFromError(): BoundaryState {
    return { failed: true }
  }

  render() {
    if (this.state.failed) return this.props.fallback(this.props.text)
    return this.props.children
  }
}

export function TurnBoundary({ text, fallback, children }: TurnBoundaryProps) {
  return (
    <Boundary text={text} fallback={fallback}>
      {children}
    </Boundary>
  )
}
