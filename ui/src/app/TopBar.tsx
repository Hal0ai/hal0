import { Bell } from './Bell'
import { SessionChip } from './SessionChip'

export function TopBar() {
  return (
    <div className="app-topbar">
      <Bell />
      <SessionChip />
    </div>
  )
}
