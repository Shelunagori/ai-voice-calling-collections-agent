// Per-call usage, cost estimate and call-recovery derivations (backend: app/voice/usage.py,
// call resume in app/api/telephony.py). Pure functions so they can be unit-tested.
import type { AuditRow, Row } from "./session-detail";

export type CallUsage = {
  telephony_seconds?: number;
  stt_audio_seconds?: number;
  stt_streams?: number;
  tts_requests?: number;
  tts_chars?: number;
  tts_chars_cached?: number;
  llm_requests?: number;
  llm_errors?: number;
  answered_by?: string | null;
};

export type CostEstimate = {
  currency: string;
  components: Record<"telephony" | "stt" | "tts" | "llm", number | null>;
  total: number | null;
  tts_saved_by_cache: number | null;
};

export type UsageGroup = {
  calls: number;
  avg_stt_audio_seconds: number;
  avg_tts_chars: number;
  avg_llm_requests: number;
  tts_cache_char_share: number | null;
  cost_per_call_p50: number | null;
  cost_per_call_p95: number | null;
  cost_known_for_calls: number;
};

export type UsageMetrics = {
  note: string;
  currency: string;
  rates_configured: boolean;
  overall: UsageGroup | null;
  by_outcome: Record<string, UsageGroup>;
};

export function asUsage(v: unknown): CallUsage | null {
  return v && typeof v === "object" ? (v as CallUsage) : null;
}

const num = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? v : 0);

export function fmtSeconds(v: number | null | undefined): string {
  if (v === null || v === undefined) return "—";
  if (v < 60) return `${v.toFixed(v < 10 ? 1 : 0)} s`;
  return `${Math.floor(v / 60)}m ${String(Math.round(v % 60)).padStart(2, "0")}s`;
}

/** A cost, or "unknown" when a used component has no configured rate (never shown as 0). */
export function fmtCost(v: number | null | undefined, currency = "USD"): string {
  if (v === null || v === undefined) return "unknown";
  if (v === 0) return `0 ${currency}`;
  const digits = v < 0.01 ? 4 : v < 1 ? 3 : 2;
  return `${v.toFixed(digits)} ${currency}`;
}

export function fmtShare(v: number | null | undefined): string {
  return v === null || v === undefined ? "—" : `${Math.round(v * 100)}%`;
}

export type UsageLine = { key: string; label: string; value: string; cost: string | null };

/** One line per metered component, with its cost when an estimate is available. */
export function usageLines(u: CallUsage, cost: CostEstimate | null | undefined): UsageLine[] {
  const c = (k: keyof CostEstimate["components"]) => (cost ? fmtCost(cost.components[k], cost.currency) : null);
  const cached = num(u.tts_chars_cached);
  return [
    { key: "telephony", label: "Phone time (Twilio)", value: u.telephony_seconds ? fmtSeconds(u.telephony_seconds) : "not reported", cost: c("telephony") },
    { key: "stt", label: "Speech-to-text audio", value: `${fmtSeconds(num(u.stt_audio_seconds))} · ${num(u.stt_streams)} stream(s)`, cost: c("stt") },
    {
      key: "tts",
      label: "Text-to-speech",
      value: `${num(u.tts_chars).toLocaleString("en-US")} chars · ${num(u.tts_requests)} request(s)${cached ? ` · ${cached.toLocaleString("en-US")} from cache` : ""}`,
      cost: c("tts"),
    },
    { key: "llm", label: "Language model", value: `${num(u.llm_requests)} request(s)${num(u.llm_errors) ? ` · ${num(u.llm_errors)} failed` : ""}`, cost: c("llm") },
  ];
}

const ANSWERED_BY: Record<string, string> = {
  human: "A person",
  unknown: "Undetermined (treated as a person)",
  machine_start: "Answering machine (greeting)",
  machine_end_beep: "Answering machine (after beep)",
  machine_end_silence: "Answering machine (after silence)",
  machine_end_other: "Answering machine",
  fax: "Fax",
};

/** Twilio answering-machine detection result, or null when detection did not run. */
export function answeredByLabel(v: unknown): { text: string; machine: boolean } | null {
  if (!v) return null;
  const k = String(v);
  return { text: ANSWERED_BY[k] ?? k, machine: k.startsWith("machine") || k === "fax" };
}

// ------------------------------------------------------------------ call recovery
export type RecoveryStep = {
  id: string;
  kind: "dropped" | "resumed";
  turn: number | null;
  at: string;
  label: string;
  detail: string;
};

const DROP_LABELS: Record<string, string> = {
  media_stream_disconnected: "Media stream dropped",
  server_handoff: "Handed off (server redeploy)",
  superseded: "Moved to another replica",
  server_error: "Server error",
};

/** Drop → resume pairs from the audit trail. Only drops that can be resumed are listed. */
export function callRecovery(audit: AuditRow[]): RecoveryStep[] {
  const out: RecoveryStep[] = [];
  for (const e of audit) {
    const d = (e.data ?? {}) as Row;
    if (e.type === "call.disconnected" && String(d.reason ?? "") in DROP_LABELS) {
      out.push({ id: e.id, kind: "dropped", turn: e.turn_index, at: e.at, label: DROP_LABELS[String(d.reason)], detail: String(d.reason) });
    } else if (e.type === "call.resumed") {
      const phase = String(d.phase ?? "?").toLowerCase().replace(/_/g, " ");
      out.push({ id: e.id, kind: "resumed", turn: e.turn_index, at: e.at, label: `Resumed #${d.resume_count ?? "?"}`, detail: `continued at ${phase} · identity ${String(d.identity_status ?? "?").toLowerCase()}` });
    }
  }
  return out;
}

export function resumeCount(audit: AuditRow[]): number {
  return audit.filter((e) => e.type === "call.resumed").length;
}

// ------------------------------------------------------------------ outcome groups
const OUTCOME_LABELS: Record<string, string> = {
  promise: "Promise confirmed",
  voicemail: "Voicemail",
  voicemail_left: "Voicemail left",
  answering_machine: "Answering machine, hung up",
  caller_hangup: "Caller hung up",
  completed: "Completed, no promise",
  stop_contact_requested: "Stop-contact",
  silence_timeout: "Silence timeout",
  identity_verification_failed: "Identity failed",
  transferred_to_human: "Transferred",
  media_stream_disconnected: "Stream dropped",
  call_completed: "Ended by Twilio",
};

/** "phone:promise" → { channel: "Phone", outcome: "Promise confirmed" }. */
export function outcomeLabel(key: string): { channel: string; outcome: string } {
  const [ch, ...rest] = key.split(":");
  const o = rest.join(":");
  const channel = ch === "phone" ? "Phone" : ch === "browser" ? "Browser" : ch || "—";
  const outcome = OUTCOME_LABELS[o] ?? (o ? o.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase()) : "—");
  return { channel, outcome };
}

/** Outcome groups, largest first. */
export function sortedGroups(m: UsageMetrics): [string, UsageGroup][] {
  return Object.entries(m.by_outcome).sort((a, b) => b[1].calls - a[1].calls || a[0].localeCompare(b[0]));
}
