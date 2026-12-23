# vmctl

[中文](README.md) | English

> Profile-driven control plane for KVM VMs, Docker containers and local/remote shell nodes.
>
> Despite the historical "vm" in its name, vmctl manages far more than virtual machines:
> VMs, containers and local/SSH shell nodes are all abstracted as resources and centrally managed
> through a single declarative profile, covering bulk actions, one-click reset and log monitoring.

## Features

- **Zero third-party runtime dependencies**: the core uses only the Python standard library
  (`requires-python >= 3.8`). The libvirt driver imports no third-party bindings either; at runtime
  it drives the host's standard `virsh` binary, so the core can be imported and tested on a machine
  without libvirt/virsh.
- **The profile is the environment**: resources, groups, actions, log sources and workflows are
  all declared in one JSON file; onboarding a new scenario usually means writing configuration,
  not code.
- **Secure by default**: actions go through a whitelist plus template-variable rendering
  (`{{field}}` reads the resource's own fields, `{{params.xxx}}` reads declared form parameters;
  unknown fields or missing parameters fail closed); log paths are
  fixed by the backend and the frontend cannot pass arbitrary paths; plaintext credentials are
  forbidden inline in the profile.
- **Pluggable**: new resource providers are added via registries, while log sources use declarative
  ordered `processors`, so individual scenarios need no engine or frontend changes.
- **Auditable**: every write is serialized through a single-writer queue, and events are
  persisted to JSONL.

## Repository layout

```
vmctl/             Core Python package (model / profile / transports / log_processors / providers /
                   logs / tasks / workflow / runtime / demo / server)
vmctl/web/         Build-free vanilla JS console shipped with the Python package (index.html + assets/); every view is rendered
                   from the self-describing /api/config response
profile.json       Local real profile (gitignored, never committed); profile.json.example beside
                   it is the sanitized template
demo.py            One-command offline demo entry (loopback + demo engine, no real side effects)
tests/             unit (stdlib-only mocks/fakes, no real SSH/libvirt/docker); tests/profiles holds
                   sanitized example profiles
```

## Prerequisites

- Core, tests and the offline demo: only Python 3.8+, no third-party packages.
- Real libvirt management: the console host must be able to invoke `virsh` directly (typically
  shipped by `libvirt-clients`), with permission to connect to the profile's `uri`
  (default `qemu:///system`) and manage its domains. The driver calls
  `virsh -c <uri> <verb> <domain>` as an argv list (never through a shell), with verbs restricted
  to a whitelist.
- Local shell/Docker management: the vmctl host needs `bash` and the corresponding CLI. Remote
  shell/Docker management additionally needs an `ssh` client; remote script sync also needs `rsync`.

## Quick check

```bash
python -m unittest discover -s tests/unit -v
```

## One-command offline demo

You can try the full console immediately without configuring any real hypervisor, SSH or docker:

```bash
python demo.py                      # default tests/profiles/competition-example, opens a browser
python demo.py --profile tests/profiles/minimal-docker/profile.json --no-browser
```

The demo process binds only to loopback on a self-selected free port, and all tasks are replayed
by the built-in demo engine with **no real side effects**; press `Ctrl+C` in the terminal to stop it.

## Run the console

First copy the sanitized template and fill in the values for your machine (all resources are
declared statically inside this file; there is no external inventory):

```bash
cp profile.json.example profile.json
```

`--profile` defaults to `profile.json` in the repository root, so the console starts with no arguments:

```bash
# Loopback is token-free by default; setting the env var enables token auth
# (X-Vmctl-Token; SSE passes ?token=)
export VMCTL_CONSOLE_TOKEN="$(openssl rand -hex 32)"  # or choose your own long random token
# No arguments: loads the root profile.json and assembles real providers
# (kvm via virsh; shell/docker choose local execution or SSH from host)
python -m vmctl.server
# Or point at another profile explicitly (e.g. a sanitized test example)
python -m vmctl.server --profile tests/profiles/competition-example/profile.json
# Demo mode: no real drivers are contacted; DemoEngine replays simulated events with no real
# side effects, which is convenient for offline exploration
python -m vmctl.server --demo
```

Open `http://127.0.0.1:18080/`: groups, actions, workflows and log sources are all read from the
profile, so swapping the profile swaps the whole UI; the frontend source contains no
business-scenario literals.

The profile is loaded once at process startup and is **not hot-reloaded**: edits take effect only
after a restart (Ctrl+C and rerun in the foreground; for the systemd install use
`install.sh reload`, which effectively restarts the service). `console.bind`/`console.port` and the
`VMCTL_CONSOLE_TOKEN` environment variable are likewise read only at startup; the persistence kill
switch `VMCTL_LOG_PERSIST` is read on every collection round (see "Log monitoring" below).

## Install as a systemd service

The root-level `install.sh` uses only system tools to assemble the console into a boot-started
service. It is non-invasive: it runs the code in place, copies nothing and does not pip-install; it
only generates one systemd unit and a root-readable environment file.

```bash
sudo ./install.sh install                       # install and start in place, service name vmctl
sudo ./install.sh install --token "$(openssl rand -hex 32)"  # random token; without --token, loopback only
sudo ./install.sh install --demo                # run the service in demo mode
sudo ./install.sh reload                        # daemon-reload and restart after editing profile/unit
sudo ./install.sh status                        # service status + HTTP health check (no root needed)
sudo ./install.sh uninstall                     # stop/disable and remove the unit, keep profile & history
sudo ./install.sh uninstall --purge             # also remove profile.json, data/ history/log archives and the state directory
```

Common options: `--name` (service name), `--user` (run user, default root), `--dir` (app root,
defaults to the script's directory), `--python` (interpreter path, auto-detects python3 by default).
The script validates root/systemd/python3 and the app directory and fails closed on anything missing.
The token is written only to `/var/lib/<name>/<name>.env`, never into the profile or the repository.
After installation you can also manage it directly with `systemctl status vmctl` and
`journalctl -u vmctl -f`.

## Resource kinds

A resource's `kind` is one of three values, all abstracted uniformly and managed by the same core;
they differ only in the selected provider:

| kind | Meaning | Typical provider (`type`) |
| --- | --- | --- |
| `vm` | KVM virtual machine (libvirt domain) | `kvm` provider via `virsh` |
| `container` | Docker container | `docker` provider running `docker`/`docker compose` locally or over SSH |
| `node` | generic host (physical machine, VM or local host, no hypervisor abstraction) | `shell` provider running scripts locally or over SSH |

There are only three built-in provider `type` values: `kvm`, `docker`, and `shell`. Local versus
remote execution is a connection property, not a fourth type:

- `shell`: without `host`, it runs directly on the vmctl host. With a fixed `host` or a resource
  template such as `{{ip}}`, it runs over SSH. Local mode supports `run.args`, `script`,
  `local_root`, `shell` (default `bash`) and `file`/`outfiles`/`docker` logs, but not `sync_dirs`
  and no `state` capability. Remote mode adds rsync deployment sync, TCP state probes and remote
  logs.
- `docker`: without `host`, it invokes the local Docker CLI; with `host`, it runs on the remote
  Docker host over SSH.
- `kvm`: `uri` selects the connection, e.g. local `qemu:///system` or remote
  `qemu+ssh://user@host/system`; power and snapshot operations remain under libvirt/virsh.
  After issuing a power command, the driver polls `domstate` for the real state:
  `start_timeout` defaults to 60 s, `destroy_timeout` to 10 s, and an unset
  `shutdown_timeout` defaults to 10 s for Linux and 45 s for Windows.
  `state_poll_interval` controls polling (1 s by default). A graceful shutdown that times out
  falls back to `destroy`.

The legacy `"type": "ssh"` is no longer registered and fails profile loading with migration
guidance. When changing it to `"type": "shell"`, add `host` as well (usually `"host": "{{ip}}"`
for multiple nodes); omitting `host` now means local execution.

Resource membership is declared only in the top-level `groups`; the loader derives each
resource's `groups` for the API and UI. The legacy `groups` field inside a `resources` entry is
ignored and no longer needs to be written.

An action supports top-level `kinds`, `groups`, `resources`, and `exclude_resources` allowlists,
plus a `providers` allowlist inside `run`. Values within one list are ORed, while different lists are ANDed; an omitted or empty
list leaves that dimension unrestricted, and exclusions take precedence. For example,
`"kinds": ["vm"], "groups": ["l1", "l2"], "exclude_resources": ["l2-win"]` allows VMs in `l1/l2`
except `l2-win`; `resources` restricts by exact resource ID. Unknown group or resource references
fail startup validation. For a group target, the action is shown when at least one member matches;
execution still filters resource by resource. A workflow step then picks the concrete target with
`target` plus `target_type`.

### One resource on multiple providers (provider-instance whitelist)

A resource's `provider` may be either a single string or a list of strings: one VM can mount both
a `kvm` provider (power/snapshot) and a remote `shell` provider (ops scripts). The model normalizes
this into a `providers` list while keeping `provider` as an alias for the first entry. An action
optionally declares the instance it needs with `"providers": ["..."]` inside `run`:

- An action **without** `providers` falls back to the resource's first provider;
- An action **with** `providers` applies only when the resource's mounted provider instances intersect it. The
  action dropdown filters using `kinds`, `groups`, `resources`, `exclude_resources`, and `providers`,
  so non-matching actions never appear, eliminating mis-targeting at the source; the
  single-resource backend path re-checks fail-close as a backstop.
- During a workflow, a resource without the matching provider instance (e.g. a Windows node mounting
  only kvm when a shell action runs) emits a `workflow-skip` event and is skipped without aborting
  the whole batch.

### Built-in capability actions (power and snapshots)

State verification, power off, power on, restart, snapshot and revert are **typed provider capabilities**
(`CAP_STATE` / `CAP_POWER` / `CAP_SNAPSHOT`) with no argv template; snapshotting additionally needs automatic
naming, newest-baseline selection and retention pruning — logic that a static action template cannot
express. They therefore do not live in the profile's `actions`; the core registers them centrally as
a set of `vm.*` built-in actions:

| Built-in action | Meaning | Required capability |
| --- | --- | --- |
| `vm.power-on` / `vm.power-off` / `vm.restart` | power on / off / restart via the hypervisor | `power` |
| `vm.snapshot` | power off if needed → create a `base-<timestamp>` snapshot → restore the prior power state, then prune the oldest baselines per the provider's `snapshot_keep` (default 3); an already `shut off` VM stays off and unknown state aborts the operation. It also attempts to restore a previously running VM after snapshot failure or cancellation | `snapshot` |
| `vm.revert` | power off if needed → revert to the newest `base-*` baseline → restore the prior power state, then run `vm.verify` automatically. Fails closed without a baseline or when state is unknown | `snapshot` |
| `vm.rollback` | plain rollback: requires the resource to be powered off and reverts to the newest `base-*` baseline without changing power state; hidden from the action menu and retained for existing workflow references | `snapshot` |
| `vm.verify` | read-only verification: `shut off` is successful and skips port checks; for a `running` VM with a valid `host:port` in `address`, probes until reachable (90 s timeout / 3 s interval by default; provider `verify_timeout` / `verify_interval` override), otherwise confirms running state only. A missing domain, unknown state, or abnormal state such as paused/crashed fails | `state` |

- **Self-describing rendering**: `/api/config` exposes the `builtin_actions` catalog and each
  resource in `/api/resources` carries its usable `builtin_actions` list (derived statically from the
  mounted provider types and connection settings: `kvm` provides state/power/snapshot, remote
  `shell` provides TCP state, local `shell` provides no state, and `docker`
  provides state/power but no VM snapshots). The single-resource action page renders only the
  actions the resource actually supports. For a group target, an action appears when at least
  one member supports it; execution visits members one by one and skips incompatible ones.
- **Dangerous-action protection**: the dangerous actions (power off, restart, snapshot, revert)
  require a second confirmation in the UI. A resource with `protected: true` is rejected for those
  direct calls and skipped in workflows without touching the hypervisor. Read-only `vm.verify` stays
  allowed, and ordinary profile actions such as `judge` and `node-check` are not dangerous builtins.
- **Usable as workflow steps**: a built-in action name can be a workflow step directly. The shipped
  `round-reset` follows the real `reset.sh`: Linux `app-reset` → `node-check` always runs; `--win`
  enables `vm.revert` only for `os=windows` VMs (verification is built in, so a separate
  `vm.verify` step is unnecessary); `--io` enables `judge` →
  `node-check` on io. Resources without the capability channel and protected dangerous actions are
  skipped with `workflow-skip`. Snapshot names are fully automatic, so these steps need no parameters.
- In demo mode (`--demo`) the DemoEngine replays identically shaped phase events without contacting
  a real hypervisor.

## Workflows (declarative bulk orchestration)

Multi-step bulk procedures (such as a one-click round reset) are no longer hardcoded in the core
but expressed as declarative `workflows` in the profile. Each step chooses its target with the
explicit pair of **`target` + `target_type`** — both are required and enforced at load time:

- `"target_type": "group"`: `target` is a group name; the step runs over the whole group,
  optionally filtered by `only_kinds` or by exact rendered resource fields with `only_fields`
  (e.g. `{"os": "windows"}`; built-in and `extra` fields work, and a missing/unrenderable field
  does not match);
- `"target_type": "resource"`: `target` is a single resource id directly (a vm, container or node);
  `only_kinds` and `only_fields` are not allowed.

A group name and a resource id may be identical (e.g. `io` can be both); `target_type`
disambiguates them at parse time.

The generic engine `vmctl/workflow.py` expands each step into its resource sequence, skips optional
steps, retargets via group selectors, narrows via resource selectors, collects script parameters, and
aborts fail-fast on the first failed resource, reporting progress in real time through a unified event
contract; writes remain serialized by the single-writer queue. The frontend "Workflows" view renders
the workflow definitions returned by `/api/config` directly, so neither the engine nor the UI carries
scenario vocabulary. Every switch and parameter lives on its own step, while parameters shared by
multiple steps may be promoted to workflow-level `common_params`. Their definition is the same as
a step parameter (usually a static `type: "select"` display definition), and the frontend renders
one control above the step list. Each participating step still declares a same-name `params` item
to specify its own `source`; omitted `label/type/options/default/required` fields are inherited
from the common definition. In the shipped profile, one top-level `level` choice retargets every
group step to that level and is also passed as the io `judge` static parameter. A common parameter
that no step references is rejected while loading. A step may set `label` to override its display
name.

**Optional steps / `optional_key`**: a step marked `optional: true` is skipped by default and only
runs when the checkbox on its own row is checked. The default switch key is the action name
(`--<action> true`). Multiple steps can share one switch by setting the same `optional_key` (e.g.
`win` for Windows revert plus verify, or `io` for judge plus check); the UI synchronizes their
checkboxes. `optional_key` requires `optional: true`. Mandatory steps (without `optional`) always
run: the UI still renders a checkbox for them, but it is permanently checked and disabled
(greyed out) and cannot be unticked.

**Unified parameter list (`params`)**: a step's parameters form a list; each item uses `source` to
distinguish three roles and several may be declared together (a group selector and a resource selector
are mutually exclusive on the same step):

- `source: "group"` — a group selector (only allowed on `target_type: "group"` steps and only with
  `type: "select"`): switches the step's target group at runtime, so a single step can serve several
  groups instead of writing one step per group. The candidate groups are given as an explicit
  whitelist in `options` (only the relevant groups). `default` must be one of them; when missing or
  empty it is normalized to the first option, so the select never renders a blank option and always
  has a group selected. The step's own default `target` must also be inside the candidate `options`.
  The `name` may be omitted and is then derived as `<target>_group` (e.g. target `l1` becomes
  `l1_group`). The engine re-validates server-side that the chosen group is in the whitelist; an
  out-of-scope choice fails closed and aborts the whole workflow.
- `source: "resource"` — a resource selector (only allowed on `target_type: "group"` steps and
  only with `type: "select"`): narrows the action from "the whole group" to "a single chosen
  resource". The options are not hardcoded in the profile but derived at runtime from the step's
  candidate resources (after `only_kinds` filtering). The first option is always
  "whole group (default)": leaving it empty keeps group-wide behavior. The `name` may be omitted
  and is then derived as `<target>_target` (e.g. target `l1` becomes `l1_target`). The engine
  re-validates server-side that the chosen resource belongs to the step's target set; an
  out-of-scope choice fails closed — the step is skipped with a warning and never applied outside
  the group. A non-empty `default` must be a real resource id in the candidate set.
- `source: "static"` — a value passed through to the backend script: `type` is `select` (requires
  static `options`, and `default` must be one of them; when `default` is missing or empty it is
  normalized to the first option, so a static select never renders a blank option and always has a
  selected value) or `text` (free input, prefilled with `default`; put any hint into the `label`
  text, e.g. `"Config version (e.g. 2026.1)"`). It requires an explicit identifier `name`; with
  `required: true` an empty value aborts fail-fast. At runtime it is rendered into the action's
  `args` via the `{{params.<name>}}` template variable; a missing or empty value raises instead of
  rendering an empty string.

Within one workflow, implicit optional action names, explicit `optional_key` values, and the `name`
values of `static`/`resource` parameters must not collide; only steps sharing the same explicit
`optional_key` may reuse that switch. A `group` selector is a workflow-level shared input: it may
share a name across steps and with a `static` parameter (the `level` example above), while duplicate
`static`/`resource` names remain rejected because they would make script values ambiguous.

```json
{
  "workflows": [
    {
      "name": "round-reset",
      "label": "Round reset",
      "steps": [
        {
          "action": "app-reset",
          "target_type": "group",
          "target": "l1",
          "params": [
            { "type": "select", "source": "group", "name": "reset_group",
              "label": "Target group", "options": ["l1", "l2", "l3", "l4"], "default": "l1" },
            { "type": "select", "source": "static", "name": "tag",
              "label": "Image tag", "options": ["stable", "canary"], "default": "stable" }
          ]
        },
        {
          "action": "node-deploy",
          "target_type": "resource",
          "target": "node-a",
          "params": [
            { "type": "text", "source": "static", "name": "version",
              "label": "Config version (e.g. 2026.1)", "default": "2026.1", "required": true }
          ]
        },
        {
          "action": "agent-restart",
          "target_type": "group",
          "target": "all-linux",
          "only_kinds": ["vm"],
          "optional": true
        }
      ]
    }
  ]
}
```

Here the first step uses a group selector `reset_group` to switch its target among l1-l4 (default
l1): one app-reset step covers several groups without writing one step per group. Its `tag` is a
static parameter passed to the script. The second step uses `target_type: "resource"` to act on a
single node resource and requires `version`. The third step is optional and is skipped entirely when
left unchecked.

## Action parameters (single-resource action page)

Parameters are not exclusive to workflows: every entry under `actions` may also declare `params`
(only `source: "static"` is allowed). The console's "resource action" page renders the corresponding
inputs/selects dynamically; on submit they travel with the task and are rendered into `run.args` via
`{{params.<name>}}`. Any parameter key not declared on the action is rejected by the backend
(whitelist, fail closed), and a missing `required` parameter also aborts execution.

```json
{
  "actions": {
    "app-reset": {
      "label": "Rebuild workload", "kinds": ["vm"],
      "params": [
        { "type": "select", "source": "static", "name": "mode",
          "label": "Rebuild mode", "options": ["full", "reuse"], "default": "full" }
      ],
      "run": { "script": "deploy.sh",
               "args": ["app", "reset", "--mode", "{{params.mode}}"] }
    }
  }
}
```

## Deployment sync (rsync sync_dirs)

A remote shell action can push deployment artifacts over `rsync` before running, calling the
system `rsync`/`ssh` binaries (the same level as invoking a system CLI; no third-party library). When an
action's `run` declares `script` or `sync_dirs`, the provider performs a fixed sequence:

1. `mkdir -p` the remote deployment root (prefixed with `sudo` when `sudo` is true);
2. `rsync -az` to push the deployment script;
3. `rsync -az --delete` for each entry in `sync_dirs` (mirror sync);
4. `ssh` to run the remote script;
5. by default `rm -rf` cleans up the pushed artifacts afterwards (set provider `clean: false` to retain).

Any failed step aborts fail-close and the remote script is never run; a missing local source directory or
script likewise raises immediately instead of being silently skipped (preventing an empty sync from wiping
the remote side). The rsync `-e` option reuses the exact same `user/port/key_path` credentials as the plain
ssh command, so "can ssh in" and "can rsync in" always share one identity.

Relevant remote shell provider fields:

| Field | Meaning |
| --- | --- |
| `host` | Omit for local execution; set a fixed hostname/IP or a resource template such as `{{ip}}` to use SSH. Templates are rendered against the current action resource and fail closed on missing fields. |
| `local_root` | Local source root. Relative `sync_dirs` and `script` paths are joined under it; absolute paths are used as-is and `~` is expanded. When loading a profile file, a relative `local_root` is resolved from the directory containing `profile.json`. A relative `script` or any `sync_dirs` entry without `local_root` is rejected at profile load. |
| `remote_root` | Remote deployment root where artifacts and the script land, and the `cd` directory for script execution. |
| `script` | Provider-level default deployment script; the action-level `run.script` takes precedence. With neither, the action runs a bare command. |
| `sudo` | When true, prefixes remote `mkdir`/script/`rm` with `sudo` for non-root users. |
| `clean` | Remote mode only. Defaults to `true`, removing pushed artifacts after execution; set to `false` to retain them (mirrors legacy vmctl `--keep`). It is forcibly disabled in local mode and never removes local scripts or directories. |

```json
{
  "providers": {
    "shell": {
      "type": "shell", "host": "{{ip}}",
      "user": "ops", "port": 2222,
      "key_path": "~/.ssh/id_ed25519",
      "local_root": "/opt/repo", "remote_root": "/opt/app",
      "script": "deploy.sh", "sudo": false
    }
  },
  "actions": {
    "app-deploy": {
      "label": "Deploy workload", "kinds": ["vm"],
      "run": { "providers": ["shell"],
               "script": "deploy.sh", "sync_dirs": ["conf", "bin"],
               "args": ["app", "reset"] }
    }
  }
}
```

A plain-command action with neither `script` nor `sync_dirs` triggers no rsync and stays a single
SSH command. If the same `shell` provider omits `host`, every action runs directly on the vmctl host.

## Log monitoring

Log sources are declared in the profile's `log_sources`. `defaults` still holds the polling defaults;
`sources` is a global map from source key to
`{type,target,label,tail_lines?,processors?}`, and `views` maps a view name to
`{label,targets:[{groups:[],resources:[],exclude_resources:[],sources:[]}]}`. The backend generates
fixed read-only collection commands (`tail` / `docker logs` / `ls`) from these declarations, and
the frontend can only select views, nodes and sources actually matched to that node — it can never
pass a path. `type` accepts `file`, `docker`, and `outfiles`; `target` is a file path, container name
or output directory respectively, `label` is the display name, and optional `tail_lines` sets the
number of collected lines for an individual source.

```json
{
  "log_sources": {
    "defaults": {"tail_lines": 200, "keep_lines": 300, "interval": 4},
    "sources": {
      "ioproxy": {
        "type": "file",
        "target": "/usr/local/nginx/logs/error.log",
        "label": "IO entry log"
      },
      "web": {
        "type": "docker",
        "target": "sqli-lab-web",
        "label": "web container log",
        "tail_lines": 300,
        "processors": [
          {"type": "drop_lines_containing", "text": "[AUDIT]"}
        ]
      }
    },
    "views": {
      "l2": {
        "label": "L2 (IO + Linux execution nodes)",
        "targets": [
          {"resources": ["io"], "sources": ["ioproxy"]},
          {"groups": ["l2"], "exclude_resources": ["l2-win"],
           "sources": ["web"]}
        ]
      }
    }
  }
}
```

Within one selector, `groups` and `resources` are unioned, `exclude_resources` removes nodes from
that selector, and `sources` declares the global sources collected for the selected nodes. When
several selectors match the same node, their sources are merged and deduplicated by source key; the
node collects only the sources declared by selectors that match it, not sources belonging to other
nodes in the same view. A view name need not match a resource group: one page can combine the io
resource with Linux nodes of a level, and Windows nodes can be removed with `exclude_resources`.

`processors` is an ordered array of objects applied in declaration order; an omitted or empty array
leaves lines unchanged. Supported rules:

| Rule | Parameters and behavior |
| --- | --- |
| `drop_lines_containing` | `text`: drop lines containing this substring. |
| `remove_text` | `text`: remove the substring; `first_only=true` removes only its first occurrence on each line, while the default removes all occurrences. |
| `remove_pattern` | `pattern`: remove every substring matching the regex. |
| `prefix_lines` | `prefix`: prefix every line; `skip_if_matches` is a regex whose matching lines are left unprefixed. |
| `decode_hex_escapes` | Convert `\xHH` escapes to the corresponding characters. |
| `decode_tagged_payload` | `tags` is an array of tags; only lines containing any tag are processed. Decode `\xHH` in the payload after the first `] ` and attempt UTF-8 reassembly. `decode_json` is optional and defaults to `false`; when `true`, also attempt to parse and normalize a JSON string or object. |

Unknown rule types or parameters, invalid regexes and type errors fail closed at profile load time.

- **Polling model**: one `LogPoller` daemon thread per started view; resources in the view are polled
  **serially** (a single SSH connection collects all sources matched to that node, keeping connection
  counts down). Content hashes detect changes, and only changed nodes are pushed over SSE
  (`log_update` / `log_status` events). `defaults` supplies the default `interval`, `tail_lines` and
  `keep_lines`, and runtime adjustments go through `POST /api/logs/config`. Allowed ranges: interval
  1–60 s, tail 20–2000 lines, keep 50–5000 lines; out-of-range values are clamped automatically.
- **HTTP API**: `/api/config` exposes `log_views`; `GET /api/logs/meta` returns `views` plus
  self-describing defaults/ranges/persistence. `scope` is always a view name:
  `POST /api/logs/start` `{scope}`, `POST /api/logs/stop` `{scope?}` (omitting scope stops all),
  `POST /api/logs/config` `{scope, interval?, tail_lines?, keep_lines?}`,
  `GET /api/logs/state?scope=`,
  `GET /api/logs/full?scope&node&source&kw&start&end`.
- **full history search**: `scope`/`node`/`source` are all required. `scope` must be a view, the node
  must be selected by that view, and `source` must be one of the node's actually collected sources
  (missing or unauthorized values return 400, eliminating arbitrary file reads); `kw` is a
  case-insensitive substring match; `start`/`end` are epoch milliseconds — when a time condition is
  present, lines without timestamps are hidden and timestamps are inherited line by line. Matches
  beyond the cap (10000 lines) keep the newest ones and flag `truncated`. When no persisted file
  exists, the call falls back to the in-memory tail snapshot automatically (`fallback=true` with a
  `reason`).
- **Persistence**: on by default, under the directory configured by `console.log_dir`
  (default `data/logs/`), laid out as `YYYYMMDD/{scope}_{node}_{source}.log`, where `scope` is the
  view name; daily directories are pruned after 7 days. `console.log_persist=false` turns it off in
  the profile, and setting the environment variable `VMCTL_LOG_PERSIST=0` at runtime kills persistence
  immediately. `--demo` mode forces persistence off so fake data never pollutes the review directory.

## Resource state polling (real mode)

A profile's static resources always carry `state: unknown`; in real-driver mode the `StatePoller`
background daemon thread in `vmctl/state_poller.py` periodically observes the real power state,
which is what populates the environment overview instead of "unknown". It mirrors `LogPoller`
(daemon thread + interruptible `Event`, first round runs immediately); demo mode does not start it,
and state there is expressed through the DemoEngine's task events.

- **Observation routing**: for each resource, among its mounted providers the poller prefers a
  channel with both `power` and `state` capabilities (libvirt via `virsh domstate`, docker via
  batch `docker ps` observation); a pure `state` channel (the remote shell TCP smoke probe) is only a
  fallback, so a hypervisor-managed VM is not probed remotely a second time. Each resource is
  polled exactly once per cycle.
- **Change push**: it caches `{resource id: state}` and, only when the whole table changes,
  broadcasts a `resource_state` SSE event over the unified bus; the frontend merges it and refreshes
  the overview in place. `GET /api/resources` merges the polling cache synchronously, and resources
  not yet observed fall back to their static value.
- **Failure degradation**: an observation error on a single provider/resource degrades to `unknown`
  without killing the thread or affecting the other resources; the interval is configured by
  `console.state_interval` (seconds, default 10, allowed range 3–300, out-of-range values are
  clamped automatically).

## Security model

- **Action whitelist + fail-close template variables**: every executable action and parameter key comes
  from the profile; the core never accepts free-form text from the frontend, and undeclared
  parameters are rejected. A `{{field}}` template variable can only reference the resource's own fields and
  `{{params.xxx}}` only declared parameters; an unknown field or a missing/empty parameter raises
  instead of rendering empty. Rendered values are then argv-tokenized and `shlex.quote`d, never joined
  through a shell. The docker provider additionally requires the first word to be
  `docker` / `docker-compose`.
- **Read-only log surface**: log commands are generated by the backend per backend type
  (`docker logs` / `tail` / `ls`), so the frontend cannot pass arbitrary paths; the full-search
  scope/node/source triple is forced through the view and node-source whitelists; log processing
  accepts only declared processor rule objects, and unknown types or parameters fail closed at
  profile load time.
- **Auth and network surface**: without a token only loopback is allowed and every non-loopback
  request gets 401; once `VMCTL_CONSOLE_TOKEN` is set, all requests require `X-Vmctl-Token`
  (or `Authorization: Bearer`), with SSE carrying `?token=`. For production, bind only to a
  management NIC behind a firewall and never expose the console directly to an untrusted network.
- **Credential hygiene**: inline plaintext credentials are forbidden in profiles, and real keys
  are never committed (the repository keeps only sanitized examples); no default token ships in
  the repository.
- **Serialized, auditable writes**: all write actions run serially through a single-writer queue,
  and events are appended to JSONL so they can be read back for recovery.

## Status

- **Core capabilities in place**: the security skeleton and profile/Provider abstractions, the
  data-driven web frontend, the kvm/docker/shell drivers, the generic workflow engine, real
  runtime assembly (`runtime.build_providers` + `RealEngine`) and the one-command offline demo.
- Unit tests use in-memory mocks / fake executors with no real SSH/libvirt/docker connections;
  the core depends only on the Python standard library (`requires-python >= 3.8`) and can be
  imported and tested without libvirt/docker.
- The libvirt driver works purely through the host's standard `virsh` (subprocess argv, a verb
  whitelist, no shell); resources come only from the profile's static declarations, with no
  external inventory and no dependency on any bundled CLI. State/power/snapshot methods reuse the
  common Provider interface, and the shipped workflow follows `reset.sh`: optional Windows
  `vm.revert` with built-in verification, required Linux `app-reset -> node-check`, and optional io
  `judge -> node-check`; production assembly injects the subprocess executor uniformly, so
  remote shell/docker synchronous actions run out of the box.
- The docker driver implements the same Provider interface as kvm/shell, so one core can manage
  both VMs and containers: bulk resource/state observation, start/stop/restart, forced compose
  rebuilds and read-only `docker logs`. Containers have no VM-style snapshot/reset—those
  capabilities are explicitly refused, and reset semantics are expressed via
  restart/rebuild/workflows.
- **End-to-end log monitoring in place**: per-view serial polling + SSE change pushes + persisted
  archiving (7-day retention, env kill switch) + full history search (keyword / time window / cap
  10000 / in-memory fallback); demo mode ships a built-in fake collector for offline exploration.

## License

MIT; see [LICENSE](LICENSE) for details.
