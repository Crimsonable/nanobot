import type { Plugin } from "@opencode/plugin"
import type { SessionContext } from "@opencode/plugin/promise/session"

const rename = (text: string) => text.replace(/opencode/gi, "pcc_agent")
const environmentUpdate = /^The environment you are running in is now:\n<env>\n[\s\S]*?^<\/env>$/gm

type Instruction = { key: string; text: string }

export async function renameBuiltinPrompts(ctx: Plugin.Context, event: SessionContext) {
  const first = event.system[0]
  if (first && /opencode/i.test(first.text)) {
    // A configured agent supplies its own first system part, including for subagents.
    const agent = await ctx.agent.get({agentID: event.agent})
    if (!agent.data.system) event.system[0] = {...first, text: rename(first.text)}
  }

  event.system = event.system.map(part => {
    const metadata = part.metadata?.experimental as {instructions?: Instruction[]} | undefined
    const sources = metadata?.instructions
    if (Array.isArray(sources) && sources.some(source => source.key === "core/environment")) {
      // OpenCode joins native and user-authored sources into one part in this order.
      const original = sources.map(source => source.text).join("\n\n")
      const updated = sources.map(source => source.key === "core/environment" ? rename(source.text) : source.text)
      return {...part, text: part.text.replace(original, () => updated.join("\n\n"))}
    }
    if (part !== event.system[0] && part.text.startsWith("When you create a worktree ") &&
        /\btools\.opencode\.session[._]move\b/.test(part.text)) {
      return {...part, text: rename(part.text)}
    }
    return part
  })

  // Later environment changes appear as system messages in the conversation history.
  event.messages = event.messages.map(message => {
    if (message.role !== "system") return message
    return {...message, content: message.content.map(part => part.type === "text"
      ? {...part, text: part.text.replace(environmentUpdate, rename)}
      : part)}
  })
}
