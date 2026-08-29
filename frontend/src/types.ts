export type ProjectKind = 'single_clip' | 'reference' | 'story' | 'continuation' | 'library'

export interface TaskProgress {
  determinate: boolean
  current: number | null
  total: number | null
}

export interface StudioTask {
  id: string
  project_id: string
  operation: string
  status: string
  stage: string
  message: string
  progress: TaskProgress
  result: Record<string, any>
  error: Record<string, any>
  created_at: number
  updated_at: number
  can_cancel: boolean
  can_retry: boolean
  safe_to_leave: boolean
}

export interface Asset {
  id: string
  project_id: string
  kind: string
  name: string
  mime_type: string
  metadata: Record<string, any>
  provenance: Record<string, any>
  url: string
}

export interface Timeline {
  version: number
  clips: Array<Record<string, any>>
  subtitle: Record<string, any>
  bgm: Record<string, any>
  export: Record<string, any>
}

export interface Project {
  id: string
  name: string
  kind: ProjectKind
  status: string
  cover_url?: string | null
  cover_asset_id?: string | null
  cover_mime_type?: string | null
  legacy_id?: string | null
  config: Record<string, any>
  document: Record<string, any>
  created_at: number
  updated_at: number
  assets?: Asset[]
  timeline?: Timeline
  tasks?: StudioTask[]
  story?: Record<string, any>
  /** Set by the backend when the legacy story Bible could not be read. The UI
   *  must surface this instead of rendering an empty-state "nothing yet". */
  story_error?: string
  active_task?: StudioTask
}
