import { useCallback, useEffect, useId, useMemo, useState } from "react"
import { Bar, Choice, Command, Dialog, Events, NoticeLine, Panel, StateDot, Tag, type Tone } from "@neon"

/* Remote control of the ACTIVE source, through CoMPASS's own HTTP port.
   Every key goes through the server's gate (armed, port answering, a fresh
   view, the run it expects, a cooldown) and leaves an audit line; this page
   only offers what the gate would take and shows what it said. */

export type ControlLink = {
  state: "none" | "unknown" | "up" | "down"
  ok: boolean
  armed: boolean
  endpoint: string | null
  detail: string
  at?: string | null
  latency_ms?: number | null
}

type Reply = { ok?: boolean; action?: string; reply?: { request?: string; status?: number | null; detail?: string } }
type AuditEntry = { at: string; action: string; who: string; via: string; outcome: string; params: Record<string, unknown>; note: string; reply?: { detail?: string } }
type ConfigFile = {
  project: string
  name: string
  path: string
  basename?: string
  live: boolean
  home?: boolean
  loadable?: boolean
  size_bytes?: number
  age_seconds?: number
  summary?: { boards?: number; models?: string[]; runId?: string } | null
  error?: string
}

/** What a refusal says: the gate's {error}, a remote error's {error, hint}, or plain text. */
function errText(detail: unknown): string {
  if (!detail) return "refused"
  if (typeof detail === "string") return detail
  const d = detail as { error?: string; hint?: string; detail?: string }
  return [d.error ?? d.detail ?? JSON.stringify(detail), d.hint].filter(Boolean).join(" — ")
}

async function call<T = Reply>(path: string, body?: unknown): Promise<T> {
  const answer = await fetch(path, body === undefined ? undefined : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
  const data = await answer.json().catch(() => ({}))
  if (!answer.ok) throw new Error(errText(data.detail ?? answer.statusText))
  return data as T
}

const outcomeTone = (o: string): Tone | undefined => (o === "sent-ok" ? "ok" : o === "refused" ? "warn" : o === "sent-failed" || o === "error" ? "alarm" : undefined)

export function ControlPanel({ control, openRun, sourceId, seen }: { control: ControlLink | null; openRun: number | null; sourceId: string | null; seen: boolean }) {
  const [busy, setBusy] = useState(false)
  const [said, setSaid] = useState<{ tone: "alarm" | "warn" | null; text: string } | null>(null)
  const [audit, setAudit] = useState<AuditEntry[]>([])
  const [runId, setRunId] = useState("")
  const [autoInc, setAutoInc] = useState(true)
  const [timed, setTimed] = useState(false)
  const [seconds, setSeconds] = useState("3600")

  const loadAudit = useCallback(() => {
    call<{ entries: AuditEntry[] }>("api/audit?limit=12").then((r) => setAudit(r.entries ?? [])).catch(() => undefined)
  }, [])
  useEffect(() => {
    setAudit([])
    setSaid(null)
    loadAudit()
    const timer = setInterval(loadAudit, 10000)
    return () => clearInterval(timer)
  }, [loadAudit, sourceId])

  const run = async (path: string, body: unknown, what: string) => {
    setBusy(true)
    try {
      const r = await call(path, body)
      const detail = r.reply ? ` · ${r.reply.request ?? ""} → HTTP ${r.reply.status ?? "—"} ${r.reply.detail ?? ""}` : ""
      setSaid({ tone: r.ok === false ? "alarm" : null, text: `${what}: ${r.ok === false ? "CoMPASS refused" : "done"}${detail}` })
    } catch (err) {
      setSaid({ tone: "warn", text: `${what} refused — ${err instanceof Error ? err.message : String(err)}` })
    } finally {
      setBusy(false)
      loadAudit()
    }
  }

  const params = () => {
    const p: Record<string, unknown> = { autoIncrementRunId: autoInc, timedRunEnabled: timed }
    if (runId.trim()) p.runId = runId.trim()
    if (timed) p.timedRunDuration = Number(seconds) || 0
    return p
  }

  if (!control || control.state === "none")
    return (
      <Panel title="Remote control">
        <div className="faint">{control?.detail ?? "Waiting for the first update…"} Set a control port on the Sources tab.</div>
      </Panel>
    )

  const armed = control.armed
  const reachable = control.state === "up"
  const ready = armed && reachable && seen && !busy
  const open = openRun != null

  return (
    <Panel
      title={
        <span className="cp-tags">
          Remote control
          <Tag label="PORT">{control.endpoint ?? "—"}</Tag>
          <Tag label="ARMED" on={armed}>{armed ? "yes" : "no"}</Tag>
        </span>
      }
      actions={
        <span className="cp-tags">
          <span title={control.detail}>
            <StateDot tone={reachable ? "ok" : control.state === "down" ? "alarm" : "idle"} reserve={["port answers", "port down", "not tested"]}>
              {reachable ? "port answers" : control.state === "down" ? "port down" : "not tested"}
            </StateDot>
          </span>
          <Command small disabled={busy} onRun={() => void run("api/control/probe", {}, "Probe")}>
            Test port
          </Command>
          {armed ? (
            <Command small disabled={busy} onRun={() => void run("api/control/arm", { armed: false }, "Disarm")}>
              Disarm
            </Command>
          ) : (
            <Command small disabled={busy} confirm="Arm: really?" onRun={() => void run("api/control/arm", { armed: true }, "Arm")}>
              Arm
            </Command>
          )}
        </span>
      }
    >
      <div className="cp-stack">
        <Bar>
          <input className="neon-input" style={{ width: 160 }} placeholder="run id (blank = keep)" value={runId} onChange={(e) => setRunId(e.currentTarget.value)} />
          <label className="cp-check">
            <input type="checkbox" checked={autoInc} onChange={(e) => setAutoInc(e.currentTarget.checked)} /> auto-increment
          </label>
          <label className="cp-check">
            <input type="checkbox" checked={timed} onChange={(e) => setTimed(e.currentTarget.checked)} /> timed
          </label>
          <input className="neon-input tabular" style={{ width: 90 }} disabled={!timed} value={seconds} onChange={(e) => setSeconds(e.currentTarget.value)} />
          <span className="faint">s</span>
          <Command small disabled={!ready || open} onRun={() => void run("api/control/parameters", { params: params() }, "Set parameters")}>
            Set parameters
          </Command>
          <Command primary disabled={!ready || open} onRun={() => void run("api/control/start", { params: params() }, "Start")}>
            Start run
          </Command>
          {open ? (
            <Command danger disabled={!ready} confirm={`Stop run ${openRun}?`} onRun={() => void run("api/control/stop", { expect_run: openRun }, `Stop run ${openRun}`)}>
              Stop run {openRun}
            </Command>
          ) : (
            <Command danger disabled={!ready} confirm="No run seen open — stop anyway?" onRun={() => void run("api/control/stop", { force: true }, "Force stop")}>
              Force stop
            </Command>
          )}
        </Bar>
        <NoticeLine tone={said?.tone ?? (!armed || !seen ? "warn" : !reachable ? "alarm" : null)}>
          {said?.text ??
            (!armed
              ? "Not armed: no command is sent until someone arms control for this machine."
              : !reachable
                ? `The control port does not answer — ${control.detail}`
                : !seen
                  ? "The ssh view of this machine is not fresh: no command is sent to a DAQ this page cannot see."
                  : open
                  ? `Run ${openRun} is open: Stop names it, so a stale page never stops another run.`
                  : "Idle: parameters and Start go to CoMPASS; each is checked and logged.")}
        </NoticeLine>
        {audit.length ? (
          <Events
            items={audit.slice(0, 8).map((e) => ({
              at: new Date(e.at).toLocaleString(),
              text: `${e.action} · ${e.outcome} · ${e.who}${e.note ? ` · ${e.note}` : e.reply?.detail ? ` · ${e.reply.detail}` : ""}`,
              tone: outcomeTone(e.outcome),
            }))}
          />
        ) : null}
        <Configs ready={ready} open={open} onSaid={setSaid} onDone={loadAudit} />
      </div>
    </Panel>
  )
}

/** The configuration files CoMPASS could load, listed over ssh on request. */
function Configs({ ready, open, onSaid, onDone }: { ready: boolean; open: boolean; onSaid: (s: { tone: "alarm" | "warn" | null; text: string }) => void; onDone: () => void }) {
  const [files, setFiles] = useState<ConfigFile[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [editing, setEditing] = useState<string | null>(null)

  const list = () => {
    setError(null)
    call<{ files: ConfigFile[] }>("api/control/configs")
      .then((r) => setFiles((r.files ?? []).filter((f) => !f.error)))
      .catch((err) => setError(String(err instanceof Error ? err.message : err)))
  }
  const load = async (f: ConfigFile) => {
    const name = f.basename ?? f.name
    try {
      const r = await call("api/control/load", { name })
      onSaid({ tone: r.ok === false ? "alarm" : null, text: `loadConfigFile ${name}: ${r.ok === false ? "CoMPASS refused" : "done"} · HTTP ${r.reply?.status ?? "—"} ${r.reply?.detail ?? ""}` })
    } catch (err) {
      onSaid({ tone: "warn", text: `loadConfigFile ${name} refused — ${err instanceof Error ? err.message : String(err)}` })
    } finally {
      onDone()
    }
  }

  return (
    <div className="cp-stack">
      <span className="cp-tags">
        <b>Configuration files</b>
        <Command small onRun={list}>
          {files ? "List again" : "List"}
        </Command>
        {error ? <span className="tone-text-alarm">{error}</span> : null}
      </span>
      {files && !files.length ? <div className="faint">No configuration files in the project folders.</div> : null}
      {files?.length ? (
        <table className="cp-table">
          <tbody>
            {files.map((f) => (
              <tr key={f.path}>
                <td title={f.path}>
                  <code>{f.name}</code> {f.live ? <span className="tone-text-ok">live</span> : null}
                </td>
                <td className="faint">{f.summary ? `${f.summary.boards ?? "?"} boards ${f.summary.models?.join(", ") ?? ""}` : ""}</td>
                <td className="faint tabular">{f.age_seconds != null ? `${Math.round(f.age_seconds / 3600)} h ago` : ""}</td>
                <td className="cp-keys">
                  {/\.xml$/i.test(f.path) ? (
                    <Command small onRun={() => setEditing(f.path)}>
                      Edit
                    </Command>
                  ) : null}
                  {!f.live && f.loadable ? (
                    <Command small danger disabled={!ready || open} confirm="Load: replaces the boards' setup" onRun={() => void load(f)}>
                      Load
                    </Command>
                  ) : null}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
      {editing ? (
        <ConfigEditor
          path={editing}
          onClose={() => setEditing(null)}
          onWritten={() => {
            list()
            onDone()
          }}
        />
      ) : null}
    </div>
  )
}

/* ── The settings.xml editor ─────────────────────────────────────────────────
   The model config_read.py gives: per board, board-level values (params) and
   per-channel overrides. Changes collect here and are written as a NEW file in
   the project's config/ (or ~/Compass/config); the live settings.xml is never
   written, and loading the new file is the separate, gated Load. */

type Descriptor = { type?: string; category?: string; unit?: string; minimum?: number; maximum?: number; values?: string[] }
type Channel = { index: number; overrides: Record<string, unknown> }
type Board = { id: string; model: string; serial: string; label?: string; params: Record<string, unknown>; channels: Channel[] }
type Model = { sha256: string; boards: Board[]; descriptors: Record<string, Descriptor>; categories?: string[]; enums?: Record<string, string[]> }
type Change = { params: Record<string, unknown>; channels: Record<string, Record<string, unknown>> }

const short = (k: string) => k.replace(/^(SRV_PARAM_|SW_PARAMETER_|SW_PARAM_)/, "")
const show = (v: unknown) => (v == null ? "" : String(v))

function Value({ desc, options, value, onChange, placeholder }: { desc?: Descriptor; options?: string[]; value: unknown; onChange: (v: unknown) => void; placeholder?: string }) {
  const listId = useId()
  if (desc?.type === "BOOLEAN")
    return (
      <Choice
        small
        options={[
          { value: "true", label: "true" },
          { value: "false", label: "false" },
        ]}
        value={value == null ? "" : String(value)}
        onChange={(v) => onChange(v === "true")}
      />
    )
  const list = options?.length ? options : desc?.values
  const id = list?.length ? listId : undefined
  return (
    <>
      <input
        className="neon-input tabular"
        style={{ width: 150 }}
        list={id}
        placeholder={placeholder}
        value={show(value)}
        onChange={(e) => {
          const raw = e.currentTarget.value
          onChange(desc?.type === "DOUBLE" && raw !== "" && !Number.isNaN(Number(raw)) ? Number(raw) : raw)
        }}
      />
      {id ? (
        <datalist id={id}>
          {list!.map((o) => (
            <option key={o} value={o} />
          ))}
        </datalist>
      ) : null}
    </>
  )
}

function ConfigEditor({ path, onClose, onWritten }: { path: string; onClose: () => void; onWritten: () => void }) {
  const [model, setModel] = useState<Model | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [boardIdx, setBoardIdx] = useState(0)
  const [cat, setCat] = useState("")
  const [q, setQ] = useState("")
  const [picked, setPicked] = useState<Set<number>>(new Set())
  const [pending, setPending] = useState<Record<string, Change>>({})
  const [name, setName] = useState(() => {
    const d = new Date()
    const p = (n: number) => String(n).padStart(2, "0")
    return `edit_${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}_${p(d.getHours())}${p(d.getMinutes())}.xml`
  })
  const [dest, setDest] = useState<"project" | "home">("project")
  const [overwrite, setOverwrite] = useState(false)
  const [result, setResult] = useState<string | null>(null)

  useEffect(() => {
    call<Model>(`api/control/config/model?path=${encodeURIComponent(path)}`)
      .then(setModel)
      .catch((err) => setError(err instanceof Error ? err.message : String(err)))
  }, [path])

  const board = model?.boards[boardIdx]
  const descs = model?.descriptors ?? {}
  const mine: Change = (board && pending[board.id]) || { params: {}, channels: {} }
  const boardValue = (k: string) => (k in mine.params ? mine.params[k] : board!.params[k])
  const chanValue = (c: Channel, k: string) => {
    const p = mine.channels[String(c.index)]
    if (p && k in p) return p[k]
    return c.overrides[k] ?? null
  }

  const rows = useMemo(() => {
    if (!board) return []
    return Object.keys(board.params)
      .filter((k) => (!cat || descs[k]?.category === cat) && (!q || k.toLowerCase().includes(q.toLowerCase())))
      .sort((a, b) => (descs[a]?.category ?? "").localeCompare(descs[b]?.category ?? "") || a.localeCompare(b))
  }, [board, cat, q, descs])

  const edit = (fn: (c: Change) => void) =>
    setPending((p) => {
      const cur: Change = { params: { ...(p[board!.id]?.params ?? {}) }, channels: { ...(p[board!.id]?.channels ?? {}) } }
      fn(cur)
      return { ...p, [board!.id]: cur }
    })
  const setBoard = (k: string, v: unknown) =>
    edit((c) => {
      if (v === board!.params[k]) delete c.params[k]
      else c.params[k] = v
    })
  /** null = inherit the board value. */
  const setChannels = (k: string, v: unknown) =>
    edit((c) => {
      for (const idx of picked) {
        const ch = board!.channels.find((x) => x.index === idx)
        const inFile = ch?.overrides[k] != null
        const one = { ...(c.channels[String(idx)] ?? {}) }
        if ((v === null && !inFile) || (inFile && ch!.overrides[k] === v)) delete one[k]
        else one[k] = v
        if (Object.keys(one).length) c.channels[String(idx)] = one
        else delete c.channels[String(idx)]
      }
    })

  const changes = Object.fromEntries(Object.entries(pending).filter(([, c]) => Object.keys(c.params).length || Object.keys(c.channels).length))
  const count = Object.values(changes).reduce((n, c) => n + Object.keys(c.params).length + Object.values(c.channels).reduce((m, x) => m + Object.keys(x).length, 0), 0)

  const write = async (dryRun: boolean) => {
    setResult(null)
    try {
      const r = await call<{ dest?: string; changed?: number; diff?: unknown }>("api/control/config/write", {
        source: path,
        name,
        dest,
        changes,
        expected_sha256: model?.sha256,
        overwrite,
        dry_run: dryRun,
      })
      setResult(dryRun ? `Would write ${r.dest ?? name}: ${count} change${count === 1 ? "" : "s"}.` : `Written: ${r.dest ?? name}. Load it from the list when CoMPASS is idle.`)
      if (!dryRun) onWritten()
    } catch (err) {
      setResult(`Not written — ${err instanceof Error ? err.message : String(err)}`)
    }
  }

  const categories = (model?.categories ?? []).filter((c) => board && Object.keys(board.params).some((k) => descs[k]?.category === c))

  return (
    <Dialog title={<code>{path}</code>} onClose={onClose} wide>
      <div className="cp-stack cp-editor">
        {error ? <NoticeLine tone="alarm">{error}</NoticeLine> : null}
        {!model && !error ? <div className="faint">reading over ssh…</div> : null}
        {model && board ? (
          <>
            <span className="cp-tags">
              {model.boards.length > 1 ? (
                <Choice small options={model.boards.map((b, i) => ({ value: i, label: `${b.model} #${b.serial}` }))} value={boardIdx} onChange={setBoardIdx} />
              ) : (
                <Tag label="BOARD">{`${board.model} #${board.serial}`}</Tag>
              )}
              <span className="faint">sha {model.sha256.slice(0, 10)}</span>
            </span>
            <div className="cp-chans">
              {board.channels.map((c) => (
                <button
                  key={c.index}
                  type="button"
                  className={`neon-command small${picked.has(c.index) ? " on" : ""}`}
                  title={Object.entries(c.overrides).filter(([, v]) => v != null).map(([k, v]) => `${short(k)} = ${show(v)}`).join("\n") || "no overrides"}
                  onClick={() =>
                    setPicked((s) => {
                      const n = new Set(s)
                      if (n.has(c.index)) n.delete(c.index)
                      else n.add(c.index)
                      return n
                    })
                  }
                >
                  {c.index}
                </button>
              ))}
              <Command small onRun={() => setPicked(new Set())}>
                none
              </Command>
            </div>
            <span className="cp-tags">
              <Choice small options={[{ value: "", label: "all" }, ...categories.map((c) => ({ value: c, label: c }))]} value={cat} onChange={setCat} />
              <input className="neon-input" placeholder="find" value={q} onChange={(e) => setQ(e.currentTarget.value)} />
            </span>
            <div className="cp-edit-rows">
              <table className="cp-table">
                <thead>
                  <tr>
                    <th>parameter</th>
                    <th>board</th>
                    {picked.size ? <th>channels {[...picked].sort((a, b) => a - b).join(", ")}</th> : null}
                  </tr>
                </thead>
                <tbody>
                  {rows.map((k) => {
                    const d = descs[k]
                    const changed = k in mine.params
                    const vals = board.channels.filter((c) => picked.has(c.index)).map((c) => chanValue(c, k))
                    const same = vals.every((v) => v === vals[0])
                    return (
                      <tr key={k} className={changed ? "cp-changed" : undefined}>
                        <td title={`${k}\n${d?.category ?? ""} · ${d?.type ?? ""}${d?.unit ? ` · ${d.unit}` : ""}`}>
                          <code>{short(k)}</code>
                        </td>
                        <td>
                          <Value desc={d} options={model.enums?.[k]} value={boardValue(k)} onChange={(v) => setBoard(k, v)} />
                          {changed ? <span className="faint"> ← {show(board.params[k])}</span> : null}
                        </td>
                        {picked.size ? (
                          <td>
                            {/_CH_/.test(k) ? (
                              <span className="cp-tags">
                                <Value
                                  desc={d}
                                  options={model.enums?.[k]}
                                  value={same ? vals[0] : null}
                                  placeholder={same ? `board: ${show(boardValue(k))}` : "mixed"}
                                  onChange={(v) => setChannels(k, v)}
                                />
                                {vals.some((v) => v != null) ? (
                                  <Command small onRun={() => setChannels(k, null)}>
                                    inherit
                                  </Command>
                                ) : null}
                              </span>
                            ) : (
                              <span className="faint">—</span>
                            )}
                          </td>
                        ) : null}
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
            <Bar>
              <span className={count ? "tone-text-warn" : "faint"}>{count} change{count === 1 ? "" : "s"}</span>
              <Command small disabled={!count} onRun={() => setPending({})}>
                Discard
              </Command>
              <input className="neon-input" style={{ width: 220 }} value={name} onChange={(e) => setName(e.currentTarget.value)} />
              <Choice
                small
                options={[
                  { value: "project", label: "project config/" },
                  { value: "home", label: "~/Compass/config" },
                ]}
                value={dest}
                onChange={setDest}
              />
              <label className="cp-check">
                <input type="checkbox" checked={overwrite} onChange={(e) => setOverwrite(e.currentTarget.checked)} /> overwrite
              </label>
              <Command small onRun={() => void write(true)}>
                Preview
              </Command>
              <Command primary confirm="Write the new file?" onRun={() => void write(false)}>
                {count ? "Write new file" : "Write a copy"}
              </Command>
            </Bar>
            {result ? <NoticeLine tone={result.startsWith("Not") ? "warn" : null}>{result}</NoticeLine> : null}
          </>
        ) : null}
      </div>
    </Dialog>
  )
}
