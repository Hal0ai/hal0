# ADR-0065: The bundled agent runs as its own account

## Status

**ACCEPTED (2026-11-29)** on the operator's delegation, which is recorded on
#4041; the Decision comment is on #3134. The operator may amend this record
before the changes that enforce it merge. Nothing below is built yet. It settles
issue #3134, which carries out ADR-0002 Option B and ADR-0024 items 1, 3
and 4 for the box's own agents.

It amends:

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
  `:175-176`).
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
3. **Loopback callers are not asked for a credential on the shipped
   posture** (`require_auth_enabled()` and `_lan_admin_gate` in
   `src/hal0/api/auth.py`). This record changes that. The agent reaches
   hal0-api over loopback, so a new account and a narrower key do nothing on
   their own.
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

**Five rules for hal0 code near the agent's files:**

- **hal0 never takes configuration, policy or a prompt from a file the agent
  can write.** No file hal0 reads as its own configuration lives in the
  agent's home: no approval or tool policy, no persona or system prompt that
  hal0's own code applies, no setting that changes what hal0 does. Each such
  file moves to a path hal0 owns and the agent can only read (under
  `/var/lib/hal0`, outside `HERMES_HOME`). When Hermes needs its own copy,
  hal0 renders that copy from hal0's file. PR 7 inventories every hal0 read
  under `HERMES_HOME` and moves every configuration file out, and PR 8 cannot
  merge until that is done. What hal0 may still read from the agent's home is
  data that only the agent's own conduct depends on: its API server keys,
  model wiring and environment snapshot, read under the rule for reads below.
- **hal0 never runs Hermes code against a tree the agent can write.** Every
  `hermes` CLI call that provisioning makes runs as `hal0-agent`:
  - from root, through the rule for root's drop below;
  - from hal0-api, through a new `hal0-agentenv` verb that runs only an
    allow-listed argv (`config migrate`, and `config set` for the keys hal0
    owns) as `hal0-agent`.

  Wherever hal0 can write a `config.yaml` key itself, as
  `_discovery_key_layer` already does, the CLI call goes away. The MCP client
  probe may still run the venv's interpreter as `hal0`, with an empty,
  hal0-owned `HERMES_HOME`.
- **Root drops to the agent account cleanly.** Root runs work as
  `hal0-agent` only through wave B's owner-drop helper (`as_owner`,
  `owner_command` and `owner_argv` in `src/hal0/system/owner_fs.py`, #4177),
  wrapped by PR 7. The dropped process gets:
  - a clean environment, `env -i` plus the few variables the work names;
  - a new session and no controlling terminal, so it cannot push input to
    the terminal of the root caller;
  - `no_new_privs`, set after the switch to the account and before the
    work runs. For a command, the argv chain carries `setsid` and
    `setpriv --no-new-privs` after the switch, so only `env -i` and `setsid`
    run in between and none of the agent's code. For in-process work, the
    forked child switches to the account, then calls `os.setsid()` and sets
    `PR_SET_NO_NEW_PRIVS`, with nothing else run in between;
  - the agent's own groups only.

  The agent account is denied `cron` and `at` (`cron.deny`, `at.deny`), gets
  no systemd user instance (`loginctl` linger is off), and has no login shell.
  So nothing it schedules runs outside its units.
- **No write into the agent's home reaches past what the agent could reach.**
  Each writer has its own rule:
  - **Root writes as the owner**, through `as_owner` with `write_atomic`. A
    write done that way reaches only what the agent account could reach
    anyway, and the files it creates are already the agent's.
  - **hal0 writes by descriptor.** hal0 cannot drop to another account. It
    writes through the group bits, by descriptor with `O_NOFOLLOW`, and always
    by atomic replace (write a new file, then rename it over the old). A
    planted hard link is therefore replaced and never written through.
  - **Root's chowns refuse hard links.** The chowns root still does itself are
    the handover in section 7 and its reverse. They go by descriptor and refuse
    a regular file with more than one hard link, because a chown follows a hard
    link to its inode.
- **Everything read from the agent's home is untrusted input.** This covers
  every hal0 or root read of a file the agent can write: `config.yaml`, the
  profile `.env` files hal0-api reads the API server keys from, the
  environment snapshot render-context reads, and every state file under
  `HERMES_HOME`. Each read must:
  - open the file by descriptor without following links;
  - accept only a regular file with one link;
  - refuse a file larger than its stated cap: 256 KiB for `config.yaml`,
    16 KiB for a `.env` file, and a cap set per file, 1 MiB at most, for every
    state file;
  - parse it with a safe parser: a YAML loader built on `yaml.safe_load`'s
    loader that refuses anchors and aliases, since `safe_load` alone does not
    bound alias expansion, and a `.env` reader that does no variable expansion
    and no command substitution;
  - treat every value as data. A value that names a host must be loopback.
    The Hermes API server's host and port, which `api_server_endpoint` takes
    from the agent's config today (`src/hal0/agents/hermes_api.py:95-100`), are
    accepted only as a loopback address with a valid port, the way the bridge's
    skill paths are already checked. A value that names a path is checked
    against an allow-list. A key is checked against its expected shape.

  None of today's readers meets the whole rule:
  - `nofollow.read_bytes` (`src/hal0/security/nofollow.py:147`) meets the link
    and regular-file parts, but has no size cap and no link-count check. Wave
    B's `read_regular` is the reader to build on.
  - `hermes_api._config` and `_dotenv_get` (`src/hal0/agents/hermes_api.py:68`,
    `:219`) read by path, and so does render-context's read of `config.yaml`.
  - `_parse_yaml_config` (`src/hal0/agents/hermes_provision.py:1963`) uses
    `yaml.safe_load`, which is safe against code but does not bound aliases.

Two checks back these rules:

- A CI test fails on a path-based read or write under `HERMES_HOME` in
  `src/hal0/`.
- `hal0 doctor` reports `fs.protected_symlinks` and `fs.protected_hardlinks`.
  The rules above do not depend on either one: links are refused by
  descriptor, writes are by atomic replace, and reads and chowns refuse a
  second link. In an LXC guest these settings belong to the host and the
  guest cannot change them, so a value of off is a WARN that names the host
  setting, and the agent still starts.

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
- **No unapproved tool changes what hal0 runs.** For an `agent` principal,
  an admin MCP tool that can change what hal0 runs is gated or hidden. That
  covers changes to slots, profiles, runner flags, units and installed
  servers. PR 2 audits every tool that runs without approval today against
  this rule.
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

### 5. Loopback stops being a credential

Two rules change how hal0-api judges a caller on the box. The first is the
boundary. The second is a second line, and on a box with no admin key it is the
only line.

#### Rule 1: once an admin key exists, ADMIN needs a credential from loopback too

On a box with an admin key, every ADMIN-class and BOOTSTRAP-class request
must present a credential that the class admits. This applies from loopback
and from the box's own addresses as from anywhere else, whatever the
`require_auth` setting. The LAN admin gate's loopback exemption ends there.
CLIENT and OPEN routes are unchanged.

This closes the agent account without depending on attribution:

- An agent that sends no key is refused.
- An agent that sends its own key gets the `agent` tier.
- No local caller gains ADMIN or BOOTSTRAP authority from its address or its
  account. It presents a credential.

The operator at the console signs in, as from any other machine. The dashboard
already does that: it opens its sign-in drawer on `admin_sign_in_required`
(`ui/src/dash/auth/gateDecision.js`). Once rule 1 is enforced (PR 6b), that
flag turns true for a browser on the box itself.

**Every keyless loopback caller hal0 ships, and how each gets a credential.**
From an inventory of main. Callers that already send a credential, or that
call only OPEN or CLIENT routes, are left out.

| Caller | Runs as | Today | After |
|---|---|---|---|
| The Hermes memory plugin (`src/hal0/agents/hermes/plugins/memory_hindsight/_client.py`), calling six `/api/memory/*` routes, which are ADMIN | the agent | no bearer | sends the agent key (PR 3); the agent tier is admitted on those six routes (PR 2) |
| `hal0-pi-setup` (`installer/hal0-pi-setup`), whose probe of `/mcp/admin/mcp` decides whether Pi is on a hal0 box | the operator | no bearer | probes `GET /api/health` (OPEN) instead |
| The `hal0` CLI, run as an operator's own account with no key exported | the operator | no bearer, because `api.env` is `0600` and unreadable to that account | 401 `auth.required`. The message names `sudo hal0 …` or exporting `HAL0_ADMIN_KEY` (`src/hal0/cli/_shared.py`). As root or `hal0` the CLI reads `api.env` and is unaffected |
| render-context, slot list and model contexts | `hal0` (section 2) | CLIENT routes only | unaffected; it attaches the client key anyway |
| A local MCP client with no bearer | its own account | no bearer | needs a key: an agent key, a bridge key, or the admin key |
| A companion (Open WebUI) | its container | its managed bridge key and the client key | unaffected: it already sends credentials, and it reaches hal0-api from its own network |

Every other caller the inventory found already sends a credential:

- the CLI as root or `hal0`, through `api.env`;
- the bench timer and its workers;
- provisioning's slot reads;
- the installer's smoke test;
- the memory engine;
- the image editor's gate credential, which is not a tier and admits its four
  requests only;
- Open WebUI;
- hal0-api's own self-calls.

The memory engine, the installer's health waits and the self-calls are on
CLIENT or OPEN routes. hal0's timers and other units make no ADMIN call
without a key.

**Operators' own keyless local scripts.** A script on the box that calls an
ADMIN route without a key starts receiving `401 auth.required` once this rule
is enforced. The release before enforcement warns about it:

- hal0-api logs each keyless ADMIN request from loopback on a box with an admin
  key, once a minute at most. The log line names the route and the account the
  kernel attributes the connection to, and it never carries a credential.
- A doctor row, `loopback-keyless`, counts those requests since the last start.
- The release notes say what will change.

This warn-only mode is temporary, and it carries a `HAL0-SUNSET` marker for the
release that enforces the rule.

**A box with no admin key.** Rule 1 does nothing there. ADMIN routes stay open
to every caller, including callers from the network. #4048 keeps that posture
for an upgraded box that has no key. On such a box, rule 2 below is the only
thing that holds the agent account back, and the boundary is weaker: a request
that leaves the box and comes back is a network caller, and a keyless box
admits it. `SECURITY.md` and the `agent-uid` row say so. The account split's
claims hold in full only on a box with an admin key.

#### Rule 2: the agent account has a ceiling, and everything not attributed sits under it

hal0-api asks the kernel which account owns the peer socket of every connection
from one of the box's addresses. The answer decides between two outcomes:

- **Escapes the ceiling.** The kernel attributes an established socket to an
  allow-listed account. The allow-list is exactly:
  - `root`;
  - `hal0`;
  - a person's login account: a uid from `UID_MIN` to `UID_MAX` in
    `/etc/login.defs`, other than `nobody`, whose shell is listed in
    `/etc/shells` and is not `nologin` or `false`.

  Such a connection is judged normally. The `local-attribution` row lists every
  account in that uid range that does not qualify, so that a service or a
  container process given a uid in the range is visible.
- **Judged under the ceiling.** Everything else is judged at the `agent` tier
  at most, whatever credential it presents:
  - the agent account itself;
  - any other system account;
  - the overflow uid an unmapped owner reads as;
  - a socket the kernel cannot find;
  - a socket that is not established. A socket that is closing can read as
    uid 0, so a caller that sends and closes at once never passes as root.

  A connection under the ceiling never gets the dev-open bypass. It never
  reaches the installer routes (the BOOTSTRAP class), and it never gets more
  than the `agent` tier, even when it presents the admin key. This is how the
  BRIDGE class is already judged: deny by default, not single out one account.

**How the lookup is made.**

- **When.** Once per connection, when the connection is accepted and before
  its first request is read, through a hook in the server protocol hal0-api
  runs under. The answer is attached to the connection, and every request on
  it carries it. It is never cached by address across connections, and never
  read from a header.
- **Off the event loop.** The lookup runs in a worker thread with a 50 ms
  limit. A lookup that times out leaves the connection unattributed.
- **Which peers.** A peer is asked about when its address is loopback or
  belongs to one of the box's interfaces. Both address families are checked.
  An IPv4-mapped address arriving on an IPv6 socket (`::ffff:127.0.0.1`) is
  looked up as the IPv4 address it is. Any other peer is a network caller.
- **How.** A `sock_diag` lookup by the connection's address and port pair,
  with the socket state checked. The fallback is a read of `/proc/net/tcp` and
  `/proc/net/tcp6`, which carry the state too. Neither needs a capability:
  both report socket owners to an unprivileged reader inside its own network
  namespace. The `sock_diag` path also needs the kernel's TCP diagnostics
  support, which a container cannot load itself. That is why the fallback
  exists.
- **When it cannot work.** hal0-api checks at start that one of the two paths
  works. If neither does:
  - every local connection is judged under the ceiling;
  - the agent units do not start, and the context oneshot fails and says why;
  - `hal0 doctor` fails the `local-attribution` row.

  On a box with an admin key, the console is not locked out: it signs in under
  rule 1. Agent units that never start would still be a regression on the
  Proxmox script's default guest, an unprivileged LXC. So the real-box proof
  of attribution gates PR 6, not PR 8.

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
- **The `hermes` CLI wrapper** (`installer/wrappers/hermes`) and the
  `hal0-agentenv` run verb drop to `hal0-agent` only through the owner-drop
  helper (section 3). From any account other than root, the wrapper refuses
  and names the `sudo` command to use. No sudoers grant is added for it.
  - **An interactive `hermes` needs a terminal.** The dropped process never
    gets the operator's own one, so root allocates a new pseudo-terminal, makes
    it the controlling terminal of the dropped process's new session, and
    relays bytes between it and the operator's terminal. Anything the agent
    pushes into its terminal lands in its own pseudo-terminal.

**Three requirements for what the service manager loads.** The split must
meet each of these, and each is judged by what the agent account can steer,
not only by what `hal0` can.

- **Environment files.** Every environment file the service manager reads for
  a unit must be owned by root or by that unit's own account. It must sit in a
  directory that no less-privileged account can write, and it must never be
  reached through a link that another account controls. PR 8 carries this for
  every unit it writes, and its doctor row checks it.
- **Container unit files.** The helper verb that writes container unit files
  must accept only a fixed list of keys. For volume, capability, device and
  exec lines it must also accept only a fixed list of values or shapes, and it
  must refuse anything else. This is its own change, and PR 8 does not merge
  before it.
- **One write path.** Every unit file must be rendered through that one checked
  write path, with no code path writing a unit beside it. The same change
  carries this, and it also comes before PR 8.

### 7. The migration of an existing box

**One owner: `hal0.install.agent_account.converge()`.** It runs as root and
is idempotent. It keeps a root-owned record of its progress (see "The record" below).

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

**The hold.** Converge and the revert stop the agent with a hold that survives
a crash and a reboot. A hold is two things:

- **A persistent mask.** Every `hal0-agent@` instance and the gateway unit are
  masked with `systemctl mask`, not `--runtime`. That also binds the older unit
  files, which know nothing about this record.
- **A root-owned marker.** `/etc/hal0/agents/hold` is root-owned in a directory
  root owns, and it names the step that set it. The new units carry
  `ExecCondition=` on its absence. The agent start and enable verbs of
  `hal0-systemctl` refuse while it exists, and so does every start path of
  hal0-api.

`hal0-systemctl` has no unmask verb. Only the root step that set a hold lifts
it.

**The record** is `/etc/hal0/agents/hermes-account.json`, root-owned in that
root-owned directory, so neither `hal0` nor the agent can change it. It holds:

- the last phase completed;
- when the hold was set;
- a salted digest of each secret that existed before the split.

The record is a hint only. Each phase checks the box itself (the units on
disk, the owners in the home, the key in the store) before it decides there is
nothing to do.

**The phases, in this order.** The agent is held from phase 1 until the end of
phase 7, and it starts only when every phase before has succeeded:

1. **Hold.** Set the hold, stop every `hal0-agent@` unit and the gateway, and
   confirm that no process of theirs is left. Record a salted digest of every
   secret the agent could have read: the session secret, the gate credential,
   the managed bridge keys, the admin key, the client key, the identity secret
   and the unmanaged bridge keys.
2. **Account.** Create the group and the account, add `hal0` to `hal0-agent`,
   deny the account `cron` and `at`, and confirm that linger is off.
3. **Hand-over.** Hand `HERMES_HOME` to the agent account. The chown goes by
   descriptor and follows no link:
   - Only entries that `hal0` owns change owner. An entry that root owns stays
     root's.
   - A regular file with more than one hard link is refused and listed, and
     the phase fails.
   - Modes become those of section 3.
   - Files that hal0 reads as configuration (section 3) move out of the home
     before it changes hands.
4. **Agent key.** Mint the agent key as `hal0` and render it (section 4).
5. **Units.** Write the units: the agent template and its drop-in, the
   context oneshot, and the gateway unit, which `hermes_gateway_regen` writes
   with the new user. Run `daemon-reload`, then run phase 3 once more. That
   second pass catches anything created in the home between the first pass
   and this point.
6. **Finish.** The finishing step is `hal0-update converge-agent-account
   --finish`, run as root. On an update, the new hal0-api calls it after the
   update's own restart, which is also when hal0-api gains the group. On a
   fresh install or a reprovision, the caller runs it after restarting
   hal0-api. It does three things:
   - **It checks that the agent did not run.** systemd's start timestamps of
     every agent unit must predate the hold. If any agent unit started since
     the hold was set (a reboot into a box that lost its mask, or an older
     start path), every automatic secret counts as exposed again. Phase 3 runs
     once more, and the rotation below runs again.
   - **It checks for secrets older than the split.** It compares every current
     secret with the digests from phase 1, and with those of any earlier
     migration still in the record:
     - An automatic secret that matches (restored from a backup, say) is
       rotated.
     - A secret that waits for the operator and matches raises its
       `agent-secrets` WARN again.
     - If the record itself is missing, because it was restored from before
       the migration, the box counts as not migrated, and converge starts
       again from phase 1.
   - **It rotates.** The automatic secrets are rotated last, immediately
     before the hold is lifted, so nothing can run under the old account
     between the rotation and the first start under the new one. Where
     hal0-api holds a rotated secret in memory, the step try-restarts hal0-api
     once more after the rotation.
7. **Start.** Lift the hold (unmask, remove the marker), then start the agent
   and the gateway.

**The secrets rotated in phase 6.** A secret is rotated automatically only
when hal0 both mints it and renders it again everywhere it is used, so that no
person and no other machine holds a copy. Everything else waits for the
operator.

- **Rotated automatically.** For each one, what happens to whatever uses it:
  - **The session secret.** Every dashboard session ends. On a box with an
    admin key, a signed-in browser gets the sign-in drawer on its next ADMIN
    call. On a box with no admin key, nothing changes for the browser.
  - **The image editor's gate credential.** hal0 renders it again where the
    gate node reads it. A render running across the switch may be refused
    once and retried.
  - **The keys of the managed bridge clients whose every copy hal0 renders.**
    For Open WebUI's client, this is the existing rotate flow: `openwebui.env`
    is rendered again and Open WebUI is try-restarted. Open chats lose their
    hal0 tools until the restart has finished.
  - **The agent key**, already new from phase 4.
- **Not rotated on update.** A person or another machine may hold a copy of
  each of these, so the operator rotates them:
  - the admin key;
  - the client key, which may have been handed to other machines;
  - bridge keys that hal0 does not manage, and managed ones whose copy sits in
    an operator's home directory (Pi's memory client);
  - the identity secret behind ADR-0062's agent identity keys, because Pi's
    copy of its derived key sits in the operator's home directory.

  For each one, the `agent-secrets` doctor row WARNs, naming the secret and
  its one rotation command, until that secret's digest no longer matches the
  one recorded in phase 1. The row cannot be dismissed. The rotation commands:
  - `sudo hal0 auth rotate admin` for the admin key;
  - `sudo hal0 auth rotate client` for the client key;
  - `hal0 bridge rotate <name>` for a bridge key;
  - for the identity secret, the rotation command PR 8 adds if none exists.

  The release notes explain why: before the split, the agent could read these
  secrets. A fresh install is unaffected, because it starts split.
- **Credentials hal0 cannot mint.** Provider keys, `HF_TOKEN` and the gateway's
  platform tokens. The same row lists them by name.

Automatic rotation of the admin key was weighed and rejected. It would lock
out, with no warning and in the middle of an unattended update, every holder
off the box: the operator's dashboard sign-in from another machine, remote MCP
and memory clients, and scripts. The migration does not clean a box whose
agent was already compromised (below), so an automatic rotation would cost a
lock-out without buying a clean box.

**A box where it fails half way** stays safe and says so:

- The hold keeps the agent units stopped, across a reboot too, until a run of
  converge completes. Its chat,
  tools and gateway platforms are down until then. That is the price of never
  running the agent half-migrated.
- `hal0 doctor` fails the `agent-uid` row and names the phase that failed. The
  next run of any caller resumes from that phase. Each phase checks the box,
  not only the record.
- If phase 3 fails on a hard link, nothing resumes it automatically. The row
  names the files. The operator removes them and runs
  `sudo hal0 agent reprovision hermes`.
- A box whose agent was already compromised before the migration is not
  cleaned by it. Rotating the secrets ends the old ones, but not what
  the agent may have planted under hal0's own account before the split. The
  remedy for that is a reinstall, and `SECURITY.md` says so.

**An older installer run on a migrated box.** Reinstalling from an older
release's install.sh, or re-running one, without first running the revert
from the newer release, leaves this state:

- **The units:** `User=hal0` again, with the old `ReadWritePaths=` and
  `RuntimeDirectory=hal0`.
- **The home:** the older ownership table sets `HERMES_HOME` itself back to
  `hal0:hal0 0700`. The files inside stay `hal0-agent`'s.
- **The key:** the older code writes the admin key into the agent's env file
  and headers again.

What works: hal0 is still in `hal0-agent`, and the files hal0 wrote are
group-writable, so chat, the MCP tools and the gateway keep working in the old
posture.

What does not work: files the agent account created owner-only stay
unreadable to the agent, which now runs as `hal0` again. These are Hermes's own
`auth.json`, its MCP OAuth tokens, and any `.env` file Hermes rewrote with mode
`0600`. Features that need them fail.

What doctor reports: the older release's `agent-uid` row WARNs, as it does
today. A roll forward converges again, because each phase checks the box, and
that repairs it. `SECURITY.md` and the upgrade guide say to run
`sudo hal0 agent account revert` before installing an older release over a
migrated box.

**A restore from backup.**

- **A backup taken before the migration** brings back a home owned by `hal0`,
  with the admin key in it, under units that say `hal0-agent`. The agent
  cannot write its own files, and the `agent-key` row fails. Converge,
  triggered by the next reprovision or by `hal0 doctor perms --fix`, hands the
  home over and renders the agent key again. The restored copies of the old
  admin key stay live until the operator rotates the admin key, and the
  `agent-secrets` row says so.
- **A backup taken after the migration** restores into the same state, with
  nothing left to do.

**Rollback** runs in the outgoing release, because `activate_release` is the
single activation primitive (`src/hal0/updater/updater.py:4320`). When the
release it returns to predates this change, the outgoing release first runs
`revert-agent-account`:

- The revert sets the hold first and lifts it only as its last step, so the
  agent units stay stopped across a crash or a reboot until it is done.
- The units go back to `User=hal0`.
- `HERMES_HOME` goes back to `hal0:hal0`, by the same descriptor rules.
- The agent key is revoked.
- `hermes.env` and the `config.yaml` headers are rendered the way the older
  release expects them.
- The revert lists every plugin under `HERMES_HOME` that hal0 did not ship,
  because the older release runs Hermes code as `hal0` again (see "Risks
  accepted").

The account and group stay. They are inert, and deleting an account during a
rollback is riskier than leaving it. A roll forward converges again. Rolling
back to a release that already has this change reverts nothing.

**When the outgoing release cannot run** (a broken venv, for example), the
revert cannot run either. The operator then installs the older release with
its own installer, which is the "older installer" state above. That state is
functional in the old posture, and the old doctor warns about it.
`sudo hal0 agent account revert` is also a stand-alone root script in the
release tree, and it needs only the Python standard library. The operator can
run it from the newer tree even when that tree's venv is broken.

**Uninstall** removes `hal0-agent` along with `hal0`, after its processes have
stopped (`installer/uninstall.sh`, #4159).

### 8. Pi and the other bundled agents

- **Pi** is `kind="cli"`. It has no unit and runs as whoever starts it
  (`src/hal0/agents/pi_coder/driver.py:4-6`). It does not move to
  `hal0-agent`: an operator's own coding agent runs with the operator's own
  rights. Its `mcp.json` stops carrying the admin key and carries an `agent`
  key named `pi`, minted by hal0-api over REST when Pi is installed. The
  agent account's ceiling (section 5) does not apply to Pi, because Pi does
  not run as that account.
  - On a box with an admin key, Pi gets admin authority only by presenting the
    admin key, from loopback as from anywhere else (section 5). Its own key
    opens what the `agent` tier opens.
  - On a box with no admin key, Pi gets what every caller on the box gets
    there. That posture is open by design, and this record does not narrow it
    (section 5).
- **`hal0-brain` and every named profile** are Hermes profiles, run by the
  same gateway, so they are covered by `hal0-agent` and the `hermes` key.
- **Open WebUI** keeps its managed bridge client (ADR-0043). It is not an
  agent account. The memory engine, ComfyUI and the bench workers are hal0
  services and stay `hal0`.
- **Two rules for companions and the memory engine.** A companion is a front
  end that reaches hal0 with a key hal0 gives it, such as Open WebUI through
  its managed bridge client. Both rules must hold before PR 8's boundary
  claim, so PR 8 cannot merge until they do:
  - **A companion's key opens no agent profile with autonomous admin tools
    to an unauthenticated front end.** If a companion lets people in without
    signing them in, its bridge key does not reach a Hermes profile whose
    tools include admin tools that run without approval. hal0 checks this
    when it renders the companion's key. It refuses to grant `agents` for
    such a profile while the companion's own sign-in is off. The doctor row
    for the companion fails if the two are ever combined.
  - **The memory engine needs a credential from the agent account and from
    every companion.** Neither reaches the memory engine except through hal0
    with its own key, or with a credential the engine itself checks. Being on
    the box is not that credential.

  Each rule gets its own issue, filed through `SECURITY.md`'s process, and is
  listed with PR 8 in the build plan.
- **The terminal on runs started through the bridge.** Of all the autonomous
  tools, the terminal matters most, so the split must meet three requirements
  for it:
  - **Explicit opt-in.** A profile that the bridge can reach has the terminal
    tool on runs started through its API server only when the terminal is
    switched on for those runs explicitly. PR 3 (#4180) carries this: hal0
    writes the toolset list for API-started runs itself, and that list follows
    the terminal switch.
  - **No silent default.** When no tool list is set for API-started runs, the
    built-in set that includes the terminal must not apply. PR 3 (#4180)
    carries this as well: hal0 always writes an explicit list, and `hal0
    doctor` fails a profile that lacks one.
  - **No terminal behind an open front end.** A companion that accepts callers
    without its own sign-in is never wired to a profile that has the terminal.
    The change that carries the companion-key rule above adds this check, run
    when hal0 renders a companion's key, and it covers the terminal case
    explicitly. PR 8 does not merge before that change. #4212 adds a doctor row
    that fails when the combination exists.
- **A future bundled agent with a unit** gets its own account by a record of
  its own (anti-scar rule 3). This record does not build a general scheme for
  agents that do not exist.

### 9. `hal0 doctor`

| Row | Before (today) | After |
|---|---|---|
| `agent-uid` (`check_agent_uid_isolation`, `src/hal0/cli/doctor_all.py:705`) | WARN: an agent unit runs as hal0-api's user | **PASS** only when all of the following hold. **FAIL** when the units name `hal0-agent` but one does not, or when the migration stopped at a phase (named). **WARN** on a box not yet migrated. |
| `agent-key` (new) | none | PASS when every agent file holds a key that verifies at the `agent` tier and none holds the admin key. FAIL otherwise. |
| `local-attribution` (new) | none | PASS when hal0-api can attribute local connections, and names the path it uses (`sock_diag` or `/proc/net/tcp`). FAIL when it can do neither, which also keeps the agent units stopped. |
| `loopback-keyless` (new) | none | Counts the keyless ADMIN requests from loopback since start on a box with an admin key, and names the account each one is attributed to. WARN in the warn-only release when the count is not zero; after enforcement it counts the refusals. |
| `agent-secrets` (new) | none | Lists, by name only, the credentials hal0 cannot mint that the agent could read before the split (provider keys, `HF_TOKEN`, platform tokens), and every secret that waits for the operator (section 7) with its rotation command. It stays until each one is rotated. |

The conditions the `agent-uid` row checks:

- The units resolve to `hal0-agent`, a different uid from hal0-api's.
- The account is in no group of section 1.
- No sudoers file names it.
- No unit grants it `/etc/hal0`.
- The box has an admin key. Without one, the row WARNs that rule 2 of section
  5 is the only control.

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
- On a box with an admin key, an ADMIN request needs a credential from
  loopback too, so being on the box is not a credential.
- hal0-api judges every request from the agent's account, and from any local
  account it cannot attribute to root, `hal0` or a person, at the agent tier at
  most. That holds on loopback and with `require_auth` off.
- On a box with no admin key, the second rule is the only control, and the
  claims above are weaker. Set an admin key.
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

### 11. What the split does not reach

The record claims one boundary: between the agent account and what `hal0`
holds. It makes no claim about the following. `SECURITY.md` lists them as
outside the boundary.

- **What every local account can read.** World-readable files (`hal0.db` and
  `activity.db` are `0644`, ADR-0043; `/etc/hal0` is `2775`), other
  processes' command lines unless the agent unit hides them, the system bus,
  and abstract Unix sockets.
- **Services with their own listeners** are judged by their own rules. PR 6
  reviews each one for local callers through `SECURITY.md`'s process. The
  memory engine has its own rule, in section 8.
- **No local caller gains ADMIN or BOOTSTRAP authority from its address or its
  account**; it presents a credential (section 5, rule 1). What a service on
  the box can do as its own account, outside hal0-api, is that service's own
  decision, and its own records cover it.
- **Persuasion.** The approval inbox stops a gated tool until a person
  decides. It does not stop the agent asking.

### 12. Risks accepted

- **A rollback hands agent-written plugins back to `hal0`.** After the revert,
  the older release runs Hermes code as `hal0` against a home the agent wrote.
  The revert lists every plugin that hal0 did not ship, and `SECURITY.md`
  names the risk. It does not delete them, because an operator's own plugins
  live there too.
- **A half-reverted box.** A revert holds the agent units stopped, by the same
  hold converge uses (section 7), from its first step until its last. A revert
  that stops half way therefore leaves the agent stopped, not running under
  the older auth layer. The next run of the revert, or of converge, finishes
  the job.
- **The agent may hold copies of the secrets that wait for the operator** (the
  admin key, the client key, bridge keys hal0 does not manage, the identity
  secret) until the operator rotates them. The `agent-secrets` row stays until
  each one is rotated, and the release notes say why.
- **One kernel lookup per local connection**, made once, at accept.
- **The agent can still ask for approvals.** See section 11.

### 13. Questions the record answers

- **Account mapping inside a user namespace.** In an unprivileged LXC, and in
  the rootless podman box (ADR-0051), hal0-api and the agent share one user
  namespace and one network namespace. The kernel reports socket owners
  mapped into the reader's namespace, so `hal0` and `hal0-agent` appear as
  themselves. An owner that cannot be mapped reads as the overflow uid
  (65534), and section 5 treats that as unattributed. The PR 6 proof checks
  this in both guests.
- **Hosts where `fs.protected_*` are off and the guest cannot change them.**
  The agent still starts and doctor warns. The section 3 rules do not depend
  on those settings.
- **What "local peer" means for containers.** A container on a bridged
  network reaches hal0-api from its own address, not one of the box's, so it
  is a network caller. How connections forwarded into the rootless box are
  attributed is recorded by the PR 6a proof. Rule 1 does not depend on
  attribution.
- **A downgrade by an older installer, a restore from backup, and a revert
  when the outgoing release cannot run.** See section 7.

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
- **A bridge key for Hermes.** The deciding reason is what the agent account
  must not escape. A bridge principal is judged by its scopes, and nothing
  ties it to the account it comes from. The agent tier is what the agent
  account's ceiling (section 5) is set to, and `SECURITY.md` promises that
  ceiling, not a scope set an operator can widen with `hal0 bridge scopes`.
  There are smaller reasons too:
  - A bridge key is refused on `/v1/*`, which Hermes needs for chat.
  - It always opens `/mcp/agents`.
  - `hermes` is a reserved bridge name.

  The machinery is reused: the store, the hash lookup, and the service
  identity behind `/mcp/admin`. The tier is not.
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
- **Attribution as the boundary.** A design whose only control is the kernel
  lookup has these problems:
  - It depends on how socket owners are reported in every guest type.
  - It ties console trust to the account a service runs as, whatever that
    service runs.
  - It makes local authority depend on every local service's own conduct.

  Requiring a credential on loopback once an admin key exists (section 5,
  rule 1) closes these without trusting the lookup. The lookup stays as the
  second line, and as the only line on a keyless box.
- **Singling out the agent account and keeping the loopback exemption for
  every other local account.** An account nobody listed would keep the
  console's trust. The ceiling denies by default instead (section 5, rule 2).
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
| 2 | The `agent` tier. An audit of every admin MCP tool that runs without approval for an agent principal: any tool that can change what hal0 runs (such as a slot edit that sets a profile, since profiles carry runner flags) becomes gated or hidden for the `agent` tier. Also the `agent_keys` table (bridge.db schema migration), `resolve_principal`, exposure rows (including the memory plugin's six routes), `/mcp/admin` as service identity with `agent:<name>`, an auth matrix test like `tests/api/test_auth_bridge_tier.py` | M | **yes**, a database schema migration | inert until a key exists |
| 3 | Mint and render the `hermes` key. Its merge is gated on the live-home proof (below). Every `service_key(prefer="admin")` site under `src/hal0/agents/` (Context, point 1) moves to it. Provider `api_key`, the memory plugin's bearer, `hal0 agent key rotate`, the `agent-key` doctor row | M | **yes**, it rewrites agent env and config files on upgrade | the agent's files stop holding the admin key, though it can still read that key from disk |
| 4 | Pi's `pi` key in place of the admin key in `mcp.json` | S | **yes**, it rewrites an operator-home file | may ship apart from the rest |
| 5 | Hermes code runs only as the agent account: the `hal0-agentenv` run verb, direct YAML writes, the context oneshot, the probe with an empty home. Still `User=hal0` everywhere, so behaviour does not change | M | no, but it adds a sudo-seam verb | security review |
| 6a | Local attribution and the deny-by-default ceiling (section 5, rule 2); rule 1 in warn-only mode (the log line and the `loopback-keyless` row); the start-up check and the `local-attribution` row; the `hal0-pi-setup` probe moved to `/api/health` | M | no migration. The operator merges it, because it changes how local callers are judged | the attribution proof gates its merge (below). It must ship one release before 6b, because it is the warning |
| 6b | Rule 1 enforced: ADMIN and BOOTSTRAP need a credential from loopback once an admin key exists; the `HAL0-SUNSET` warn-only path removed | S | no migration. It changes the default posture for every keyed box, so the operator merges it | needs PR 3 (the memory plugin's key) and a release of 6a before it |
| 7 | The section 3 write and read rules for every hal0 and root access under `HERMES_HOME`. Its inventory of hal0 reads covers every per-agent tool-approval overlay. It also adds the capped `nofollow` read, readers moved to it, and the CI test | S–M | no | builds on wave B's owner-drop helper (#4177, wave B #4024), so it lands after #4177. It wraps the helper; it does not change it |
| 8 | The account: `agent_account.converge()` and its four callers, the units and the gateway unit, `perms.py` rows, the `hermes` wrapper, uninstall, the `agent-uid` row flipped, the `SECURITY.md` rewrite with its test, and status lines in ADR-0002 and ADR-0024 | L | **yes**, an ownership migration | the boundary starts here. The installer's Hermes stop and lift logic (#4083) follows the new unit user, and the real-install harness's uninstall check (#4100) checks the `hal0-agent` account and its processes as well |
| 9 | `revert-agent-account` on rollback to an older release | M | **yes**, an ownership migration | merges with or before PR 8 in the same release |

PRs 2, 3, 4, 6a, 6b, 8 and 9 need the operator's merge. Under `CLAUDE.md` none of
them may automerge, and PR 5 changes a sudo seam.

Order:

- PR 3 needs PR 2.
- PR 6a needs PR 2.
- PR 6b needs PR 3, and 6a in an earlier release.
- PR 8 needs PRs 3, 5, 6a, 6b and 7. The boundary `SECURITY.md` claims
  with PR 8 rests on rule 1, so 6b ships with PR 8 or before it.
- PR 9 ships in the same release as PR 8.
- PR 8 also needs the two companion and memory-engine rules of section 8.
  Each is its own issue.
- PR 8 also needs the container-unit helper change of section 6: a fixed key
  and value list, and one write path for every unit file. That change has its
  own issue, #4196.

### Proofs on a real box

None of these can be proven in CI. Two of them gate a merge rather than
following it.

**Gates PR 6a's merge.** Attribution must work, through at least one of its two
paths, in each of these:

- a privileged LXC;
- an unprivileged LXC, the Proxmox script's default guest;
- the rootless podman box (`install.sh --box`, ADR-0051);
- a bare-metal install.

The doctor row has to name the working path in each. Each guest also records:

- what the rootless box's network helper's forwarded connections attribute
  to;
- that a socket in the closing state is refused;
- that an IPv4-mapped loopback peer is attributed.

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
- **A migration killed between each pair of phases** resumes. The agent
  units stay stopped in between, and everything else on the box works.
- **Phase 6's checks and rotation:**
  - Dashboard sessions end, and a browser signs in again.
  - The image editor's gate works.
  - Open WebUI works after its restart.
  - The `agent-secrets` row names every secret that waits for the operator,
    with its command, and clears once that secret is rotated.
  - Rebooting between each pair of phases leaves the agent stopped under both
    the old and the new unit files.
  - A secret restored from a pre-migration backup is detected and handled.
- **The configuration files moved out of the agent's home** are the ones
  hal0 reads after the hand-over, and Hermes's rendered copies work.
- **With 6b enforced:** the dashboard on the box asks for sign-in, and the CLI
  as root and as `hal0` works.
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

The managing session decided the following on 2026-11-29. This record stays
PROPOSED until it approves the revised sections 5 and 7.

- **v1.9.0 (freeze about 2026-12-11, tag by 2026-12-18), if each is read clear
  before the freeze:**
  - **PR 2** (#4178).
  - **PR 7** (#4179), after wave B's helper (#4177) has merged.
  - **PR 3** (#4180) is built now. It merges only after its live-home proof
    on a real box, and it moves to v1.10.0 if that proof cannot be done before
    the freeze.
- **Not yet:** PRs 5, 6a, 6b, 8 and 9 wait for the revised record to be
  approved.

The record recommends the following for the rest:

- **PR 6a goes in v1.9.0 if it is approved and its proof is done in time.** It
  is the warn-only release that rule 1 needs before enforcement.
- **PRs 5, 6b, 8 and 9, and PR 4, go in v1.10.0.** That release is the
  installer overhaul, which brings the real-install harness PR 8's proofs can
  run on.
- **If 6a slips to v1.10.0, then 6b and PR 8 slip to the release after it.**
  PR 8's boundary claim rests on rule 1.

What PR 3 buys in v1.9.0 without PR 8 is modest, and it is not a boundary:

- The agent's own files, and anything copied from them, no longer carry the
  admin key. That covers a `config.yaml` shared while debugging, a backup of
  the Hermes home, and a profile export.
- Rotating the admin key no longer leaves the agent with a stale copy.
- The admin MCP audit trail names `agent:hermes`.
- The credential change is proven one release before the ownership migration.

**#4048 is decided on its own issue: it lands with or after PR 8.** PRs 2 and
3 meet the letter of its 2026-11-28 Decision ("or a scoped agent credential")
but not its purpose. While the agent still runs as `hal0`, it can read the
admin key from disk.

## Consequences

- The bundled agent stops being root-equivalent on a migrated box, provided
  PR 2's audit holds: no tool the agent may run without approval can change
  what hal0 runs. What it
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
- On a box with an admin key, the console signs in, and an operator's keyless
  local scripts that call ADMIN routes need a key. The release before
  enforcement logs them and counts them in the `loopback-keyless` row.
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
