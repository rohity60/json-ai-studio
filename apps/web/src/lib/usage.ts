import type { TurnUsage } from './api';

/** SSE `usage` event → TurnUsage, summed onto `prev` (a turn may make
 *  several model calls, e.g. a resumed one). Mirrors the server's
 *  chat_history_service.add_usage so live and stored numbers match. */
export function usageFromEvent(data: any, prev: TurnUsage | null): TurnUsage {
  const base: TurnUsage = prev ?? {
    model: null,
    prompt_tokens: 0,
    completion_tokens: 0,
    cost_usd: 0,
    credits_used: 0,
    shadow_cost_usd: 0,
    shadow_credits: 0,
  };
  const num = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) ? v : 0);
  return {
    model: data?.model ?? base.model ?? null,
    prompt_tokens: base.prompt_tokens + num(data?.tokens?.prompt),
    completion_tokens: base.completion_tokens + num(data?.tokens?.completion),
    cost_usd: base.cost_usd + num(data?.cost_usd),
    credits_used: base.credits_used + num(data?.credits_used),
    shadow_cost_usd: base.shadow_cost_usd + num(data?.shadow_cost_usd),
    shadow_credits: base.shadow_credits + num(data?.shadow_credits),
  };
}

const fmtCredits = (c: number) => (c >= 10 ? c.toFixed(1) : c >= 0.1 ? c.toFixed(2) : c.toFixed(3));
const fmtUsd = (usd: number) => (usd > 0 && usd < 0.0001 ? '<$0.0001' : `$${usd.toFixed(4)}`);
const fmtTokens = (n: number) => (n >= 1000 ? `${(n / 1000).toFixed(n >= 100_000 ? 0 : 1)}k` : String(n));

/** One short line for a turn's cost, plus a tooltip with the breakdown.
 *  Paid model: real credits + $. Free model with a shadow price: the
 *  shadow figure, marked as an estimate. Neither: tokens only. */
export function describeUsage(u: TurnUsage): { label: string; title: string; estimated: boolean } {
  const total = u.prompt_tokens + u.completion_tokens;
  const tokens = `${fmtTokens(total)} tokens`;
  const breakdown = `${u.prompt_tokens.toLocaleString()} in + ${u.completion_tokens.toLocaleString()} out${
    u.model ? ` · ${u.model}` : ''
  }`;
  if (u.cost_usd > 0 || u.credits_used > 0) {
    return {
      label: `${fmtCredits(u.credits_used)} credits · ${fmtUsd(u.cost_usd)} · ${tokens}`,
      title: `This message cost ${fmtCredits(u.credits_used)} credits (${fmtUsd(u.cost_usd)}). ${breakdown}. 1 credit = $0.001.`,
      estimated: false,
    };
  }
  if (u.shadow_credits > 0) {
    return {
      label: `≈ ${fmtCredits(u.shadow_credits)} credits · ${fmtUsd(u.shadow_cost_usd)} · ${tokens}`,
      title:
        `Free model — no charge. At a typical paid price this message would cost ` +
        `${fmtCredits(u.shadow_credits)} credits (${fmtUsd(u.shadow_cost_usd)}). ${breakdown}. 1 credit = $0.001.`,
      estimated: true,
    };
  }
  return { label: tokens, title: breakdown, estimated: false };
}
