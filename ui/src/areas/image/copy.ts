import { emptyCopy, type Copy } from '../../ui/copy-type'

/** Every visible string of the Image area. Short labels here, sentences only in `text`. */
export const COPY: Copy = {
  ...emptyCopy(),
  label: {
    area: 'Image',
    engine: 'Engine',
    running: 'Rendering',
    waiting: 'Waiting',
    render: 'Render',
    model: 'Model',
    step: 'Step',
    elapsed: 'Elapsed',
    gpu: 'GPU',
    temp: 'Temperature',
    paused: 'Paused slots',
    logs: 'Logs',
    editor: 'Open ComfyUI',
  },
  tab: { monitor: 'Monitor' },
  action: { cancel: 'Cancel render', restart: 'Restart' },
  tip: {
    cancel: 'Cancel render',
    restart: 'Restart ComfyUI',
    editor: 'Open the ComfyUI editor in a new tab',
  },
  state: { down: 'ComfyUI is not running', starting: 'Starting', idle: 'Idle', rendering: 'Rendering', waiting: 'Renders waiting' },
  text: {
    pageTip: 'ComfyUI takes the GPU only while a render runs, then gives it back.',
    handover: 'The GPU is lent to ComfyUI while it renders. These slots are paused and come back after.',
    down: 'ComfyUI is not running.',
    noLogs: 'No log lines yet.',
    unreachable: 'The image engine did not answer.',
    cancelFailed: 'Could not cancel the render.',
    restartFailed: 'Could not restart ComfyUI.',
  },
}
