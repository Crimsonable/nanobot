import type { Plugin } from "@opencode/plugin"
import { createDecipheriv, createHash } from "node:crypto"
import * as fs from "node:fs"
import * as path from "node:path"
import { scopeFor } from "./policy.js"

const packages = {
  "openai-compatible": "@opencode/ai/providers/openai-compatible",
  openai: "@opencode/ai/providers/openai",
  anthropic: "@opencode/ai/providers/anthropic",
  google: "@opencode/ai/providers/google",
} as const

type RequestModel = {
  provider: keyof typeof packages; baseURL: string; apiKey: string; model: string
  contextWindow: number; maxOutputTokens: number
  name?: string; reasoningEffort?: string
  inputModalities?: string[]; outputModalities?: string[]
}

function validModalities(value: unknown): boolean {
  return value === undefined || (Array.isArray(value) && value.length > 0 &&
    value.every(item => typeof item === "string" && item.trim().length > 0))
}

function readModel(config: any, reference: string): RequestModel {
  try {
    if (!/^[0-9a-f]{64}$/.test(reference)) throw new Error()
    const root = path.join(config.state_root, "request-models")
    const envelope = JSON.parse(fs.readFileSync(path.join(root, reference + ".json"), "utf8"))
    if (envelope.version !== 1) throw new Error()
    const cipher = createDecipheriv("aes-256-gcm", fs.readFileSync(path.join(root, ".key")), Buffer.from(envelope.nonce, "base64"))
    cipher.setAAD(Buffer.from(reference))
    cipher.setAuthTag(Buffer.from(envelope.tag, "base64"))
    const value = JSON.parse(Buffer.concat([cipher.update(Buffer.from(envelope.ciphertext, "base64")), cipher.final()]).toString())
    if (!Object.hasOwn(packages, value.provider) || typeof value.apiKey !== "string" || !value.apiKey ||
        typeof value.model !== "string" || !value.model || !/^https?:\/\//.test(value.baseURL) ||
        (value.name !== undefined && (typeof value.name !== "string" || !value.name.trim())) ||
        (value.reasoningEffort !== undefined && (typeof value.reasoningEffort !== "string" || !value.reasoningEffort.trim())) ||
        !validModalities(value.inputModalities) || !validModalities(value.outputModalities) ||
        !Number.isInteger(value.contextWindow) || !Number.isInteger(value.maxOutputTokens) ||
        value.maxOutputTokens <= 0 || value.contextWindow < value.maxOutputTokens) throw new Error()
    return value
  } catch {
    throw new Error("Request model configuration is missing or unreadable")
  }
}

export async function requestModels(ctx: Parameters<Plugin.Plugin["setup"]>[0], config: any) {
  const registered = new Map<string, Promise<unknown>>()
  const routes = new Map<string, string>()
  await ctx.session.hook("experimental.model.resolve", async event => {
    const scope = await scopeFor(ctx, config, event.sessionID)
    const reference = scope.model_config_ref
    if (!reference) return
    if (reference !== createHash("sha256").update(scope.request_id).digest("hex"))
      throw new Error("Request model reference mismatch")
    const {apiKey: _credential, ...model} = readModel(config, reference)
    const id = "managed-request-" + reference
    const key = JSON.stringify([event.model.providerID, id])
    if (!registered.has(key)) {
      // The resolve hook preserves the native provider ID. Per-model packages
      // select the wire protocol; credentials are injected only at request time.
      const registration = ctx.model.transform(editor => editor.update(event.model.providerID, id, draft => {
        draft.modelID = model.model as typeof draft.modelID
        draft.name = model.name ?? model.model
        draft.package = packages[model.provider]
        draft.settings = {apiKey: false, baseURL: model.baseURL, transport: "http",
          ...(model.reasoningEffort !== undefined ? {reasoningEffort: model.reasoningEffort} : {})}
        draft.headers = {}
        draft.body = {}
        draft.variants = []
        draft.limit = {context: model.contextWindow, output: model.maxOutputTokens}
        draft.capabilities = {tools: true, input: model.inputModalities ?? ["text", "image"],
          output: model.outputModalities ?? ["text"]}
        draft.enabled = false // available to resolution, hidden from the picker
      }))
      registered.set(key, registration)
      registration.catch(() => registered.delete(key))
    }
    await registered.get(key)
    routes.set(JSON.stringify([event.sessionID, event.model.providerID, id]), reference)
    event.model = {providerID: event.model.providerID, id: id as typeof event.model.id}
  })
  await ctx.session.hook("model.request", event => {
    const reference = routes.get(JSON.stringify([event.sessionID, event.model.providerID, event.model.id]))
    if (!reference) {
      if (event.model.id.startsWith("managed-request-")) throw new Error("Missing request model route")
      return
    }
    const model = readModel(config, reference)
    event.baseURL = model.baseURL
    // A frontend's headers/credentials must not follow a request to another endpoint.
    event.headers = model.provider === "anthropic" ? {"x-api-key": model.apiKey}
      : model.provider === "google" ? {"x-goog-api-key": model.apiKey}
      : {authorization: "Bearer " + model.apiKey}
  })
  await ctx.session.hook("http.request", event => {
    const reference = routes.get(JSON.stringify([event.sessionID, event.model.providerID, event.model.id]))
    if (!reference) return
    const model = readModel(config, reference)
    // Drivers apply provider auth after model.request. Replace it at the final
    // HTTP boundary too, preserving only protocol headers, never frontend secrets.
    const headers = new Headers()
    for (const name of ["content-type", "accept", "anthropic-version", "anthropic-beta"]) {
      const value = event.request.headers.get(name)
      if (value) headers.set(name, value)
    }
    headers.set(model.provider === "anthropic" ? "x-api-key" : model.provider === "google" ? "x-goog-api-key" : "authorization",
      ["anthropic", "google"].includes(model.provider) ? model.apiKey : "Bearer " + model.apiKey)
    event.request = new Request(event.request, {headers})
  })
}
