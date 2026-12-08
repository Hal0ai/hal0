import { QueryClientProvider } from '@tanstack/react-query'
import { queryClient } from '../lib/queryClient'
import { AuthGate } from './AuthGate'
import { Shell } from './Shell'

export function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <AuthGate>
        <Shell />
      </AuthGate>
    </QueryClientProvider>
  )
}
