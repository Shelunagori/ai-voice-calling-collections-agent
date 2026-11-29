"use client";

// Per-call usage and cost, aggregated by outcome (backend GET /api/metrics/usage).
// No per-person data: only counts, averages and percentiles.
import { useCallback, useEffect, useState } from "react";
import s from "@/components/sessions/sessions.module.css";
import { Chip } from "@/components/ui/Chip";
import { cx } from "@/components/ui/cx";
import { MotionRoot } from "@/components/ui/motion";
import ui from "@/components/ui/ui.module.css";
import { getJSON } from "@/lib/api";
import { fmtCost, fmtSeconds, fmtShare, outcomeLabel, sortedGroups, type UsageMetrics } from "@/lib/usage";
import u from "./usage.module.css";

export function UsageDashboard() {
  const [data, setData] = useState<UsageMetrics | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let live = true;
    getJSON<UsageMetrics>("/api/metrics/usage?limit=500")
      .then((r) => {
        if (!live) return;
        setData(r);
        setErr(null);
      })
      .catch((e: Error) => {
        if (live) setErr(`Could not load usage (${e.message}).`);
      });
    return () => {
      live = false;
    };
  }, [attempt]);
  const retry = useCallback(() => {
    setErr(null);
    setData(null);
    setAttempt((n) => n + 1);
  }, []);

  const o = data?.overall ?? null;
  const cur = data?.currency ?? "USD";
  const groups = data ? sortedGroups(data) : [];

  return (
    <MotionRoot>
      <main className={s.page}>
        <header className={s.head}>
          <span className={ui.overline}>/usage & cost</span>
          <h1 className={ui.h1}>
            What each call uses.
            <br />
            <span className={ui.grad}>And what it costs.</span>
          </h1>
          <p className={ui.lead}>
            Counted per call, not estimated: audio sent to speech-to-text, characters sent to text-to-speech, language-model requests, and the phone time Twilio reports.
            Cost is that usage times the prices configured on the backend.
          </p>
        </header>

        {err && (
          <div className={s.errorCard}>
            <div className={cx(ui.banner, ui.bannerBad)} role="alert">
              <span>{err}</span>
            </div>
            <div className={s.errorActions}>
              <button type="button" className={ui.ghostBtn} onClick={retry}>
                Retry
              </button>
            </div>
          </div>
        )}

        {data && !data.rates_configured && (
          <div className={cx(ui.banner, ui.bannerWarn)} role="status" data-testid="rates-warning">
            <span>
              No prices are configured on this deployment (<code>COST_*</code> settings), so costs show as <b>unknown</b>. Usage is still measured.
            </span>
          </div>
        )}

        <div className={s.detail}>
          <div className={s.tiles} aria-busy={!data && !err}>
            {(
              [
                ["Metered calls", o ? String(o.calls) : "–", undefined],
                ["Cost / call p50", o ? fmtCost(o.cost_per_call_p50, cur) : "–", o && o.cost_per_call_p50 === null ? "warn" : undefined],
                ["Cost / call p95", o ? fmtCost(o.cost_per_call_p95, cur) : "–", o && o.cost_per_call_p95 === null ? "warn" : undefined],
                ["Avg STT audio", o ? fmtSeconds(o.avg_stt_audio_seconds) : "–", undefined],
                ["Avg TTS chars", o ? Math.round(o.avg_tts_chars).toLocaleString("en-US") : "–", undefined],
                ["TTS from cache", o ? fmtShare(o.tts_cache_char_share) : "–", undefined],
              ] as const
            ).map(([label, value, tone]) => (
              <div key={label} className={s.tile} data-tone={tone}>
                <span>{label}</span>
                <b>{value}</b>
              </div>
            ))}
          </div>

          <section className={cx(s.panel, s.panelWide)} aria-label="By outcome">
            <div className={s.panelHead}>
              <h3>By call outcome</h3>
              <span>{o ? `cost known for ${o.cost_known_for_calls} of ${o.calls} calls` : ""}</span>
            </div>
            {data && groups.length === 0 ? (
              <p className={s.muted} data-testid="usage-empty">
                No metered calls yet. Usage is recorded for sessions that end after this build was deployed.
              </p>
            ) : (
              <div className={u.scroller}>
                <table className={u.table} data-testid="usage-table">
                  <thead>
                    <tr>
                      <th scope="col">Outcome</th>
                      <th scope="col">Calls</th>
                      <th scope="col">Avg STT</th>
                      <th scope="col">Avg TTS chars</th>
                      <th scope="col">Avg LLM req.</th>
                      <th scope="col">TTS cached</th>
                      <th scope="col">Cost p50</th>
                      <th scope="col">Cost p95</th>
                    </tr>
                  </thead>
                  <tbody>
                    {groups.map(([key, g]) => {
                      const l = outcomeLabel(key);
                      return (
                        <tr key={key}>
                          <td>
                            {l.outcome}
                            <span className={u.channel}>{l.channel}</span>
                          </td>
                          <td>{g.calls}</td>
                          <td>{fmtSeconds(g.avg_stt_audio_seconds)}</td>
                          <td>{Math.round(g.avg_tts_chars).toLocaleString("en-US")}</td>
                          <td>{g.avg_llm_requests.toFixed(1)}</td>
                          <td>{fmtShare(g.tts_cache_char_share)}</td>
                          <td className={cx(g.cost_per_call_p50 === null && u.unknown)}>{fmtCost(g.cost_per_call_p50, cur)}</td>
                          <td className={cx(g.cost_per_call_p95 === null && u.unknown)}>{fmtCost(g.cost_per_call_p95, cur)}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          <section className={cx(s.panel, s.panelWide)} aria-label="How this is measured">
            <div className={s.panelHead}>
              <h3>How this is measured</h3>
              <Chip tone="info">metered, not estimated</Chip>
            </div>
            <ul className={u.notes}>
              <li>Each call wraps the shared providers with counters; nothing is guessed from transcript length.</li>
              <li>Text-to-speech is counted when it is requested, because the provider bills what it was sent even if a barge-in stops playback.</li>
              <li>Phone time comes from Twilio&apos;s final status callback, so it appears a few seconds after the call ends.</li>
              <li>
                If a component was used but has no price set, the cost is <b>unknown</b> rather than a lower number. Prices: <code>COST_TELEPHONY_PER_MIN</code>,{" "}
                <code>COST_STT_PER_MIN</code>, <code>COST_TTS_PER_1K_CHARS</code>, <code>COST_LLM_PER_REQUEST</code>.
              </li>
              <li>
                &ldquo;TTS cached&rdquo; is the share of spoken characters served from the audio cache instead of the provider. Only sentences without a name, amount
                or date are shared between calls; each call&apos;s greeting is rendered privately while the phone rings.
              </li>
            </ul>
          </section>
        </div>
      </main>
    </MotionRoot>
  );
}
