// The tool steps of child runs. A child's steps live in that child's own event history, so
// each opened child reads its stream once and keeps only the steps; a stream that ends or
// breaks is closed rather than retried, because the steps it already gave stay on screen.
import { useEffect, useMemo, useState } from "react";
import { V2 } from "../../api/v2/endpoints";
import type { RichState, Step } from "../../api/v2/types";
import {
  EMPTY_RICH,
  RUN_EVENT_TYPES,
  parseRunEvent,
  reduceRich,
} from "./events";

export function useChildSteps(runIds: string[]): Record<string, Step[]> {
  const [steps, setSteps] = useState<Record<string, Step[]>>({});
  const key = useMemo(() => [...new Set(runIds)].sort().join("|"), [runIds]);

  useEffect(() => {
    const ids = key ? key.split("|") : [];
    const rich: Record<string, RichState> = {};
    const sources = ids.map((id) => {
      const source = new EventSource(V2.runEvents(id));
      const onEvent = (event: MessageEvent) => {
        let raw: unknown = null;
        try {
          raw = JSON.parse(String(event.data));
        } catch {
          return;
        }
        const parsed = parseRunEvent(raw);
        if (
          !parsed ||
          (parsed.type !== "tool.started" && parsed.type !== "tool.completed")
        )
          return;
        const next = reduceRich(rich[id] ?? EMPTY_RICH, parsed);
        if (next === rich[id]) return;
        rich[id] = next;
        setSteps((s) => ({ ...s, [id]: next.steps }));
      };
      for (const type of RUN_EVENT_TYPES)
        source.addEventListener(type, onEvent as EventListener);
      source.onerror = () => source.close();
      return source;
    });
    return () => sources.forEach((s) => s.close());
  }, [key]);

  return steps;
}
