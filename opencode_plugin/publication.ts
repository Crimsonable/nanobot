import * as fs from "node:fs"
import * as path from "node:path"
import { fileURLToPath } from "node:url"
import { spawn } from "node:child_process"
import { randomUUID } from "node:crypto"

const pending = new Map<string, Promise<any>>()

export async function publication(config: any, scope: any, files: any[], context: any) {
  const key = JSON.stringify([context.sessionID,context.messageID,files])
  if (pending.has(key)) return pending.get(key)
  const task = publish(config,scope,files,context)
  pending.set(key,task)
  try {return await task} finally {pending.delete(key)}
}

async function snapshotFiles(config: any, scope: any, files: any[], context: any) {
  const root = path.join(config.state_root, "publications"), python = process.env.PYTHON_BINARY ?? "/usr/local/bin/python"
  if (!Array.isArray(files) || files.length < 1 || files.length > 32 || !context.messageID)
    throw new Error("Invalid publication")
  // Bound the upload and its temporary snapshot even for an open-ended turn.
  if (scope.deadline_at === null) scope = {...scope, deadline_at: Date.now() / 1000 + 600}
  const remaining = scope.deadline_at * 1000 - Date.now()
  if (!Number.isFinite(remaining) || remaining <= 0) throw new Error("Request deadline expired")
  const signal = AbortSignal.any([context.signal, AbortSignal.timeout(Math.ceil(remaining))])
  signal.throwIfAborted()
  const key = randomUUID()
  const attachments: any[] = await new Promise((resolve,reject) => {
    const child = spawn(python, [fileURLToPath(new URL("../snapshot.py",import.meta.url))],
      {stdio:["pipe","pipe","pipe"], detached:process.platform !== "win32"})
    let output = "", error = ""
    const cancel = () => {try {process.kill(process.platform === "win32" ? child.pid! : -child.pid!,"SIGKILL")} catch {}}
    signal.addEventListener("abort",cancel,{once:true})
    child.stdout.setEncoding("utf8").on("data",data=>{output+=data})
    child.stderr.setEncoding("utf8").on("data",data=>{error+=data})
    child.on("error",reject)
    child.stdin.on("error",reject)
    child.on("close",code=>{
      signal.removeEventListener("abort",cancel)
      if (signal.aborted) return reject(signal.reason)
      if (code !== 0) return reject(new Error(error || "Publication snapshot failed"))
      try {resolve(JSON.parse(output))} catch (error) {reject(error)}
    })
    child.stdin.end(JSON.stringify({scope,root,key,files}))
  })
  // Only remove the private directory allocated here. Never derive the
  // deletion target from a file path supplied by a tool or a receipt.
  const cleanup = async () => {
    try {
      await fs.promises.rm(path.join(root, key), {recursive: true, force: true})
    } catch (error: any) {
      // A failed cleanup must not turn a delivered attachment into a retry.
      console.warn("Snapshot cleanup deferred to sweeper", key, error?.code)
    }
  }
  return {attachments, signal, cleanup}
}

export async function officeFile(config: any, scope: any, file: string, context: any) {
  const {attachments: [snapshot], signal, cleanup} = await snapshotFiles(config, scope, [{path: file}], context)
  try {
    const bytes = await fs.promises.readFile(snapshot.path, {signal})
    return {filename: snapshot.filename, content_base64: bytes.toString("base64")}
  } finally {
    await cleanup()
  }
}

async function publish(config: any, scope: any, files: any[], context: any) {
  const adapter = config.adapter_callback_url
  const token = process.env.ADAPTER_CALLBACK_TOKEN
  if (!adapter || !token) throw new Error("Adapter callback is not configured")
  const rootSession = scope.root_session, requestID = scope.request_id, policy = scope.policy
  if ((policy.session.tools.publish_attachment ?? policy.session.default_tools) !== true ||
      policy.filesystem.workspace === "none") throw new Error("Attachment publication is not permitted")
  const {attachments, signal, cleanup} = await snapshotFiles(config,scope,files,context)
  try {
    return await uploadAttachments(adapter, token, requestID, rootSession, attachments, signal)
  } finally {
    await cleanup()
  }
}

async function uploadAttachments(adapter: string, token: string, requestID: string, rootSession: string,
                                 attachments: any[], signal: AbortSignal) {
  const published = []
  for (const attachment of attachments) {
    const url = new URL(`/v1/requests/${encodeURIComponent(requestID)}/artifacts/${encodeURIComponent(attachment.attachment_id)}`,adapter)
    for (const name of ["filename","content_type","sha256"]) url.searchParams.set(name,attachment[name])
    const input = fs.createReadStream(attachment.path)
    try {
      const response = await fetch(url,{method:"POST", headers:{"authorization":`Bearer ${token}`,
        "x-root-session-id":rootSession!,"content-type":"application/octet-stream"},
        body:input as any, duplex:"half", signal} as any)
      if (!response.ok) throw new Error(`Adapter upload rejected: ${response.status}`)
      const result = await response.json()
      for (const name of ["attachment_id","filename","size","sha256"])
        if (result[name] !== attachment[name]) throw new Error("Adapter returned a different attachment")
      published.push(result)
    } finally {input.destroy()}
  }
  return {status:published.every(item=>item.delivered === true) ? "delivered" : "queued_for_reply",attachments:published}
}
