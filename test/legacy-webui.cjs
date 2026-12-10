'use strict';

const { execFileSync } = require('node:child_process');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');

// The v1.4 VM DOM fixtures target these assets, not the v1.5.4 Studio.
const LEGACY_WEBUI_COMMIT = '84bea834b06af49b1c279f996f0ecbc2819174cd';
const repoRoot = resolve(__dirname, '..');
const filenames = new Set(['app.js', 'index.html', 'style.css']);

function legacyAsset(name, { allowRedControl = false } = {}) {
  if (!filenames.has(name)) throw new Error(`Unknown legacy UI asset: ${name}`);
  const redControl = allowRedControl && name === 'app.js' && process.env.IMAGO_WEBUI_APP;
  const frozenDirectory = process.env.IMAGO_LEGACY_WEBUI_DIR;
  // Isolated physical snapshots have no .git. The gate exports pages/webui
  // from LEGACY_WEBUI_COMMIT separately and passes that directory read-only.
  const localFile = (redControl && resolve(redControl)) || (frozenDirectory && resolve(frozenDirectory, name));
  const filename = localFile || `${LEGACY_WEBUI_COMMIT}:pages/webui/${name}`;
  const source = localFile
    ? readFileSync(filename, 'utf8')
    : execFileSync('git', ['-C', repoRoot, 'show', filename], { encoding: 'utf8' });
  return { filename, source };
}

module.exports = { legacyAsset };
