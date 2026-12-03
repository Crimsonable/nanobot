// Build-time only: freeze the existing public V1 message/part shapes. Neither
// CU nor Gateway loads the OpenCode SDK at runtime.
import { writeFileSync } from "node:fs"
import { Schema } from "effect"
import * as V1 from "@opencode/schema/session-v1"

for (const [name, type] of [["message", V1.Info], ["part", V1.Part]]) {
  const value = Schema.toJsonSchemaDocument(type)
  const schema = { $schema: "https://json-schema.org/draft/2020-12/schema",
    title: `Agent opencode-v1 ${name} (frozen from @opencode/schema 2.3.2)`,
    ...value.schema, $defs: value.definitions }
  writeFileSync(new URL(`../docs/protocol/opencode-v1-${name}.schema.json`, import.meta.url),
    JSON.stringify(schema, null, 2) + "\n")
}
