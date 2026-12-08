import { EmptyState } from '../../ui'
import { COPY } from './copy'

/** Memory's own models (embedding, reranking, decision). Their view is built separately; the mental models moved to the Knowledge tab. */
export function ModelsTab() {
  return <EmptyState title={COPY.text.modelsTabPending} />
}
