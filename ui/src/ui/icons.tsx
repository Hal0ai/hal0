// Icon paths ported from the 2.0 prototype's icon map. Strokes use currentColor only.
export type IconName =
  | 'chat'
  | 'image'
  | 'agents'
  | 'slots'
  | 'memory'
  | 'activity'
  | 'board'
  | 'settings'
  | 'down'
  | 'up'
  | 'right'
  | 'left'
  | 'close'
  | 'clip'
  | 'send'
  | 'stop'
  | 'plus'
  | 'search'
  | 'file'
  | 'info'
  | 'edit'
  | 'dots'
  | 'pin'
  | 'caret'
  | 'folder'
  | 'menu'
  | 'map'
  | 'bolt'
  | 'tool'
  | 'box'
  | 'bank'
  | 'lock'
  | 'bell'
  | 'key'
  | 'recall'
  | 'save'
  | 'warn'
  | 'hand'
  | 'ok'
  | 'x'
  | 'link'
  | 'copy'
  | 'trash'
  | 'refresh'
  | 'play'
  | 'put'
  | 'pause'
  | 'eye'
  | 'update'
  | 'back'
  | 'hash'
  | 'mic'
  | 'speaker'
  | 'download'
  | 'export'
  | 'import'
  | 'chip'

export const ICON_PATHS: Record<IconName, string> = {
  'image': '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="10" r="1.6"/><path d="m4 18 5-5 4 4 3-3 4 4"/>',
  'chat': '<path d="M4 5h16v11H9l-5 4z"/>',
  'agents': '<circle cx="9" cy="8" r="3.2"/><path d="M3 19c.8-3.3 3.2-5 6-5s5.2 1.7 6 5"/><circle cx="17.5" cy="9" r="2.4"/><path d="M16 14.2c2.4.2 4 1.7 4.6 4.3"/>',
  'slots': '<rect x="3" y="4" width="18" height="5" rx="1.5"/><rect x="3" y="15" width="18" height="5" rx="1.5"/><circle cx="7" cy="6.5" r=".9" fill="currentColor"/><circle cx="7" cy="17.5" r=".9" fill="currentColor"/>',
  'memory': '<ellipse cx="12" cy="6" rx="7" ry="2.6"/><path d="M5 6v6c0 1.4 3.1 2.6 7 2.6s7-1.2 7-2.6V6"/><path d="M5 12v6c0 1.4 3.1 2.6 7 2.6s7-1.2 7-2.6v-6"/>',
  'board': '<rect x="3" y="4" width="5" height="16" rx="1"/><rect x="10" y="4" width="5" height="10" rx="1"/><rect x="17" y="4" width="4" height="13" rx="1"/>',
  'activity': '<path d="M3 12h4l3-7 4 14 3-7h4"/>',
  'settings': '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-2.9 1.2V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-2.9-1.2l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1A1.7 1.7 0 0 0 3 14.1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.2-2.9l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 2.9 1.2l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9c.3.6.9 1 1.5 1H21a2 2 0 1 1 0 4h-.1c-.6 0-1.2.4-1.5 1z"/>',
  'down': '<path d="m6 9 6 6 6-6"/>',
  'up': '<path d="m18 15-6-6-6 6"/>',
  'right': '<path d="m9 6 6 6-6 6"/>',
  'left': '<path d="m15 6-6 6 6 6"/>',
  'close': '<path d="M6 6l12 12M18 6 6 18"/>',
  'clip': '<path d="m21 11-8.6 8.6a5 5 0 0 1-7-7L14 4a3.3 3.3 0 0 1 4.7 4.7l-8.6 8.6a1.7 1.7 0 0 1-2.4-2.4l8-8"/>',
  'send': '<path d="M12 19V5M6 11l6-6 6 6"/>',
  'stop': '<rect x="7" y="7" width="10" height="10" rx="2"/>',
  'plus': '<path d="M12 5v14M5 12h14"/>',
  'search': '<circle cx="11" cy="11" r="6.5"/><path d="m20 20-4-4"/>',
  'file': '<path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4"/>',
  'info': '<circle cx="12" cy="12" r="9"/><path d="M12 11v5"/><circle cx="12" cy="7.8" r=".6" fill="currentColor"/>',
  'edit': '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="m13.5 6.5 4 4"/>',
  'dots': '<circle cx="5" cy="12" r="1.7"/><circle cx="12" cy="12" r="1.7"/><circle cx="19" cy="12" r="1.7"/>',
  'pin': '<path d="M9 4h6l-1 6 4 3v2H6v-2l4-3z"/><path d="M12 15v5"/>',
  'caret': '<path d="M6 9l6 6 6-6"/>',
  'folder': '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
  'menu': '<path d="M4 7h16M4 12h16M4 17h10"/>',
  'map': '<circle cx="5" cy="6" r="2"/><circle cx="19" cy="6" r="2"/><circle cx="12" cy="18" r="2"/><circle cx="12" cy="10" r="2.4"/><path d="M6.7 7l3.4 2M17.3 7l-3.4 2M12 12.4V16"/>',
  'bolt': '<path d="M13 3 5 13h6l-1 8 8-10h-6z"/>',
  'box': '<path d="M21 8 12 3 3 8v8l9 5 9-5z"/><path d="m3 8 9 5 9-5M12 13v8"/>',
  'tool': '<path d="M14.7 6.3a4 4 0 0 0-5.4 5.2L3 17.8V21h3.2l6.3-6.3a4 4 0 0 0 5.2-5.4l-2.6 2.6-2.6-.5-.5-2.6z"/>',
  'bank': '<ellipse cx="12" cy="6" rx="7" ry="2.6"/><path d="M5 6v12c0 1.4 3.1 2.6 7 2.6s7-1.2 7-2.6V6"/>',
  'bell': '<path d="M6 16v-5a6 6 0 0 1 12 0v5l2 2H4z"/><path d="M10 21h4"/>',
  'lock': '<rect x="5" y="11" width="14" height="9" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
  'key': '<circle cx="8" cy="15" r="4"/><path d="m11 12 9-9M17 6l3 3"/>',
  'recall': '<path d="M3 12a9 9 0 1 0 3-6.7"/><path d="M3 4v4h4"/>',
  'save': '<path d="M12 4v11M7 10l5 5 5-5M5 20h14"/>',
  'warn': '<path d="M12 3 2 20h20z"/><path d="M12 10v4M12 17v.01"/>',
  'hand': '<path d="M12 3v9M8.5 5v8M15.5 5v8M5 10v5a7 7 0 0 0 14 0V8"/>',
  'ok': '<path d="m5 12 5 5 9-10"/>',
  'x': '<path d="M6 6l12 12M18 6 6 18"/>',
  'link': '<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>',
  'copy': '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h8"/>',
  'trash': '<path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/>',
  'refresh': '<path d="M20 12a8 8 0 1 1-2.3-5.7"/><path d="M20 4v5h-5"/>',
  'play': '<path d="M8 5.5v13l11-6.5z"/>',
  'put': '<path d="M3 12h11M10 8l4 4-4 4"/><path d="M18 5v14"/>',
  'pause': '<path d="M9 5v14M15 5v14"/>',
  'eye': '<path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
  'update': '<path d="M12 20V8M7 12l5-5 5 5M5 4h14"/>',
  'back': '<path d="M4 12a8 8 0 1 0 2.6-5.9"/><path d="M4 4v5h5"/>',
  'chip': '<rect x="6" y="6" width="12" height="12" rx="2"/><rect x="9.5" y="9.5" width="5" height="5" rx=".8"/><path d="M9 3v3M15 3v3M9 18v3M15 18v3M3 9h3M3 15h3M18 9h3M18 15h3"/>',
  'hash': '<path d="M9 4 7 20M17 4l-2 16M4 9h17M3 15h17"/>',
  'mic': '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/>',
  'download': '<path d="M12 3v12M8 11l4 4 4-4"/><path d="M4 15v4a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-4"/>',
  'export': '<path d="M12 15V4M8 8l4-4 4 4"/><path d="M5 13v6h14v-6"/>',
  'import': '<path d="M12 3v9M8 8l4 4 4-4"/><path d="M3 13h5l1 2h6l1-2h5v6a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z"/>',
  'speaker': '<path d="M4 10v4h3l5 4V6l-5 4z"/><path d="M16 9a4 4 0 0 1 0 6M18.5 6.5a8 8 0 0 1 0 11"/>',
}
