#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROFILE_HELPER="$SCRIPT_DIR/lib/dsh-bridge-profile.mjs"

PROFILE_DIR="${HOME}/.dsh/profiles/desktop"
DSH_HOME="${HOME}/.dsh"
ANTIGRAVITY_PLUGINS_DIR="${HOME}/.gemini/config/plugins"
REMOVE_CONFIG=0

plan_dir=""
backup_dir=""
applying=0
manifest_applied=0
patch_applied=0
had_patch=0
left_nonlocal=0

usage() {
    cat <<'EOF'
Usage: scripts/uninstall.sh [options]

Remove dsh-bridge from a local DeepSeek Harness profile and the Antigravity
plugin directory. Only this plugin's own registrations and owned directories
are removed. Credential files are never read or modified.

Options:
  --profile-dir PATH                DSH profile directory (default: ~/.dsh/profiles/desktop)
  --dsh-home PATH                   DSH home directory (default: ~/.dsh)
  --antigravity-plugins-dir PATH    Antigravity plugins directory (default: ~/.gemini/config/plugins)
  --remove-config                   Also delete commander-bridge.json (the bridge Token file)
  -h, --help                        Show this help
EOF
}

step() {
    printf '==> %s\n' "$1"
}

warn() {
    printf 'dsh-bridge uninstall: warning: %s\n' "$1" >&2
}

die() {
    printf 'dsh-bridge uninstall: %s\n' "$1" >&2
    exit 1
}

cleanup() {
    if [ -n "$plan_dir" ] && [ -e "$plan_dir" ]; then rm -rf "$plan_dir"; fi
}

rollback() {
    set +e
    printf 'dsh-bridge uninstall: uninstall failed while updating the profile; attempting to restore the previous files.\n' >&2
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
}

on_exit() {
    local status=$?
    trap - EXIT
    set +e
    if [ "$status" -ne 0 ] && [ "$applying" -eq 1 ] && [ -n "$backup_dir" ]; then
        rollback
        printf 'dsh-bridge uninstall: backup is at %s\n' "$backup_dir" >&2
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
        --remove-config)
            REMOVE_CONFIG=1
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

json_name() {
    node -e 'const fs = require("node:fs"); const raw = fs.readFileSync(process.argv[1], "utf8").replace(/^\uFEFF/, ""); const manifest = JSON.parse(raw); process.stdout.write(String(manifest.name ?? ""));' "$1"
}

mkdir -p "$DSH_HOME" || die "cannot create DSH home directory: $DSH_HOME"
DSH_HOME="$(cd "$DSH_HOME" && pwd)"

changed=0
failed=0
profile_exists=0
if [ -d "$PROFILE_DIR" ]; then
    profile_exists=1
    PROFILE_DIR="$(cd "$PROFILE_DIR" && pwd)"
    PROFILE_MANIFEST="$PROFILE_DIR/package.json"
    PATCH_PATH="$PROFILE_DIR/cordis.patch.yml"
    had_patch=0
    if [ -f "$PATCH_PATH" ]; then had_patch=1; fi

    plan_dir="$(mktemp -d "$PROFILE_DIR/.dsh-bridge-plan-XXXXXX")"
    if ! node "$PROFILE_HELPER" plan-uninstall --profile "$PROFILE_DIR" --output "$plan_dir"; then
        die "profile manifest validation failed; nothing was changed"
    fi

    if [ -f "$plan_dir/left-nonlocal" ] && [ "$(cat "$plan_dir/left-nonlocal")" = "1" ]; then
        left_nonlocal=1
        warn 'The DSH profile records dsh-plugin-commander-bridge from a non-local dependency. Leaving its dependency entry, bundle selection, and package directory untouched; remove it from DSH Plugins if desired.'
    fi
    if [ -f "$plan_dir/unmanaged-row" ] && [ "$(cat "$plan_dir/unmanaged-row")" = "1" ]; then
        warn 'cordis.patch.yml has an unmanaged "dsh-bridge" row; it was left untouched. Review it manually.'
    fi

    manifest_changed=0
    patch_changed=0
    if [ -f "$plan_dir/manifest.json" ]; then manifest_changed=1; fi
    if [ -f "$plan_dir/cordis.patch.yml" ]; then patch_changed=1; fi

    if [ "$manifest_changed" -eq 1 ] || [ "$patch_changed" -eq 1 ]; then
        stamp="$(date +%Y%m%d-%H%M%S)"
        backup_dir="$DSH_HOME/backups/dsh-bridge/uninstall-$stamp"
        suffix=1
        while [ -e "$backup_dir" ]; do
            backup_dir="$DSH_HOME/backups/dsh-bridge/uninstall-$stamp-$suffix"
            suffix=$((suffix + 1))
        done
        mkdir -p "$backup_dir"
        if [ "$manifest_changed" -eq 1 ]; then cp "$PROFILE_MANIFEST" "$backup_dir/package.json"; fi
        if [ "$patch_changed" -eq 1 ]; then cp "$PATCH_PATH" "$backup_dir/cordis.patch.yml"; fi

        applying=1
        if [ "$manifest_changed" -eq 1 ]; then
            step "Removing dsh-bridge registration from $PROFILE_MANIFEST"
            mv -f "$plan_dir/manifest.json" "$PROFILE_MANIFEST"
            manifest_applied=1
        fi
        if [ "$patch_changed" -eq 1 ]; then
            step "Removing dsh-bridge managed block from $PATCH_PATH"
            mv -f "$plan_dir/cordis.patch.yml" "$PATCH_PATH"
            patch_applied=1
        fi
        applying=0
        changed=1
    fi

    dsh_target="$PROFILE_DIR/node_modules/dsh-plugin-commander-bridge"
    if [ -e "$dsh_target" ] && [ "$left_nonlocal" -eq 1 ]; then
        printf 'Leaving %s because the DSH profile owns this package from a non-local dependency.\n' "$dsh_target"
    elif [ -e "$dsh_target" ]; then
        if [ ! -f "$dsh_target/package.json" ]; then
            warn "Leaving $dsh_target untouched because it has no package.json."
        elif ! name="$(json_name "$dsh_target/package.json")"; then
            warn "Leaving $dsh_target untouched because its package.json cannot be parsed."
        elif [ "$name" = "dsh-plugin-commander-bridge" ]; then
            step "Removing $dsh_target"
            if rm -rf "$dsh_target"; then changed=1; else warn "could not remove $dsh_target"; failed=1; fi
        else
            warn "Leaving $dsh_target untouched because it belongs to '$name'."
        fi
    fi
else
    warn "DeepSeek Harness profile not found: $PROFILE_DIR (skipping profile cleanup)."
fi

if [ -d "$ANTIGRAVITY_PLUGINS_DIR" ]; then
    agy_target="$ANTIGRAVITY_PLUGINS_DIR/dsh-bridge"
    if [ -e "$agy_target" ]; then
        if [ ! -f "$agy_target/plugin.json" ]; then
            warn "Leaving $agy_target untouched because it has no plugin.json."
        elif ! name="$(json_name "$agy_target/plugin.json")"; then
            warn "Leaving $agy_target untouched because its plugin.json cannot be parsed."
        elif [ "$name" = "dsh-bridge" ]; then
            step "Removing $agy_target"
            if rm -rf "$agy_target"; then changed=1; else warn "could not remove $agy_target"; failed=1; fi
        else
            warn "Leaving $agy_target untouched because it belongs to '$name'."
        fi
    fi
else
    printf 'No Antigravity plugins directory at %s; skipping plugin cleanup.\n' "$ANTIGRAVITY_PLUGINS_DIR"
fi

config_path="$DSH_HOME/commander-bridge.json"
if [ "$REMOVE_CONFIG" -eq 1 ]; then
    if [ -f "$config_path" ]; then
        step "Removing bridge config $config_path"
        rm -f "$config_path"
        changed=1
    else
        printf 'No bridge config at %s.\n' "$config_path"
    fi
else
    printf 'Bridge config kept: %s (use --remove-config to delete it).\n' "$config_path"
fi

printf '\n'
if [ "$changed" -eq 1 ]; then
    printf 'dsh-bridge uninstalled.\n'
else
    printf 'Nothing to uninstall (dsh-bridge was not present).\n'
fi
if [ -n "$backup_dir" ]; then
    printf '  Profile backup: %s\n' "$backup_dir"
fi
printf 'Other plugins, dependency entries, bundle selections, cordis.patch.yml rows, and credential files were left untouched.\n'
printf 'Restart DeepSeek Harness / reload Antigravity to drop the MCP tools and loopback listener.\n'
if [ "$failed" -eq 1 ]; then
    die "some plugin directories could not be removed; see the warnings above."
fi
