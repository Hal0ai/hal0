/** Every area and tab at the wide size. SHOT_ONLY filters by name. */
import { AREAS, WIDE, open, shoot, test } from './shot'

const only = process.env.SHOT_ONLY ? new RegExp(process.env.SHOT_ONLY) : null

for (const [area, tabs] of AREAS) {
  for (const tab of tabs) {
    const name = tab ? `${area}-${tab}` : area
    if (only && !only.test(name)) continue
    test(name, async ({ page }) => {
      await open(page, `#${tab ? `${area}/${tab}` : area}`, WIDE)
      await shoot(page, name)
    })
  }
}
