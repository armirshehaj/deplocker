// The time between two moments in whole seconds, such as "1h 4m 2s". An end
// before the start counts as no time.
export function formatDuration(startedAt: string, completedAt: string): string {
  const milliseconds = Date.parse(completedAt) - Date.parse(startedAt);
  const total = Math.max(0, Math.floor(milliseconds / 1000));

  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;

  if (hours > 0) return `${hours}h ${minutes}m ${seconds}s`;
  if (minutes > 0) return `${minutes}m ${seconds}s`;
  return `${seconds}s`;
}
