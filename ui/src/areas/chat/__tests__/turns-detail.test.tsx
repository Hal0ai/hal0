// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest';
import type {
  ApprovalRequest,
  MemoryItem,
  RichState,
} from "../../../api/v2/types";
import type { Turn } from "../../../api/v2/chat";
import { ApprovalCard } from "../../../features/runs/ApprovalCard";
import { parseRunEvent, reduceRich } from "../../../features/runs/events";
import { mount } from '../../../test/mount'
import { stubEventSource } from '../../activity/__tests__/helpers';
import { Home } from "../Home";
import { RichTurn } from "../RichTurn";
import { EMPTY_RICH } from "../stream";

const calls: { method: string; path: string; body?: unknown }[] = []
let restoreSse = () => {}
beforeEach(() => {
  calls.length = 0
  restoreSse = stubEventSource().restore
  vi.stubGlobal(
    'fetch',
    vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      calls.push({
        method: init?.method ?? 'GET',
        path: new URL(url, 'http://x').pathname,
        body: typeof init?.body === 'string' ? JSON.parse(init.body) : undefined,
      })
      return Promise.resolve(new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } }))
    }),
  )
})
afterEach(() => {
  restoreSse()
  vi.unstubAllGlobals()
})

const turn: Turn = {
  id: "turn-1",
  role: "agent",
  text: "The reply.",
  agent: "hal0",
  slot: "agent",
  model: "qwen3.8-27b-q4_k_m",
};
const rich = (over: Partial<RichState> = {}): RichState => ({
  ...EMPTY_RICH,
  ...over,
});
const step = (
  over: Partial<RichState["steps"][number]> = {},
): RichState["steps"][number] => ({
  tool_id: "t1",
  name: "terminal",
  summary: "list the folder",
  state: "ok",
  duration_ms: 600,
  ...over,
});

describe("steps", () => {
  test("test_step_with_output_expands_to_args_and_output", async () => {
    const state = rich({
      steps: [step({ args: "cmd=ls -la", output: "total 4" })],
    });
    const m = mount(
      <RichTurn turn={turn} text="x" rich={state} live={false} />,
    );
    expect(m.text()).not.toContain("total 4");
    await m.click("button.chat-step-head");
    expect(m.text()).toContain("cmd=ls -la");
    expect(m.text()).toContain("total 4");
    m.unmount();
  });

  test("test_step_without_body_is_not_a_button", () => {
    const m = mount(
      <RichTurn
        turn={turn}
        text="x"
        rich={rich({ steps: [step()] })}
        live={false}
      />,
    );
    expect(m.all("button.chat-step-head")).toHaveLength(0);
    m.unmount();
  });

  test("test_running_step_has_progress_and_skipped_step_is_marked", () => {
    const m = mount(
      <RichTurn
        turn={turn}
        text="x"
        rich={rich({
          steps: [
            step({ state: "running", duration_ms: null }),
            step({ tool_id: "t2", skipped: true }),
          ],
        })}
        live={false}
      />,
    );
    expect(m.all(".chat-step-bar")).toHaveLength(1);
    expect(m.all(".chat-step-skipped")).toHaveLength(1);
    m.unmount();
  });
});

describe("memory rows", () => {
  test("test_recalled_row_shows_why_and_match_score", async () => {
    const item: MemoryItem = {
      id: "mem-1",
      text: "The site deploys from main.",
      bank: "shared",
      tags: [],
      kind: "fact",
      agent: "hal0",
      created_at: "",
      why: "You asked about deploys.",
      score: 0.87,
    };
    const m = mount(
      <RichTurn
        turn={turn}
        text="x"
        rich={rich({ recalled: [item] })}
        live={false}
      />,
    );
    await m.click(".chat-chip-btn");
    expect(m.text()).toContain("You asked about deploys.");
    expect(m.text()).toContain("87% match");
    m.unmount();
  });

  test('test_forget_deletes_the_memory_and_marks_the_row', async () => {
    const item = {
      id: 'mem-9',
      text: 'Keep it short.',
      bank: 'hal0:shared',
      tags: [],
      kind: 'fact',
      agent: 'hal0',
      install: null,
      run: null,
      promoted_from: null,
      created_at: '',
    } as MemoryItem
    const m = mount(<RichTurn turn={turn} text="x" rich={rich({ saved: [item] })} live={false} />)
    await m.click('.chat-chip-btn')
    await m.click('.chat-forget')
    expect(calls).toContainEqual({ method: 'POST', path: '/api/memory/delete', body: { ids: ['mem-9'], dataset: 'shared' } })
    expect(m.text()).toContain('forgotten')
    m.unmount()
  })
})

describe("image", () => {
  test("test_image_opens_large_and_downloads", async () => {
    const m = mount(
      <RichTurn
        turn={turn}
        text="x"
        rich={rich({
          images: [{ url: "https://box.example/a.png", alt: "A banner" }],
        })}
        live={false}
      />,
    );
    expect(m.q("a.chat-image-dl").getAttribute("href")).toBe(
      "https://box.example/a.png",
    );
    expect(m.all(".chat-lightbox")).toHaveLength(0);
    await m.click(".chat-image-open");
    expect(m.all(".chat-lightbox")).toHaveLength(1);
    await m.click(".chat-lightbox-x");
    expect(m.all(".chat-lightbox")).toHaveLength(0);
    m.unmount();
  });
});

describe("approval result line", () => {
  const settled = (over: Partial<ApprovalRequest>): ApprovalRequest => ({
    id: "ap-1",
    run_id: "run-1",
    root_run_id: "run-1",
    agent: "hal0",
    summary: "s",
    tool: "rm",
    created_at: "2026-12-08T09:00:00Z",
    state: "denied",
    ...over,
  });

  test("test_decided_line_names_who_and_when", () => {
    const at = new Date(Date.now() - 5 * 60_000).toISOString();
    const m = mount(
      <ApprovalCard
        approval={settled({ decided_by: "operator", decided_at: at })}
        agentKind="hermes-profile"
        onDecide={async () => {}}
      />,
    );
    expect(m.text()).toContain("Denied by you · 5m ago");
    m.unmount();
  });

  test("test_decided_line_without_who_is_just_the_state", () => {
    const m = mount(
      <ApprovalCard
        approval={settled({ state: "approved" })}
        agentKind="hermes-profile"
        onDecide={async () => {}}
      />,
    );
    expect(m.text()).toContain("Approved");
    expect(m.text()).not.toContain(" by ");
    m.unmount();
  });
});

describe("events carry step bodies", () => {
  test("test_tool_args_output_and_skipped_reach_the_step", () => {
    const started = parseRunEvent({
      seq: 1,
      type: "tool.started",
      run_id: "r",
      tool_id: "t",
      name: "terminal",
      summary: "ls",
      args: "cmd=ls",
    });
    const done = parseRunEvent({
      seq: 2,
      type: "tool.completed",
      run_id: "r",
      tool_id: "t",
      duration_ms: 5,
      ok: true,
      output: "out",
      skipped: true,
    });
    let s = EMPTY_RICH;
    for (const e of [started, done]) if (e) s = reduceRich(s, e);
    expect(s.steps[0]).toMatchObject({
      args: "cmd=ls",
      output: "out",
      skipped: true,
      state: "ok",
    });
  });

  test("test_approval_event_keeps_decided_by", () => {
    const e = parseRunEvent({
      seq: 1,
      type: "approval.decided",
      run_id: "r",
      approval: {
        id: "a",
        run_id: "r",
        agent: "hal0",
        state: "approved",
        decided_by: "hermes",
        decided_at: "2026-12-08T10:00:00Z",
      },
    });
    expect(e && e.type === "approval.decided" && e.approval.decided_by).toBe(
      "hermes",
    );
  });
});

describe("home", () => {
  const base = {
    slot: null,
    reach: 0,
    onOpenReach() {},
    onOpenAgent() {},
    onAsk: async () => {},
  };
  const agent = (
    kind: "hermes-profile" | "claude-code",
    instructions?: string,
  ) =>
    ({
      name: "hal0",
      kind,
      grants: { default_slot: "agent" },
      created_at: "",
      instructions,
    }) as never;

  test("test_lede_uses_agent_instructions_else_fixed_line", () => {
    const a = mount(
      <Home {...base} agent={agent("hermes-profile", "Keep answers short.")} />,
    );
    expect(a.text()).toContain("Keep answers short.");
    a.unmount();
    const b = mount(<Home {...base} agent={agent("hermes-profile")} />);
    expect(b.text()).toContain("You run this box.");
    b.unmount();
  });

  test("test_outside_agent_home_is_a_mark_with_later_and_no_slot", () => {
    const m = mount(<Home {...base} agent={agent("claude-code")} />);
    expect(m.text()).toContain("later");
    expect(m.text()).toContain("own terminal");
    expect(m.all(".chat-sjack")).toHaveLength(0);
    expect(
      m
        .all("button.chat-starter")
        .every((b) => (b as HTMLButtonElement).disabled),
    ).toBe(true);
    m.unmount();
  });
});
