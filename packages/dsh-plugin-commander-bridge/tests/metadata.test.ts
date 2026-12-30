import test from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readFileSync, statSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

interface PackageManifest {
  name: string;
  version: string;
  description: string;
  icon: string;
  exports: Record<string, string>;
  files: string[];
  dsh: {
    bundle: { patch: string };
    client: { platform: string; immediately: boolean; inject: string[] };
  };
}

interface LocaleFile {
  meta?: {
    title?: string;
    description?: string;
  };
}

const packageRoot = fileURLToPath(new URL('../../', import.meta.url));

function readText(relativePath: string): string {
  return readFileSync(join(packageRoot, relativePath), 'utf8');
}

function readJson<T>(relativePath: string): T {
  return JSON.parse(readText(relativePath)) as T;
}

function assertNonEmptyString(value: unknown, label: string): asserts value is string {
  if (typeof value !== 'string') {
    assert.fail(`${label} must be a string`);
  }
  assert.ok(value.trim().length > 0, `${label} must not be empty`);
}

test('metadata: manifest exposes display fields and packable bundle resources', () => {
  const manifest = readJson<PackageManifest>('package.json');

  assert.equal(manifest.name, 'dsh-plugin-commander-bridge');
  assert.match(manifest.version, /^\d+\.\d+\.\d+$/);
  assert.ok(manifest.description.trim().length > 20);
  assert.equal(manifest.dsh.bundle.patch, './cordis.patch.yml');
  assert.equal(manifest.exports['./locale/*.json'], './locale/*.json');
  assert.equal(manifest.exports['./icon'], './assets/icon.svg');
  assert.equal(manifest.exports['./client'], './client/index.js');
  assert.ok(manifest.icon.startsWith('./'), 'icon must be a relative path inside the package');
  for (const required of ['lib', 'client', 'cordis.patch.yml', 'locale', 'assets/icon.svg', 'README.md']) {
    assert.ok(manifest.files.includes(required), `package files must include ${required}`);
  }
  assert.ok(existsSync(join(packageRoot, 'client', 'index.js')), 'client artifact must exist');
  assert.equal(manifest.dsh.client.platform, 'web');
  assert.equal(manifest.dsh.client.immediately, true);
  assert.ok(manifest.dsh.client.inject.includes('@deepseek-ai/dsh-api-remotes'));
  assert.ok(manifest.dsh.client.inject.includes('@deepseek-ai/dsh-client-ui-conversation'));

  const iconPath = join(packageRoot, manifest.icon);
  assert.ok(existsSync(iconPath), 'icon file must exist');
  const iconStat = statSync(iconPath);
  assert.ok(iconStat.isFile());
  assert.ok(iconStat.size <= 256 * 1024, 'DSH rejects icons above 256 KiB');
  assert.match(readFileSync(iconPath, 'utf8'), /<svg[^>]*xmlns="http:\/\/www\.w3\.org\/2000\/svg"/);
});

test('metadata: English and Chinese locales provide a non-empty title and description', () => {
  for (const language of ['en', 'zh']) {
    const locale = readJson<LocaleFile>(`locale/${language}.json`);
    assert.ok(locale.meta, `${language} locale must define meta`);
    const title = locale.meta.title;
    const description = locale.meta.description;
    assertNonEmptyString(title, `${language} meta.title`);
    assertNonEmptyString(description, `${language} meta.description`);
    assert.ok(title.trim().length <= 80);
    assert.ok(description.trim().length > 20);
    assert.match(title, /DeepSeek Harness/);
    assert.match(description, /Antigravity/);
    assert.match(description, /DeepSeek Harness/);
  }
  const english = readJson<LocaleFile>('locale/en.json');
  const chinese = readJson<LocaleFile>('locale/zh.json');
  assert.notEqual(english.meta?.description, chinese.meta?.description);
});

test('metadata: bundle patch declares exactly one unique dsh-bridge row', () => {
  const patch = readText('cordis.patch.yml');
  assert.equal((patch.match(/^\s*-\s+id:/gm) ?? []).length, 1);
  assert.match(patch, /^\s*-\s+id:\s*dsh-bridge\s*$/m);
  assert.match(patch, /^\s*name:\s*dsh-plugin-commander-bridge\s*$/m);
});

test('metadata: Node resolves packaged locale and icon through subpath exports', () => {
  const require = createRequire(import.meta.url);
  const english = require.resolve('dsh-plugin-commander-bridge/locale/en.json');
  const chinese = require.resolve('dsh-plugin-commander-bridge/locale/zh.json');
  const icon = require.resolve('dsh-plugin-commander-bridge/icon');

  assert.ok(english.toLowerCase().endsWith(join('locale', 'en.json').toLowerCase()));
  assert.ok(chinese.toLowerCase().endsWith(join('locale', 'zh.json').toLowerCase()));
  assert.ok(icon.toLowerCase().endsWith(join('assets', 'icon.svg').toLowerCase()));
});

test('metadata: version stays in sync between the manifest and health version', async () => {
  const manifest = readJson<PackageManifest>('package.json');
  const versionModule = await import('../src/version.js');
  assert.equal(versionModule.BRIDGE_VERSION, manifest.version);
  assert.equal(manifest.version, '0.4.0');
});
