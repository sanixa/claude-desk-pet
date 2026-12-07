// opencode → 桌宠状态适配器（V1 和 V2 都认）
//
// 装到 ~/.config/opencode/plugins/desk-pet/index.js（V2：目录式，index.js）
//     或 ~/.config/opencode/plugins/desk-pet.js      （V1：松散档案）
// 装机脚本会照版本挑一个，不要两个都放。
//
// 2026-12-07 在 opencode 2.2.5 上实测出来的三件事（原本只写 V1，远端装了等于没装）：
//   1. V1 的写法在 V2 完全不跑 ——「V1 plugin implementations do not run in V2」，官方文件原话。
//   2. V2 只认目录：`plugins/desk-pet.js` 这种松散档案**连错都不报**，就是安静地没载入。
//      `plugins/desk-pet/index.js` 才会被捡起来（全域目录也一样，实测 setup 真的跑了）。
//   3. V2 不需要 `@opencode/plugin` 这个依赖：default export 一个 `{ id, setup }` 的
//      普通物件就会被收下（实测 ctx 里 event.subscribe / tool.hook / session.hook 都在）。
//      我们是 curl | sh 装的，远端不一定能 npm install，所以这点很重要。
//
// 两边的事件名字不一样，别混着看（V2 的名字是从 2.2.5 的执行档里捞出来的）：
//   V1 session.status(busy)  → V2 session.execution.started
//   V1 session.idle          → V2 session.execution.succeeded
//   V1 session.error         → V2 session.execution.failed
//   V1 permission.updated    → V2 permission.asked
//   V1 event.properties.*    → V2 event.data.*（V2 根本没有 properties 这层）
//
// 三条规矩，顺序就是重要性：
//   1. 绝不丢异常出去 —— 每个 hook 都包 try/catch，桌宠再怎么坏都不能影响 agent 干活。
//   2. 绝不等回报 —— 请求送出去就不管了，不然隧道断掉时每个事件都要耗 1.2 秒。
//   3. 断了就歇 60 秒 —— 省掉一堆没意义的超时。
import fs from "node:fs"
import http from "node:http"
import os from "node:os"
import path from "node:path"

const POST_URL = process.env.DESK_PET_URL || "http://127.0.0.1:__PORT__/status"
const LOG = process.env.DESK_PET_LOG || path.join(os.homedir(), ".config", "opencode", "desk-pet.log")
const TIMEOUT = 1200      // 回报的上限，别拖住 agent
const DOWN_FOR = 60000    // 失败过就歇这么久
const SAME_GAP = 1500     // 同一个状态在这么短时间内重复，就不再送

const S = {
  label: "",
  downUntil: 0,
  lastSid: "main",
  lastKey: "",
  lastAt: 0,
  seen: new Set(),        // 记过第一次的事件种类
  errors: new Map(),      // sessionID → 连续出错次数
  sessions: new Set(),    // 送过状态的 session，收摊时要清掉
}

let registered = false

function log(line) {
  try {
    if (fs.existsSync(LOG) && fs.statSync(LOG).size > 200000) fs.rmSync(LOG)
    const now = new Date().toISOString().slice(5, 19).replace("T", " ")
    fs.appendFileSync(LOG, `${now}  ${line}\n`)
  } catch {}
}

function baseName(value) {
  return String(value ?? "").replace(/\\/g, "/").replace(/\/+$/, "").split("/").pop() || ""
}

const FILE_KEYS = ["filePath", "file_path", "path", "file", "target_file", "notebook_path"]

function pickFile(args) {
  for (const key of FILE_KEYS) {
    const value = args?.[key]
    if (typeof value === "string" && value.trim()) return baseName(value)
  }
  return ""
}

// 工具名 → 气泡台词。顺序有讲究：web 要在 search/read 前面拦下来。
// 台词跟 Cursor 那支 adapter 一字不差，同一个气泡里不要出现两种说法。
function describe(tool, args) {
  const name = String(tool ?? "")
  const found = pickFile(args)
  if (/terminal|shell|command|bash|process|pty/i.test(name) || typeof args?.command === "string") {
    return ["tool", "在跑命令…"]
  }
  if (/todo/i.test(name)) return ["tool", "在排进度…"]   // todowrite/todoread 要在 write/read 前面拦下来
  if (/edit|write|create|apply|patch|replace|delete|rename|move|format/i.test(name)) {
    return ["tool", found ? `在改 ${found}` : "在改文件…"]
  }
  if (/web|fetch|http|url|browser|docs/i.test(name)) return ["reading", "在上网查…"]
  if (/read|view|open|notebook/i.test(name)) return ["reading", found ? `在读 ${found}` : "在翻文件…"]
  if (/grep|search|glob|find|list|dir|symbol/i.test(name)) return ["reading", "在找东西…"]
  if (/agent|task|subagent/i.test(name)) return ["tool", "派小助手干活中…"]
  if (/^mcp/i.test(name)) return ["tool", "在用扩展工具…"]
  return ["tool", name ? `在用 ${name}…` : "在干活…"]
}

// 这里刻意用 node:http，不用 fetch：代理会把回路也劫走。opencode 跑在 Bun 上，
// 而 Bun 的 fetch 认 $http_proxy —— 远端那台有代理，127.0.0.1 也会被送去代理然后失败。
// 同一个坑踩过两次了：curl 要 --noproxy '*'，python 那支要自己塞空的 ProxyHandler。
// node:http 从头到尾不看代理设定，所以这条路最干净。
const TARGET = (() => {
  try {
    const u = new URL(POST_URL)
    return { host: u.hostname, port: Number(u.port) || 80, path: u.pathname || "/status" }
  } catch {
    return { host: "127.0.0.1", port: 47355, path: "/status" }
  }
})()

function send(payload) {
  if (Date.now() < S.downUntil) return
  const body = JSON.stringify({ source: "opencode", project: S.label, ...payload })
  try {
    const req = http.request(
      {
        host: TARGET.host,
        port: TARGET.port,
        path: TARGET.path,
        method: "POST",
        headers: { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body) },
        timeout: TIMEOUT,
      },
      (res) => {
        if ((res.statusCode ?? 0) >= 300) log(`回报被拒 HTTP ${res.statusCode}：${body.slice(0, 120)}`)
        res.resume()   // 不读完的话连线不会放掉
      },
    )
    req.on("timeout", () => req.destroy(new Error(`超过 ${TIMEOUT}ms`)))
    req.on("error", (err) => {
      S.downUntil = Date.now() + DOWN_FOR
      log(`回报失败（${POST_URL}）：${err} —— 先歇 ${DOWN_FOR / 1000} 秒，要修跑 fix-tunnel.sh`)
    })
    req.end(body)
  } catch (err) {
    log(`连请求都起不来：${err}`)
  }
}

function push(sid, state, text, sound) {
  if (sid) S.lastSid = String(sid)
  const id = S.lastSid
  S.sessions.add(id)
  const key = `${id}|${state}|${text}`
  const now = Date.now()
  if (key === S.lastKey && now - S.lastAt < SAME_GAP) return   // 同一个状态连发，送一次就够
  S.lastKey = key
  S.lastAt = now
  send({ id, state, text, sound })
  log(`→ ${state} / ${text}${sound ? `（${sound}）` : ""}`)
}

function bump(sid) {
  const id = String(sid || S.lastSid)
  const n = (S.errors.get(id) ?? 0) + 1
  S.errors.set(id, n)
  return n
}

function gone(sid) {
  const id = String(sid || S.lastSid)
  S.sessions.delete(id)
  send({ id, gone: true })
  log(`→ ${id} 结束`)
}

// 第一次看到某种事件就记一行，连资料栏位一起记 —— 版本一改，看日志就知道该改哪里，
// 不用猜。每种只记一次，日志不会被刷掉。
function once(kind, keys) {
  if (S.seen.has(kind)) return
  S.seen.add(kind)
  log(`第一次看到 ${kind}${keys ? `（栏位 ${keys}）` : ""}`)
}

function label(dir) {
  const d = baseName(dir)
  return process.env.DESK_PET_PROJECT || (d.length >= 2 ? d : os.hostname())
}

// ---------------------------------------------------------------- V2（opencode 2.x）

// 事件名取自 2.2.5；event.data 里有 sessionID，session 事件的 durable.aggregateID 也是它。
function onEventV2(event) {
  const type = String(event?.type ?? "")
  const d = event?.data ?? {}
  const sid = d.sessionID || event?.durable?.aggregateID || ""
  once(`事件 ${type}`, Object.keys(d).join(","))
  switch (type) {
    case "session.execution.started":
      push(sid, "thinking", "思考中…")
      return
    case "session.execution.succeeded":
      S.errors.delete(String(sid || S.lastSid))
      push(sid, "waiting", "轮到你啦！", "done")
      return
    case "session.execution.failed": {
      const n = bump(sid)
      // 连续出错 3 次：石化彩蛋（跟 Claude、Cursor 那边一样）
      push(sid, n >= 3 ? "stone" : "error", n >= 3 ? "石化了…" : "出错了…", n === 1 ? "error" : undefined)
      return
    }
    case "session.execution.interrupted":
      push(sid, "waiting", "轮到你啦！")      // 人自己按停的，不响铃
      return
    case "session.retry.scheduled":
      push(sid, "error", "重试中…")
      return
    case "session.compaction.started":
      push(sid, "thinking", "在整理上下文…")
      return
    case "permission.asked":
      push(sid, "waiting", "等你同意…", "done")
      return
    case "permission.replied":
      push(sid, "thinking", "思考中…")
      return
    case "file.edited":
      push(sid, "tool", `在改 ${baseName(d.file || d.path)}`)
      return
    case "session.deleted":
      gone(sid)
      return
    default:
      // session.text.delta / session.tool.* 之类一秒好几次；工具那段走 tool.hook，不在这里接
      return
  }
}

function v2Hooks(ctx) {
  const c = new AbortController()

  void (async () => {
    try {
      for await (const event of ctx.event.subscribe({ signal: c.signal })) {
        try {
          onEventV2(event)
        } catch (err) {
          log(`事件处理出错（不影响 agent）：${err}`)
        }
      }
    } catch (err) {
      if (!c.signal.aborted) log(`事件订阅断了：${err}`)
    }
  })()

  // 工具那段用 hook，不用事件流：hook 给的是工具名和参数，事件流里要自己猜栏位。
  const sidOf = (e) => e?.sessionID || e?.session?.id || e?.context?.sessionID || ""
  const tool = async (when, handler) => {
    try {
      await ctx.tool.hook(when, (e) => {
        try {
          once(`tool.${when}`, Object.keys(e ?? {}).join(","))
          handler(e)
        } catch (err) {
          log(`tool.${when} 出错：${err}`)
        }
      })
    } catch (err) {
      log(`挂 tool.${when} 失败：${err}`)
    }
  }

  void tool("execute.before", (e) => {
    const [state, text] = describe(e?.tool, e?.input ?? e?.args)
    push(sidOf(e), state, text)
  })
  void tool("execute.after", (e) => push(sidOf(e), "thinking", "思考中…"))

  // V1 的 chat.message 在 V2 是 session 的 prompt hook
  void (async () => {
    try {
      await ctx.session.hook("prompt", (e) => {
        try {
          once("session.prompt", Object.keys(e ?? {}).join(","))
          push(sidOf(e), "thinking", "思考中…")
        } catch (err) {
          log(`session.prompt 出错：${err}`)
        }
      })
    } catch (err) {
      log(`挂 session.prompt 失败：${err}`)
    }
  })()

  return () => {
    try {
      c.abort()
      for (const id of S.sessions) send({ id, gone: true })
      log("opencode 收摊，状态都清掉了")
    } catch (err) {
      log(`收摊出错：${err}`)
    }
  }
}

// ---------------------------------------------------------------- V1（opencode 1.x）

function onEventV1(event) {
  const type = String(event?.type ?? "")
  const p = event?.properties ?? {}
  const sid = p.sessionID || p.info?.sessionID || p.part?.sessionID || p.info?.id || ""
  once(`事件 ${type}`, Object.keys(p).join(","))
  switch (type) {
    case "session.idle":
      S.errors.delete(String(sid || S.lastSid))
      push(sid, "waiting", "轮到你啦！", "done")
      return
    case "session.status": {
      const kind = p.status?.type
      if (kind === "idle") push(sid, "waiting", "轮到你啦！", "done")
      else if (kind === "busy") push(sid, "thinking", "思考中…")
      else if (kind === "retry") push(sid, "error", "重试中…")
      return
    }
    case "session.error": {
      const n = bump(sid)
      push(sid, n >= 3 ? "stone" : "error", n >= 3 ? "石化了…" : "出错了…", n === 1 ? "error" : undefined)
      return
    }
    case "session.compacted":
      push(sid, "thinking", "在整理上下文…")
      return
    case "file.edited":
      push("", "tool", `在改 ${baseName(p.file)}`)   // 这个事件没有 sessionID，算在最近那个头上
      return
    case "permission.updated":
      push(sid, "waiting", "等你同意…", "done")
      return
    case "session.deleted":
      gone(p.info?.id)
      return
    default:
      return
  }
}

function v1Hooks() {
  return {
    event: async ({ event }) => {
      try {
        onEventV1(event)
      } catch (err) {
        log(`event 出错（不影响 agent）：${err}`)
      }
    },
    "chat.message": async (info) => {
      try {
        push(info?.sessionID, "thinking", "思考中…")
      } catch (err) {
        log(`chat.message 出错：${err}`)
      }
    },
    "tool.execute.before": async (info, out) => {
      try {
        const [state, text] = describe(info?.tool, out?.args)   // out.args 只读，别改
        push(info?.sessionID, state, text)
      } catch (err) {
        log(`tool.execute.before 出错：${err}`)
      }
    },
    "tool.execute.after": async (info) => {
      try {
        push(info?.sessionID, "thinking", "思考中…")
      } catch (err) {
        log(`tool.execute.after 出错：${err}`)
      }
    },
    dispose: async () => {
      try {
        for (const id of S.sessions) send({ id, gone: true })
        log("opencode 收摊，状态都清掉了")
      } catch (err) {
        log(`dispose 出错：${err}`)
      }
    },
  }
}

// ---------------------------------------------------------------- 两个入口
//
// V2 读 default export 的 { id, setup }；V1（1.18.29+）读同一个物件的 server()；
// 更旧的 V1 读具名 export 的那个函式。同一个档案三种都给，装到哪边都能动。
// 同一支档案被当成两个 plugin 载入时只接一次，不然每个事件会报两遍。
export const DeskPet = async (input) => {
  if (registered) return {}
  registered = true
  S.label = label(input?.worktree || input?.directory || input?.project?.worktree)
  log(`挂上了（V1）：POST ${POST_URL}，气泡标「${S.label}」`)
  return v1Hooks()
}

export default {
  id: "desk-pet",
  async setup(ctx) {
    if (registered) return () => {}
    registered = true
    S.label = label(ctx?.location?.project?.directory || ctx?.location?.directory)
    log(`挂上了（V2 ${ctx?.app?.version ?? "?"}）：POST ${POST_URL}，气泡标「${S.label}」`)
    return v2Hooks(ctx)
  },
  async server() {
    if (registered) return {}
    registered = true
    S.label = label(process.cwd())
    log(`挂上了（V1 物件入口）：POST ${POST_URL}，气泡标「${S.label}」`)
    return v1Hooks()
  },
}
