import type { CampaignImportMapping, CampaignImportUpload } from "./api";

export const importFieldNames = ["dst_addr", "field_1", "field_2", "field_3", "field_4", "field_5"];

export function initialImportMappings(upload: CampaignImportUpload): CampaignImportMapping[] {
  return (upload.sources || []).map((source) => {
    const columns = source.column_count || Math.max(1, ...source.sample_rows.map((row) => row.length));
    const columnFields = Object.fromEntries(importFieldNames.map((key, index) => [key, index < columns ? index : null]));
    const zip = upload.format === "zip";
    return {
      source_id: source.id,
      data_fields: zip ? columnFields : source.suggested_fields || columnFields,
      skip_rows: zip ? 0 : source.suggested_skip_rows || 0,
    };
  });
}
