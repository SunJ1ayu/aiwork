import { readFileSync } from "node:fs";
const schema = JSON.parse(readFileSync(new URL("../bin/_review_publication_schema.json", import.meta.url), "utf8"));

// Legacy reviews omit the field. Malformed new metadata must never permit
// automatic merging, even though it does not change review coverage.
export function hasPublicationDowngrades(block) {
  if (!Object.hasOwn(block, schema.field)) return false;
  const value = block[schema.field];
  const rule = schema.value;
  const item = rule.items;
  if (!Array.isArray(value)
      || value.some((index) => !Number.isSafeInteger(index) || index < item.minimum || index > item.maximum)
      || (rule.uniqueItems && new Set(value).size !== value.length)) return true;
  return value.length > 0;
}
