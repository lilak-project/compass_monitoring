import { useCallback, useEffect, useState } from "react"
import {
  Alert,
  Badge,
  Button,
  Card,
  Checkbox,
  Code,
  Group,
  NumberInput,
  Stack,
  Text,
  TextInput,
  Title,
  UnstyledButton,
} from "@mantine/core"
import { AlertTriangle, CheckCircle2, Play, Plus, Search, Unplug, X } from "lucide-react"
import { Command, FileDialog } from "@neon"

/** The settings this service keeps about the machine it watches. Nothing here
    reaches the DAQ — it is this service's own configuration. */
export type SourceConfig = {
  id: string
  host: string
  user: string
  ssh_port: number
  identity_file: string
  daq_dirs: string[]
  global_settings: string
  poll_interval: number
  live_file_window: number
  run_limit: number
  label: string
  enabled: boolean
  /** CoMPASS's remote-control port (0 = watched only) and its host when it is not `host`. */
  control_host: string
  control_port: number
  /** Armed on the Control panel only; a save never arms. */
  control_enabled?: boolean
}

type Candidate = {
  path: string
  label: string
  readable: boolean
  run_count?: number
  latest_run?: number | null
  age_seconds?: number | null
  settings_file?: string | null
  error?: string
}

type TestResult = {
  ok: boolean
  stage: string
  error?: string
  hint?: string
  detail?: string
  note?: string
  hostname?: string
  home?: string
  latency_ms?: number
  candidates?: Candidate[]
  global_settings_guesses?: string[]
  tz_name?: string
  tz_offset_seconds?: number
  python?: string
  runs_total?: number
  processes_running?: number
  processes_total?: number
  boards?: number
  newest_run?: { run_number: number; started_at: string | null; size_bytes: number } | null
  errors?: string[]
}

function age(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "never"
  if (seconds < 3600) return `${Math.round(seconds / 60)} min ago`
  if (seconds < 86400) return `${(seconds / 3600).toFixed(1)} h ago`
  return `${(seconds / 86400).toFixed(1)} d ago`
}

type Listed = SourceConfig & { link?: { state: string; title: string; error: string | null } }

const BLANK: SourceConfig = {
  id: "",
  host: "",
  user: "",
  ssh_port: 22,
  identity_file: "",
  daq_dirs: [],
  global_settings: "",
  poll_interval: 2,
  live_file_window: 20,
  run_limit: 200,
  label: "",
  enabled: true,
  control_host: "",
  control_port: 0,
}

export default function SourcePanel({
  activeId,
  onChanged,
  onPick,
}: {
  activeId: string | null
  onChanged: () => void
  onPick: (id: string) => void
}) {
  const [list, setList] = useState<Listed[]>([])
  /** Which machine the form below is editing — or "new" for one being added. */
  const [editing, setEditing] = useState<string | null>(null)
  const [form, setForm] = useState<SourceConfig | null>(null)
  const [dirty, setDirty] = useState(false)
  const [busy, setBusy] = useState<"" | "test" | "save" | "discover" | "toggle">("")
  const [result, setResult] = useState<TestResult | null>(null)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [saved, setSaved] = useState(false)
  const [manualDir, setManualDir] = useState("")
  const [picker, setPicker] = useState<"key" | "dir" | "settings" | null>(null)

  const reload = useCallback(async (pick?: string | null) => {
    const answer = await fetch("api/sources")
    if (!answer.ok) return
    const data = await answer.json()
    const rows: Listed[] = data.sources ?? []
    setList(rows)
    setEditing((current) => {
      const wanted = pick ?? current ?? activeId ?? rows[0]?.id ?? null
      return rows.some((r) => r.id === wanted) ? wanted : (rows[0]?.id ?? null)
    })
    return rows
  }, [activeId])

  useEffect(() => {
    void reload()
  }, [reload])

  // Load the form from the list whenever the selection moves, unless there are
  // unsaved edits — losing what somebody typed because a poll landed is the
  // one thing a settings page must never do.
  useEffect(() => {
    if (editing === "new") return
    if (dirty) return
    const found = list.find((r) => r.id === editing)
    if (found) {
      const { link: _link, ...config } = found
      setForm(config)
    }
  }, [editing, list, dirty])

  const set = useCallback(<K extends keyof SourceConfig>(key: K, value: SourceConfig[K]) => {
    setForm((current) => (current ? { ...current, [key]: value } : current))
    setDirty(true)
    setSaved(false)
  }, [])

  const test = useCallback(async () => {
    if (!form) return
    setBusy("test")
    setResult(null)
    try {
      const answer = await fetch("api/sources/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(form),
      })
      setResult(await answer.json())
    } catch (err) {
      setResult({ ok: false, stage: "network", error: String(err) })
    } finally {
      setBusy("")
    }
  }, [form])

  const save = useCallback(async () => {
    if (!form) return
    setBusy("save")
    setSaveError(null)
    const adding = editing === "new"
    try {
      const answer = await fetch(
        adding ? "api/sources" : `api/sources/${encodeURIComponent(form.id)}`,
        {
          method: adding ? "POST" : "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(form),
        },
      )
      if (!answer.ok) {
        const body = await answer.json().catch(() => ({}))
        setSaveError(
          typeof body.detail === "string" ? body.detail : `HTTP ${answer.status}`,
        )
        return
      }
      const body = await answer.json()
      setDirty(false)
      setSaved(true)
      await reload(body.source?.id)
      onChanged()
    } catch (err) {
      setSaveError(String(err))
    } finally {
      setBusy("")
    }
  }, [form, editing, reload, onChanged])

  const remove = useCallback(async (id: string) => {
    setBusy("save")
    setSaveError(null)
    try {
      const answer = await fetch(`api/sources/${encodeURIComponent(id)}`, {
        method: "DELETE",
      })
      if (!answer.ok) {
        const body = await answer.json().catch(() => ({}))
        setSaveError(
          typeof body.detail === "string" ? body.detail : `HTTP ${answer.status}`,
        )
        return
      }
      setDirty(false)
      await reload(null)
      onChanged()
    } catch (err) {
      setSaveError(String(err))
    } finally {
      setBusy("")
    }
  }, [reload, onChanged])

  const toggle = useCallback(async () => {
    if (!form) return
    setBusy("toggle")
    setSaveError(null)
    const next = { ...form, enabled: !form.enabled }
    try {
      const answer = await fetch(`api/sources/${encodeURIComponent(next.id)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(next),
      })
      if (!answer.ok) {
        const body = await answer.json().catch(() => ({}))
        setSaveError(body.detail ?? `HTTP ${answer.status}`)
        return
      }
      setForm(next)
      setDirty(false)
      await reload(next.id)
      onChanged()
    } catch (err) {
      setSaveError(String(err))
    } finally {
      setBusy("")
    }
  }, [form, reload, onChanged])

  if (!form) return <Text c="dimmed">Loading…</Text>

  const chosen = new Set(form.daq_dirs)
  const candidates = result?.candidates ?? []
  // The DAQ host is browsed through a SAVED machine's ssh connection (its host, user, key).
  const remoteApi = editing !== "new" && form.id ? `./api/sources/${encodeURIComponent(form.id)}/files` : null
  const browse = (what: "key" | "dir" | "settings", disabled = false) => (
    <button type="button" className="neon-command small" disabled={disabled}
      title={disabled ? "Save this machine first: the DAQ host is browsed over its ssh connection" : undefined}
      onClick={() => setPicker(what)}>
      Browse
    </button>
  )

  const toggleDir = (path: string, on: boolean) =>
    set("daq_dirs", on ? [...form.daq_dirs, path] : form.daq_dirs.filter((d) => d !== path))

  const STATE_COLOR: Record<string, string> = {
    live: "teal", stale: "orange", offline: "red", off: "gray",
  }

  return (
    <Stack gap="md">
      {/* ── The machines ─────────────────────────────────────────────────── */}
      <Card withBorder radius="md" padding="md">
        <Group justify="space-between" mb="sm">
          <Title order={4}>Machines</Title>
          <Button
            size="compact-sm"
            variant="light"
            leftSection={<Plus size={15} />}
            onClick={() => {
              setEditing("new")
              setForm({ ...BLANK })
              setResult(null)
              setSaved(false)
              setDirty(true)
            }}
          >
            Add machine
          </Button>
        </Group>
        <Stack gap={6}>
          {list.map((row) => {
            const chosen = row.id === editing
            const tone = STATE_COLOR[row.link?.state ?? "offline"] ?? "gray"
            return (
              <Group key={row.id} gap="xs" wrap="nowrap">
                <UnstyledButton
                  style={{
                    flex: 1,
                    padding: "8px 12px",
                    borderRadius: "var(--mantine-radius-sm)",
                    border: `1px solid ${chosen ? "var(--neon-accent)" : "var(--neon-line)"}`,
                    background: chosen ? "color-mix(in srgb, var(--neon-accent) 12%, transparent)" : undefined,
                  }}
                  onClick={() => {
                    setEditing(row.id)
                    setDirty(false)
                    setResult(null)
                    setSaved(false)
                  }}
                >
                  <Group gap="sm" wrap="nowrap">
                    <Badge size="sm" color={tone} variant="light">
                      {row.link?.state ?? "?"}
                    </Badge>
                    <Text size="sm" fw={chosen ? 700 : 500}>
                      {row.label || row.host}
                    </Text>
                    <Text size="xs" c="dimmed" ff="monospace">
                      {row.user ? `${row.user}@${row.host}` : row.host} · id {row.id} ·{" "}
                      {row.daq_dirs.length} dir
                    </Text>
                    {row.id === activeId && (
                      <Badge size="xs" variant="outline">
                        showing
                      </Badge>
                    )}
                  </Group>
                </UnstyledButton>
                <Button
                  size="compact-xs"
                  variant="subtle"
                  onClick={() => onPick(row.id)}
                  disabled={row.id === activeId}
                >
                  view
                </Button>
                {/* Two presses, in place: the browser's own yes/no box is
                    suppressed inside the portal frame, so it would never ask. */}
                <Command
                  small
                  danger
                  disabled={list.length < 2}
                  confirm="delete its history?"
                  onRun={() => void remove(row.id)}
                >
                  remove
                </Command>
              </Group>
            )
          })}
          {editing === "new" && (
            <Text size="sm" className="tone-text-ok" fw={600} pl={12}>
              New machine — fill in the form below and press Save.
            </Text>
          )}
        </Stack>
      </Card>

      {!form.enabled && (
        // neon:allow — appears because Connect was switched off here, not on its own
        <Alert color="gray" icon={<Unplug size={18} />}
               title="Not connected — nothing is being polled">
          <Text size="sm">
            The settings below and the run history are kept. Press{" "}
            <b>Connect</b> to start watching again, or change the machine first.
          </Text>
        </Alert>
      )}

      <Card withBorder radius="md" padding="lg">
        <Title order={4} mb={4}>
          The machine running CoMPASS
        </Title>
        <Text size="sm" c="dimmed" mb="md">
          Reached over ssh as{" "}
          <Code>{form.user ? `${form.user}@${form.host}` : form.host}</Code>. Nothing is
          installed there — the collector is sent on each poll and prints JSON back. This
          service authenticates with a key and never a password, so the key has to be
          installed on that machine first.
        </Text>

        <Group grow align="flex-start" mb="sm">
          <TextInput
            label="Host"
            description="IP address, hostname, or an ssh_config alias"
            placeholder="192.168.1.37"
            value={form.host}
            onChange={(e) => set("host", e.currentTarget.value)}
          />
          <TextInput
            label="ssh user"
            description="Blank = whatever ssh_config says"
            placeholder="top-tier"
            value={form.user}
            onChange={(e) => set("user", e.currentTarget.value)}
          />
          <NumberInput
            label="ssh port"
            value={form.ssh_port}
            min={1}
            max={65535}
            onChange={(v) => set("ssh_port", Number(v) || 22)}
          />
        </Group>
        <Group grow align="flex-start">
          <TextInput
            label="Identity file"
            description="Blank = ssh's own default key lookup"
            placeholder="/home/cens-alpha-00/.ssh/id_ed25519"
            value={form.identity_file}
            onChange={(e) => set("identity_file", e.currentTarget.value)}
            rightSection={browse("key")}
            rightSectionWidth={84}
          />
          <TextInput
            label="Label"
            description="Shown in the header. Optional."
            placeholder="the 4-digitiser setup in B03"
            value={form.label}
            onChange={(e) => set("label", e.currentTarget.value)}
          />
        </Group>

        <Group mt="md">
          <Button
            leftSection={<Search size={16} />}
            onClick={test}
            loading={busy === "test"}
            variant="light"
          >
            Test connection
          </Button>
          <Button onClick={save} loading={busy === "save"} disabled={!dirty}>
            Save
          </Button>
          {/* Stopping the watch is not the same as forgetting the machine.
              This drops the ssh connection and stops polling; the settings and
              the run history stay exactly where they are, which is the only
              behaviour that makes sense for a service whose job is remembering
              what a DAQ was doing. */}
          <Button
            variant="subtle"
            display={editing === "new" ? "none" : undefined}
            color={form.enabled ? "red" : "teal"}
            leftSection={form.enabled ? <Unplug size={16} /> : <Play size={16} />}
            loading={busy === "toggle"}
            onClick={() => void toggle()}
          >
            {form.enabled ? "Disconnect" : "Connect"}
          </Button>
          {saved && (
            <Group gap={6}>
              <CheckCircle2 size={16} color="var(--mantine-color-teal-7)" />
              <Text size="sm" c="teal.7">
                Saved — the watch re-pointed without a restart.
              </Text>
            </Group>
          )}
          {dirty && !saved && (
            <Text size="sm" c="dimmed">
              Unsaved changes
            </Text>
          )}
        </Group>

        {saveError && (
          // neon:allow — the answer to pressing Save
          <Alert color="red" icon={<AlertTriangle size={18} />} mt="sm">
            {saveError}
          </Alert>
        )}
      </Card>

      {/* ── What the test said ─────────────────────────────────────────────── */}
      {result && !result.ok && (
        // neon:allow — the answer to pressing Test
        <Alert
          color="red"
          icon={<AlertTriangle size={18} />}
          title={result.error ?? "That did not work"}
        >
          <Stack gap={6}>
            {result.hint && <Text size="sm">{result.hint}</Text>}
            {result.detail && (
              <Code block style={{ whiteSpace: "pre-wrap", fontSize: 12 }}>
                {result.detail}
              </Code>
            )}
          </Stack>
        </Alert>
      )}
      {result?.ok && (
        // neon:allow — the answer to pressing Test
        <Alert
          color={result.stage === "no_dirs" ? "yellow" : "teal"}
          icon={<CheckCircle2 size={18} />}
          title={`${result.hostname} answered in ${Math.round(result.latency_ms ?? 0)} ms`}
        >
          <Group gap="lg">
            {result.tz_name && (
              <Text size="sm">
                clock <b>{result.tz_name}</b>{" "}
                {result.tz_offset_seconds !== undefined &&
                  `(UTC${result.tz_offset_seconds >= 0 ? "+" : ""}${(
                    result.tz_offset_seconds / 3600
                  ).toFixed(0)})`}
              </Text>
            )}
            {result.python && <Text size="sm">python {result.python}</Text>}
            {result.processes_total !== undefined && (
              <Text size="sm">
                CoMPASS {result.processes_running}/{result.processes_total} up
              </Text>
            )}
            {result.runs_total !== undefined && (
              <Text size="sm">{result.runs_total} runs visible</Text>
            )}
            {result.newest_run && (
              <Text size="sm">newest run {result.newest_run.run_number}</Text>
            )}
          </Group>
          {result.note && (
            <Text size="sm" mt={6}>
              {result.note}
            </Text>
          )}
        </Alert>
      )}

      {/* ── DAQ directories ────────────────────────────────────────────────── */}
      <Card withBorder radius="md" padding="lg">
        <Title order={4} mb={4}>
          DAQ directories
        </Title>
        <Text size="sm" c="dimmed" mb="md">
          Which experiments to watch, as absolute paths on that machine. These are
          never guessed: one real host carries three unrelated sets of CoMPASS data at
          three different depths, and a service that picked for you would sooner or
          later show somebody else's experiment and look perfectly healthy doing it.
          Run <b>Test connection</b> to list what is there.
        </Text>

        <Stack gap={6} mb="md">
          {form.daq_dirs.length === 0 && (
            <Text size="sm" c="orange.7">
              None chosen — the panel will show no runs.
            </Text>
          )}
          {form.daq_dirs.map((dir) => (
            <Group key={dir} gap="xs" wrap="nowrap">
              <Code style={{ flex: 1 }}>{dir}</Code>
              <Button
                size="compact-xs"
                variant="subtle"
                color="red"
                onClick={() => toggleDir(dir, false)}
                leftSection={<X size={13} />}
              >
                remove
              </Button>
            </Group>
          ))}
        </Stack>

        {candidates.length > 0 && (
          <>
            <Text size="sm" fw={600} mb={6}>
              Found on {result?.hostname} · most recently active first
            </Text>
            <Stack gap={4} mb="md">
              {candidates.map((c) => (
                <Group key={c.path} gap="sm" wrap="nowrap">
                  <Checkbox
                    checked={chosen.has(c.path)}
                    onChange={(e) => toggleDir(c.path, e.currentTarget.checked)}
                    disabled={!c.readable}
                    label={
                      <Group gap="xs" wrap="nowrap">
                        <Text size="sm" fw={600}>
                          {c.label}
                        </Text>
                        <Text size="xs" c="dimmed" ff="monospace">
                          {c.path}
                        </Text>
                      </Group>
                    }
                  />
                  {c.readable ? (
                    <Group gap={6} wrap="nowrap">
                      <Badge size="xs" variant="light" color={c.run_count ? "teal" : "gray"}>
                        {c.run_count ?? 0} runs
                      </Badge>
                      {c.latest_run !== null && c.latest_run !== undefined && (
                        <Badge size="xs" variant="light" color="gray">
                          latest {c.latest_run}
                        </Badge>
                      )}
                      <Text size="xs" c="dimmed">
                        {age(c.age_seconds)}
                      </Text>
                    </Group>
                  ) : (
                    <Badge size="xs" color="red" variant="light">
                      unreadable
                    </Badge>
                  )}
                </Group>
              ))}
            </Stack>
          </>
        )}

        <Group gap="xs" align="flex-end">
          <TextInput
            style={{ flex: 1 }}
            label="Add by hand"
            placeholder="/home/user/experiment/DAQ"
            value={manualDir}
            onChange={(e) => setManualDir(e.currentTarget.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && manualDir.trim()) {
                toggleDir(manualDir.trim().replace(/\/+$/, ""), true)
                setManualDir("")
              }
            }}
          />
          <Button
            variant="light"
            leftSection={<Plus size={16} />}
            disabled={!manualDir.trim()}
            onClick={() => {
              toggleDir(manualDir.trim().replace(/\/+$/, ""), true)
              setManualDir("")
            }}
          >
            Add
          </Button>
          {browse("dir", !remoteApi)}
        </Group>

        <TextInput
          mt="md"
          label="Global settings.xml"
          description="Optional. The per-experiment one beside each DAQ directory is always read."
          placeholder="/home/user/.compass/settings.xml"
          value={form.global_settings}
          onChange={(e) => set("global_settings", e.currentTarget.value)}
          rightSection={browse("settings", !remoteApi)}
          rightSectionWidth={84}
        />
        {(result?.global_settings_guesses?.length ?? 0) > 0 && (
          <Group gap={6} mt={6}>
            <Text size="xs" c="dimmed">
              found:
            </Text>
            {result!.global_settings_guesses!.map((g) => (
              <Button
                key={g}
                size="compact-xs"
                variant="subtle"
                onClick={() => set("global_settings", g)}
              >
                {g}
              </Button>
            ))}
          </Group>
        )}
      </Card>

      {/* ── Remote control ───────────────────────────────────────────────── */}
      <Card withBorder radius="md" padding="lg">
        <Title order={4} mb={4}>
          Remote control
        </Title>
        <Text size="sm" c="dimmed" mb="md">
          CoMPASS's own remote-control HTTP port (Settings → Remote control in CoMPASS). 0 = this
          machine is only watched. Changing it disarms control; arm it on the Control panel.
        </Text>
        <Group grow align="flex-start">
          <TextInput
            label="Control host"
            description="Blank = the ssh host"
            placeholder={form.host || "192.168.1.37"}
            value={form.control_host ?? ""}
            onChange={(e) => set("control_host", e.currentTarget.value)}
          />
          <NumberInput
            label="Control port"
            description="0 = watched only"
            value={form.control_port ?? 0}
            min={0}
            max={65535}
            onChange={(v) => set("control_port", Number(v) || 0)}
          />
        </Group>
      </Card>

      {/* ── Timing ─────────────────────────────────────────────────────────── */}
      <Card withBorder radius="md" padding="lg">
        <Title order={4} mb={4}>
          Timing
        </Title>
        <Text size="sm" c="dimmed" mb="md">
          A poll costs one ssh round trip — about 80 ms once the connection is warm,
          because only the newest few runs are re-read each time.
        </Text>
        <Group grow>
          <NumberInput
            label="Poll interval"
            description="seconds"
            value={form.poll_interval}
            min={0.5}
            max={300}
            step={0.5}
            decimalScale={1}
            onChange={(v) => set("poll_interval", Number(v) || 2)}
          />
          <NumberInput
            label="Live file window"
            description="A run counts as running if its files changed this recently"
            value={form.live_file_window}
            min={1}
            max={3600}
            onChange={(v) => set("live_file_window", Number(v) || 20)}
          />
          <NumberInput
            label="Runs per poll"
            description="How far back each poll looks"
            value={form.run_limit}
            min={1}
            max={5000}
            onChange={(v) => set("run_limit", Number(v) || 200)}
          />
        </Group>
      </Card>
      {picker === "key" ? (
        <FileDialog mode="file" title="Identity file" start={form.identity_file ? form.identity_file.replace(/\/[^/]*$/, "") : undefined}
          onClose={() => setPicker(null)} onConfirm={([p]) => { set("identity_file", p); setPicker(null) }} />
      ) : picker && remoteApi ? (
        <FileDialog
          api={remoteApi}
          mode={picker === "dir" ? "folder" : "file"}
          title={picker === "dir" ? `DAQ directory on ${form.host}` : `settings.xml on ${form.host}`}
          start={picker === "settings" && form.global_settings ? form.global_settings.replace(/\/[^/]*$/, "") : undefined}
          onClose={() => setPicker(null)}
          onConfirm={([p]) => {
            if (picker === "dir") toggleDir(p.replace(/\/+$/, ""), true)
            else set("global_settings", p)
            setPicker(null)
          }}
        />
      ) : null}
    </Stack>
  )
}
