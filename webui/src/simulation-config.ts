import type { SimClientType } from './api';
import { downloadPresets } from './data/downloadPresets';

export interface PresetSimulationConfig {
  client_type: SimClientType;
  /** First preset retained for compatibility with older servers. */
  url: string;
  /** Complete verified preset pool; the server continuously chooses from it. */
  urls: string[];
  rate_limit_mbps: number;
  indices?: number[] | 'all';
}

export function presetDownloadUrls(): string[] {
  return downloadPresets.map((preset) => preset.url);
}

export function buildPresetSimulationConfig(
  clientType: SimClientType,
  rateLimitMbps: number,
  indices: number[] | 'all' = 'all'
): PresetSimulationConfig {
  const urls = presetDownloadUrls();
  return {
    client_type: clientType,
    url: urls[0] ?? '',
    urls,
    rate_limit_mbps: rateLimitMbps,
    indices,
  };
}

export function normalizeSimulationConfig(input: unknown): PresetSimulationConfig | null {
  if (!input || typeof input !== 'object') return null;
  const value = input as Record<string, unknown>;
  if (value.client_type !== 'wired' && value.client_type !== 'wireless') return null;
  if (
    typeof value.rate_limit_mbps !== 'number' ||
    !Number.isFinite(value.rate_limit_mbps) ||
    value.rate_limit_mbps < 0.1
  ) {
    return null;
  }
  const indices =
    value.indices === 'all' ||
    (Array.isArray(value.indices) && value.indices.every((index) => typeof index === 'number'))
      ? (value.indices as number[] | 'all')
      : undefined;
  const urls = presetDownloadUrls();
  return {
    client_type: value.client_type,
    url: urls[0] ?? '',
    urls,
    rate_limit_mbps: value.rate_limit_mbps,
    ...(indices === undefined ? {} : { indices }),
  };
}
