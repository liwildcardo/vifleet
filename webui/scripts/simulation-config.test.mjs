import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';

const here = dirname(fileURLToPath(import.meta.url));
let presetCatalog = null;

function loadTs(relativePath) {
  const source = readFileSync(join(here, '..', relativePath), 'utf8');
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
  });
  const loaded = { exports: {} };
  const requireModule = (specifier) => {
    if (specifier === './data/downloadPresets' && presetCatalog) return presetCatalog;
    throw new Error(`unexpected test import: ${specifier}`);
  };
  new Function('exports', 'module', 'require', outputText)(loaded.exports, loaded, requireModule);
  return loaded.exports;
}

const { downloadPresets } = loadTs('src/data/downloadPresets.ts');
presetCatalog = { downloadPresets };
const {
  presetDownloadUrls,
  buildPresetSimulationConfig,
  normalizeSimulationConfig,
} = loadTs('src/simulation-config.ts');

const urls = presetDownloadUrls();
assert.deepEqual(urls, downloadPresets.map((preset) => preset.url));
assert.ok(urls.length >= 15);
assert.equal(new Set(urls).size, urls.length);

const config = buildPresetSimulationConfig('wired', 1.25, [0, 2]);
assert.equal(config.client_type, 'wired');
assert.equal(config.rate_limit_mbps, 1.25);
assert.deepEqual(config.indices, [0, 2]);
assert.equal(config.url, downloadPresets[0].url);
assert.deepEqual(config.urls, urls);

const migrated = normalizeSimulationConfig({
  client_type: 'wireless',
  url: 'https://legacy.invalid/custom-file',
  rate_limit_mbps: 2,
  indices: 'all',
});
assert.ok(migrated);
assert.equal(migrated.client_type, 'wireless');
assert.equal(migrated.url, downloadPresets[0].url);
assert.deepEqual(migrated.urls, urls);
assert.equal(JSON.stringify(migrated).includes('legacy.invalid'), false);
assert.equal(normalizeSimulationConfig({ client_type: 'other' }), null);

const readSource = (path) => readFileSync(join(here, '..', path), 'utf8');
const simulationTab = readSource('src/components/SimulationTab.tsx');
const selectedModal = readSource('src/components/SimulateSelectedModal.tsx');
const wiredTab = readSource('src/components/WiredTab.tsx');
const wirelessTab = readSource('src/components/WirelessTab.tsx');
const fleetContext = readSource('src/fleet-context.tsx');
const fleetApi = readSource('src/fleet-api.ts');

assert.match(simulationTab, /buildPresetSimulationConfig\(/);
assert.doesNotMatch(simulationTab, /const \[url, setUrl\]/);
assert.match(selectedModal, /presetDownloadUrls\(/);
assert.doesNotMatch(selectedModal, /const \[url, setUrl\]/);
assert.match(wiredTab, /buildPresetSimulationConfig\(/);
assert.match(wirelessTab, /buildPresetSimulationConfig\(/);
assert.match(fleetContext, /normalizeSimulationConfig\(/);
assert.match(fleetApi, /urls: string\[\]/);
assert.match(fleetApi, /cleaned: boolean/);
assert.match(simulationTab, /status\?\.stop_error/);
assert.match(simulationTab, /row\.stopError/);

console.log('simulation config: all assertions passed');
