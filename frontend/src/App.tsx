import { useCallback, useEffect, useRef, useState } from "react"
import {
  Alert,
  Badge,
  Box,
  Card,
  Code,
  Container,
  Group,
  Paper,
  ScrollArea,
  SegmentedControl,
  Stack,
  Table,
  Text,
  Title,
  Tooltip,
  UnstyledButton,
} from "@mantine/core"
import {
  AlertTriangle,
  Clock,
  Cpu,
  Gauge,
  HardDrive,
  Link2Off,
  Radio,
  Satellite,
  Settings,
} from "lucide-react"

import SourcePanel from "./SourcePanel.tsx"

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

const LINK_COLOR: Record<LinkState, string> = {
  live: "teal",
  stale: "orange",
  offline: "red",
  // Grey, deliberately. Nobody asked this to watch anything, so nothing is
  // wrong, and a red badge would send someone looking for a fault there isn't.
  off: "gray",
}

export default function App() {
  const [sources, setSources] = useState<Status[]>([])
  const [activeId, setActiveId] = useState<string | null>(null)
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
  // so when it is, the numbers are dimmed as one. Hiding them would be worse —
  // the last known state of a DAQ is exactly what you want at 3am — but showing
  // them at full strength would be a lie told in typography.
  const dim = link && !link.fresh ? 0.55 : 1

  return (
    <Container size="xl" py="lg">
      <Group justify="space-between" align="flex-end" mb="md" wrap="wrap">
        <Box>
          <Title order={2}>COMPASS DAQ</Title>
          <Text size="sm" c="dimmed">
            {sources.length > 1
              ? `${sources.length} machines · read over ssh · read-only`
              : `${link?.remote_hostname ?? link?.host ?? "…"} · read over ssh · read-only`}
          </Text>
        </Box>
        <Group gap="xs">
          <SegmentedControl
            size="xs"
            value={depth}
            onChange={(value) => setDepth(value as Depth)}
            data={[
              { label: "Minimum", value: "min" },
              { label: "Rich", value: "rich" },
            ]}
          />
          <Badge
            size="lg"
            variant={connected ? "light" : "filled"}
            color={connected ? "gray" : "red"}
          >
            {connected ? "panel connected" : "panel unreachable"}
          </Badge>
          <Tooltip
            label={
              link?.fresh
                ? `updated ${shortAge(link.age_seconds)} ago · ${Math.round(link.latency_ms ?? 0)} ms`
                : link?.error ?? "no upstream"
            }
          >
            <Badge
              size="lg"
              color={LINK_COLOR[link?.state ?? "offline"]}
              variant={link?.fresh || link?.state === "off" ? "light" : "filled"}
              leftSection={link?.fresh ? <Satellite size={13} /> : <Link2Off size={13} />}
            >
              {link?.state === "off"
                ? "not connected"
                : link?.fresh
                  ? "link live"
                  : `link ${link?.state ?? "offline"}`}
            </Badge>
          </Tooltip>
          <Badge
            size="lg"
            color={status?.compass_running ? "teal" : "red"}
            variant={status?.compass_running ? "light" : "filled"}
          >
            {status?.compass_running === null || status?.compass_running === undefined
              ? "CoMPASS unknown"
              : status.compass_running
                ? "CoMPASS up"
                : "CoMPASS down"}
          </Badge>
        </Group>
      </Group>

      {/* ── The link, when it is not simply working ───────────────────────── */}
      {link?.state === "off" && (
        <Alert color="gray" icon={<Link2Off size={18} />} mb="md"
               title="Not connected — nothing is being polled">
          <Text size="sm">
            {status?.have_data
              ? `Everything below is the last thing seen on ${
                  link.remote_hostname ?? link.host
                }, ${shortAge(link.age_seconds)} old. Settings and run history are kept.`
              : "Open the Source tab to choose a machine to watch."}
          </Text>
        </Alert>
      )}

      {link && !link.fresh && link.state !== "off" && (
        <Alert
          color={LINK_COLOR[link.state]}
          icon={<AlertTriangle size={18} />}
          mb="md"
          data-link-lost={link.state === "offline" ? "" : undefined}
          title={
            // Blaming the machine for our own fault sends people to the wrong
            // room. It has happened: a stale path after the service directory
            // was moved read on screen as "the DAQ host did not answer".
            link.internal
              ? `The monitoring service is failing — ${link.host} is not the problem`
              : link.state === "offline"
                ? `No contact with ${link.host} — everything below is ${shortAge(link.age_seconds)} old`
                : `${link.host} is late — last update ${shortAge(link.age_seconds)} ago`
          }
        >
          <Stack gap={6}>
            <Text size="sm">
              {link.error ?? "the DAQ host did not answer"}
              {link.consecutive_failures > 1 &&
                ` · ${link.consecutive_failures} failed polls in a row`}
            </Text>
            {/* The one thing worth putting on screen is what to do next. ssh
                fails in a handful of distinct ways — an untrusted host key, a
                key that was never installed, a machine that is simply off — and
                each has a different fix, so the backend names it rather than
                printing "exit 255". */}
            {link.hint && <Text size="sm">{link.hint}</Text>}
            {link.detail && (
              <Code block style={{ whiteSpace: "pre-wrap", fontSize: 12 }}>
                {link.detail}
              </Code>
            )}
          </Stack>
        </Alert>
      )}

      {/* The machines, as tabs. Deliberately large: the earlier version put this
          in a small segmented control in the header and it was missed entirely,
          which is the whole reason this row looks the way it does. Each tab
          carries its own state, so a machine that stopped while you were
          looking at another one says so without being opened. */}
      <SourceTabs
        sources={sources}
        activeId={activeId}
        tab={tab}
        onPick={(id) => {
          setActiveId(id)
          setTab("monitor")
          void fetch(`api/sources/${encodeURIComponent(id)}/activate`, { method: "POST" })
        }}
        onSettings={() => setTab("sources")}
      />

      {tab === "sources" && (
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
      )}

      {tab === "monitor" && status && (
      <>
      {/* ── The DAQ host's clocks disagreeing ─────────────────────────────── */}
      {status?.clock_skew && (
        <Alert
          color="yellow"
          icon={<Clock size={18} />}
          mb="md"
          title={`Run times on ${link?.remote_hostname ?? link?.host ?? "the DAQ host"} are ${
            status.clock_skew.hours > 0 ? "ahead of" : "behind"
          } the files by ${Math.abs(status.clock_skew.hours).toFixed(1)} h`}
        >
          <Text size="sm">{status.clock_skew.detail}</Text>
        </Alert>
      )}

      <Box style={{ opacity: dim, transition: "opacity 300ms" }}>
        {/* ── The run ────────────────────────────────────────────────────── */}
        <Card withBorder radius="md" padding="lg" mb="md">
          {shown ? (
            <Stack gap="sm">
              <Group justify="space-between" align="flex-start">
                <Group gap="sm" align="center">
                  <Radio
                    size={26}
                    color={
                      live
                        ? "var(--mantine-color-teal-6)"
                        : "var(--mantine-color-gray-5)"
                    }
                  />
                  <Title order={1} style={{ lineHeight: 1 }}>
                    Run {shown.run_number}
                  </Title>
                  <Badge color={live ? "teal" : "gray"} size="lg" variant="light">
                    {live ? "running" : (shown.state ?? "finished")}
                  </Badge>
                  {!live && (
                    <Text size="sm" c="dimmed">
                      most recent · nothing is taking data
                    </Text>
                  )}
                </Group>
                <Stack gap={0} align="flex-end">
                  <Text size="sm" c="dimmed">
                    started {localTime(shown.started_at)}
                  </Text>
                  {shown.stopped_at && (
                    <Text size="sm" c="dimmed">
                      stopped {localTime(shown.stopped_at)}
                    </Text>
                  )}
                </Stack>
              </Group>

              <Paper withBorder radius="sm" p="xs" bg="var(--mantine-color-gray-0)">
                <Text size="sm" ff="monospace">
                  {experiment(shown.daq_dir)} · {shown.run_id}
                </Text>
              </Paper>

              <Group gap="xl">
                <Metric label="length" value={humanDuration(shown.duration_seconds)} />
                <Metric label="written" value={humanSize(shown.total_size_bytes)} />
                <Metric
                  label="write rate"
                  value={
                    shown.activity?.write_rate_bps
                      ? `${humanSize(shown.activity.write_rate_bps)}/s`
                      : live
                        ? "measuring…"
                        : "—"
                  }
                />
                <Metric
                  label="channels"
                  value={
                    shown.metrics?.channels_active === null ||
                    shown.metrics?.channels_active === undefined
                      ? "—"
                      : `${shown.metrics.channels_active} / ${shown.metrics.channels_total ?? "?"}`
                  }
                />
                <Metric
                  label="hot channel"
                  value={humanRate(shown.metrics?.hot_channel?.input_rate_cps)}
                  hint={shown.metrics?.hot_channel?.name ?? undefined}
                />
                <Metric
                  label="dead time"
                  value={shown.metrics?.hot_channel?.dead_time ?? "—"}
                />
              </Group>

              {rich && (shown.data_files?.length ?? 0) > 0 && (
                <Text size="xs" c="dimmed" ff="monospace">
                  {shown.data_files
                    .map((f) => `${f.name} (${humanSize(f.size_bytes)})`)
                    .join("  ·  ")}
                </Text>
              )}
              {(shown.data_files?.length ?? 0) === 0 && (
                <Text size="sm" c="orange.7">
                  No data file on disk for this run.
                </Text>
              )}
            </Stack>
          ) : (
            <Group gap="sm">
              <HardDrive size={22} color="var(--mantine-color-gray-5)" />
              <Text size="lg" c="dimmed">
                {status?.have_data ? "No run on record" : "Waiting for the first update…"}
              </Text>
            </Group>
          )}
        </Card>

        {/* ── The boards ─────────────────────────────────────────────────── */}
        {(status?.boards?.length ?? 0) > 0 && (
          <Card withBorder radius="md" padding="md" mb="md">
            <Group gap="xs" mb="xs">
              <Cpu size={16} />
              <Text size="sm" fw={600}>
                Digitisers
              </Text>
            </Group>
            <Group gap="sm">
              {status!.boards.map((board, index) => (
                <Paper
                  key={`${board.id}-${index}`}
                  withBorder
                  radius="sm"
                  p="xs"
                  bg={
                    board.connected
                      ? "var(--mantine-color-gray-0)"
                      : "var(--mantine-color-red-0)"
                  }
                >
                  <Group gap="xs" align="center">
                    <Badge
                      color={board.connected ? "teal" : "red"}
                      variant={board.connected ? "light" : "filled"}
                      size="sm"
                    >
                      {board.model}
                    </Badge>
                    <Text size="sm" fw={600} ff="monospace">
                      #{board.serial_number}
                    </Text>
                    {/* A digitiser that is hot is the thing that will end the
                        run in an hour's time, so the temperature sits beside
                        the name rather than in a tooltip. */}
                    <Temperature label="board" value={board.temperature_c} warn={55} />
                    <Temperature label="core" value={board.core_temperature_c} warn={85} />
                  </Group>
                  {rich && (
                    <Text size="xs" c="dimmed" ff="monospace" mt={4}>
                      {board.ip_address} · fw {board.firmware ?? "?"} ·{" "}
                      {board.active ? "active" : "inactive"}
                    </Text>
                  )}
                </Paper>
              ))}
            </Group>
          </Card>
        )}

        {/* ── The processes on the DAQ host ──────────────────────────────── */}
        {rich && (status?.processes?.length ?? 0) > 0 && (
          <Card withBorder radius="md" padding="md" mb="md">
            <Text size="sm" fw={600} mb="xs">
              Processes on {link?.remote_hostname ?? link?.host ?? "the DAQ host"}
            </Text>
            <Group gap="xs">
              {status!.processes.map((process) => (
                <Tooltip
                  key={process.label}
                  label={
                    process.running
                      ? `pid ${process.pid} · since ${localTime(process.started_at)}`
                      : "not running"
                  }
                >
                  <Badge
                    color={process.running ? "teal" : "red"}
                    variant={process.running ? "light" : "filled"}
                    size="sm"
                  >
                    {process.label}
                  </Badge>
                </Tooltip>
              ))}
            </Group>
          </Card>
        )}

        {/* ── Every run ──────────────────────────────────────────────────── */}
        <Card withBorder radius="md" padding="md">
          <Group justify="space-between" mb="xs">
            <Text size="sm" fw={600}>
              Runs · newest first
            </Text>
            {/* Said out loud because it is the reason this panel exists: the
                catalogue is kept HERE, so it outlives the watcher's 200-run
                window and its host being rebooted. */}
            <Text size="xs" c="dimmed">
              {status?.runs_known ?? 0} kept on this machine
            </Text>
          </Group>
          <ScrollArea.Autosize mah={520}>
            <Table stickyHeader highlightOnHover verticalSpacing="xs" fz="sm">
              <Table.Thead>
                <Table.Tr>
                  <Table.Th w={70}>Run</Table.Th>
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
                  const isLive =
                    live?.run_number === run.run_number && live?.daq_dir === run.daq_dir
                  return (
                    <Table.Tr key={`${run.daq_dir}#${run.run_number}`}>
                      <Table.Td>
                        <Group gap={6} wrap="nowrap">
                          <Text fw={600}>{run.run_number}</Text>
                          {isLive && (
                            <Badge size="xs" color="teal" variant="light">
                              live
                            </Badge>
                          )}
                        </Group>
                      </Table.Td>
                      {rich && (
                        <Table.Td>
                          <Text size="xs" ff="monospace">
                            {experiment(run.daq_dir)}
                          </Text>
                        </Table.Td>
                      )}
                      <Table.Td>{localTime(run.started_at)}</Table.Td>
                      <Table.Td>{humanDuration(run.duration_seconds)}</Table.Td>
                      <Table.Td>
                        {run.total_size_bytes ? (
                          humanSize(run.total_size_bytes)
                        ) : (
                          <Text span c="dimmed" size="xs">
                            no file
                          </Text>
                        )}
                      </Table.Td>
                      {rich && (
                        <Table.Td>
                          {run.metrics?.channels_active ?? "—"}
                          <Text span c="dimmed" size="xs">
                            {run.metrics?.channels_total
                              ? ` / ${run.metrics.channels_total}`
                              : ""}
                          </Text>
                        </Table.Td>
                      )}
                      <Table.Td>
                        <Tooltip
                          label={run.metrics?.hot_channel?.name ?? "no channel data"}
                          disabled={!run.metrics?.hot_channel?.name}
                        >
                          <Text size="sm" ff="monospace">
                            {humanRate(run.metrics?.hot_channel?.input_rate_cps)}
                          </Text>
                        </Tooltip>
                      </Table.Td>
                      <Table.Td>
                        <Text size="sm" ff="monospace">
                          {run.metrics?.hot_channel?.dead_time ?? "—"}
                        </Text>
                      </Table.Td>
                    </Table.Tr>
                  )
                })}
              </Table.Tbody>
            </Table>
          </ScrollArea.Autosize>
        </Card>
      </Box>

      {/* ── When the link last changed ─────────────────────────────────────── */}
      {rich && (link?.events?.length ?? 0) > 0 && (
        <Card withBorder radius="md" padding="md" mt="md">
          <Group gap="xs" mb="xs">
            <Gauge size={16} />
            <Text size="sm" fw={600}>
              Link to {link!.target}
            </Text>
            <Text size="xs" c="dimmed">
              {link!.polls_ok} of {link!.polls} polls answered
              {link!.latency_ms !== null && ` · ${Math.round(link!.latency_ms)} ms`}
            </Text>
          </Group>
          <Stack gap={2}>
            {link!.events.slice(0, 8).map((event) => (
              <Text key={event.at} size="xs" ff="monospace" c="dimmed">
                {localTime(event.at)} · {event.state}
                {event.detail ? ` · ${event.detail}` : ""}
              </Text>
            ))}
          </Stack>
        </Card>
      )}
      </>
      )}
    </Container>
  )
}

/** The colour a machine's tab carries. State only — never the identity colour. */
function tabTone(s: Status): { color: string; text: string } {
  const state = s.link?.state
  if (state === "off") return { color: "gray", text: "not connected" }
  if (state === "offline") return { color: "red", text: "no contact" }
  if (state === "stale") return { color: "orange", text: "late" }
  if (s.compass_running === false) return { color: "red", text: "CoMPASS down" }
  if (s.run_active) {
    // The OPEN run, not the writing one: between flushes there is no
    // `live_run`, and reading the number from it left the tab saying "idle"
    // in the middle of a perfectly healthy run.
    const run = (s.current_run ?? s.live_run)?.run_number
    const quiet = s.writing === false
    return { color: "teal", text: run ? `run ${run} · ${quiet ? "open" : "running"}` : "running" }
  }
  const run = s.latest_run?.run_number
  return { color: "gray", text: run ? `run ${run} · idle` : "idle" }
}

function SourceTabs({
  sources,
  activeId,
  tab,
  onPick,
  onSettings,
}: {
  sources: Status[]
  activeId: string | null
  tab: "monitor" | "sources"
  onPick: (id: string) => void
  onSettings: () => void
}) {
  return (
    <Group gap="xs" mb="md" align="stretch" wrap="wrap">
      {sources.map((s) => {
        const tone = tabTone(s)
        const active = tab === "monitor" && s.source_id === activeId
        return (
          <UnstyledButton
            key={s.source_id}
            onClick={() => onPick(s.source_id)}
            style={{
              minWidth: 190,
              padding: "10px 16px",
              borderRadius: "var(--mantine-radius-md)",
              border: `1px solid var(--mantine-color-${active ? "indigo" : "gray"}-${active ? 4 : 3})`,
              background: active
                ? "var(--mantine-color-indigo-0)"
                : "var(--mantine-color-white)",
              // The selected machine is stated twice — filled and underlined —
              // because on a wall display at a distance the fill alone reads as
              // a highlight rather than a selection.
              boxShadow: active ? "inset 0 -3px 0 var(--mantine-color-indigo-6)" : undefined,
            }}
          >
            <Group gap="sm" wrap="nowrap">
              <Box
                style={{
                  width: 10,
                  height: 10,
                  borderRadius: 10,
                  flexShrink: 0,
                  background: `var(--mantine-color-${tone.color}-6)`,
                }}
              />
              <Box>
                <Text size="md" fw={active ? 700 : 500} lh={1.2}>
                  {s.link?.title || s.link?.host || s.source_id}
                </Text>
                <Text size="xs" c={tone.color === "gray" ? "dimmed" : `${tone.color}.7`} lh={1.4}>
                  {tone.text}
                </Text>
              </Box>
            </Group>
          </UnstyledButton>
        )
      })}

      <UnstyledButton
        onClick={onSettings}
        style={{
          padding: "10px 16px",
          borderRadius: "var(--mantine-radius-md)",
          border: `1px dashed var(--mantine-color-${tab === "sources" ? "indigo-4" : "gray-4"})`,
          background:
            tab === "sources" ? "var(--mantine-color-indigo-0)" : "transparent",
          boxShadow:
            tab === "sources" ? "inset 0 -3px 0 var(--mantine-color-indigo-6)" : undefined,
        }}
      >
        <Group gap={8} wrap="nowrap">
          <Settings size={16} />
          <Text size="md" fw={tab === "sources" ? 700 : 500}>
            Sources
          </Text>
        </Group>
      </UnstyledButton>
    </Group>
  )
}

function Metric({
  label,
  value,
  hint,
}: {
  label: string
  value: string
  hint?: string
}) {
  const body = (
    <Box>
      <Text size="xs" c="dimmed" tt="uppercase" fw={600}>
        {label}
      </Text>
      <Text size="xl" fw={600} ff="monospace">
        {value}
      </Text>
    </Box>
  )
  return hint ? <Tooltip label={hint}>{body}</Tooltip> : body
}

function Temperature({
  label,
  value,
  warn,
}: {
  label: string
  value: number | null
  warn: number
}) {
  if (value === null || value === undefined) return null
  const hot = value >= warn
  return (
    <Tooltip label={`${label} temperature${hot ? ` — above ${warn} °C` : ""}`}>
      <Text size="sm" ff="monospace" c={hot ? "red.7" : "dimmed"} fw={hot ? 700 : 400}>
        {value.toFixed(1)} °C
      </Text>
    </Tooltip>
  )
}
