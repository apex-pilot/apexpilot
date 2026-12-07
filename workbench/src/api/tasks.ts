/**
 * 任务接口。试验台第一条真实可跑的功能就走这里 —— 只读查询，无副作用。
 *
 * 方法只保留试验台用得到的：列表与取消。其余（pause/resume/start）等有面板要用时再加，
 * 不预先摆一堆没人调的封装。
 */
import { api } from './client'

export interface TaskItem {
  id: string
  session_id: string | null
  parent_task_id: string | null
  type: string
  status: string
  input: Record<string, any> | null
  output: Record<string, any> | null
  error: string | null
  created_at: string
  started_at: string | null
  completed_at: string | null
  metadata: Record<string, any> | null
  duration_ms: number | null
}

export interface TaskListParams {
  session_id?: string
  status?: string
  type?: string
  limit?: number
  page?: number
  page_size?: number
}

export interface TaskListStats {
  total: number
  active: number
  completed: number
  failed: number
}

export interface TaskPage {
  list: TaskItem[]
  total: number
  page: number
  size: number
  stats?: TaskListStats
}

export const tasksApi = {
  /** 查询任务列表（不传 session_id 时按当前用户全量查询） */
  list(params: TaskListParams = {}) {
    const query = new URLSearchParams()
    if (params.session_id) query.set('session_id', params.session_id)
    if (params.status) query.set('status', params.status)
    if (params.type) query.set('type', params.type)
    if (params.limit) query.set('limit', String(params.limit))
    if (params.page) query.set('page', String(params.page))
    if (params.page_size) query.set('page_size', String(params.page_size))
    const qs = query.toString()
    return api.get<TaskItem[] | TaskPage>(`/tasks${qs ? `?${qs}` : ''}`)
  },
  get: (id: string) => api.get<TaskItem>(`/tasks/${id}`),
  cancel: (id: string) => api.post<TaskItem>(`/tasks/${id}/cancel`),
}
