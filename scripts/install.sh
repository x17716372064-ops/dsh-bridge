#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DSH_SOURCE="$REPO_ROOT/packages/dsh-plugin-commander-bridge"
AGY_SOURCE="$REPO_ROOT/packages/antigravity-plugin-dsh-bridge"
PROFILE_HELPER="$SCRIPT_DIR/lib/dsh-bridge-profile.mjs"

PROFILE_DIR="${HOME}/.dsh/profiles/desktop"
DSH_HOME="${HOME}/.dsh"
ANTIGRAVITY_PLUGINS_DIR="${HOME}/.gemini/config/plugins"
SKIP_BUILD=0

plan_dir=""
backup_dir=""
dsh_stage=""
agy_stage=""
applying=0
manifest_applied=0
patch_applied=0
had_patch=0
had_dsh_target=0
had_agy_target=0

usage() {
    cat <<'EOF'
Usage: scripts/install.sh [options]

Install or hot-update dsh-bridge in a local DeepSeek Harness profile and the
Antigravity plugin directory.

Options:
  --profile-dir PATH                DSH profile directory (default: ~/.dsh/profiles/desktop)
  --dsh-home PATH                   DSH home directory (default: ~/.dsh)
  --antigravity-plugins-dir PATH    Antigravity plugins directory (default: ~/.gemini/config/plugins)
  --skip-build                      Skip npm install/build; requires lib/index.js to exist
  -h, --help                        Show this help

Existing plugin directories are updated in place. Credential files are never
read or modified.
EOF
}

step() {
    printf '==> %s\n' "$1"
}

warn() {
    printf 'dsh-bridge install: warning: %s\n' "$1" >&2
}

die() {
    printf 'dsh-bridge install: %s\n' "$1" >&2
    exit 1
}

cleanup() {
    if [ -n "$plan_dir" ] && [ -e "$plan_dir" ]; then rm -rf "$plan_dir"; fi
    if [ -n "$dsh_stage" ] && [ -e "$dsh_stage" ]; then rm -rf "$dsh_stage"; fi
    if [ -n "$agy_stage" ] && [ -e "$agy_stage" ]; then rm -rf "$agy_stage"; fi
}

sync_dir() {
    local src="$1"
    local dst="$2"
    local rel
    if [ ! -d "$src" ]; then
        printf 'dsh-bridge install: staged plugin payload not found: %s\n' "$src" >&2
        return 1
    fi
    if [ -f "$dst" ]; then
        printf 'dsh-bridge install: plugin destination is a file, not a directory: %s\n' "$dst" >&2
        return 1
    fi
    mkdir -p "$dst"

    while IFS= read -r rel; do
        mkdir -p "$dst/$rel"
    done < <(cd "$src" && find . -mindepth 1 -type d -print)

    while IFS= read -r rel; do
        rel="${rel#./}"
        mkdir -p "$dst/$(dirname "$rel")"
        cp -f "$src/$rel" "$dst/$rel"
    done < <(cd "$src" && find . -type f -print)

    while IFS= read -r rel; do
        rel="${rel#./}"
        if [ ! -f "$src/$rel" ]; then
            rm -f "$dst/$rel"
        fi
    done < <(cd "$dst" && find . -type f -print)

    while IFS= read -r rel; do
        rel="${rel#./}"
        if [ ! -d "$src/$rel" ]; then
            rmdir "$dst/$rel" 2>/dev/null || true
        fi
    done < <(cd "$dst" && find . -mindepth 1 -depth -type d -print)
}

rollback() {
    set +e
    printf 'dsh-bridge install: install failed; attempting to restore the previous profile and plugin directories.\n' >&2
    if [ "$manifest_applied" -eq 1 ] && [ -f "$backup_dir/package.json" ]; then
        cp "$backup_dir/package.json" "$PROFILE_MANIFEST" || warn "could not restore $PROFILE_MANIFEST"
    fi
    if [ "$patch_applied" -eq 1 ]; then
        if [ "$had_patch" -eq 1 ]; then
            cp "$backup_dir/cordis.patch.yml" "$PATCH_PATH" || warn "could not restore $PATCH_PATH"
        else
            rm -f "$PATCH_PATH"
        fi
    fi
    if [ "$had_dsh_target" -eq 1 ]; then
        sync_dir "$backup_dir/dsh-plugin-commander-bridge" "$dsh_target" || warn "could not restore $dsh_target"
    elif [ -e "$dsh_target" ]; then
        rm -rf "$dsh_target"
    fi
    if [ "$had_agy_target" -eq 1 ]; then
        sync_dir "$backup_dir/antigravity-plugin-dsh-bridge" "$agy_target" || warn "could not restore $agy_target"
    elif [ -e "$agy_target" ]; then
        rm -rf "$agy_target"
    fi
}

on_exit() {
    local status=$?
    trap - EXIT
    set +e
    if [ "$status" -ne 0 ] && [ "$applying" -eq 1 ] && [ -n "$backup_dir" ]; then
        rollback
        printf 'dsh-bridge install: backup is at %s\n' "$backup_dir" >&2
    fi
    cleanup
    exit "$status"
}

trap on_exit EXIT

while [ "$#" -gt 0 ]; do
    case "$1" in
        --profile-dir)
            [ "$#" -ge 2 ] || die "--profile-dir requires a value"
            PROFILE_DIR="$2"
            shift 2
            ;;
        --dsh-home)
            [ "$#" -ge 2 ] || die "--dsh-home requires a value"
            DSH_HOME="$2"
            shift 2
            ;;
        --antigravity-plugins-dir)
            [ "$#" -ge 2 ] || die "--antigravity-plugins-dir requires a value"
            ANTIGRAVITY_PLUGINS_DIR="$2"
            shift 2
            ;;
        --skip-build)
            SKIP_BUILD=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "unknown option: $1 (use --help)"
            ;;
    esac
done

command -v node >/dev/null 2>&1 || die "node was not found on PATH. Install Node.js 22+ and retry."
[ -f "$PROFILE_HELPER" ] || die "shared profile helper not found: $PROFILE_HELPER"
[ -d "$PROFILE_DIR" ] || die "DeepSeek Harness profile directory not found: $PROFILE_DIR"
[ -f "$PROFILE_DIR/package.json" ] || die "Not a DeepSeek Harness profile (package.json missing): $PROFILE_DIR"
PROFILE_DIR="$(cd "$PROFILE_DIR" && pwd)"

json_name() {
    node -e 'const fs = require("node:fs"); const raw = fs.readFileSync(process.argv[1], "utf8").replace(/^\uFEFF/, ""); const manifest = JSON.parse(raw); process.stdout.write(String(manifest.name ?? ""));' "$1"
}

assert_owned_dsh_target() {
    local target="$1"
    local name
    if [ ! -e "$target" ]; then return 0; fi
    if [ ! -f "$target/package.json" ]; then
        die "Existing $target has no package.json. Refusing to overwrite something this script does not own."
    fi
    if ! name="$(json_name "$target/package.json")"; then
        die "Cannot parse the existing DSH plugin package.json at $target/package.json"
    fi
    if [ "$name" != "dsh-plugin-commander-bridge" ]; then
        die "Existing $target belongs to '$name', not dsh-plugin-commander-bridge. Refusing to overwrite it."
    fi
}

assert_owned_agy_target() {
    local target="$1"
    local name
    if [ ! -e "$target" ]; then return 0; fi
    if [ ! -f "$target/plugin.json" ]; then
        die "Existing $target has no plugin.json. Refusing to overwrite something this script does not own."
    fi
    if ! name="$(json_name "$target/plugin.json")"; then
        die "Cannot parse the existing Antigravity plugin manifest at $target/plugin.json"
    fi
    if [ "$name" != "dsh-bridge" ]; then
        die "Existing $target belongs to '$name', not dsh-bridge. Refusing to overwrite it."
    fi
}

copy_dsh_payload() {
    local dest="$1"
    cp "$DSH_SOURCE/package.json" "$dest/package.json"
    cp "$DSH_SOURCE/cordis.patch.yml" "$dest/cordis.patch.yml"
    cp -R "$DSH_SOURCE/lib" "$dest/lib"
    cp -R "$DSH_SOURCE/client" "$dest/client"
    cp -R "$DSH_SOURCE/locale" "$dest/locale"
    cp -R "$DSH_SOURCE/assets" "$dest/assets"
    if [ -f "$DSH_SOURCE/README.md" ]; then cp "$DSH_SOURCE/README.md" "$dest/README.md"; fi
}

copy_agy_payload() {
    local dest="$1"
    local file
    cp "$AGY_SOURCE/plugin.json" "$dest/plugin.json"
    cp "$AGY_SOURCE/mcp_config.json" "$dest/mcp_config.json"
    cp -R "$AGY_SOURCE/skills" "$dest/skills"
    if [ -d "$AGY_SOURCE/rules" ]; then cp -R "$AGY_SOURCE/rules" "$dest/rules"; fi
    mkdir -p "$dest/server"
    for file in "$AGY_SOURCE"/server/*.py; do
        if [ -f "$file" ]; then cp "$file" "$dest/server/"; fi
    done
    [ -f "$dest/server/mcp_server.py" ] || die "The Antigravity server/mcp_server.py payload is missing."
    if [ -f "$AGY_SOURCE/README.md" ]; then cp "$AGY_SOURCE/README.md" "$dest/README.md"; fi
}

[ -f "$DSH_SOURCE/package.json" ] || die "DSH plugin source not found: $DSH_SOURCE"
for required in cordis.patch.yml client/index.js locale/en.json locale/zh.json assets/icon.svg; do
    [ -f "$DSH_SOURCE/$required" ] || die "DSH plugin source is missing required payload: $required"
done
[ -f "$AGY_SOURCE/server/mcp_server.py" ] || die "Antigravity plugin source not found: $AGY_SOURCE"
[ -f "$AGY_SOURCE/skills/dsh-bridge/references/model-profiles.md" ] || die "Antigravity skill reference payload is missing: skills/dsh-bridge/references/model-profiles.md"
for required in rules/dsh-bridge-commander.md skills/dsh-bridge/references/task-and-code-quality.md skills/dsh-bridge/references/repo-hygiene.md skills/dsh-bridge/references/autopilot.md server/hygiene_check.py server/quality_check.py server/bridge_cli.py server/autopilot_state.py; do
    [ -f "$AGY_SOURCE/$required" ] || die "Antigravity plugin source is missing required payload: $required"
done

if [ "$SKIP_BUILD" -eq 0 ]; then
    command -v npm >/dev/null 2>&1 || die "npm was not found on PATH. Install Node.js 22+ (and npm), or run with --skip-build after building the DSH package."
    if [ ! -f "$DSH_SOURCE/node_modules/typescript/bin/tsc" ]; then
        step "Installing plugin build dependencies with npm install"
        if ! (cd "$DSH_SOURCE" && npm install --no-audit --no-fund); then
            die "npm install failed"
        fi
    fi
    step "Building $DSH_SOURCE"
    if ! (cd "$DSH_SOURCE" && npm run build --silent); then
        die "npm run build failed"
    fi
fi

[ -f "$DSH_SOURCE/lib/index.js" ] || die "Build output is missing: $DSH_SOURCE/lib/index.js. Run npm run build first."

mkdir -p "$DSH_HOME" "$ANTIGRAVITY_PLUGINS_DIR"
DSH_HOME="$(cd "$DSH_HOME" && pwd)"
ANTIGRAVITY_PLUGINS_DIR="$(cd "$ANTIGRAVITY_PLUGINS_DIR" && pwd)"
PROFILE_MANIFEST="$PROFILE_DIR/package.json"
PATCH_PATH="$PROFILE_DIR/cordis.patch.yml"
dsh_target="$PROFILE_DIR/node_modules/dsh-plugin-commander-bridge"
agy_target="$ANTIGRAVITY_PLUGINS_DIR/dsh-bridge"

assert_owned_dsh_target "$dsh_target"
assert_owned_agy_target "$agy_target"

plan_dir="$(mktemp -d "$PROFILE_DIR/.dsh-bridge-plan-XXXXXX")"
if ! node "$PROFILE_HELPER" plan-install --profile "$PROFILE_DIR" --source "$DSH_SOURCE" --output "$plan_dir"; then
    die "profile manifest or patch validation failed; nothing was changed"
fi

if [ -f "$PATCH_PATH" ]; then had_patch=1; fi

stamp="$(date +%Y%m%d-%H%M%S)"
backup_root="$DSH_HOME/backups/dsh-bridge"
backup_dir="$backup_root/$stamp"
suffix=1
while [ -e "$backup_dir" ]; do
    backup_dir="$backup_root/$stamp-$suffix"
    suffix=$((suffix + 1))
done
mkdir -p "$backup_dir"
if [ "$had_patch" -eq 1 ]; then cp "$PATCH_PATH" "$backup_dir/cordis.patch.yml"; fi
cp "$PROFILE_MANIFEST" "$backup_dir/package.json"
if [ -d "$dsh_target" ]; then
    had_dsh_target=1
    cp -R "$dsh_target" "$backup_dir/dsh-plugin-commander-bridge"
fi
if [ -d "$agy_target" ]; then
    had_agy_target=1
    cp -R "$agy_target" "$backup_dir/antigravity-plugin-dsh-bridge"
fi
step "Backup written to $backup_dir"

mkdir -p "$PROFILE_DIR/node_modules"
dsh_stage="$(mktemp -d "$PROFILE_DIR/node_modules/.dsh-bridge-staging-XXXXXX")"
copy_dsh_payload "$dsh_stage"
agy_stage="$(mktemp -d "$ANTIGRAVITY_PLUGINS_DIR/.dsh-bridge-staging-XXXXXX")"
copy_agy_payload "$agy_stage"

applying=1
if [ -f "$plan_dir/manifest.json" ]; then
    step "Registering the DSH bundle in $PROFILE_MANIFEST"
    mv -f "$plan_dir/manifest.json" "$PROFILE_MANIFEST"
    manifest_applied=1
fi
if [ -f "$plan_dir/cordis.patch.yml" ]; then
    step "Removing the legacy dsh-bridge block from $PATCH_PATH"
    mv -f "$plan_dir/cordis.patch.yml" "$PATCH_PATH"
    patch_applied=1
fi

# Update in place: keep the directories themselves and mirror the staged files.
sync_dir "$dsh_stage" "$dsh_target"
sync_dir "$agy_stage" "$agy_target"
applying=0

printf '\ndsh-bridge installed.\n'
printf '  DSH profile:          %s\n' "$PROFILE_DIR"
printf '  DSH plugin package:   %s\n' "$dsh_target"
printf '  DSH bundle:           dsh-plugin-commander-bridge (profile dependency + bundle selection)\n'
printf '  Antigravity plugin:   %s\n' "$agy_target"
printf '  Backup:               %s\n\n' "$backup_dir"
printf 'Next steps:\n'
printf '  1. Restart DeepSeek Harness (or reload the desktop profile). The plugin appears in Plugins -> Installed and starts enabled.\n'
printf '  2. Reload Antigravity / its MCP configuration. The plugin exposes the dsh_* tools.\n'
printf '  3. The DSH plugin creates %s/commander-bridge.json on first start; never share its token.\n' "$DSH_HOME"
printf '  4. Check GET /health on 127.0.0.1:17890 with the generated token, or call dsh_health from Antigravity.\n'
printf 'No credential file was read or modified by this installer.\n'
