import { cloneElement, type ReactElement } from 'react'

export interface TipProps {
  text: string
  children: ReactElement<{ 'data-tip'?: string; tabIndex?: number }>
}

/** Hover and focus text. The rule lives in base.css on `[data-tip]`. */
export function Tip({ text, children }: TipProps) {
  const tabIndex = children.props.tabIndex ?? 0
  return cloneElement(children, { 'data-tip': text, tabIndex })
}
