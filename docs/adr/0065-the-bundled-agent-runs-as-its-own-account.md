# ADR-0065: The bundled agent runs as its own account

## Status

**PROPOSED (2026-11-29).** Design only; nothing below is built. It settles
issue #3134, which carries out ADR-0002 Option B and ADR-0024 items 1, 3
and 4 for the box's own agents.

When accepted, it amends:

- **ADR-0002.** Option B is decided here.
- **ADR-0024.** Item 1 (the `agent` key tier), item 3 (the admin MCP server
  calls REST as itself) and item 4 (the account split) are decided here for
  the box's own agents. Item 2 shipped as ADR-0048.
- **ADR-0043.** The bridge tier is reused for its machinery and is not
  extended to the box's own agents (see "Rejected").
- **ADR-0050.** Its decision 4 (rootless slots wait for the split) reopens
  once PR 8 below has shipped.

## Context

The bundled Hermes agent runs as the account hal0-api runs as:

- `hal0-agent@.service` sets `User=hal0` and `Group=hal0`
  (`installer/systemd/hal0-agent@.service:31-32`).
- The gateway unit hal0 renders sets the same, through
  `GATEWAY_USER = "hal0"` (`src/hal0/agents/hermes_gateway_regen.py:83`,
  `:175-176`). That unit carries no sandboxing directives.
- hal0-api is `User=hal0` too (`installer/systemd/hal0-api.service.in:18-19`).

`SECURITY.md` ("Bundled agent trust boundary") and ADR-0002 already publish
what follows from that: the agent can read what the `hal0` account can read,
it holds every sudo grant issued to `hal0`, and it can write `/etc/hal0`
(`hal0:hal0 2775`, `src/hal0/install/perms.py:380`, granted to the unit by
`ReadWritePaths=/etc/hal0 …` at `hal0-agent@.service:136`).

Five more facts from the tree shape this record.

1. **The agent's own files hold the box admin key.** Every place hal0 hands
   Hermes a credential uses `service_key(prefer="admin")`:
   - `HAL0_MCP_TOKEN` in `/etc/hal0/agents/hermes.env`
     (`src/hal0/agents/hermes_provision.py:9940-9942`).
   - The MCP `Authorization` headers in the default profile's `config.yaml`
     (`:2635`) and in the named profiles' and `hal0-brain`'s (`:5806`).
   - The probes and the REST fallback (`:4349`, `:4548`, `:5396`).
   - Pi's `~/.pi/agent/mcp.json` (`src/hal0/agents/pi_coder/driver.py:682`).

   ADR-0002's open question and ADR-0024 both say a new account changes
   nothing while this stays true.
2. **The admin MCP server forwards the agent's bearer to REST unchanged**
   (`_call_rest`, `src/hal0/mcp/admin.py:2328`). Only a bridge principal is
   swapped for hal0's service identity, with `bridge:<name>` as its audit
   label (`src/hal0/api/mcp_mount.py:297`).
3. **Loopback is trusted on the shipped posture.** With
   `[security].require_auth` off (the default, `require_auth_enabled()` in
   `src/hal0/api/auth.py`), a request from loopback passes every ADMIN route
   without a credential. The LAN admin gate exempts loopback callers by
   design (`_lan_admin_gate`, same file). The agent
   reaches hal0-api over loopback, so an agent that drops its key is
   judged like the operator at the console. A new account and a narrower key
   do nothing about that on their own. The judgement has to follow the
   account that made the connection.
4. **hal0 runs Hermes code against Hermes's home.** Provisioning runs
   `hermes config migrate` and `hermes config set` with `HERMES_HOME` set
   (`src/hal0/agents/hermes_provision.py:2733`, `:2768`), as `hal0`. The
   default profile's plugins live under that home. Once the agent owns its
   home, any `hal0` process that runs Hermes against it would run code the
   agent can change.
5. **Nothing but install.sh writes the agent unit.** The updater re-renders
   the hal0-api unit through a privileged verb (`refresh_api_unit`,
   `src/hal0/updater/updater.py:3720`). It never touches `hal0-agent@` or its
   drop-in. Rollback swaps the release back (`rollback`, `:5144`, through
   `activate_release`, `:4320`) and re-runs nothing from install.sh.

## Decision

### 1. One account, `hal0-agent`, in no group but its own

- **The account.** install.sh creates a system group `hal0-agent` and a
  system user `hal0-agent` whose primary group it is. The user has no login
  shell, and its home is `HERMES_HOME` (`/var/lib/hal0/.hermes`). It runs
  every unit that runs Hermes code: every `hal0-agent@<instance>`, and the
  Hermes gateway.
- **Its groups.** It joins no supplementary group. That excludes `hal0`,
  `systemd-journal`, `render` and `video`, and any group an operator created
  for a model share.
  - Hermes never opens a GPU device. Its inference goes through hal0-api's
    `/v1`, and the GPU groups hal0 joins (`installer/install.sh:1001-1008`)
    are for slots.
  - No model-share group is handled anywhere in the tree. A share is
    hal0's to read, not the agent's.
- **hal0 joins `hal0-agent` as a supplementary group.** That is how hal0-api
  and provisioning read and write the agent's home through group bits. The
  more privileged account reaches into the less privileged one's files, never
  the other way round.

### 2. The units

**`hal0-agent@.service`:**

- `User=hal0-agent` and `Group=hal0-agent`.
- `ReadWritePaths=/var/lib/hal0/.hermes`, and nothing else. `/etc/hal0`,
  `/var/lib/hal0` at large, `/var/log/hal0` and `/run/hal0` leave the list.
- Its own runtime and log directories: `RuntimeDirectory=hal0-agent` (with
  `RuntimeDirectoryPreserve=yes`) and `LogsDirectory=hal0-agent`. It must not
  keep `RuntimeDirectory=hal0` and `LogsDirectory=hal0`: systemd hands those
  directories to the unit's `User=`, so a shared name would give `/run/hal0`
  and `/var/log/hal0` to the agent. Nothing outside this unit uses `/run/hal0`
  today (`src/hal0/config/paths.py:233`).
- `UMask=0007`, so files the agent creates stay group-readable by hal0.
- `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp` and
  the Protect*/Restrict* set stay as they are.
- `ProtectProc=invisible` is added if it passes on a real box (see "Owed on a
  real box"). The account is the control; this is a second wall.
- `EnvironmentFile=-/etc/hal0/agents/%i.env` stays. pid1 reads it as root.
- The drop-in loses `ExecStartPre=-… render-context`
  (`installer/systemd/hal0-agent@hermes.service.d/10-hal0.conf:51`). A new
  oneshot, `hal0-agent-context@.service`, runs as `User=hal0`, and the agent
  unit pulls it in with `Wants=` and `After=`. render-context is hal0 code
  that asks hal0-api for slots and writes `HERMES.md` and `STATE.md` under
  `/var/lib/hal0`. It belongs to hal0's account, not the agent's.

**The Hermes gateway unit** (`hermes_gateway_regen`):

- `GATEWAY_USER` becomes `hal0-agent`.
- The unit gains the agent unit's sandbox: `NoNewPrivileges`,
  `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, `UMask=0007` and
  `ReadWritePaths=/var/lib/hal0/.hermes`.
- `validate_unit` refuses a unit that runs as root (as it does today) and
  also one that runs as `hal0`.
- The secrets drop-in stays as it is: pid1 loads the root-only vault.

### 3. What the agent owns, and what it does not

**The agent owns `HERMES_HOME`:** `hal0-agent:hal0-agent 2770`, with setgid
so new files keep the group. That covers its profiles, plugins, skills,
sessions and `.env` files. Files hal0 writes there are mode `0660`, group
`hal0-agent`. The profile `.env` files hal0-api reads the API server keys
from (`src/hal0/agents/hermes_api.py:235-249`) become `0640`.
`install/perms.py` gains rows for each, so `hal0 doctor perms` audits them
and `--fix` repairs them.

**The agent does not own the Hermes release tree, the venv, the Python root
or the uv cache** (`/var/lib/hal0/hermes`, `/var/lib/hal0/venvs/hermes`;
`src/hal0/agents/hermes_layout.py:32-45`). They stay `hal0`-owned and become
read-only to the agent. Two reasons:

- A compromised agent must not be able to change code that hal0 runs or
  re-runs.
- An agent that could rewrite its own interpreter would keep any foothold
  across a reprovision.

The consequence is that Hermes can no longer install an optional extra into
its venv at runtime. Provisioning installs the extras hal0's config needs, as
`hal0 agent reprovision hermes --repair` does today, and `hal0 agent status`
names a missing one.

**Two rules for hal0 code near the agent's files:**

- **hal0 never runs Hermes code against a tree the agent can write.** Every
  `hermes` CLI call provisioning makes runs as `hal0-agent`:
  - From root, through `runuser`.
  - From hal0-api, through a new `hal0-agentenv` verb that runs only an
    allow-listed argv (`config migrate`, and `config set` for keys hal0 owns)
    as `hal0-agent`.

  Root runs only `runuser`. Wherever hal0 can write `config.yaml` keys
  itself, as `_discovery_key_layer` already does, the CLI call goes away.
  The MCP client probe may still run the venv's interpreter as `hal0`, but
  with an empty, hal0-owned `HERMES_HOME`.
- **No write into the agent's home reaches past what the agent could
  reach.** Each writer has its own rule:
  - **Root writes as the owner.** Root writes into the agent's home by
    dropping to the agent account for the write. It uses the owner-drop
    helper that wave B (#4024) adds for trees another account owns, where a
    forked child takes the owner's groups, gid and uid. A write done that
    way can reach only what the agent account could reach anyway, and the
    files it creates are already the agent's.
  - **hal0 writes by descriptor.** hal0 cannot drop to another account, so it
    writes through the group bits, by descriptor with `O_NOFOLLOW` (the
    `nofollow` module, as `perms.commit()` already does).
  - **Root's chowns refuse hard links.** The chowns root itself still does
    are the handover in section 7, phase 2, and its reverse. They also go by
    descriptor, and they refuse a regular file with more than one hard link,
    because a chown follows a hard link to its inode.

  Two checks back these rules:
  - A CI test fails on a path-based write under `HERMES_HOME` in
    `src/hal0/agents/`.
  - `hal0 doctor` checks that `fs.protected_symlinks` and
    `fs.protected_hardlinks` are on, and the agent unit does not start while
    either is off.
- **Everything read from the agent's home is untrusted input.** This covers
  every hal0 or root read of a file the agent can write: `config.yaml`, the
  profile `.env` files hal0-api reads the API server keys from, the
  environment snapshot render-context reads, and any state file under
  `HERMES_HOME`. Each read must:
  - open the file by descriptor without following links;
  - accept a regular file only;
  - refuse a file larger than a stated cap (256 KiB for `config.yaml`, 16 KiB
    for a `.env` file);
  - parse it with a safe parser: `yaml.safe_load` (as
    `_parse_yaml_config` already does), and the `.env` reader with no
    variable expansion and no command substitution;
  - take no path, URL or command from the content. A value is data. One that
    names a path or a URL is checked against an allow-list before use, and a
    key is checked against its expected shape.

  None of today's readers meets the whole rule:
  - `nofollow.read_bytes` (`src/hal0/security/nofollow.py:147`) meets the link
    and regular-file parts but has no size cap.
  - `hermes_api._config` and `_dotenv_get` (`src/hal0/agents/hermes_api.py:68`,
    `:219`) read by path, and so does render-context's read of `config.yaml`.
  - `_parse_yaml_config` (`src/hal0/agents/hermes_provision.py:1963`) is the
    only part already safe as written.

  PR 7 adds a capped `nofollow` read and moves every reader to it. The CI test
  covers reads under `HERMES_HOME` as well as writes.

### 4. The agent key

The agent holds a key of its own, at a new tier. It no longer holds the
admin key. This is ADR-0024 item 1, built with ADR-0043's machinery.

- **The tier.** `Tier` (`src/hal0/api/auth.py`) gains `"agent"`. The key
  is `hal0ag_<agent>.<token>`, where `<token>` is `secrets.token_urlsafe(32)`.
  The prefix is distinct from the bridge key (`hal0bk_`) and from ADR-0062's
  identity key (`hal0ak_`).
- **The store.** A new table, `agent_keys`, in `bridge.db` (`hal0:hal0 0600`,
  ADR-0043 decision 2), added by a bridge.db schema migration. It holds the
  sha256 of the key, the agent name, `created_at`, `rotated_at` and
  `revoked_at`, never the key. `resolve_principal` looks a `hal0ag_` bearer
  up exactly as it looks up a `hal0bk_` one.
- **What it admits.** An `agent` principal is admitted on:
  - `/mcp/admin` and `/mcp/memory`.
  - Every CLIENT route, `/v1/*` included, which Hermes uses for chat.
  - The six `/api/memory/*` routes the bundled memory plugin calls
    (`src/hal0/agents/hermes/plugins/memory_hindsight/_client.py`), each named
    in the exposure table. The plugin sends the key as its bearer.

  It is refused on every other route:
  - Every other ADMIN route.
  - Every BRIDGE route (`/mcp/agents`, `/api/bridge/me`,
    `/api/memory/compat`).
  - Every BOOTSTRAP route.
  - The approval routes, which already refuse every key (ADR-0048).
- **The admin MCP server calls REST as itself for an agent.** It uses hal0's
  service identity, with `agent:<name>` as the audit label, exactly as it does
  for a bridge principal (`src/hal0/api/mcp_mount.py:297`). Gated tools still
  go to the approval inbox, and the approve tool stays hidden.
- **Minting.** Only the `hal0` service account mints, through the bridge
  store, as for a managed bridge client (ADR-0043, "Managed client for Open
  WebUI"). A root caller renders what exists and never creates a row.
  - Provisioning mints a missing key.
  - hal0-api's start-up sweep mints one when the copy in the agent's
    `config.yaml` does not verify. The store holds hashes only, so "does not
    verify" is how a lost key is found.
- **Where the plaintext goes.** One renderer writes it to two places, both of
  them the agent's own:
  - `HAL0_MCP_TOKEN` in `/etc/hal0/agents/hermes.env`, through
    `hal0-agentenv write-driver-env` (root, `0600`).
  - The MCP `Authorization` headers and the provider `api_key` in the
    profiles' `config.yaml`. That key replaces the `hal0-local` placeholder,
    because the agent account's `/v1` calls are judged (section 5).

  Where Hermes can read the value from its environment, the env file is the
  only copy.
- **Rotation.** `hal0 agent key rotate <agent>` goes through an ADMIN REST
  route. It writes the new hash, revokes the old one at once, re-renders both
  places and try-restarts the agent and the gateway. Rotating the admin key
  no longer touches any agent file. Removing an agent revokes its row.
- **One key for each agent kind.** `hermes` covers every Hermes profile;
  `pi` is Pi's (section 8). A profile's memory identity stays where ADR-0062
  put it, in the `X-hal0-Agent` and `X-hal0-Agent-Key` headers. This record
  does not change memory identity.

### 5. Loopback trust follows the account, at every posture

Two rules change how hal0-api judges a caller on the box itself.

**The loopback exemption is granted by allow-list.** Today, any local
connection gets the dev-open bypass with `require_auth` off, and the LAN admin
gate's loopback exemption. After this change, only a connection whose socket
belongs to one of these accounts gets them:

- `root`;
- `hal0`;
- a person's login account, meaning a uid between `UID_MIN` and `UID_MAX` in
  `/etc/login.defs`, other than `nobody`;
- a system account the operator names in a new `[security]` list,
  `loopback_trusted_accounts`, which is empty by default.

Every other local account is judged as a network caller would be, whether hal0
knows about it or not: by its credential and the LAN gate. Allow-listing is
better than lowering one named account:

- An account nobody planned for does not inherit the console's trust.
- A local service that forwards requests for others is closed by default. A
  reverse proxy on the box in front of hal0-api is the usual case. Today such a
  proxy makes its network callers look like the console.
- An operator who runs a proxy on purpose names its account, and the doctor
  row shows it.

This is a behaviour change for a box that already has a local forwarder. The
release notes of the PR that ships it (PR 6) must say so.

**The agent account has a ceiling.** hal0-api judges every request from
`hal0-agent` at the `agent` tier at most, whatever credential it presents and
whatever the posture:

- It never gets the dev-open bypass or the loopback exemption. `hal0-agent` is
  a system account, so the allow-list already excludes it, and it can never be
  added to `loopback_trusted_accounts`.
- It never reaches the installer routes (the BOOTSTRAP class), at any posture.
  Other callers are held to the admin rule there once an admin key exists. The
  agent account is refused even before one does.
- Its request is judged as the lower of its credential's tier and `agent`. An
  admin key presented from the agent account counts as an agent principal. A
  request with no key is anonymous, and is refused wherever enforcement refuses
  anonymous. This is how the BRIDGE class is already judged.

**How hal0-api knows the account.**

- **When it asks.** It asks once per connection, when the connection is
  accepted and before the first request on it is read. The hook is in the
  server protocol hal0-api runs under. The answer is attached to that
  connection, and every request on the connection carries it. It is never
  cached by address across connections, and it is never read from a header.
- **Which peers.** The kernel is asked about a peer whose address belongs to
  the box: loopback, or an address on one of the box's interfaces. Any other
  peer is a network caller and is judged as one.
- **What it asks.** The kernel reports which account owns the peer socket for
  that address and port pair. hal0-api asks through a `sock_diag` lookup and
  falls back to reading `/proc/net/tcp` and `/proc/net/tcp6`. Neither needs a
  capability: both report socket owners to an unprivileged reader in its own
  network namespace. The `sock_diag` path also needs the kernel's TCP
  diagnostics support. A container cannot load that module itself, which is
  why the `/proc` fallback exists.
- **No answer.** If the peer has already closed, or the socket is not found,
  the connection is unattributed. An unattributed connection from a box address
  gets no exemption and is judged with the agent ceiling. A closed peer has no
  request left to serve, so this costs nothing.
- **Checked at start.** hal0-api checks at start that one of the two paths
  works. If neither does, hal0-api keeps serving, but every local caller loses
  the exemption, the agent units do not start (the context oneshot fails and
  says why), and `hal0 doctor` fails the `local-attribution` row. Agent units
  that never start would be a regression on the Proxmox script's default
  guest, an unprivileged LXC. So the real-box proof of attribution there gates
  PR 6, not PR 8.

**What it does not cover.** A request that leaves the box and comes back is
judged by its credential and the LAN gate, like any network caller. A
container on its own network reaches hal0-api from an address that is not the
box's, so it is a network caller too. That covers Open WebUI, which presents
its own keys.

### 6. Sudo grants and privileged helpers

Re-checked for the new account:

- **No sudoers file grants anything to `hal0-agent`, ever.** Every grant
  under `packaging/sudoers/` names the user `hal0`. A test fails if any file
  there names `hal0-agent`, and the doctor row checks the installed files.
  `NoNewPrivileges` stays on both units.
- **`hal0-agentenv`.** Its caller is still `hal0`. It gains the run-Hermes
  verb from section 3. `write-driver-env` now carries the agent key, not the
  admin key.
- **`hal0-podman-rw`, `hal0-podman-ro`, `hal0-benchctl`, `hal0-flmctl`.**
  Unchanged. The agent loses them because it is no longer `hal0`.
- **`hal0-systemctl`.** The agent verbs stay hal0-api's. `write-gateway-dropin`
  is unchanged. Slot-container authoring, the escalation ADR-0002 Bypass B
  describes, is no longer reachable from the agent.
- **`hal0-update`.** It gains `converge-agent-account` and
  `revert-agent-account` (section 7), granted to `hal0` like its other verbs.
- **The `hermes` CLI wrapper** (`installer/wrappers/hermes`) runs Hermes as
  `hal0-agent`: from root through `runuser`, and it refuses from any other
  account with the `sudo` command to use. No sudoers grant is added for it.

### 7. The migration of an existing box

**One owner: `hal0.install.agent_account.converge()`.** It runs as root and
is idempotent. It records the last phase it completed in
`/var/lib/hal0/state/agents/hermes/account.json`. That record is a hint only:
each phase checks the box itself (the units on disk, the owners in the home,
the key in the store) before it decides there is nothing to do. A box changed
behind the record's back therefore converges again.

It has four callers:

- install.sh, on a fresh install and on a re-run.
- The updater, after activation, through `hal0-update converge-agent-account`,
  run from a fresh interpreter of the new release, the way `refresh-api-unit`
  is run today.
- The root prelude of `hal0 agent reprovision hermes`.
- `hal0 doctor perms --fix`, for the ownership rows only. Those rows live in
  the ownership table in `install/perms.py`. The installer applies the same
  table, so there is one source of what the agent owns.

An operator can run the reverse step by hand as root with
`sudo hal0 agent account revert` (see "Rollback" below).

**Conditions from the installer.**

- In install.sh, converge runs after the permissions step and before any
  agent unit starts, on a fresh install and on a re-run alike.
- It needs no network and no Python beyond hal0's main venv.
- A re-run of an unfinished first install counts as a fresh install, and
  converge is idempotent for that case too.

**Where it sits in an update.** The updater's commit already runs in this
order:

1. The swap and venv re-pip, as root, including the Hermes plugin-tree
   converge.
2. The post-activation config migrations, under the new code.
3. The slot-unit re-render.
4. The route layer's try-restart of hal0-api.

Converge runs between steps 2 and 3, so it reads configuration that is already
migrated.

On a box that comes straight from the upgrade floor (1.5.0 for v1.9.0), the
config migrations bring the configuration to the latest version first. Converge
then runs the reprovision root prelude's layout phases, if the Hermes tree
still has a pre-layout shape (`LEGACY_PYTHON_ROOT`, a venv outside
`hermes_layout`). It reuses the prelude's functions rather than copying them.
`bridge.db` is created by its store on first open if a release that old never
made it. Converge depends on no state that only a release after the floor
creates.

**The phases, in this order:**

1. Stop the agent units. Create the group and the account, and add `hal0` to
   `hal0-agent`.
2. Hand `HERMES_HOME` to the agent account. The chown goes by descriptor and
   follows no link:
   - Only entries that `hal0` owns change owner. An entry root owns stays
     root's.
   - A regular file with more than one hard link is refused and listed, and
     the phase fails.
   - Modes become those of section 3.
3. Mint the agent key as `hal0` (`runuser`, with the new release's code) and
   render it (section 4).
4. Write the units, then run `daemon-reload`. The units are the agent template
   and its drop-in, the context oneshot, and the gateway unit, which
   `hermes_gateway_regen` writes with the new user.
5. After the update's own restart of hal0-api, the new hal0-api starts the
   agent and the gateway through the existing `hal0-systemctl` agent verbs.
   That restart is also when hal0-api gains the `hal0-agent` group. On a
   fresh install or a reprovision, the caller starts them itself after
   restarting hal0-api.

**A box where it fails half way** keeps running and says so:

- Before phase 4, the units on disk still say `User=hal0`. hal0 is in the
  agent's group, so the agent runs in the old posture against a home that is
  partly handed over.
- `hal0 doctor` fails the `agent-uid` row and names the phase that failed. The
  next run of any caller resumes from that phase.
- If phase 2 fails on a hard link, nothing resumes it automatically. The row
  names the files. The operator removes them and runs
  `sudo hal0 agent reprovision hermes`.
- A box whose agent was already compromised before the migration is not
  cleaned by it. The remedy is a reinstall, and `SECURITY.md` says so.

**An older installer run on a migrated box.** Reinstalling from an older
release's install.sh, or re-running one, without first running the revert
from the newer release, leaves this state:

- **The units:** `User=hal0` again, with the old `ReadWritePaths=` and
  `RuntimeDirectory=hal0`.
- **The home:** the older ownership table puts `HERMES_HOME` itself back to
  `hal0:hal0 0700`. The files inside stay `hal0-agent`'s.
- **The key:** the older code writes the admin key back into the agent's env
  file and headers.

What works: hal0 is still in `hal0-agent`, and the files hal0 wrote are
group-writable, so chat, the MCP tools and the gateway keep working in the old
posture.

What does not work: files the agent account created owner-only stay unreadable
to the agent, which now runs as `hal0`. These are Hermes's own `auth.json`, its
MCP OAuth tokens, and any `.env` Hermes rewrote `0600`. The features that need
them fail.

What doctor reports: the older release's `agent-uid` row WARNs exactly as it
does today. A roll forward to a release with this change converges again,
because each phase checks the box and not the record, and that repairs it.
`SECURITY.md` and the upgrade guide say to run `sudo hal0 agent account revert`
before installing an older release over a migrated box.

**Rollback** runs in the outgoing release, because `activate_release` is the
single activation primitive (`src/hal0/updater/updater.py:4320`). When the
release it returns to predates this change, the outgoing release first runs
`revert-agent-account`:

- The units go back to `User=hal0`.
- `HERMES_HOME` goes back to `hal0:hal0`, by the same descriptor rules.
- The agent key is revoked.
- `hermes.env` and the `config.yaml` headers are rendered as the older
  release expects them.

The account and group stay. They are inert, and deleting an account during a
rollback is riskier than leaving it. A roll forward converges again. Rolling
back to a release that already has this change reverts nothing.

**Uninstall** removes `hal0-agent` along with `hal0`, after its processes have
stopped (`installer/uninstall.sh`, #4159).

### 8. Pi and the other bundled agents

- **Pi** is `kind="cli"`. It has no unit and runs as whoever starts it
  (`src/hal0/agents/pi_coder/driver.py:4-6`). It does not move to
  `hal0-agent`: an operator's own coding agent runs with the operator's own
  rights. Its `mcp.json` stops carrying the admin key and carries an `agent`
  key named `pi`, minted by hal0-api over REST when Pi is installed. The
  ceiling of section 5 does not apply to it, because it is not the agent
  account. Its boundary is the key.
- **`hal0-brain` and every named profile** are Hermes profiles, run by the
  same gateway, so they are covered by `hal0-agent` and the `hermes` key.
- **Open WebUI** keeps its managed bridge client (ADR-0043). It is not an
  agent account. The memory engine, ComfyUI and the bench workers are hal0
  services and stay `hal0`.
- **A future bundled agent with a unit** gets its own account by a record of
  its own (anti-scar rule 3). This record does not build a general scheme for
  agents that do not exist.

### 9. `hal0 doctor`

| Row | Before (today) | After |
|---|---|---|
| `agent-uid` (`check_agent_uid_isolation`, `src/hal0/cli/doctor_all.py:705`) | WARN: an agent unit runs as hal0-api's user | **PASS** only when all of the following hold. **FAIL** when the units name `hal0-agent` but one does not, or when the migration stopped at a phase (named). **WARN** on a box not yet migrated. |
| `agent-key` (new) | none | PASS when every agent file holds a key that verifies at the `agent` tier and none holds the admin key. FAIL otherwise. |
| `local-attribution` (new) | none | PASS when hal0-api can attribute local connections, and names the path it uses (`sock_diag` or `/proc/net/tcp`). FAIL when it can do neither, which also keeps the agent units stopped. |
| `loopback-trust` (new) | none | Lists the accounts that hold the loopback exemption: root, `hal0`, the login range and `loopback_trusted_accounts`. Since start, it also lists every local account hal0-api has judged without the exemption, so a forwarder in front of hal0-api shows up here. WARN when `loopback_trusted_accounts` names an account. FAIL when it names `hal0-agent`, which the config also refuses. |

The conditions the `agent-uid` row checks:

- The units resolve to `hal0-agent`, a different uid from hal0-api's.
- The account is in no group of section 1.
- No sudoers file names it.
- No unit grants it `/etc/hal0`.
- `fs.protected_*` are on.

### 10. What `SECURITY.md` will say

"Bundled agent trust boundary" is rewritten in the PR that ships the account
(PR 8), not before. Until then it keeps today's text, including that the
agent is root-equivalent. The new text says:

- The agent runs as its own account. It cannot read hal0-api's
  configuration, secrets or process environment, cannot write `/etc/hal0`,
  and holds no sudo grant.
- It holds an `agent` key that opens the admin and memory MCP servers, the
  model API and its memory plugin's routes, and nothing else on the REST
  surface.
- hal0-api judges every request from the agent's account at that tier at
  most, on loopback and with `require_auth` off.
- Only root, `hal0`, people's login accounts and the accounts the operator
  names hold the loopback exemption. Every other local account, and anything
  forwarding for it, is judged as a network caller.
- What it still can do:
  - Everything the admin MCP server's tools allow. Gated tools wait in the
    approval inbox.
  - Use its own credentials: provider keys, platform tokens and its own
    profiles' API server keys.
  - Read what every local account can read, and reach the network.
- Treat the bundled agent as an operator of the box through its tools, not
  as root.
- Boxes that have not migrated keep the old posture, and the `agent-uid` row
  says so.

`tests/docs/test_security_md_documents_agent_boundary.py` pins the old
wording (`1.1`, `accepted`, `Agent UID split`) and changes in the same PR.

## Rejected

- **A second account with no key change.** ADR-0002's open question and
  ADR-0024 say why: an agent that keeps the admin key in its own env file
  keeps the API.
- **A narrower key with no account change.** The agent can still read the
  admin key from `api.env` and from hal0-api's process environment
  (ADR-0002, Bypass A). It ships first only as a step (PR 3), and
  `SECURITY.md` does not call it a boundary.
- **A narrower key and a new account, without the account ceiling.** On the
  default posture an agent that sends no key is judged as the console
  (Context, point 3).
- **A bridge key for Hermes.** A bridge key is refused on `/v1/*`, which
  Hermes needs for chat. It always opens `/mcp/agents`, which would let the
  agent start runs on itself. `hermes` is a reserved bridge name. And
  `SECURITY.md` defines a bridge client as a remote agent. The machinery (the
  store, hash lookup, service identity behind `/mcp/admin`) is reused; the
  tier is not.
- **The ADR-0062 identity key as the credential.** It is derived from one
  secret for every agent, so it cannot be revoked for one agent alone.
  ADR-0062 defines it as a memory identity, not an authorization tier.
- **A file of its own for agent keys.** It would be one more `0600` file with
  its permission rows and a doctor row, for one table. `bridge.db` already is
  that store.
- **Account names.**
  - `hermes` collides with accounts upstream's own installer may create.
  - One account per instance (`hal0-agent-<id>`) is impossible, because one
    gateway process serves every profile from one home.
  - `DynamicUser=` gives hal0 no stable uid to share a home with.
- **Groups.**
  - Joining `render` or `video` buys the agent nothing it uses and gives it
    the GPU.
  - Joining a model-share group by default reads files that are hal0's.
- **ACLs instead of hal0 joining `hal0-agent`.** Not every filesystem or
  container carries them, and `hal0 doctor perms` audits owner, group and
  mode, not ACLs.
- **A firewall rule or `IPAddressDeny=` to keep the agent off hal0-api's
  port.** `IPAddressDeny=` filters by address, not port, so it would also cut
  hal0-api's calls to the Hermes API server. A firewall rule is a host-wide
  change that varies by container type.
- **A Unix socket with `SO_PEERCRED` as the agent's only way in.** Nothing
  stops the agent from using TCP as well, so the TCP path still needs the
  attribution in section 5.
- **Handing the release tree and the venv to the agent.** The agent could
  rewrite code hal0 runs, and its own interpreter (section 3).
- **Lowering only the agent account and keeping the loopback exemption for
  every other local account.** An account nobody listed, and a local
  forwarder in front of hal0-api, would keep the console's trust, and the
  forwarder would hand it to its network callers. The allow-list closes both
  by default (section 5).
- **A per-request lookup, or a cache keyed by address.** A per-request lookup
  races a peer that has already closed. A cache keyed by address can hand one
  connection's answer to a later connection from the same address and port.
  The lookup is made once per connection, at accept, and kept on that
  connection.
- **Rolling back by leaving the migrated state for the older release.** The
  older release writes the admin key into the agent's env again on its next
  reprovision, and its doctor reports a split that its auth code does not
  enforce.

## Build plan

Each PR merges alone and leaves the box working. Sizes are XS to L.

| # | PR | Size | Config or ownership migration | Notes |
|---|---|---|---|---|
| 1 | This record | S | no | docs only |
| 2 | The `agent` tier. `agent_keys` table (bridge.db schema migration), `resolve_principal`, exposure rows (including the memory plugin's six routes), `/mcp/admin` as service identity with `agent:<name>`, an auth matrix test like `tests/api/test_auth_bridge_tier.py` | M | **yes**, a database schema migration | inert until a key exists |
| 3 | Mint and render the `hermes` key. Its merge is gated on the live-home proof (below). Every `service_key(prefer="admin")` site under `src/hal0/agents/` (Context, point 1) moves to it. Provider `api_key`, the memory plugin's bearer, `hal0 agent key rotate`, the `agent-key` doctor row | M | **yes**, it rewrites agent env and config files on upgrade | the agent's files stop holding the admin key, though it can still read that key from disk |
| 4 | Pi's `pi` key in place of the admin key in `mcp.json` | S | **yes**, it rewrites an operator-home file | may ship apart from the rest |
| 5 | Hermes code runs only as the agent account: the `hal0-agentenv` run verb, direct YAML writes, the context oneshot, the probe with an empty home. Still `User=hal0` everywhere, so behaviour does not change | M | no, but it adds a sudo-seam verb | security review |
| 6 | Local attribution, the loopback allow-list with `[security].loopback_trusted_accounts`, and the agent account ceiling (section 5). Also the start-up check and the `local-attribution` and `loopback-trust` rows | M | no migration. It changes behaviour for a box with a local forwarder, so it gets a release note and the operator's merge | the attribution proof in an unprivileged LXC gates its merge (below) |
| 7 | The section 3 write and read rules for every hal0 and root access under `HERMES_HOME`: the capped `nofollow` read, readers moved to it, and the CI test | S–M | no | builds on wave B's owner-drop helper (#4024), so it lands after wave B |
| 8 | The account: `agent_account.converge()` and its four callers, the units and the gateway unit, `perms.py` rows, the `hermes` wrapper, uninstall, the `agent-uid` row flipped, the `SECURITY.md` rewrite with its test, and status lines in ADR-0002 and ADR-0024 | L | **yes**, an ownership migration | the boundary starts here. The installer's Hermes stop and lift logic (#4083) follows the new unit user, and the real-install harness's uninstall check (#4100) checks the `hal0-agent` account and its processes as well |
| 9 | `revert-agent-account` on rollback to an older release | M | **yes**, an ownership migration | merges with or before PR 8 in the same release |

PRs 2, 3, 4, 6, 8 and 9 need the operator's merge. Under `CLAUDE.md` none of
them may automerge, and PR 5 changes a sudo seam.

Order:

- PR 3 needs PR 2.
- PR 6 needs PR 2.
- PR 8 needs PRs 3, 5, 6 and 7.
- PR 9 ships in the same release as PR 8.

### Proofs on a real box

None of these can be proven in CI. Two of them gate a merge rather than
following it.

**Gates PR 6's merge.** Attribution must work, through at least one of its two
paths, in each of these:

- a privileged LXC;
- an unprivileged LXC, the Proxmox script's default guest;
- the rootless podman box (`install.sh --box`, ADR-0051);
- a bare-metal install.

The doctor row has to name the working path in each, and a box with a local
forwarder in front of hal0-api has to show up in the `loopback-trust` row.

**Gates PR 3's merge.** On an upgraded box with a live Hermes home, after the
key is rendered, each of these must work:

- every MCP tool;
- chat;
- the memory plugin;
- each gateway platform in use;
- a bundled skill that calls hal0 with the token;
- `hal0 agent key rotate`, followed by all of the above again.

**Owed with PR 8 and PR 9:**

- **An upgraded box with a live Hermes home** (profiles, plugins, gateway
  platforms in use) migrates, and every platform and every MCP tool works
  afterwards.
- **A migration killed between each pair of phases** resumes, and the box
  works in between.
- **Rollback to the previous release** and a roll forward: the agent works
  each time.
- **From the agent account:**
  - `api.env`, hal0-api's process environment, `identity.bin`, `secret.bin`
    and `bridge.db` are refused.
  - A request to an ADMIN route with no key, or with the admin key, is
    refused on loopback with `require_auth` off.
  - Chat and the MCP tools work.
- **`ProtectProc=invisible`** either passes in each of the four guests above
  or is left out.
- **An older installer run over a migrated box** reaches the state section 7
  describes, and a roll forward repairs it.
- **A box upgraded straight from the floor**, 1.5.0, converges.
- **The Hermes optional extras** in use on a box work from a read-only venv.

## Release

**Recommendation: split the work across two releases.**

- **v1.9.0 (freeze about 2026-12-11, tag by 2026-12-18): PRs 2, 6 and 7
  for certain, and PR 3 only if its live-home proof is done before the
  freeze.** None of these changes an account or an owner.
  - **PR 6** needs its attribution proof before it merges.
  - **PR 3** rewrites live agent credentials on every upgraded box, so it
    merges only after its proof on a real box. That proof needs a test box,
    and a test box needs the operator's word. Without the proof before the
    freeze, PR 3 moves to v1.10.0.

  What PR 3 buys in v1.9.0 without PR 8 is modest, and it is not a boundary:
  - The agent's own files and anything copied from them (a `config.yaml`
    shared while debugging, a backup of the Hermes home, a profile export) no
    longer carry the admin key.
  - Rotating the admin key no longer leaves the agent holding a stale key.
  - The admin MCP audit trail names `agent:hermes` instead of a hash of the
    admin key.
  - The credential change is proven one release before the ownership
    migration, so v1.10.0 does not carry both failure surfaces at once.

  Unblocking #4048 is not among those gains, because #4048 waits for PR 8
  (below). If the proof cannot be had in time, nothing that v1.9.0 needs is
  lost.
- **v1.10.0: PRs 5, 8 and 9, and PR 4 if it has not shipped.** Three reasons:
  - The ownership migration needs the real-box proofs above while the test
    boxes are stopped, and twelve days is not enough for an L change with an
    operator-merged migration.
  - v1.10.0 is the installer overhaul. It is already rewriting the install.sh
    paths PR 8 touches and brings the real-install harness PR 8's proofs can
    run on.
  - The release tracking issue (#4041) already allows v1.10.0 at the latest.

**What #4048 needs from this: PRs 2 and 3 at the letter, PR 8 for its
purpose.** The Decision of 2026-11-28 on #4048 holds the admin key at install
until "the separate agent account (#3134) or a scoped agent credential" is in
place.

- **The letter.** PRs 2 and 3 are the scoped credential: a fresh install that
  creates an admin key never writes it into the agent's files.
- **The purpose.** While the agent still runs as `hal0`, it can read the
  admin key from `api.env` or from hal0-api's environment. With that key it
  can sign in and decide approvals. Only PR 8 stops that.

The recommendation is that #4048 lands with or after PR 8, in v1.10.0, the
release it is already on. If it lands on PRs 2 and 3 alone, that is the
managing session's choice to make knowingly, and #4048's own record must say
what stays open until PR 8.

## Consequences

- The bundled agent stops being root-equivalent on a migrated box. What it
  keeps is what its tools allow, and the approval inbox gates those tools.
- The known gaps `tests/api/test_agent_self_approval.py` pins for the agent
  close on a migrated box:
  - It holds no admin key to exchange for a session.
  - It cannot read `secret.bin`.
  - It cannot reach the approval routes without a key through loopback.

  The keyless-box gap stays as it is for other callers.
- Rotating the admin key no longer has to reach the agents, which today keep
  the old key until a `--repair`.
- The release tree and the venv are read-only to the agent, so a Hermes
  feature that installs packages at runtime fails until provisioning installs
  them.
- hal0-api makes one kernel lookup per connection from a local peer.
- A box with a local forwarder in front of hal0-api loses the exemption for
  that forwarder's callers. The operator either names the forwarder's account
  or gives its callers a key. The `loopback-trust` row shows which applies.
- ADR-0050's question about rootless slots reopens once PR 8 has shipped.
  #3126 (the account inside a slot container) is a separate item.

## References

- Issue #3134. Issue #4048 and its Decision comments. Release tracking issue
  #4041.
- ADR-0002, ADR-0024, ADR-0043, ADR-0048, ADR-0050, ADR-0051 and ADR-0062.
- `installer/systemd/hal0-agent@.service`,
  `installer/systemd/hal0-agent@hermes.service.d/10-hal0.conf` and
  `installer/systemd/hal0-api.service.in`.
- `src/hal0/agents/hermes_gateway_regen.py` and
  `src/hal0/agents/hermes_gateway_unit.py`.
- `src/hal0/agents/hermes_provision.py` (the credential sites and the Hermes
  CLI calls in Context) and `src/hal0/agents/hermes_layout.py`.
- `src/hal0/cli/agent_commands.py` (`_AGENT_RUNTIME_USER`, `:460`; the root
  prelude) and `src/hal0/install/perms.py` (`ownership_table`, `plan`,
  `commit`).
- `src/hal0/api/auth.py`, `src/hal0/security/exposure.py`,
  `src/hal0/api/mcp_mount.py` and `src/hal0/mcp/admin.py`.
- `src/hal0/bridge/keys.py`, `src/hal0/bridge/store.py` and
  `src/hal0/bridge/managed.py`.
- `src/hal0/cli/doctor_all.py` (`check_agent_uid_isolation`).
- `src/hal0/updater/updater.py` (`refresh_api_unit`, `activate_release` and
  `rollback`).
- `packaging/sudoers/` and `installer/wrappers/`.
- `SECURITY.md` ("Bundled agent trust boundary") and
  `tests/docs/test_security_md_documents_agent_boundary.py`.
