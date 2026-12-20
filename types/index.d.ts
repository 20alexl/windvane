// windvane's $.state contract: the values its band and pane draw from.

// What the model last read from windvane: one hook-context row carrying
// windvane's tags, counted deterministically from its text.
export type WindvaneRead = {
  // ms since the epoch when the row was appended
  at: number
  // the distinct <windvane-*> tags in the row, without the prefix
  tags: string[]
  // the session banner's source (startup, resume, compact, clear) when read
  started?: string
  // rules the row named: the banner's "Rules (N, ...)" plus each rule line
  // of a <windvane-rule> block
  rules: number
  // mistakes the row showed: the AUTO-CHECK past-mistakes lines
  mistakes: number
  // the engine's margin-band nudge: the trigger is near, save now
  checkpointNow: boolean
  // the early_compaction mark's note: save at the step's end, compact if
  // the phase has closed
  checkpointAtStepEnd: boolean
  headsUp: boolean
  stall: boolean
}

// The status line's figures, written by its 10 s tick.
export type Pressure = {
  percent?: number
  checkpointCreated?: number
  // the mark the fill stands at: the engine's last call ('checkpoint'), or
  // the early_compaction row's mark under it ('early'); absent below both
  mark?: 'early' | 'checkpoint'
}

export type Line = { id: string; content: string }

// The pane's body, read from the store when /windvane opens it or Refresh
// is pressed.
export type PaneView = {
  loadedAt: number
  store: string
  project?: string
  checkpoint?: {
    created?: number
    kind?: string
    task_id?: string
    project_path?: string
    task_description?: string
    current_step?: string
    completed: string[]
    pending: string[]
    files: string[]
    warnings: string[]
    context_needed: string[]
    handoff?: string
    goal?: string
  }
  rules: Line[]
  file?: string
  mistakes: Line[]
  // What windvane last put into this session's context, by kind (sessions/<id>.delivered).
  shown?: { at: number; labels: string[] }
}

declare module 'claude-code' {
  interface PluginState {
    windvane: {
      read: WindvaneRead | null
      pressure: Pressure | null
      bandHidden: boolean
      lastFile: string | null
      pane: PaneView | null
      // compact_now asked for the compaction at the turn's end; kept here,
      // not in a module variable, so a reload before the turn ends keeps it
      compactPending: boolean
    }
  }
}
