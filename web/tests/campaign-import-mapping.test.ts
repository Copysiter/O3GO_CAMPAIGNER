import { describe, expect, it } from "vitest";
import type { CampaignImportUpload } from "../src/lib/api";
import { initialImportMappings } from "../src/lib/campaign-import-mapping";

const suggestedFields = {
  dst_addr: 0,
  field_1: 1,
  field_2: 2,
  field_3: null,
  field_4: null,
  field_5: null,
};

describe("ZIP import mappings", () => {
  it("keeps the fields suggested from the parsed ZIP columns", () => {
    const upload: CampaignImportUpload = {
      filename: "audience.zip",
      fields: ["79991234567", "Анна", "Москва"],
      format: "zip",
      import_id: "00000000-0000-0000-0000-000000000001",
      sources: [{
        id: "zip-phones",
        name: "Номера из ZIP",
        row_count: 1,
        column_count: 3,
        sample_rows: [["79991234567", "Анна", "Москва"]],
        suggested_fields: suggestedFields,
        suggested_skip_rows: 0,
      }],
    };

    expect(initialImportMappings(upload)).toEqual([{
      source_id: "zip-phones",
      data_fields: suggestedFields,
      skip_rows: 0,
    }]);
  });

  it("falls back to column order without server suggestions", () => {
    const upload: CampaignImportUpload = {
      filename: "audience.txt",
      fields: ["79991234567", "Анна", "Москва"],
      format: "txt",
      sources: [{
        id: "file",
        name: "audience.txt",
        row_count: 1,
        column_count: 3,
        sample_rows: [["79991234567", "Анна", "Москва"]],
      }],
    };

    expect(initialImportMappings(upload)[0].data_fields).toEqual(suggestedFields);
  });

  it("keeps ZIP recipients in column zero when suggestions mistake a field for a header", () => {
    const upload: CampaignImportUpload = {
      filename: "audience.zip",
      fields: ["79991234567", "phone", "Москва"],
      format: "zip",
      sources: [{
        id: "zip-phones",
        name: "Номера из ZIP",
        row_count: 2,
        column_count: 3,
        sample_rows: [["79991234567", "phone", "Москва"], ["77011234567", "79991234568", "Алматы"]],
        suggested_fields: { ...suggestedFields, dst_addr: 1, field_1: 0 },
        suggested_skip_rows: 1,
      }],
    };

    expect(initialImportMappings(upload)).toEqual([{
      source_id: "zip-phones",
      data_fields: suggestedFields,
      skip_rows: 0,
    }]);
  });

  it("preserves detected headers and phone columns for standalone tables", () => {
    const fields = { ...suggestedFields, dst_addr: 1, field_1: 0 };
    const upload: CampaignImportUpload = {
      filename: "audience.csv",
      fields: ["Имя", "Телефон", "Город"],
      format: "csv",
      sources: [{
        id: "file",
        name: "audience.csv",
        row_count: 2,
        column_count: 3,
        sample_rows: [["Имя", "Телефон", "Город"], ["Анна", "79991234567", "Москва"]],
        suggested_fields: fields,
        suggested_skip_rows: 1,
      }],
    };

    expect(initialImportMappings(upload)).toEqual([{
      source_id: "file",
      data_fields: fields,
      skip_rows: 1,
    }]);
  });
});
