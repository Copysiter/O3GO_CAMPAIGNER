import { describe, expect, it } from 'vitest'
import {
  CAMPAIGN_COMPACT_LAYOUT_REVISION,
  migrateCampaignCompactColumns,
} from '../src/lib/campaign-compact-columns'

const defaults = ['name', 'status', 'msg_total', 'msg_delivered']

describe('campaign compact layout restoration', () => {
  it('restores the published layout from the saved custom columns in the screenshot', () => {
    const saved = {
      version: 2,
      mode: 'compact',
      hidden: ['webhook_url'],
      compactKeys: ['msg_failed', 'msg_undelivered', 'msg_sent', 'user_id', 'name'],
    }
    const restored = migrateCampaignCompactColumns('campaigns', saved, defaults)

    expect(restored).toEqual({
      ...saved,
      compactKeys: defaults,
      campaignCompactLayoutRevision: CAMPAIGN_COMPACT_LAYOUT_REVISION,
    })
    expect(saved.compactKeys).toEqual([
      'msg_failed', 'msg_undelivered', 'msg_sent', 'user_id', 'name',
    ])
  })

  it('preserves Scroll visibility, mode, table version and other saved preferences', () => {
    const saved = {
      version: 2,
      mode: 'scroll',
      hidden: ['id', 'webhook_url', 'android_names'],
      compactKeys: ['tags', 'name'],
      extraPreference: { untouched: true },
    }
    const restored = migrateCampaignCompactColumns('campaigns', saved, defaults)

    expect(restored).toEqual({
      ...saved,
      compactKeys: defaults,
      campaignCompactLayoutRevision: CAMPAIGN_COMPACT_LAYOUT_REVISION,
    })
    expect(restored?.hidden).toBe(saved.hidden)
    expect(restored?.extraPreference).toBe(saved.extraPreference)
  })

  it('does not repeat the migration after saving the revision', () => {
    const restored = migrateCampaignCompactColumns('campaigns', { compactKeys: ['id'] }, defaults)
    expect(migrateCampaignCompactColumns('campaigns', restored, defaults)).toBe(restored)
  })

  it('keeps later customizations when the page reloads', () => {
    const customized = {
      mode: 'compact',
      compactKeys: ['tags', 'name', 'msg_sent'],
      campaignCompactLayoutRevision: CAMPAIGN_COMPACT_LAYOUT_REVISION,
    }
    expect(migrateCampaignCompactColumns('campaigns', customized, defaults)).toBe(customized)
  })

  it('does not change preferences of other tables', () => {
    const saved = { version: 1, mode: 'compact', hidden: ['id'], compactKeys: ['status'] }
    for (const resource of ['messages-1455', 'tags', 'users']) {
      expect(migrateCampaignCompactColumns(resource, saved, defaults)).toBe(saved)
    }
  })

  it('leaves a new browser without saved table preferences alone', () => {
    expect(migrateCampaignCompactColumns('campaigns', null, defaults)).toBeNull()
  })
})
