// @vitest-environment jsdom
/**
 * Usage & cost and call recovery: pure derivations, the session-detail panels and the /usage page.
 * Cost is "unknown" whenever a used component has no price, never 0.
 */
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { callRecovery, fmtCost, outcomeLabel, resumeCount, sortedGroups, usageLines, type UsageMetrics } from "../lib/usage";
import { phoneDetail, PHONE_ID } from "./fixtures";

let currentId: string | null = null;
vi.mock("next/navigation", () => ({ useSearchParams: () => ({ get: (k: string) => (k === "id" ? currentId : null) }) }));
vi.mock("next/link", () => ({ default: ({ href, children }: { href: string; children: React.ReactNode }) => <a href={href}>{children}</a> }));

const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const ev = (id: string, type: string, turn: number, data: Record<string, unknown>) => ({ id, type, turn_index: turn, at: "2026-11-29T10:00:00", data });

function resumedPhone() {
  const d = phoneDetail();
  d.session.usage = { telephony_seconds: 95, stt_audio_seconds: 80.4, stt_streams: 2, tts_requests: 6, tts_chars: 412, tts_chars_cached: 0, llm_requests: 4, llm_errors: 0 };
  d.cost_estimate = { currency: "USD", components: { telephony: 0.0221, stt: null, tts: 0.0206, llm: 0.0004 }, total: null, tts_saved_by_cache: 0 };
  d.audit = [
    ...d.audit,
    ev("r1", "call.disconnected", 3, { reason: "server_handoff" }),
    ev("r2", "call.resumed", 3, { phase: "NEGOTIATION", identity_status: "VERIFIED", resume_count: 1 }),
  ];
  return d;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("usage helpers", () => {
  it("never shows an unknown cost as zero", () => {
    expect(fmtCost(null)).toBe("unknown");
    expect(fmtCost(0)).toBe("0 USD");
    expect(fmtCost(0.0123, "USD")).toBe("0.012 USD");
    expect(fmtCost(0.004)).toBe("0.0040 USD");
  });

  it("lists each metered component with its cost", () => {
    const d = resumedPhone();
    const lines = usageLines(d.session.usage as never, d.cost_estimate);
    expect(lines.map((l) => l.key)).toEqual(["telephony", "stt", "tts", "llm"]);
    expect(lines[1].cost).toBe("unknown");
    expect(lines[2].value).toContain("412 chars");
    expect(usageLines({}, null)[0].value).toBe("not reported");
  });

  it("pairs drops and resumes, ignoring ordinary hang-ups", () => {
    const audit = [
      ev("a", "call.disconnected", 2, { reason: "media_stream_disconnected" }),
      ev("b", "call.resumed", 2, { phase: "IDENTITY_DOB", identity_status: "NAME_CONFIRMED", resume_count: 1 }),
      ev("c", "call.disconnected", 5, { reason: "caller_hangup" }),
    ];
    const steps = callRecovery(audit);
    expect(steps.map((s) => s.kind)).toEqual(["dropped", "resumed"]);
    expect(steps[1].detail).toBe("continued at identity dob · identity name_confirmed");
    expect(resumeCount(audit)).toBe(1);
  });

  it("labels and sorts outcome groups", () => {
    expect(outcomeLabel("phone:promise")).toEqual({ channel: "Phone", outcome: "Promise confirmed" });
    expect(outcomeLabel("browser:some_new_reason").outcome).toBe("Some new reason");
    const g = { calls: 1, avg_stt_audio_seconds: 0, avg_tts_chars: 0, avg_llm_requests: 0, tts_cache_char_share: null, cost_per_call_p50: null, cost_per_call_p95: null, cost_known_for_calls: 0 };
    const m = { by_outcome: { "phone:a": g, "phone:b": { ...g, calls: 3 } } } as unknown as UsageMetrics;
    expect(sortedGroups(m).map(([k]) => k)).toEqual(["phone:b", "phone:a"]);
  });
});

describe("session detail: usage and recovery panels", () => {
  beforeEach(() => vi.resetModules());

  it("shows usage, an unknown total and the resume trail", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json(200, { ok: true, operator: true, detail: resumedPhone() })),
    );
    currentId = PHONE_ID;
    const { default: Page } = await import("../app/sessions/page");
    await act(async () => {
      render(<Page />);
    });
    await waitFor(() => expect(screen.getByTestId("session-detail")).toBeTruthy());
    expect(screen.getByRole("region", { name: "Usage & cost" })).toBeTruthy();
    expect(screen.getByTestId("cost-total").textContent).toBe("unknown");
    expect(screen.getByTestId("resumed-pill").textContent).toContain("resumed ×1");
    const steps = screen.getByTestId("recovery-steps").textContent ?? "";
    expect(steps).toContain("Handed off (server redeploy)");
    expect(steps).toContain("Resumed #1");
  });

  it("old sessions without usage say so instead of showing zeros", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json(200, { ok: true, operator: true, detail: phoneDetail() })),
    );
    currentId = PHONE_ID;
    const { default: Page } = await import("../app/sessions/page");
    await act(async () => {
      render(<Page />);
    });
    await waitFor(() => expect(screen.getByTestId("session-detail")).toBeTruthy());
    expect(screen.getByText("Not metered (sessions before this build).")).toBeTruthy();
    expect(screen.queryByTestId("resumed-pill")).toBeNull();
  });
});

describe("/usage page", () => {
  beforeEach(() => vi.resetModules());

  it("renders groups and warns when prices are not configured", async () => {
    const g = { calls: 4, avg_stt_audio_seconds: 62.5, avg_tts_chars: 380, avg_llm_requests: 3.5, tts_cache_char_share: null, cost_per_call_p50: null, cost_per_call_p95: null, cost_known_for_calls: 0 };
    const body: UsageMetrics = { note: "", currency: "USD", rates_configured: false, overall: g, by_outcome: { "phone:promise": g } };
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json(200, body)),
    );
    const { default: Page } = await import("../app/usage/page");
    await act(async () => {
      render(<Page />);
    });
    await waitFor(() => expect(screen.getByTestId("usage-table")).toBeTruthy());
    expect(screen.getByTestId("rates-warning")).toBeTruthy();
    expect(screen.getByText("Promise confirmed")).toBeTruthy();
    expect(screen.getAllByText("unknown").length).toBeGreaterThan(0);
  });

  it("shows an empty state when nothing is metered yet", async () => {
    const body: UsageMetrics = { note: "", currency: "USD", rates_configured: true, overall: null, by_outcome: {} };
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json(200, body)),
    );
    const { default: Page } = await import("../app/usage/page");
    await act(async () => {
      render(<Page />);
    });
    await waitFor(() => expect(screen.getByTestId("usage-empty")).toBeTruthy());
    expect(screen.queryByTestId("rates-warning")).toBeNull();
  });
});

describe("voicemail display", () => {
  beforeEach(() => vi.resetModules());

  it("labels answering-machine results", async () => {
    const { answeredByLabel } = await import("../lib/usage");
    expect(answeredByLabel("machine_end_beep")).toEqual({ text: "Answering machine (after beep)", machine: true });
    expect(answeredByLabel("human")?.machine).toBe(false);
    expect(answeredByLabel(null)).toBeNull();
  });

  it("session ended on a voicemail shows the machine chip and outcome", async () => {
    const d = phoneDetail();
    d.session.ended_reason = "voicemail_left";
    d.session.call_status = "COMPLETED";
    d.session.usage = { tts_chars: 180, tts_requests: 2, answered_by: "machine_end_beep" };
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json(200, { ok: true, operator: true, detail: d })),
    );
    currentId = PHONE_ID;
    const { default: Page } = await import("../app/sessions/page");
    await act(async () => {
      render(<Page />);
    });
    await waitFor(() => expect(screen.getByTestId("session-detail")).toBeTruthy());
    expect(screen.getByTestId("machine-pill").textContent).toContain("Answering machine (after beep)");
    expect(screen.getByTestId("answered-by").textContent).toBe("Answering machine (after beep)");
    expect(screen.getAllByText("Voicemail").length).toBeGreaterThan(0);
  });
});
