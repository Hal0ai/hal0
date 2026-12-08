/** Every area at the phone size, the shell's narrow layout. SHOT_ONLY filters by name. */
import { AREAS, PHONE, open, shoot, test } from './shot'

const only = process.env.SHOT_ONLY ? new RegExp(process.env.SHOT_ONLY) : null

for (const [area, tabs] of AREAS) {
  for (const tab of tabs) {
    const name = `phone-${tab ? `${area}-${tab}` : area}`
    if (only && !only.test(name)) continue
    test(name, async ({ page }) => {
      await open(page, `#${tab ? `${area}/${tab}` : area}`, PHONE)
      await shoot(page, name)
    })
  }
}
