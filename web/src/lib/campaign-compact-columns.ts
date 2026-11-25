export const CAMPAIGN_COMPACT_LAYOUT_REVISION = 1

// Restore the published campaign layout once, without resetting Scroll settings
// or overwriting column choices made after this restoration.
export function migrateCampaignCompactColumns(
  resourceKey: string,
  saved: Record<string, unknown> | null,
  defaults: readonly string[],
): Record<string, unknown> | null {
  if (
    resourceKey !== 'campaigns' ||
    !saved ||
    typeof saved !== 'object' ||
    Array.isArray(saved) ||
    (typeof saved.campaignCompactLayoutRevision === 'number' &&
      saved.campaignCompactLayoutRevision >= CAMPAIGN_COMPACT_LAYOUT_REVISION)
  ) return saved

  return {
    ...saved,
    compactKeys: [...defaults],
    campaignCompactLayoutRevision: CAMPAIGN_COMPACT_LAYOUT_REVISION,
  }
}
