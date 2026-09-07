# Instances

One code folder, one process per machine watched.

**You do not need this to change which CoMPASS is watched.** That is a setting:
open the panel, go to **Source**, type the host, press Save. The watch
re-points on its next tick, no restart. This directory is only for watching
**two machines at the same time**, which needs two processes because each holds
one target.

    ./start_server.sh                     # the default instance, port 8018
    ./start_server.sh --instance b03      # reads b03.env
    ./stop_server.sh  --instance b03

Each instance gets its own port, its own pid and log files, and its own
`backend/data-<name>/` — which is where its `source.json` lives, so the two
panels have independent targets and independent run histories. They share
nothing at runtime: one DAQ host going away cannot affect the other panel, and
neither can a bad setting.

An `.env` file only has to carry the port and the data directory. Everything
about the target is entered in that instance's own Source tab:

```sh
# instances/b03.env
COMPASS_PORT=8019
```

The seed values below are used only until an instance's Source tab is saved for
the first time, so they save one round trip and nothing more:

```sh
COMPASS_SSH_HOST=192.168.1.50
COMPASS_SSH_USER=daq
COMPASS_DAQ_DIRS=/home/daq/exp1/DAQ:/home/daq/exp2/DAQ
COMPASS_GLOBAL_SETTINGS=/home/daq/.compass/settings.xml
COMPASS_LABEL=the 4-digitiser setup in B03
```

Register each instance's port in `/home/cens-alpha-00/PORT_REGISTRY.md`.
