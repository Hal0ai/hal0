# Roadmap to Hal0 2.0

2.0 is a refocus and a clean start. hal0 is the slot switchboard for one
box. It has one agent and one memory built in, and a chat-first dashboard.

The operator set this direction on 2026-12-07. The decisions, in the
operator's words, are on [#3391](https://github.com/Hal0ai/hal0/issues/3391).
The scope and its log are in the
[v2.0.0 milestone](https://github.com/Hal0ai/hal0/milestone/16). The issues
are the plan; this file summarises them. The decision record is
[ADR-0069, "What hal0 2.0 is"](docs/adr/0069-what-2-0-is.md), accepted on
2026-12-08. It replaces the 2.0 parts of
[ADR-0068](docs/adr/0068-opt-in-extension-pods.md) and of this file. Where
the two differ, the record is right.

## What 2.0 is

1. **Slots are the switchboard.** Apps and agents call a slot name, such as
   `code`, never a model name. Swapping the model behind a slot changes
   nothing for the apps that call it. Slots stay hal0's own containers.
   [#4459](https://github.com/Hal0ai/hal0/issues/4459)
2. **Agent.** Hermes ships with hal0. It is installed by its own installer
   and kept current by its own updater, and hal0 wires it with one plugin
   bundle. By default a box gets the newest Hermes that passed the last
   nightly check; a switch allows the newest untested release. An agent is a
   Hermes profile. hal0's own personas are gone.
3. **Memory.** Hindsight ships with hal0 on a tested version. Its default
   setting is light: store and recall, with background consolidation off
   until it is switched on. There is one shared bank and one private bank
   per agent. Third-party agents reach memory over MCP or the plugin.
4. **Access.** One Agents page. hal0 enforces each agent's slot, memory and
   tools through that agent's key.
5. **The agent's map of the box.** hal0 keeps one registry of everything
   reachable on the box, and each agent sees the part its key allows. The
   plugin gives the agent a summary when a session starts and a tool to ask
   for the current picture. Actions stay behind the existing approval
   prompts. The Agents page is the other view of the same registry.
   [#4462](https://github.com/Hal0ai/hal0/issues/4462)
6. **Chat.** Chat is the home screen. It talks to Hermes through hal0's runs
   path and must meet a nine-item acceptance list. If a Hermes change breaks
   the rich view, chat falls back to plain text.
   [#4458](https://github.com/Hal0ai/hal0/issues/4458)
7. **Dashboard.** Six areas: Chat, Agents, Slots and models, Memory,
   Activity (today's metrics, unchanged) and Settings.
8. **Runners.** Upstream releases drive runner updates, and Lemonade is a
   weekly parity checklist. Every build passes a quick gate. Fresh builds go
   to the early channel, and the stable pin waits for the hardware gate. A
   Whisper runner comes after the pipeline is automatic.
   [#4457](https://github.com/Hal0ai/hal0/issues/4457)

ComfyUI stays as the image slot, and the board stays.

## Not in 2.0

- Installing apps. The design keeps room for two kinds of app later: one
  hal0 installs and runs, and one that connects with an endpoint and a key.
  The pod and Hub work is on Backlog
  ([#4384](https://github.com/Hal0ai/hal0/issues/4384)).
- Open WebUI, Pi and the Brain chat engine.
- Public routed model ids such as `hal0/auto`
  ([#4386](https://github.com/Hal0ai/hal0/issues/4386)).
- Embedding Lemonade's `lemond`. It is reconsidered only on measured
  results: speed, load and switch time, whether resident models survive a
  failed load, and memory behaviour next to image generation.

## From 1.x

There is no upgrade code. On a 1.x box, the 2.0 installer offers to replace
it and proceeds only on an explicit yes. It keeps the model files and leaves
old memory data on disk, unimported. No 1.x box takes a 2.0 build
automatically; this is verified for every shipped 1.x release before any 2.0
build is published ([#4461](https://github.com/Hal0ai/hal0/issues/4461)).

## How it gets built

| Step | What happens |
| --- | --- |
| [v1.9.0](https://github.com/Hal0ai/hal0/issues/4041) | Ships first, cut down to its security fixes, the update guard and its release gates. It is the last 1.x feature release. |
| After the v1.9.0 tag | 1.x moves to a `release/1.x` branch, which takes security fixes until three months after 2.0 ships. Main becomes 2.0 with a pre-release version number. |
| Deletion first | Main starts with deletion pull requests, one per removed subsystem, before new work. |
| Installer | The v1.10.0 installer work lands in 2.0, without its upgrade-path parts. v1.10.0 never ships as a 1.x release. |
| Chat and Agents | A clickable prototype ([#4458](https://github.com/Hal0ai/hal0/issues/4458)), then the operator's approval, then the decision record, then code. All six areas have approved prototypes. The new UI is first offered on the `next` channel in 2.0 builds. |
| Testing | 2.0 builds use their own `next` update channel and one fresh test guest. |

Each of these steps (the branch, its protection and release workflow, the
channel, the switch of main, and the test guest) needs the operator's
approval when its time comes.

## Known trades

- Hermes is no longer reviewed by hal0 before it runs on a box. A nightly
  check and the plain-text fallback limit the damage a bad release can do.
- Chat's rich view depends on Hermes's runs interface.

## Owed checks

- Hermes's tool-activity events and session list, run against a real
  Hermes. They were read from its source only. Two of the chat acceptance
  items depend on them.
- Whether memory in the light setting recalls well enough to be the default.
  It is measured before it becomes the default.
- Which 1.x versions honour the update guard
  ([#4461](https://github.com/Hal0ai/hal0/issues/4461)).

## Not decided

- [v1.11.0](https://github.com/Hal0ai/hal0/issues/4388), the extra API
  families, has not been asked about.
- The remaining Lemonade-study choices are parked.
- Pod hardening is parked. It returns with app installing.
