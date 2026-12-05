import { z } from 'zod';

const HealthSchema = z.object({
  status: z.enum(['ok', 'blocked']),
  persistence: z.enum(['falkordb', 'memory']),
  falkordb: z.object({
    up: z.boolean(),
    url: z.string(),
    latency_ms: z.number().nullable(),
    version: z.string().nullable(),
    error: z.string().nullable(),
  }),
  steps: z.array(z.string()).default([]),
  warnings: z.array(z.string()).default([]),
  env: z.string().optional(),
  demo: z.boolean().optional(),
});

export type Health = z.infer<typeof HealthSchema>;

export type HealthResult = { kind: 'ok'; health: Health } | { kind: 'blocked'; health: Health } | { kind: 'unreachable'; reason: string };

/** Asks the backend whether FalkorDB is ready. No token needed. A backend that is not running at all is its own case. */
export async function fetchHealth(): Promise<HealthResult> {
  try {
    const res = await fetch('/api/health', { cache: 'no-store', signal: AbortSignal.timeout(4000) });
    if (res.status !== 200 && res.status !== 503) return { kind: 'unreachable', reason: `The backend answered HTTP ${res.status} at /api/health.` };
    const raw: unknown = await res.json();
    const parsed = HealthSchema.safeParse(raw);
    if (!parsed.success) {
      return { kind: 'unreachable', reason: `The backend returned an unexpected /api/health payload (${parsed.error.issues[0]?.path.join('.') || 'schema'}).` };
    }
    const health = parsed.data;
    return { kind: health.status === 'ok' ? 'ok' : 'blocked', health };
  } catch (e) {
    return { kind: 'unreachable', reason: e instanceof Error ? e.message : 'The backend did not answer.' };
  }
}
