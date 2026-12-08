# COMPASS DAQ Control

Watches CoMPASS DAQs running on **other machines**, from here -- and, for a
source that is armed, starts and stops their runs and sets their parameters
through CoMPASS's own remote-control port (merged from `compass_remote`,
2026-12-07; see **Remote control** below). You give it an
IP and a DAQ directory; it does the rest. Several machines at once, each on its
own tab.

Nothing is installed on the machine being watched. A collector script is piped
into `python3 -` over ssh on each poll and prints JSON back, so pointing this
panel at a different CoMPASS is a **change of settings, not a deployment** —
type the new host in the Source tab and press Save. The watch re-points on its
next tick, with no restart.

```
[ any machine running CoMPASS ]              [ here · 192.168.1.102 ]

  CoMPASS ─writes→ DAQ/run_*/                  compass_monitoring :8018
     │                  ▲                        ├─ run history   ← outlives the host's reboots
     │             reads│  (collector, sent      ├─ cached view   ← survives our own restart
     └── /proc ─────────┘   fresh each poll)     ├─ React UI + Source settings
                  ▲                              ├─ POST /api/elog  (pull service)
                  └────────── ssh ───────────────┘
```

Two modes. **Monitor** watches: the run, the boards, the processes, the run
history and the link. **Control** adds the Sources tab (add, edit, remove,
connect, switch the watched machine). Under the portal, control is for a portal
manager or an admin of this service; everyone else gets monitoring, and the
server refuses their writes (`backend/app/access.py`, checked by
`backend/tools/check_access.py`); elog's endpoints stay open. Run alone,
everything is allowed. The screens are drawn with the NEON kit (`../neon_ui`).

Not read-only any more: an armed source can be commanded (Remote control,
below). Watching alone needs nothing on the DAQ host but ssh.

> **The old watcher on `tops` is retired.** Until 2026-09-06 a second
> `compass_monitoring` ran on the DAQ host at `192.168.1.37:8018` and this
> service mirrored it over HTTP. It was stopped on 2026-09-06 and nothing needs
> it: the collector goes over ssh now. Its folder is still at
> `top-tier@tops:/home/top-tier/ko2520/compass_monitoring` and
> `./start_server.sh` there would bring it back, which is worth knowing only
> because a few people had its page bookmarked.

## Start

```bash
cd /home/cens-alpha-00/ko2520/service/compass_monitoring
./start_server.sh          # port 8018 → http://192.168.1.102:8018
./stop_server.sh
```

## Pointing it at a machine

Open the panel → **Source**.

| | |
| --- | --- |
| **Host** | IP, hostname, or an ssh_config alias |
| **ssh user** | blank means "whatever ssh_config says" |
| **DAQ directories** | absolute paths on that machine. **Test connection** lists what is there |
| **Global settings.xml** | optional; the one beside each DAQ directory is always read |

The one prerequisite is an ssh key. This service authenticates with a key and
never a password (`BatchMode=yes` — a password prompt in a service with no
terminal would hang the poll instead of failing), so the key has to be on the
target first:

```bash
ssh-copy-id user@192.168.1.50
```

Every way that can fail is turned into a sentence with the fix in it — an
untrusted host key, a key that was never installed, a machine that is simply
off, a host with no `python3` — because "ssh exited 255" is not something
anybody can act on.

**DAQ directories are never guessed.** `tops` alone carries three unrelated
sets of CoMPASS data at three different depths (`Cryostar/4digi/DAQ`,
`ko2520/csi_*/DAQ`, `Compass/data/*/DAQ`), so a service that picked for you
would sooner or later show somebody else's experiment and look perfectly
healthy doing it. Discovery lists them with run counts and last activity,
newest first; the choosing is yours.

A source's `id` is fixed once made: it names the directory holding that
machine's run history and the elog endpoint elog has been told about. The label
can be changed freely.

### Stopping the watch

**Disconnect** in the Source tab stops the polling and drops the ssh
connection. It does *not* forget anything: the settings and the run history
stay, because a service whose job is remembering what a DAQ was doing must not
lose that just because somebody stopped watching. **Connect** starts it again.

You do **not** need to disconnect in order to point the panel somewhere else —
change the host and Save; that is the whole flow.

`off` and `offline` are kept as different words on purpose. `offline` means the
watch is trying and failing, which is a fault to go and fix, and is drawn red.
`off` means nobody asked it to watch, which is not a fault, and is grey.
`/api/health` reports `ok: true` while disconnected for the same reason.

## Watching several machines

Add them in the **Sources** tab. Each gets its own tab across the top of the
panel carrying its own state, so a machine that stops while you are looking at
another one says so without being opened. They share nothing at runtime — a
watcher thread, an ssh connection, a run history and a set of files each — so
one DAQ host going away cannot affect another panel.

`instances/` still exists for running two whole *services* side by side (two
ports, two portal tiles), but it is no longer how you watch two machines.

**Each machine needs its own elog registration**, at `/api/elog/<id>`:

| source id | elog `request_url` | elog service name |
| --- | --- | --- |
| `default` | `…/api/elog` or `…/api/elog/default` | `compass` |
| `b03` | `…/api/elog/b03` | `compass_b03` |

The `log_fields` list is identical on every one of them, so elog matches them
all to the same COMPASS format rather than forking one per machine. That is
exactly why the machine is a URL path and not a declared field.

The un-suffixed `/api/elog` answers about a **fixed** source — `default` if
there is one, otherwise the first — and deliberately *not* about whichever tab
is open. "Active" is a UI state that changes when somebody clicks a tab, and a
logbook that silently started recording a different DAQ because an operator
looked at another tab would be the worst kind of wrong: plausible,
unattributable, and only noticed much later.

## What it holds that the DAQ host does not

**How old the reading is.** `link.state` is `live` (≤ 8 s), `stale` (≤ 60 s) or
`offline`, and it reaches the page, the API, `/api/health` and every elog reply.
A panel that quietly shows a two-hour-old *running* is worse than a blank one:
the blank one at least looks broken. When the link goes, everything below the
banner keeps being drawn and is dimmed as one — the last known state of a DAQ is
exactly what you want at 3am.

**The run catalogue.** Kept here, in `backend/data/run_history.json`, so it
outlives the DAQ host rebooting and this service restarting. A run taken while
this service is down is not lost either: it is on the DAQ host's disk and is
picked up on the next poll.

**A view that survives its own restart.** The last collection is cached and
reloaded at start-up, labelled `offline` until a real poll lands — it is a
record of what was true, not a claim about now.

## Cost of a poll

The collector lists run directories with one `stat` each, then fully re-reads
only what can have changed: the newest few (a live run grows a file in place,
which does not touch the directory's mtime), anything whose directory changed,
and anything we have never seen.

| | |
| --- | --- |
| first poll, 216 runs | ~370 ms |
| steady state | **~70 ms**, 3 runs re-read |
| without the incremental sweep | 420 ms, and growing with every run ever taken |

ssh's own `ControlMaster` keeps the connection up between polls, so a poll is
one round trip on an existing channel rather than a fresh handshake (~70 ms
against ~250 ms). The socket is keyed by this instance's data directory as well
as ssh's own `%C`: two panels watching the same machine would otherwise share
one master, and disconnecting either would tear down the other's connection.

## Two clocks, and why the panel checks them against each other

A run carries timestamps from two unrelated sources:

- `started_at` / `stopped_at` — parsed from CoMPASS's `run_*_info.txt`, written
  **with no timezone**, on the DAQ host's clock.
- `modified_at` — from `stat`, unambiguous.

For a finished run they describe the same moment: the last write to the run
directory *is* the stop. They should agree to under a second.

Until **2026-09-05** they were nine hours apart, because the parsing did
`.replace(tzinfo=utc)` — which *relabels* a local time as UTC instead of
converting it. Run 569, taken 16:49–17:30 KST on the 4th, was served as
`16:49:05+00:00` and rendered as **01:49 on the 5th**. The durations stayed
right (a difference of two same-clock values), which is what let it survive.

The conversion now happens **on the DAQ host**, in the timezone the string was
written in, which is both correct and portable: a CoMPASS in another timezone
just works, with nothing to configure. And `watcher.clock_skew()` compares the
two clocks on every poll and puts a banner on the panel — plus `clock_skew` on
`/api/status` and `clock_skew_hours` on `/api/health` — when they disagree by
more than five minutes.

It reports; it does not correct. Quietly rewriting the numbers would leave the
panel and the files disagreeing with nobody knowing which to believe. `ok` on
`/api/health` stays about the link: a clock that disagrees with itself is a
data-quality problem, not an outage, and turning the portal tile red for it
would train people to ignore the tile.

## API

| Endpoint | What it answers |
| --- | --- |
| `GET /api/status` | One machine's view plus its `link` block |
| `GET /api/runs?limit=N` | Every run kept for it, newest first |
| `GET /api/runs/{n}` | One run by number (`?daq_dir=` to disambiguate) |
| `GET /api/upstream` | The link alone: state, age, latency, up/down events |
| `GET /api/export` | The headline numbers, flat |
| `GET /api/health` | Whether the WATCHES are healthy — not whether any DAQ is |

Every read takes `?source=<id>` and defaults to the machine the panel is showing.
| `GET /api/sources` | Every machine being watched, with its link |
| `POST /api/sources` | Watch another machine |
| `PUT /api/sources/{id}` | Change one, or set `enabled` false to disconnect it |
| `DELETE /api/sources/{id}` | Stop watching it, and delete its run history |
| `POST /api/sources/{id}/activate` | Which machine the panel opens on |
| `POST /api/sources/test` | Try settings without saving |
| `POST /api/sources/discover` | List DAQ directories on a machine |
| `POST /api/elog[/{id}]` | elog handshake and data requests |
| `WS /ws/status` | **Every** machine's view, pushed every 2 s (~4.5 KB each) |

A quiet CoMPASS with a working link is `ok: true, system_state: "idle"`; so is
one that is deliberately disconnected. `ok` goes false only when a machine is
`offline` — being tried and failing.

The socket carries all machines, not just the one on screen, because the tabs
carry each machine's state: the whole point of watching several is noticing
that the one you are *not* looking at has stopped.

Runs are keyed by the machine's **own reported hostname** plus the run's full
path — not by the address we reached it at. `tops`, `192.168.1.37` and
`top-tier@192.168.1.37` are three ways of typing one computer, and keying on
the address listed every run twice after re-pointing the panel from the alias
to the IP. The path is in the key because CoMPASS numbers runs *per directory*,
so two different runs are both `run_379`.

## Remote control

CoMPASS ≥ 2.6 hosts a tiny HTTP server (Plotter window → first icon *Remote
control*; port under *Preferences → Port Selection*, default 8080). The whole
protocol (recovered from CAEN's `remoteControlClient.cpp` demo):

| request | meaning | answers |
|---|---|---|
| `GET /compass` | connection test | 200 + welcome line |
| `GET /compass/START` · `/STOP` | start / stop acquisition | 200 / 403 |
| `GET /compass?runId=…&autoIncrementRunId=TRUE&timedRunEnabled=TRUE&timedRunDuration=600&loadConfigFile=x.xml` | set parameters | 200 / 501 / 599 |

`timedRunDuration` is **seconds** on the wire (settings.xml stores ms). There is
no state query and **no authentication** — whoever reaches the port commands the
DAQ, which is why this service stands between the button and the port.

A source is commanded when it has a **remote-control port** (Sources tab; 0 =
watched only; `control_host` when `host` is an ssh alias the HTTP side cannot
resolve) and is **armed**. Only the ACTIVE source is commanded. Every command
goes through `backend/app/control.py`, in order:

1. **Armed** — never on a new source; changing where commands go disarms it.
2. **Reachable** — a fresh probe (`GET /compass`) finds CoMPASS's welcome line.
3. **Fresh picture** — the ssh view is polled again and must be live. A DAQ
   this panel cannot see is not commanded (there is no "blind" mode).
4. **Expectation** — STOP names the run the operator saw and is refused if
   another run is open; START is refused while a run is open. (*Force STOP*
   skips this check, for a CoMPASS acquiring with no files moving.)
5. **One at a time** — a per-source lock and a 2 s cooldown.

Refused or not, each attempt is one line in `data/<source>/audit.jsonl` (who,
from where, what, the state it was judged on, CoMPASS's reply, latency). The
**Editor** reads a settings.xml over ssh and writes a NEW configuration file
(project `config/` or `~/Compass/config`) — the live `.compass/settings.xml` is
never written; *Load* then asks CoMPASS to `loadConfigFile` it (idle only).

Who may: whoever may control (a portal manager or this service's admin; run on
its own, whoever reaches it — so `run.py` listens on 127.0.0.1 by default).

| Endpoint (control only, the active source) | |
|---|---|
| `POST /api/control/arm` `{armed}` · `/probe` | arm / disarm; connection test |
| `POST /api/control/start` `{params}` | parameters (if any), then START |
| `POST /api/control/stop` `{expect_run, force}` | STOP |
| `POST /api/control/parameters` `{params}` · `/load` `{name}` | while idle |
| `GET /api/control/configs` · `/config/model?path=` · `POST /config/write` | the editor |
| `GET /api/audit?limit=` | the command log |

Test doubles: `tools/fake_compass.py` answers like CoMPASS's remote control;
`COMPASS_ALLOW_LOOPBACK=1` lets a source point at it on 127.0.0.1.

## In the LILAK elog

A **system**, not a pull service, since 2026-09-06: it pushes run start and end
as it finds them, so elog's run number and the DAQ's are the same number by
construction rather than by somebody retyping it at four in the morning. It
still answers data requests — a system is asked about its runs the same way a
service is.

It does not own the run. CoMPASS on the DAQ host does, and CoMPASS has no way to
tell a logbook anything, so the choice is between a watcher announcing the
boundary and nobody announcing it. Two consequences follow, and neither is
hidden:

**elog cannot command a run back.** There is no path from here into CoMPASS.
Registration buys the boundaries and the numbers, not remote control.

**A boundary is found, not received.** A run is judged live by its files still
changing, so one crossed while this service was stopped or its link was down is
noticed afterwards. Every push carries how late it was noticed:

```
CoMPASS · Run 570 — finished
stopped: 2026-09-06T10:54:03+09:00
elapsed: 2,490 s
size: 5.0 GB in 1 file(s)
channels: 38 active of 63
hot channel: CH2@DT2745B_32999 — 156,459 cps, dead time 50.07 %

(noticed 5.0 h after the fact — this watcher was not running, or could not
 reach the DAQ host, at the time. The time above is the run's, not the entry's.)
```

Timestamps are in the **DAQ host's own clock**, which is what an operator
standing at that machine was reading.

Two rules keep the logbook clean across the restarts this service actually
gets:

- **A run already going at start-up is adopted in silence.** It did not start
  because the service started, and a restart mid-run must not write a second
  "run began". Reconnecting after Disconnect re-adopts the same way.
- **Boundaries already pushed are remembered on disk** (`elog_pushed.json`, per
  source). A logbook entry cannot be taken back by the thing that wrote it, so
  it is checked before posting rather than after.

Pushes go out on their own daemon threads and every failure is logged and
dropped. elog being down is the ordinary case, not the watch's problem.

### Registering

Each machine is its own system, at its own endpoint, with its own credentials
in `data/sources/<id>/elog_credentials.json` (0600, gitignored):

| source id | `request_url` | elog service name |
| --- | --- | --- |
| `default` | `…/api/elog` | `compass` |
| `b03` | `…/api/elog/b03` | `compass_b03` |

Registration is what issues the token, delivers it, and seeds the Start/End
formats, so **service → system is not an in-place change** — it has to be
re-registered:

```bash
python3 ~/ko2520/register_connectors.py --project KO2520_live --replace --only compass
```

`--only compass` matters: without it every other connector is re-registered too
and the running systems get fresh tokens for no reason.

**The service must be reachable at its `request_url` when that runs**, because
that is when elog delivers the credentials. `register_connectors.py` uses
`portal://compass_monitoring/api/elog`, which resolves only while the
portal-managed instance is running — start the tile in the portal first, or
change that line to `http://127.0.0.1:8018/api/elog` to register the standalone
instead.

Whichever is registered is the one that pushes: without credentials nothing is
sent, so two instances cannot both post the same run.

## Layout

```
backend/app/config.py     state locations and the freshness thresholds
backend/app/source.py     WHICH machines — validated, persisted, editable from the UI
backend/app/remote.py     ssh transport: ControlMaster, error messages worth reading
backend/app/watcher.py    one watch per machine: poll thread, write rates, run state, history
backend/app/elog.py       the LILAK elog pull service
backend/app/main.py       FastAPI: the API, the socket, the built UI
backend/remote/collect.py runs ON the DAQ host. Facts only; stdlib only
backend/remote/discover.py  lists candidate DAQ directories there
frontend/src/App.tsx      the panel
frontend/src/SourcePanel.tsx  the Sources tab: add, edit, disconnect, remove
```

`backend/remote/*.py` are never imported — they are read as text and shipped.
`net.py`, `theme.ts` and the shell are copies of `ganil_daq_monitoring`'s, not
imports; each service stays movable as one folder, so carry fixes across by hand.
