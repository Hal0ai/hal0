import { Card, Chip } from '../../../ui'
import { COPY, text } from '../copy'
import { Row } from '../Row'

/**
 * Backup and reset. The box has no route to back up, restore or reset from here
 * today, so each card says so and carries no control. Nothing on this page writes.
 */
export function BackupReset() {
  return (
    <>
      <Card title={COPY.label.backUp}>
        <Row id="se-backup" label={COPY.label.backUp} desc={text('backupNone')} tip={COPY.tip.backUp}>
          <Chip>{text('notYet')}</Chip>
        </Row>
      </Card>
      <Card title={text('restoreCard')}>
        <Row id="se-restore" label={text('restoreCard')} desc={text('restoreNone')} tip={COPY.tip.restore}>
          <Chip>{text('notYet')}</Chip>
        </Row>
      </Card>
      <Card title={COPY.label.reset}>
        <Row id="se-reset" label={COPY.label.reset} desc={text('resetNone')} tip={COPY.tip.reset}>
          <Chip>{text('notYet')}</Chip>
        </Row>
      </Card>
    </>
  )
}
