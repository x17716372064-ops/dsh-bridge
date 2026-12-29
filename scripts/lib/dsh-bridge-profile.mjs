#!/usr/bin/env node
// Shared profile-manifest and legacy-patch planning for install.sh/uninstall.sh.
// It only reads and writes the paths given on the command line.

import fs from 'node:fs';
import path from 'node:path';
import process from 'node:process';

const PACKAGE_NAME = 'dsh-plugin-commander-bridge';
const BUNDLE_NAME = PACKAGE_NAME;
const START_MARKER = '# >>> dsh-bridge managed block >>>';
const END_MARKER = '# <<< dsh-bridge managed block <<<';

function escapeRegExp(value) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

const MANAGED_BLOCK = new RegExp(
  escapeRegExp(START_MARKER) + '[\\s\\S]*?' + escapeRegExp(END_MARKER) + '[ \\t]*\\r?\\n?',
  'g',
);
const UNMANAGED_ROW = /^\s*-\s+id:\s*["']?dsh-bridge["']?(?:\s*#.*)?\s*$/m;
const CASE_INSENSITIVE = process.platform === 'win32';

function isObject(value) {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function hasOwn(object, key) {
  return Object.prototype.hasOwnProperty.call(object, key);
}

function readJson(file, label) {
  try {
    const text = fs.readFileSync(file, 'utf8').replace(/^\uFEFF/, '');
    return JSON.parse(text);
  } catch (error) {
    throw new Error(`Cannot parse ${label} at ${file}: ${error.message}`);
  }
}

function normalizeForCompare(value) {
  return CASE_INSENSITIVE ? value.toLowerCase() : value;
}

function trimDirectory(value) {
  const parsed = path.parse(value);
  if (value.length <= parsed.root.length) return parsed.root;
  return value.replace(/[\\/]+$/, '');
}

function resolveLocalSpec(spec, profileDir) {
  if (!spec.startsWith('file:') && !spec.startsWith('link:')) {
    throw new Error(`Not a local file:/link: dependency spec: ${spec}`);
  }
  const raw = spec.slice(5);
  if (raw.trim() === '') throw new Error('The local dependency spec has no path.');
  return trimDirectory(path.resolve(profileDir, raw));
}

function splitPath(value) {
  const root = path.parse(value).root;
  const parts = value.slice(root.length).split(/[\\/]+/).filter((part) => part.length > 0);
  return { root, parts };
}

function fileDependencySpec(profileDir, sourceDir) {
  const from = trimDirectory(path.resolve(profileDir));
  const to = trimDirectory(path.resolve(sourceDir));
  const fromParts = splitPath(from);
  const toParts = splitPath(to);
  if (normalizeForCompare(fromParts.root) !== normalizeForCompare(toParts.root)) {
    return 'file:' + to.replace(/\\/g, '/');
  }
  let common = 0;
  while (
    common < fromParts.parts.length &&
    common < toParts.parts.length &&
    normalizeForCompare(fromParts.parts[common]) === normalizeForCompare(toParts.parts[common])
  ) {
    common++;
  }
  const relative = [];
  for (let index = common; index < fromParts.parts.length; index++) relative.push('..');
  for (let index = common; index < toParts.parts.length; index++) relative.push(toParts.parts[index]);
  if (relative.length === 0) relative.push('.');
  return 'file:' + relative.join('/');
}

function childObject(parent, key, label) {
  if (!hasOwn(parent, key) || parent[key] === null) {
    parent[key] = {};
    return parent[key];
  }
  if (!isObject(parent[key])) {
    throw new Error(`The DSH profile field "${label}" must be an object.`);
  }
  return parent[key];
}

function planInstallManifest(manifest, profileDir, sourceDir) {
  if (!isObject(manifest)) throw new Error('The DSH profile manifest must be a JSON object.');
  let changed = false;

  const dependencies = childObject(manifest, 'dependencies', 'dependencies');
  const dependencySpec = fileDependencySpec(profileDir, sourceDir);
  if (hasOwn(dependencies, PACKAGE_NAME)) {
    const existingSpec = String(dependencies[PACKAGE_NAME]);
    if (!existingSpec.startsWith('file:') && !existingSpec.startsWith('link:')) {
      throw new Error(
        `The DSH profile already installs '${PACKAGE_NAME}' from '${existingSpec}'. ` +
          'Refusing to overwrite that installation; remove it from DSH Plugins first, then rerun this installer.',
      );
    }
    let existingTarget;
    try {
      existingTarget = resolveLocalSpec(existingSpec, profileDir);
    } catch (error) {
      throw new Error(`Existing local dependency spec '${existingSpec}' for ${PACKAGE_NAME} is invalid: ${error.message}`);
    }
    if (normalizeForCompare(existingTarget) !== normalizeForCompare(trimDirectory(path.resolve(sourceDir)))) {
      throw new Error(
        `The DSH profile already installs ${PACKAGE_NAME} from '${existingSpec}' (${existingTarget}), not from ` +
          `'${trimDirectory(path.resolve(sourceDir))}'. Refusing to overwrite an installation from another location; ` +
          'remove it from DSH Plugins first, then rerun this installer.',
      );
    }
    if (existingSpec !== dependencySpec) {
      dependencies[PACKAGE_NAME] = dependencySpec;
      changed = true;
    }
  } else {
    dependencies[PACKAGE_NAME] = dependencySpec;
    changed = true;
  }

  const dsh = childObject(manifest, 'dsh', 'dsh');
  const profile = childObject(dsh, 'profile', 'dsh.profile');
  if (!hasOwn(profile, 'bundles') || profile.bundles === null) {
    profile.bundles = [];
  } else if (!Array.isArray(profile.bundles)) {
    throw new Error('The DSH profile field "dsh.profile.bundles" must be an array.');
  }
  if (!profile.bundles.includes(BUNDLE_NAME)) {
    profile.bundles.push(BUNDLE_NAME);
    changed = true;
  }

  return { changed, manifest };
}

function planUninstallManifest(manifest) {
  if (!isObject(manifest)) throw new Error('The DSH profile manifest must be a JSON object.');
  let changed = false;
  let leftNonLocal = false;

  if (hasOwn(manifest, 'dependencies')) {
    const dependencies = manifest.dependencies;
    if (!isObject(dependencies)) throw new Error('The DSH profile field "dependencies" must be an object.');
    if (hasOwn(dependencies, PACKAGE_NAME)) {
      const spec = String(dependencies[PACKAGE_NAME]);
      if (spec.startsWith('file:') || spec.startsWith('link:')) {
        delete dependencies[PACKAGE_NAME];
        changed = true;
      } else {
        leftNonLocal = true;
      }
    }
  }

  if (hasOwn(manifest, 'dsh')) {
    const dsh = manifest.dsh;
    if (!isObject(dsh)) throw new Error('The DSH profile field "dsh" must be an object.');
    if (hasOwn(dsh, 'profile')) {
      const profile = dsh.profile;
      if (!isObject(profile)) throw new Error('The DSH profile field "dsh.profile" must be an object.');
      if (hasOwn(profile, 'bundles')) {
        const bundles = profile.bundles;
        if (!Array.isArray(bundles)) throw new Error('The DSH profile field "dsh.profile.bundles" must be an array.');
        if (!leftNonLocal && bundles.includes(BUNDLE_NAME)) {
          profile.bundles = bundles.filter((entry) => entry !== BUNDLE_NAME);
          changed = true;
        }
      }
    }
  }

  return { changed, manifest, leftNonLocal };
}

function planPatch(existing, uninstall) {
  const withoutBlock = existing.replace(MANAGED_BLOCK, '');
  const hadBlock = withoutBlock !== existing;
  const hasUnmanagedRow = UNMANAGED_ROW.test(withoutBlock);
  if (!uninstall && hasUnmanagedRow) {
    throw new Error(
      'cordis.patch.yml contains an unmanaged "dsh-bridge" row. Remove or review it manually; nothing was changed.',
    );
  }
  if (!hadBlock) return { changed: false, text: existing, hasUnmanagedRow };

  const newline = existing.includes('\r\n') ? '\r\n' : existing.includes('\n') ? '\n' : (process.platform === 'win32' ? '\r\n' : '\n');
  const base = withoutBlock.trimEnd();
  let hasRow = false;
  for (const line of base.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (trimmed.length > 0 && !trimmed.startsWith('#')) {
      hasRow = true;
      break;
    }
  }
  let newText;
  if (hasRow) newText = base + newline;
  else if (base.length > 0) newText = base + newline + '[]' + newline;
  else newText = '[]' + newline;
  return { changed: true, text: newText, hasUnmanagedRow };
}

function writeIfChanged(outputDir, name, text) {
  fs.writeFileSync(path.join(outputDir, name), text, 'utf8');
}

function parseArgs(argv) {
  const command = argv[0];
  const options = {};
  for (let index = 1; index < argv.length; index += 2) {
    const key = argv[index];
    const value = argv[index + 1];
    if (!key || !key.startsWith('--') || value === undefined) {
      throw new Error(`Invalid arguments near "${key ?? ''}".`);
    }
    options[key.slice(2)] = value;
  }
  return { command, options };
}

function main() {
  const { command, options } = parseArgs(process.argv.slice(2));
  const profileDir = options.profile;
  const outputDir = options.output;
  if (!['plan-install', 'plan-uninstall'].includes(command)) {
    throw new Error('Expected command "plan-install" or "plan-uninstall".');
  }
  if (!profileDir || !outputDir) throw new Error('Both --profile and --output are required.');
  fs.mkdirSync(outputDir, { recursive: true });

  const manifestPath = path.join(profileDir, 'package.json');
  const patchPath = path.join(profileDir, 'cordis.patch.yml');
  const hasManifest = fs.existsSync(manifestPath);
  if (command === 'plan-install') {
    if (!options.source) throw new Error('--source is required for plan-install.');
    if (!hasManifest) throw new Error(`The DSH profile package.json is missing at ${profileDir}.`);
    const manifest = readJson(manifestPath, 'the DSH profile package.json');
    const plan = planInstallManifest(manifest, profileDir, options.source);
    if (plan.changed) writeIfChanged(outputDir, 'manifest.json', JSON.stringify(plan.manifest, null, 2) + '\n');
  } else if (hasManifest) {
    const manifest = readJson(manifestPath, 'the DSH profile package.json');
    const plan = planUninstallManifest(manifest);
    if (plan.changed) writeIfChanged(outputDir, 'manifest.json', JSON.stringify(plan.manifest, null, 2) + '\n');
    writeIfChanged(outputDir, 'left-nonlocal', plan.leftNonLocal ? '1\n' : '0\n');
  } else {
    writeIfChanged(outputDir, 'left-nonlocal', '0\n');
  }

  if (fs.existsSync(patchPath)) {
    const existing = fs.readFileSync(patchPath, 'utf8');
    const plan = planPatch(existing, command === 'plan-uninstall');
    if (plan.changed) writeIfChanged(outputDir, 'cordis.patch.yml', plan.text);
    writeIfChanged(outputDir, 'unmanaged-row', plan.hasUnmanagedRow ? '1\n' : '0\n');
  } else {
    writeIfChanged(outputDir, 'unmanaged-row', '0\n');
  }
}

try {
  main();
} catch (error) {
  console.error(`dsh-bridge: ${error instanceof Error ? error.message : String(error)}`);
  process.exit(1);
}
