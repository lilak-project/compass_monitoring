import { useCallback, useEffect, useRef, useState } from "react"
import { Table, Tooltip } from "@mantine/core"
import {
  Brand,
  Choice,
  Events,
  Flags,
  Hold,
  NoticeLine,
  Panel,
  Readout,
  Screen,
  Spacer,
  StateDot,
  Tabs,
  Tag,
  ThemeSwitch,
  type TabItem,
  type Tone,
} from "@neon"

import SourcePanel from "./SourcePanel.tsx"
import { ControlPanel, type ControlLink } from "./ControlPanel.tsx"

/* The shapes the backend sends. Kept to what this page actually draws: a field
   it does not render is a field that cannot go stale on it. */

type LinkState = "live" | "stale" | "offline" | "off"

type LinkEvent = { at: string; state: string; detail: string }

type Link = {
  source_id: string
  /** The machine's label, or its host when it has none — what a tab says. */
  title: string
  host: string
  user: string
  /** `user@host`, or just the host — what to put in an ssh command. */
  target: string
  label: string
  remote_hostname: string | null
  remote_tz: string | null
  remote_python: string | null
  daq_dirs: string[]
  state: LinkState
  fresh: boolean
  /** False when the watch is switched off — not a fault, so it is not drawn
      like one. */
  enabled: boolean
  age_seconds: number | null
  fetched_at: string | null
  from_cache: boolean
  error: string | null
  /** True when the last failure was in this service, not on the DAQ host. */
  internal: boolean
  /** What to do about it, in a sentence. */
  hint: string | null
  detail: string | null
  latency_ms: number | null
  consecutive_failures: number
  polls: number
  polls_ok: number
  runs_read_deep: number
  events: LinkEvent[]
}

type Board = {
  id: string
  label: string
  model: string
  serial_number: string
  ip_address: string
  connected: boolean
  active: boolean
  firmware: string | null
  temperature_c: number | null
  core_temperature_c: number | null
}

type ProcessState = {
  label: string
  running: boolean
  pid: number | null
  started_at: string | null
}

type HotChannel = {
  name: string | null
  dead_time: string | null
  input_rate_cps: number | null
  output_rate_cps: number | null
}

type Run = {
  run_number: number
  run_id: string
  daq_dir: string
  started_at: string | null
  stopped_at: string | null
  duration_seconds: number | null
  total_size_bytes: number
  state: string
  data_files: { name: string; size_bytes: number }[]
  metrics: {
    channels_total: number | null
    channels_active: number | null
    total_input_counts: number | null
    total_output_counts: number | null
    hot_channel: HotChannel | null
  } | null
  activity: {
    seconds_since_update: number | null
    recently_updated: boolean
    write_rate_bps: number | null
    last_file_update_at: string | null
  } | null
}

/** The upstream's two clocks disagreeing. Null when they agree, which is the
    ordinary case and the only one worth no words. */
type ClockSkew = {
  seconds: number
  hours: number
  run_number: number | null
  detail: string
}

type Status = {
  now: string
  source_id: string
  link: Link
  clock_skew: ClockSkew | null
  have_data: boolean
  compass_running: boolean | null
  run_active: boolean | null
  system_state: string
  daq_dirs: string[]
  processes: ProcessState[]
  boards: Board[]
  live_run: Run | null
  current_run: Run | null
  latest_run: Run | null
  writing?: boolean | null
  runs_known: number
  /** CoMPASS's remote-control port, as last tested. */
  control?: ControlLink
}

/** How much of the panel to draw. The house `Minimum / Rich` toggle: a shifter
    glancing at a wall wants the run and whether anything is red; someone
    actually debugging wants the boards, the processes and the link's history. */
type Depth = "min" | "rich"

/** Bytes as an operator reads them. Binary units, because that is what `ls -lh`
    on the run directory says and the two must agree. */
function humanSize(bytes: number | null | undefined): string {
  if (!bytes) return "0 B"
  const units = ["B", "kB", "MB", "GB", "TB"]
  let value = bytes
  let unit = 0
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024
    unit += 1
  }
  return `${unit === 0 ? value : value.toFixed(1)} ${units[unit]}`
}

/** A duration a shifter can read at a glance: 4h 12m, not 15120 s. */
function humanDuration(seconds: number | null): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "—"
  const total = Math.max(0, Math.round(seconds))
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = total % 60
  if (h) return `${h}h ${String(m).padStart(2, "0")}m`
  if (m) return `${m}m ${String(s).padStart(2, "0")}s`
  return `${s}s`
}

/** Counting rates get thousands separators and no more: at 156459.3 cps the
    tenth of a count is noise, and the digit that matters is the leading one. */
function humanRate(cps: number | null | undefined): string {
  if (cps === null || cps === undefined || !Number.isFinite(cps)) return "—"
  if (cps >= 1000) return `${Math.round(cps).toLocaleString()} cps`
  return `${cps.toFixed(1)} cps`
}

/** Local time. The upstream hands over aware UTC timestamps, so the browser
    does the last step and the hour shown is the hour somebody was standing
    there — on whichever machine they are reading this from. */
function localTime(iso: string | null | undefined): string {
  if (!iso) return "—"
  const when = new Date(iso)
  return Number.isNaN(when.getTime()) ? "—" : when.toLocaleString()
}

function shortAge(seconds: number | null): string {
  if (seconds === null || seconds === undefined) return "never"
  if (seconds < 90) return `${Math.round(seconds)} s`
  if (seconds < 5400) return `${Math.round(seconds / 60)} min`
  return `${(seconds / 3600).toFixed(1)} h`
}

/** The last path element of a DAQ directory: `csi_260901_ch16-ch19_CsI/DAQ`
    reads as the experiment, and the /home/top-tier prefix is the same on every
    row and therefore carries nothing. */
function experiment(daqDir: string | null | undefined): string {
  if (!daqDir) return "—"
  const parts = daqDir.replace(/\/DAQ\/?$/, "").split("/")
  return parts[parts.length - 1] || daqDir
}

/** The link's words, every one reserved where it is shown (NEON rule 5). */
const LINK_WORDS = ["link live", "link late", "no contact", "not connected", "panel unreachable"]

/** Remembered per browser: a controller who chose to just watch stays watching. */
const MODE_KEY = "compass.mode"
type Mode = "control" | "monitor"
/** A portal role change reaches the page within this. */
const ME_INTERVAL = 30000

/**
 * One service, two modes. Control chooses which machines are watched (the
 * Sources settings); monitoring watches. Who may control is the server's call
 * (/api/me, enforced on every write); anyone who may can step down to Monitor.
 */
export default function App() {
  const [me, setMe] = useState<{ control: boolean } | null>(null)
  const [chosenMode, setChosenMode] = useState<Mode>(() => {
    try {
      return window.localStorage.getItem(MODE_KEY) === "monitor" ? "monitor" : "control"
    } catch {
      return "control"
    }
  })
  const mayControl = me?.control ?? false
  const control = mayControl && chosenMode === "control"
  useEffect(() => {
    const ask = () =>
      fetch("api/me")
        .then((r) => (r.ok ? r.json() : null))
        .then((m) => m && setMe(m))
        .catch(() => undefined)
    ask()
    const timer = setInterval(ask, ME_INTERVAL)
    return () => clearInterval(timer)
  }, [])
  const chooseMode = (next: Mode) => {
    setChosenMode(next)
    try {
      window.localStorage.setItem(MODE_KEY, next)
    } catch {
      /* it just will not be remembered */
    }
  }

  const [sources, setSources] = useState<Status[]>([])
  const [activeId, setActiveId] = useState<string | null>(null)
  /** The machine the SERVICE treats as current: the only one control reaches. */
  const [serviceActive, setServiceActive] = useState<string | null>(null)
  const [runs, setRuns] = useState<Run[]>([])
  const [connected, setConnected] = useState(false)
  const [depth, setDepth] = useState<Depth>(
    () => (localStorage.getItem("compass.depth") as Depth) || "rich",
  )
  const [tab, setTab] = useState<"monitor" | "sources">("monitor")
  const lastRunKey = useRef<string | null>(null)

  useEffect(() => {
    localStorage.setItem("compass.depth", depth)
  }, [depth])

  const loadRuns = useCallback(async (id: string | null) => {
    if (!id) return
    try {
      const answer = await fetch(`api/runs?limit=500&source=${encodeURIComponent(id)}`)
      if (!answer.ok) return
      const data = await answer.json()
      // A slow answer for the tab we just left must not overwrite the one we
      // are now looking at.
      if (data.source === id) setRuns(data.runs ?? [])
    } catch {
      /* The socket badge already says the service is unreachable; a second
         banner saying so adds nothing. */
    }
  }, [])

  useEffect(() => {
    setRuns([])
    void loadRuns(activeId)
  }, [activeId, loadRuns])

  // The live view arrives on a socket; the catalogue is refetched only when the
  // run boundary moves, which is the only thing that can change it.
  useEffect(() => {
    let socket: WebSocket | null = null
    let retry: ReturnType<typeof setTimeout> | null = null
    let closed = false

    const open = () => {
      const scheme = window.location.protocol === "https:" ? "wss" : "ws"
      const base = new URL("ws/status", window.location.href)
      base.protocol = `${scheme}:`
      socket = new WebSocket(base.href)
      socket.onopen = () => setConnected(true)
      socket.onmessage = (event) => {
        const payload = JSON.parse(event.data) as { active: string; sources: Status[] }
        setSources(payload.sources ?? [])
        setServiceActive(payload.active ?? null)
        setActiveId((current) => {
          const known = (payload.sources ?? []).some((s) => s.source_id === current)
          return known ? current : (payload.active ?? payload.sources?.[0]?.source_id ?? null)
        })
      }
      socket.onclose = () => {
        setConnected(false)
        if (!closed) retry = setTimeout(open, 3000)
      }
      socket.onerror = () => socket?.close()
    }
    open()
    return () => {
      closed = true
      if (retry) clearTimeout(retry)
      socket?.close()
    }
  }, [loadRuns])

  const status = sources.find((s) => s.source_id === activeId) ?? null

  useEffect(() => {
    if (!status) return
    const key = `${status.source_id}|${
      status.live_run ? `${status.live_run.daq_dir}#${status.live_run.run_number}` : "idle"
    }|${status.runs_known}`
    if (key !== lastRunKey.current) {
      lastRunKey.current = key
      void loadRuns(status.source_id)
    }
  }, [status, loadRuns])

  const link = status?.link ?? null
  const live = status?.live_run ?? null
  const shown = live ?? status?.latest_run ?? null
  const rich = depth === "rich"

  // Everything about the DAQ on this page came over a LAN hop that can be down,
  // so when it is, the numbers are dimmed as one. Hiding them would be worse --
  // the last known state of a DAQ is exactly what you want at 3am -- but showing
  // them at full strength would be a lie told in typography.
  const dim = link && !link.fresh ? 0.55 : 1
  const page = tab === "sources" && control ? "sources" : "monitor"

  const pick = (id: string) => {
    if (id === SOURCES_TAB) return setTab("sources")
    setActiveId(id)
    setTab("monitor")
    // Which machine the SERVICE treats as current is a setting: only a
    // controller moves it. A watcher's pick stays in their page.
    if (control) void fetch(`api/sources/${encodeURIComponent(id)}/activate`, { method: "POST" })
  }

  const tabs: TabItem[] = [
    ...sources.map((s) => {
      const tone = tabTone(s)
      return { value: s.source_id, label: s.link?.title || s.link?.host || s.source_id, state: tone.text, tone: tone.tone }
    }),
    ...(control ? [{ value: SOURCES_TAB, label: "Sources" }] : []),
  ]

  // The one line about the link (NEON rule 5): what is wrong with it, worst
  // first, or that it is fine.
  const linkLine: { tone: "alarm" | "warn" | null; text: string; more?: React.ReactNode } = !link
    ? { tone: null, text: "Waiting for the first update…" }
    : link.state === "off"
      ? {
          tone: null,
          text: status?.have_data
            ? `Not connected — nothing is being polled. Below is the last seen on ${link.remote_hostname ?? link.host}, ${shortAge(link.age_seconds)} old.`
            : "Not connected — choose a machine to watch on the Sources tab.",
        }
      : !link.fresh
        ? {
            tone: link.state === "offline" || link.internal ? "alarm" : "warn",
            // Blaming the machine for our own fault sends people to the wrong
            // room: say which side failed.
            text: link.internal
              ? `The monitoring service is failing — ${link.host} is not the problem`
              : link.state === "offline"
                ? `No contact with ${link.host} — everything below is ${shortAge(link.age_seconds)} old`
                : `${link.host} is late — last update ${shortAge(link.age_seconds)} ago`,
            more: (
              <>
                <div>
                  {link.error ?? "the DAQ host did not answer"}
                  {link.consecutive_failures > 1 && ` · ${link.consecutive_failures} failed polls in a row`}
                </div>
                {link.hint ? <div>{link.hint}</div> : null}
                {link.detail ? <pre style={{ margin: "6px 0 0", whiteSpace: "pre-wrap" }}>{link.detail}</pre> : null}
              </>
            ),
          }
        : status?.clock_skew
          ? {
              tone: "warn",
              text: `Run times on ${link.remote_hostname ?? link.host} are ${status.clock_skew.hours > 0 ? "ahead of" : "behind"} the files by ${Math.abs(status.clock_skew.hours).toFixed(1)} h`,
              more: status.clock_skew.detail,
            }
          : { tone: null, text: `Link live · updated ${shortAge(link.age_seconds)} ago · ${Math.round(link.latency_ms ?? 0)} ms` }

  const linkWord = !connected
    ? "panel unreachable"
    : link?.state === "off"
      ? "not connected"
      : link?.fresh
        ? "link live"
        : link?.state === "stale"
          ? "link late"
          : "no contact"
  const linkTone: Tone = !connected || (link && !link.fresh && link.state !== "off") ? (link?.state === "stale" ? "warn" : "alarm") : link?.state === "off" ? "idle" : "ok"

  return (
    <Screen
      top={
        <>
          {/* Monitoring is stated, not implied by missing buttons. */}
          <Brand name="COMPASS" readOnly={!control} />
          <Tabs items={tabs} value={page === "sources" ? SOURCES_TAB : (activeId ?? "")} onChange={pick} />
          <Spacer />
          <span title={link?.fresh ? `updated ${shortAge(link.age_seconds)} ago · ${Math.round(link.latency_ms ?? 0)} ms` : (link?.error ?? undefined)}>
            <StateDot tone={linkTone} reserve={LINK_WORDS}>
              {linkWord}
            </StateDot>
          </span>
          <StateDot
            tone={status?.compass_running ? "ok" : status?.compass_running === false ? "alarm" : "idle"}
            reserve={["CoMPASS up", "CoMPASS down", "CoMPASS unknown"]}
          >
            {status?.compass_running == null ? "CoMPASS unknown" : status.compass_running ? "CoMPASS up" : "CoMPASS down"}
          </StateDot>
          {/* A shifter glancing at a wall wants the run and whether anything is
              red; someone debugging wants the boards, the processes and the link. */}
          <Choice
            small
            value={depth}
            onChange={setDepth}
            options={[
              { label: "Minimum", value: "min" as Depth },
              { label: "Rich", value: "rich" as Depth },
            ]}
          />
          {mayControl ? (
            <Choice
              small
              options={[
                { value: "control", label: "Control" },
                { value: "monitor", label: "Monitor" },
              ]}
              value={control ? "control" : "monitor"}
              onChange={chooseMode}
            />
          ) : null}
          <ThemeSwitch />
        </>
      }
    >
      {page === "sources" ? (
        <SourcePanel
          activeId={activeId}
          onChanged={() => {
            void loadRuns(activeId)
          }}
          onPick={(id) => {
            setActiveId(id)
            setTab("monitor")
          }}
        />
      ) : (
        <div className="cp-stack">
          <NoticeLine tone={linkLine.tone} more={linkLine.more}>
            {linkLine.text}
          </NoticeLine>

          {control && status && status.source_id === serviceActive ? (
            <ControlPanel
              sourceId={status.source_id}
              control={status.control ?? null}
              seen={!!status.link?.fresh}
              openRun={(status.current_run ?? status.live_run)?.run_number ?? null}
            />
          ) : null}

          <div className="cp-stack cp-dim" style={{ opacity: dim }}>
            {/* ── The run: the same box whether one is going or not ──────── */}
            <Panel
              title={
                // What the run IS -- its number, its experiment, when it began --
                // as fixed tags; the number lit while the run is open (rule 4).
                <span className="cp-tags">
                  Run
                  <Tag label="RUN" on={!!live}>{shown ? shown.run_number : "—"}</Tag>
                  <Tag label="EXPERIMENT">{shown ? experiment(shown.daq_dir) : "—"}</Tag>
                  <Tag label="STARTED">
                    <Hold reserve={["8888. 88. 88. 오후 88:88:88", "—"]}>{shown ? localTime(shown.started_at) : "—"}</Hold>
                  </Tag>
                </span>
              }
              actions={
                <StateDot tone={live ? "ok" : "idle"} reserve={["running", "finished", "no run on record", "waiting…"]}>
                  {live ? "running" : shown ? (shown.state ?? "finished") : status?.have_data ? "no run on record" : "waiting…"}
                </StateDot>
              }
            >
              <div className="cp-stack">
                <div className="cp-row">
                  <Readout label="Length" value={<Hold reserve={["88h 88m"]}>{shown ? humanDuration(shown.duration_seconds) : "—"}</Hold>} />
                  <Readout label="Written" value={<Hold reserve={["888.8 GB"]}>{shown ? humanSize(shown.total_size_bytes) : "—"}</Hold>} />
                  <Readout
                    label="Write rate"
                    value={
                      <Hold reserve={["888.8 MB/s", "measuring…"]}>
                        {shown?.activity?.write_rate_bps ? `${humanSize(shown.activity.write_rate_bps)}/s` : live ? "measuring…" : "—"}
                      </Hold>
                    }
                  />
                  <Readout
                    label="Channels"
                    value={
                      <Hold reserve={["88 / 88"]}>
                        {shown?.metrics?.channels_active == null ? "—" : `${shown.metrics.channels_active} / ${shown.metrics.channels_total ?? "?"}`}
                      </Hold>
                    }
                  />
                  <span title={shown?.metrics?.hot_channel?.name ?? undefined}>
                    <Readout label="Hot channel" value={<Hold reserve={["888,888 cps"]}>{humanRate(shown?.metrics?.hot_channel?.input_rate_cps)}</Hold>} />
                  </span>
                  <Readout label="Dead time" value={<Hold reserve={["88.888%"]}>{shown?.metrics?.hot_channel?.dead_time ?? "—"}</Hold>} />
                </div>
                {/* One line either way: the files, or that there are none. */}
                <div className={`cp-files${shown && (shown.data_files?.length ?? 0) === 0 ? " tone-text-warn" : ""}`}>
                  {!shown
                    ? "—"
                    : (shown.data_files?.length ?? 0) === 0
                      ? "No data file on disk for this run."
                      : shown.data_files.map((f) => `${f.name} (${humanSize(f.size_bytes)})`).join("  ·  ")}
                </div>
              </div>
            </Panel>

            {/* ── The boards ─────────────────────────────────────────────── */}
            {(status?.boards?.length ?? 0) > 0 && (
              <Panel title="Digitisers">
                <div className="cp-boards">
                  {status!.boards.map((board, index) => (
                    <div key={`${board.id}-${index}`} className={`cp-board${board.connected ? "" : " off"}`}>
                      <div className="cp-board-head">
                        <span className={board.connected ? "tone-text-ok" : "tone-text-alarm"}>{board.model}</span>
                        <b className="tabular">#{board.serial_number}</b>
                        {/* A digitiser that is hot is the thing that will end the
                            run in an hour's time: the temperature sits by the name. */}
                        <Temperature label="board" value={board.temperature_c} warn={55} />
                        <Temperature label="core" value={board.core_temperature_c} warn={85} />
                      </div>
                      {rich ? (
                        <span className="faint tabular">
                          {board.ip_address} · fw {board.firmware ?? "?"} · {board.active ? "active" : "inactive"}
                        </span>
                      ) : null}
                    </div>
                  ))}
                </div>
              </Panel>
            )}

            {/* ── The processes on the DAQ host ──────────────────────────── */}
            {rich && (status?.processes?.length ?? 0) > 0 && (
              <Panel title={`Processes on ${link?.remote_hostname ?? link?.host ?? "the DAQ host"}`}>
                <Flags
                  items={status!.processes.map((process) => ({
                    label: process.label,
                    on: process.running,
                    tone: process.running ? ("ok" as const) : ("alarm" as const),
                    title: process.running ? `pid ${process.pid} · since ${localTime(process.started_at)}` : "not running",
                  }))}
                />
              </Panel>
            )}

            {/* ── Every run ──────────────────────────────────────────────── */}
            <Panel
              title="Runs · newest first"
              // The catalogue is kept HERE, so it outlives the watcher's window
              // and its host being rebooted.
              actions={<span className="faint">{status?.runs_known ?? 0} kept on this machine</span>}
            >
              <div className="cp-runs">
                <Table stickyHeader highlightOnHover verticalSpacing="xs">
                  <Table.Thead>
                    <Table.Tr>
                      <Table.Th w={90}>Run</Table.Th>
                      {rich && <Table.Th w={210}>Experiment</Table.Th>}
                      <Table.Th w={190}>Started</Table.Th>
                      <Table.Th w={100}>Length</Table.Th>
                      <Table.Th w={110}>Size</Table.Th>
                      {rich && <Table.Th w={90}>Channels</Table.Th>}
                      <Table.Th w={130}>Hot channel</Table.Th>
                      <Table.Th w={100}>Dead time</Table.Th>
                    </Table.Tr>
                  </Table.Thead>
                  <Table.Tbody>
                    {runs.map((run) => {
                      const isLive = live?.run_number === run.run_number && live?.daq_dir === run.daq_dir
                      return (
                        <Table.Tr key={`${run.daq_dir}#${run.run_number}`}>
                          <Table.Td>
                            <b className="tabular">{run.run_number}</b>
                            {isLive ? <span className="tone-text-ok"> live</span> : null}
                          </Table.Td>
                          {rich && <Table.Td className="tabular">{experiment(run.daq_dir)}</Table.Td>}
                          <Table.Td className="tabular">{localTime(run.started_at)}</Table.Td>
                          <Table.Td className="tabular">{humanDuration(run.duration_seconds)}</Table.Td>
                          <Table.Td className="tabular">
                            {run.total_size_bytes ? humanSize(run.total_size_bytes) : <span className="faint">no file</span>}
                          </Table.Td>
                          {rich && (
                            <Table.Td className="tabular">
                              {run.metrics?.channels_active ?? "—"}
                              <span className="faint">{run.metrics?.channels_total ? ` / ${run.metrics.channels_total}` : ""}</span>
                            </Table.Td>
                          )}
                          <Table.Td className="tabular">
                            <Tooltip label={run.metrics?.hot_channel?.name ?? "no channel data"} disabled={!run.metrics?.hot_channel?.name}>
                              <span>{humanRate(run.metrics?.hot_channel?.input_rate_cps)}</span>
                            </Tooltip>
                          </Table.Td>
                          <Table.Td className="tabular">{run.metrics?.hot_channel?.dead_time ?? "—"}</Table.Td>
                        </Table.Tr>
                      )
                    })}
                  </Table.Tbody>
                </Table>
              </div>
            </Panel>
          </div>

          {/* ── When the link last changed (last on the page: pushes nothing) */}
          {rich && (link?.events?.length ?? 0) > 0 && (
            <Panel
              title={`Link to ${link!.target}`}
              actions={
                <span className="faint">
                  {link!.polls_ok} of {link!.polls} polls answered
                  {link!.latency_ms !== null && ` · ${Math.round(link!.latency_ms)} ms`}
                </span>
              }
            >
              <Events
                items={link!.events.slice(0, 8).map((event) => ({
                  at: localTime(event.at),
                  text: `${event.state}${event.detail ? ` · ${event.detail}` : ""}`,
                  tone: event.state === "live" ? ("ok" as const) : event.state === "off" ? undefined : ("warn" as const),
                }))}
              />
            </Panel>
          )}
        </div>
      )}
    </Screen>
  )
}

/** The Sources tab's value: not a machine. */
const SOURCES_TAB = "__sources__"

/** What a machine's tab says under its name, and in which tone. State only. */
function tabTone(s: Status): { tone: Tone; text: string } {
  const state = s.link?.state
  // Off is dim, deliberately: nobody asked this to watch anything, so nothing
  // is wrong, and pink would send someone looking for a fault there isn't.
  if (state === "off") return { tone: "idle", text: "not connected" }
  if (state === "offline") return { tone: "alarm", text: "no contact" }
  if (state === "stale") return { tone: "warn", text: "late" }
  if (s.compass_running === false) return { tone: "alarm", text: "CoMPASS down" }
  if (s.run_active) {
    // The OPEN run, not the writing one: between flushes there is no
    // `live_run`, and reading the number from it left the tab saying "idle"
    // in the middle of a perfectly healthy run.
    const run = (s.current_run ?? s.live_run)?.run_number
    const quiet = s.writing === false
    return { tone: "ok", text: run ? `run ${run} · ${quiet ? "open" : "running"}` : "running" }
  }
  const run = s.latest_run?.run_number
  return { tone: "idle", text: run ? `run ${run} · idle` : "idle" }
}

function Temperature({ label, value, warn }: { label: string; value: number | null; warn: number }) {
  if (value === null || value === undefined) return null
  const hot = value >= warn
  return (
    <span className={`tabular ${hot ? "tone-text-alarm" : "faint"}`} title={`${label} temperature${hot ? ` — above ${warn} °C` : ""}`}>
      {value.toFixed(1)} °C
    </span>
  )
}
