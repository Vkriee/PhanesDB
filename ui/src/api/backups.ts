// @role: 更新迁移备份列表查询与清理接口
import { apiGet, apiPost } from '../api'
import type { MigrationBackupsResponse } from '../types'

export function fetchMigrationBackups(
  signal?: AbortSignal,
): Promise<MigrationBackupsResponse> {
  return apiGet<MigrationBackupsResponse>('/api/backups', signal)
}

export function deleteMigrationBackup(
  backupId: string,
  signal?: AbortSignal,
): Promise<MigrationBackupsResponse> {
  return apiPost<MigrationBackupsResponse>(
    '/api/backups/delete',
    { backup_id: backupId },
    signal,
  )
}

export function clearAllMigrationBackups(
  signal?: AbortSignal,
): Promise<MigrationBackupsResponse> {
  return apiPost<MigrationBackupsResponse>('/api/backups/clear', {}, signal)
}
