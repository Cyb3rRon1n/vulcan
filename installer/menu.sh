#!/usr/bin/env bash
#
# Vulcan's whiptail-driven installer front end - a real bash+whiptail
# Main Menu, DockSTARTer-style, replacing the old Python/Textual TUI
# (see CLAUDE.md/ROADMAP.md for why). Every choice gathered here is
# handed to the `vulcan` CLI, which already has a full
# --non-interactive --yes flag surface for every command - no
# detection, generation, or validation logic is duplicated here, only
# dialog plumbing and argv-building.
#
# Entry point: `vulcan` with no flags (installer/cli.py's main()
# execs this script instead of importing installer.tui). Can also be
# run directly for development: ./installer/menu.sh

set -uo pipefail

VULCAN_BIN="${VULCAN_BIN:-vulcan}"
BACKTITLE="Vulcan - Media Stack Forge"

# --- Theme ---------------------------------------------------------
#
# whiptail/newt only supports a fixed set of named colors (no
# arbitrary hex). Vulcan brand: red window background, black-on-red
# border, white text on black for labels/entries/listboxes, yellow
# for focused states.
export NEWT_COLORS='
root=white,black
border=black,red
window=white,red
shadow=black,black
title=yellow,red
button=white,red
actbutton=black,yellow
checkbox=black,red
actcheckbox=black,yellow
entry=black,red
label=black,red
listbox=black,red
actlistbox=black,yellow
sellistbox=black,red
actsellistbox=black,yellow
textbox=black,red
acttextbox=black,red
helpline=white,black
roottext=white,black
emptyscale=,black
fullscale=,red
disabledentry=gray,red
compactbutton=white,red
'

# whiptail defaults to "compact" Yes/No/OK/Cancel buttons - plain
# "<Yes>"/"<No>" text with no focused-state color of their own (there's
# no actcompactbutton in newt's colorset list, only actbutton/actcheckbox/
# actlistbox/etc. for other widgets) - so no matter what button/actbutton
# above are set to, Tab/arrow-key focus between Yes and No was never
# visible. --fullbuttons renders real boxed buttons that DO use
# button/actbutton, restoring a visible focus indicator.
#
# Only define this if nothing already has - tests/test_menu.bats
# exports its own `whiptail` mock function (real dialogs can't run
# without a terminal) to intercept every call in this script; an
# unconditional definition here would silently override that mock
# with the real binary instead, and every test relying on the mock's
# recorded output would break. Confirmed live: it did, until this
# guard was added.
if ! declare -F whiptail >/dev/null; then
    whiptail() {
        # Clear the real terminal first. Over SSH, leftover state from
        # the previous command (a Rich live panel's final frame, a
        # slow `vulcan detect`, a half-flushed escape sequence) can
        # swallow newt's initial paint, so the dialog is "open" but
        # invisible until a keypress forces a redraw. A clean screen
        # right before every dialog removes that class of stall.
        command tput clear >/dev/tty 2>/dev/null || true
        command whiptail --fullbuttons "$@"
    }
fi

# --- Auto-sizing helpers ---------------------------------------------
#
# Every dialog uses terminal-relative dimensions instead of hardcoded
# values, so the UI fills the available screen space at any terminal
# size. _dlg_rows / _dlg_cols return the usable dialog height/width
# (80% of terminal, clamped to sane minimums). _dlg_menu_items returns
# the visible-items count for --menu/--checklist/--radiolist (60% of
# terminal rows, minimum 5).

_dlg_rows() {
    local total
    total=$(tput lines 2>/dev/null || echo 24)
    local rows=$(( total * 60 / 100 ))
    [ "$rows" -lt 10 ] && rows=10
    echo "$rows"
}

_dlg_cols() {
    # 72% (was 60%) so the longest --menu item descriptions fit inside
    # the box instead of bleeding past the right border.
    local total
    total=$(tput cols 2>/dev/null || echo 80)
    local cols=$(( total * 72 / 100 ))
    [ "$cols" -lt 60 ] && cols=60
    echo "$cols"
}

_dlg_menu_items() {
    # The --menu/--checklist/--radiolist list-height. It must leave room
    # inside the DLG_ROWS-tall box for the title bar, top/bottom border,
    # the (1-3 line) message and the button row - otherwise whiptail
    # draws the list starting over the top border (no visible title) and
    # on a short terminal bails out entirely, so a menu selection just
    # bounces back with nothing drawn. Sized against DLG_ROWS, not raw
    # terminal height, for exactly that reason.
    local total rows items
    total=$(tput lines 2>/dev/null || echo 24)
    rows=$(( total * 60 / 100 ))
    [ "$rows" -lt 10 ] && rows=10
    items=$(( rows - 9 ))
    [ "$items" -lt 3 ] && items=3
    echo "$items"
}

# Compute once at startup, use everywhere
DLG_ROWS=$(_dlg_rows)
DLG_COLS=$(_dlg_cols)
DLG_ITEMS=$(_dlg_menu_items)

# --- Structured logging (Security Onion pattern) --------------------
#
# Every setup step is logged to $SETUP_LOG with timestamps and levels.
# In interactive mode the log is silent; on failure it's shown to the user.

SETUP_LOG="${SETUP_LOG:-/tmp/vulcan-setup.log}"

log() {
    local msg="$1" level="${2:-INFO}"
    local now
    now=$(date +"%Y-%m-%dT%H:%M:%S%z")
    echo "$now | $level | $msg" >> "$SETUP_LOG" 2>&1
}

log_info()  { log "$1" "INFO"; }
log_error() { log "$1" "ERROR"; }

# Writes a section header to the log (visible in the log file, not on screen).
log_title() {
    echo -e "\n-----------------------------\n $1\n-----------------------------\n" >> "$SETUP_LOG" 2>&1
}

# --- Small helpers ---------------------------------------------------

# Reads real detected state into the current shell as plain vars
# (CPU_CORES_LOGICAL, RECOMMENDED_TIER, PREVIOUS_TIER, ...) - see
# `vulcan detect --help` / installer/cli.py's detect_shell() for the
# full field list. Called fresh every time the Main Menu redraws, so
# it always reflects real current state (e.g. right after a stack was
# just generated or torn down).
refresh_detect() {
    eval "$("$VULCAN_BIN" detect)"
    # Load .env if it exists so config checks have access to env vars
    if [ -f "stack/.env" ]; then
        # shellcheck disable=SC1090
        source "stack/.env"
    fi
}

# whiptail --yesno confirm, then run the given command with real,
# live terminal output (not captured into a msgbox - a `docker pull`
# or full stack generation can be long and verbose, and truncating or
# buffering it would hide real progress/errors). Returns the command's
# own exit status; returns 130 if the user declined the confirm.
confirm_and_run() {
    local title="$1" confirm_text="$2"
    shift 2

    if ! whiptail --backtitle "$BACKTITLE" --title "$title" \
        --yesno "$confirm_text" "$DLG_ROWS" "$DLG_COLS"; then
        return 130
    fi

    clear
    echo "=== $title ==="
    echo

    # `local status` must be declared *before* running "$@", not after
    # - `local` is itself a real command with its own exit status, so
    # a bare `local status` (no assignment) run right after "$@" would
    # overwrite $? with `local`'s own exit code before `status=$?` ever
    # sees the real one. Found live, the hard way: CI's bats suite
    # caught this exact regression from an earlier, well-intentioned
    # but wrong shellcheck-SC2155 fix (splitting `local status=$?`
    # this way without also reordering it) - status silently read 0
    # for every failed command, "Done." printed even on real failures.
    local status
    # VULCAN_PROGRESS=1 turns on the CLI's Rich live progress panel
    # (installer/panel.py) - every menu action keeps its real, live
    # install/docker output on screen inside a progress panel instead
    # of dumping raw subprocess spew. Only set for this one command,
    # not exported into the menu loop itself.
    VULCAN_PROGRESS=1 "$@"
    status=$?

    echo
    if [ "$status" -eq 0 ]; then
        echo "✓ Done."
    else
        echo "✗ Failed (exit $status) - see output above."
        echo "  Tip: Check 'cd stack && docker compose logs <service>' for details."
    fi

    # Guided Setup's own success path flows straight into the Setup
    # Complete screen (see guided_setup) rather than pausing here first -
    # every other menu action still waits for a real keypress before the
    # screen clears.
    if [ "$status" -ne 0 ] || [ -z "${SKIP_RETURN_PROMPT:-}" ]; then
        read -rp "Press Enter to return to the menu..." _dummy
    fi

    return "$status"
}

# --- Media assistant -----------------------------------------------------
#
# Front end for `vulcan media scan` / `vulcan media import` - the engine
# (installer/media/) does everything; this only asks for the folder and
# confirms each step. One fixed plan path so scan and import always agree.
media_flow() {
    local source plan="stack/media-plans/menu-latest.json" import_desc="The source stays untouched."
    local -a import_args=("$plan")

    source=$(whiptail --backtitle "$BACKTITLE" --title "Media assistant" \
        --inputbox "Folder or drive with your existing movies and shows.\n\nIt is only read - nothing on it is changed." \
        "$DLG_ROWS" "$DLG_COLS" "" 3>&1 1>&2 2>&3) || return 0
    [ -n "$source" ] || return 0

    confirm_and_run "Scan media" \
        "Scan $source and write an import plan?\n\nNothing is copied yet - you'll see a summary first." \
        "$VULCAN_BIN" media scan "$source" --plan "$plan" || return 0

    if whiptail --backtitle "$BACKTITLE" --title "Media assistant" \
        --yesno "Delete the originals after each verified copy? (No = copy and keep the originals)" \
        "$DLG_ROWS" "$DLG_COLS" --defaultno; then
        import_args+=(--move)
        import_desc="The source is deleted file by file, only after each copy is verified."
    fi

    confirm_and_run "Import media" \
        "Copy the planned files into your library and register them with Sonarr/Radarr?\n\n$import_desc Duplicates, files already in the library and unrecognised files are skipped." \
        "$VULCAN_BIN" media import "${import_args[@]}" || return 0
}

# --- Main Menu -------------------------------------------------------
#
# Every item is always shown, DockSTARTer-style, rather than hidden or
# disabled when not yet applicable (e.g. no stack exists yet) - the
# underlying `vulcan` command already has its own real "no stack
# found" check and error message (installer/cli.py's update()/pull()/
# uninstall()/etc.), so re-implementing that gate here would just
# duplicate logic that already exists and is already tested. Selecting
# an inapplicable item still gives the user a clear, real answer -
# arguably more informative than a silently disabled button.
# --- Sub-menus -----------------------------------------------------------

menu_install() {
    while true; do
        refresh_detect
        local choice
        choice=$(whiptail --backtitle "$BACKTITLE" --title "Install" \
            --menu "Choose install type:" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
            "complete"      "Complete Setup (recommended) → storage → guided → configure → start" \
            "guided"        "Guided Setup → detect hardware, generate stack (no start)" \
            "storage"       "Media Storage Setup → provision blank drives as RAID/media volume" \
            "back"          "Back to main menu" \
            3>&1 1>&2 2>&3) || return 0
        case "$choice" in
            complete) complete_setup_flow ;;
            guided)   guided_setup ;;
            storage)  storage_setup_flow ;;
            back)     return ;;
        esac
    done
}

menu_configure() {
    while true; do
        refresh_detect
        local choice
        choice=$(whiptail --backtitle "$BACKTITLE" --title "Configure" \
            --menu "Configure services:" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
            "services"    "Configure Services → VPN, Tailscale, Cloudflare, Traefik, Authelia, etc." \
            "credentials" "Configure Credentials → VPN, domain, tunnel token, passwords" \
            "storage"     "Reconfigure Media Storage → change RAID, mount point, drives" \
            "reset-storage" "Reset Media Storage → unmount and wipe the media volume" \
            "back"        "Back to main menu" \
            3>&1 1>&2 2>&3) || return 0
        case "$choice" in
            services) configure_services_flow ;;
            credentials) "$VULCAN_BIN" configure; read -rp "Press Enter to return to the menu..." _ ;;
            storage)  storage_setup_flow ;;
            reset-storage) storage_teardown_flow ;;
            back)     return ;;
        esac
    done
}

menu_stack() {
    while true; do
        refresh_detect
        local choice
        choice=$(whiptail --backtitle "$BACKTITLE" --title "Stack" \
            --menu "Stack operations:" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
            "start"       "Start Stack → start an already-generated stack" \
            "status"      "Stack Status → show running/healthy/failed containers" \
            "update"      "Update Stack → pull latest images, recreate containers" \
            "pull"        "Pull Images → prep for offline start later" \
            "backup"      "Backup Stack → archive config/compose/env to backups/" \
            "restore"     "Restore Stack → from most recent backup" \
            "back"        "Back to main menu" \
            3>&1 1>&2 2>&3) || return 0
        case "$choice" in
            start)   confirm_and_run "Start Stack" "This will start stack/docker-compose.yml, reassigning any port already in use." "$VULCAN_BIN" start ;;
            status)  stack_status_flow ;;
            update)  confirm_and_run "Update Stack" "This will pull the latest images and recreate containers for stack/docker-compose.yml." "$VULCAN_BIN" update --non-interactive --yes ;;
            pull)    confirm_and_run "Pull Images" "This will pull images for stack/docker-compose.yml without starting anything." "$VULCAN_BIN" pull ;;
            backup)  confirm_and_run "Backup Stack" "This will archive stack/config/ and the compose/env files to backups/." "$VULCAN_BIN" backup ;;
            restore) restore_stack_flow ;;
            back)    return ;;
        esac
    done
}

menu_system() {
    while true; do
        refresh_detect
        local choice
        choice=$(whiptail --backtitle "$BACKTITLE" --title "System" \
            --menu "System operations:" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
            "update"      "Update Vulcan → fast-forward this checkout" \
            "uninstall"   "Uninstall Stack → stop and delete stack/ entirely" \
            "back"        "Back to main menu" \
            3>&1 1>&2 2>&3) || return 0
        case "$choice" in
            update)     confirm_and_run "Update Vulcan" "This will fast-forward this Vulcan checkout to the latest origin/main." "$VULCAN_BIN" update-self --non-interactive --yes ;;
            uninstall)  uninstall_flow ;;
            back)       return ;;
        esac
    done
}

# --- Main Menu -----------------------------------------------------------

main_menu() {
    while true; do
        refresh_detect

        local choice
        choice=$(whiptail --backtitle "$BACKTITLE" --title "Vulcan" \
            --menu "Main Menu:" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
            "install"     "Install → Complete, Guided, Storage" \
            "configure"   "Configure → Services, Storage" \
            "stack"       "Stack → Start, Status, Update, Pull, Backup, Restore" \
            "media"       "Media → Scan & import existing movies and shows" \
            "system"      "System → Update, Uninstall" \
            "exit"        "Exit" \
            3>&1 1>&2 2>&3) || { clear; return 0; }

        case "$choice" in
            install)    menu_install ;;
            configure)  menu_configure ;;
            stack)      menu_stack ;;
            media)      media_flow ;;
            system)     menu_system ;;
            exit)       clear; return 0 ;;
        esac
    done
}

# --- Media Storage Setup ------------------------------------------------
#
# The whiptail front end for `vulcan storage apply`: detects the real
# blank, unprotected devices (`vulcan detect`'s BLANK_STORAGE_DEVICES,
# computed by installer/storage.py's list_blank_unprotected_devices()),
# lets the user pick which ones to provision, and hands the resulting
# argv to the exact same `vulcan storage apply --non-interactive --yes`
# command the CLI's own plain path would build - all the real safety
# gates (plan errors, non-blank refusal without --confirm-wipe, etc.)
# live in the CLI/engine, not re-implemented in bash.
storage_setup_flow() {

    refresh_detect

    if [ -z "$ALL_UNPROTECTED_DEVICES" ]; then
        whiptail --backtitle "$BACKTITLE" --title "Media Storage Setup" \
            --msgbox "No unprotected storage devices found. All drives appear to be in use by the system (/ or /boot)." "$DLG_ROWS" "$DLG_COLS"
        return 0
    fi

    local default_mount_point="/mnt/media"

    MEDIA_MOUNT_POINT=$(whiptail --backtitle "$BACKTITLE" --title "Media Storage Setup" \
        --inputbox "Mount point for the media storage volume" "$DLG_ROWS" "$DLG_COLS" "$default_mount_point" \
        3>&1 1>&2 2>&3) || return 0
    [ -z "$MEDIA_MOUNT_POINT" ] && return 0

# Get detailed info for all unprotected devices using lsblk
    local -a device_paths
    IFS=',' read -r -a device_paths <<< "$ALL_UNPROTECTED_DEVICES"

    # Build lsblk query for these specific devices to get size, fstype, mountpoint, model, serial
    local lsblk_paths
    lsblk_paths=$(IFS=,; echo "${device_paths[*]}")

    local lsblk_output
    lsblk_output=$(lsblk -J -o "NAME,PATH,SIZE,FSTYPE,MOUNTPOINT,MODEL,SERIAL" "$lsblk_paths" 2>/dev/null || echo '{"blockdevices":[]}')

    # Parse JSON to build checklist with device info
    local -a checklist_args=()
    local -a blank_devices=()
    local device
    for device in "${device_paths[@]}"; do
        # Extract info from lsblk JSON using grep/sed
        local size fstype mountpoint model serial
        size=$(echo "$lsblk_output" | grep -o "\"path\":\"$device\"[^}]*\"size\":\"[^\"]*" | sed 's/.*"size":"\([^"]*\)".*/\1/')
        fstype=$(echo "$lsblk_output" | grep -o "\"path\":\"$device\"[^}]*\"fstype\":\"[^\"]*" | sed 's/.*"fstype":"\([^"]*\)".*/\1/')
        mountpoint=$(echo "$lsblk_output" | grep -o "\"path\":\"$device\"[^}]*\"mountpoint\":\"[^\"]*" | sed 's/.*"mountpoint":"\([^"]*\)".*/\1/')
        model=$(echo "$lsblk_output" | grep -o "\"path\":\"$device\"[^}]*\"model\":\"[^\"]*" | sed 's/.*"model":"\([^"]*\)".*/\1/')
        serial=$(echo "$lsblk_output" | grep -o "\"path\":\"$device\"[^}]*\"serial\":\"[^\"]*" | sed 's/.*"serial":"\([^"]*\)".*/\1/')

        local desc
        if [ -z "$fstype" ] && [ -z "$mountpoint" ]; then
            desc="blank - $size"
        elif [ -n "$mountpoint" ]; then
            desc="mounted at $mountpoint ($fstype) - $size"
        else
            desc="$fstype - $size"
        fi

        if [ -n "$model" ] && [ "$model" != "null" ]; then
            desc="$desc - $model"
        fi
        if [ -n "$serial" ] && [ "$serial" != "null" ]; then
            desc="$desc (SN: $serial)"
        fi

        # Track blank devices (pre-selected) vs drives with data (not pre-selected)
        if [ -z "$fstype" ] && [ -z "$mountpoint" ]; then
            blank_devices+=("$device")
            default_on="ON"
        else
            default_on="OFF"
        fi

        checklist_args+=( "$device" "$desc" "$default_on" )
    done

    CHOSEN_DEVICES=$(whiptail --backtitle "$BACKTITLE" --title "Media Storage Setup" \
        --checklist "Select drive(s) to provision as media storage (blank drives pre-selected; selecting others will WIPE them):" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
        "${checklist_args[@]}" \
        3>&1 1>&2 2>&3) || return 0

    # Same safe-eval idiom as the Optional Services checklist above:
    # whiptail's own --checklist output is properly double-quoted
    # space-separated tags, so eval is the standard idiom here too.
    # shellcheck disable=SC2034,SC2154
    eval "CHOSEN_DEVICE_LIST=($CHOSEN_DEVICES)"

    if [ "${#CHOSEN_DEVICE_LIST[@]}" -eq 0 ]; then
        return 0
    fi

    local devices_csv
    devices_csv=$(IFS=,; echo "${CHOSEN_DEVICE_LIST[*]}")

    local device_count="${#CHOSEN_DEVICE_LIST[@]}"
    local raid_level=""
    local level_summary=""

    # Determine if --confirm-wipe is needed: any chosen device NOT in blank_devices list
    local need_confirm_wipe=false
    local blank_set=" ${blank_devices[*]} "
    for device in "${CHOSEN_DEVICE_LIST[@]}"; do
        if [[ "$blank_set" != *" $device "* ]]; then
            need_confirm_wipe=true
            break
        fi
    done

    if [ "$device_count" -ge 4 ]; then

        RAID_LEVEL=$(whiptail --backtitle "$BACKTITLE" --title "Media Storage Setup" \
            --radiolist "Choose a RAID level for these $device_count devices:" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
            "0"  "RAID0 - striping, $device_count of $device_count drives usable, NO redundancy (max capacity, any drive fails = data loss)" "OFF" \
            "5"  "RAID5 - ~$((device_count - 1)) of $device_count drives usable, survives 1 drive failure (recommended)" "ON" \
            "6"  "RAID6 - ~$((device_count - 2)) of $device_count drives usable, survives 2 drive failures" "OFF" \
            "10" "RAID10 - ~$((device_count / 2)) of $device_count drives usable, survives 1 drive per pair" "OFF" \
            3>&1 1>&2 2>&3) || return 0

        raid_level="$RAID_LEVEL"
        level_summary="mdadm RAID$RAID_LEVEL"
    elif [ "$device_count" -eq 3 ]; then

        RAID_LEVEL=$(whiptail --backtitle "$BACKTITLE" --title "Media Storage Setup" \
            --radiolist "Choose a RAID level for these $device_count devices:" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
            "0"  "RAID0 - striping, 3 of 3 drives usable, NO redundancy (max capacity, any drive fails = data loss)" "OFF" \
            "5"  "RAID5 - ~2 of 3 drives usable, survives 1 drive failure (recommended)" "ON" \
            3>&1 1>&2 2>&3) || return 0

        raid_level="$RAID_LEVEL"
        level_summary="mdadm RAID$RAID_LEVEL"
    elif [ "$device_count" -eq 2 ]; then

        RAID_LEVEL=$(whiptail --backtitle "$BACKTITLE" --title "Media Storage Setup" \
            --radiolist "Choose a RAID level for these $device_count devices:" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
            "0"  "RAID0 - striping, 2 of 2 drives usable, NO redundancy (max capacity, any drive fails = data loss)" "OFF" \
            "1"  "RAID1 - mirror, 1 of 2 drives usable, survives 1 drive failure (recommended)" "ON" \
            3>&1 1>&2 2>&3) || return 0

        raid_level="$RAID_LEVEL"
        level_summary="mdadm RAID$RAID_LEVEL"
    else
        level_summary="a single ext4 volume"
    fi

    local raid_flag=()
    [ -n "$raid_level" ] && raid_flag=(--raid-level "$raid_level")

    # Check if any selected drive has existing filesystem/partition (needs --confirm-wipe)
    local need_confirm_wipe=false
    for device in "${CHOSEN_DEVICE_LIST[@]}"; do
        local fstype mountpoint
        fstype=$(echo "$lsblk_output" | grep -o "\"path\":\"$device\"[^}]*\"fstype\":\"[^\"]*" | sed 's/.*"fstype":"\([^"]*\)".*/\1/')
        mountpoint=$(echo "$lsblk_output" | grep -o "\"path\":\"$device\"[^}]*\"mountpoint\":\"[^\"]*" | sed 's/.*"mountpoint":"\([^"]*\)".*/\1/')
        if [ -n "$fstype" ] || [ -n "$mountpoint" ]; then
            need_confirm_wipe=true
            break
        fi
    done

    local wipe_flag=()
    [ "$need_confirm_wipe" = true ] && wipe_flag=(--confirm-wipe)

    confirm_and_run "Media Storage Setup" \
        "This will provision $devices_csv into a single volume mounted at $MEDIA_MOUNT_POINT as $level_summary. Continue?" \
        "$VULCAN_BIN" storage apply --devices "$devices_csv" --mount-point "$MEDIA_MOUNT_POINT" --non-interactive --yes "${raid_flag[@]}" "${wipe_flag[@]}"
}

# --- Complete Setup (Visual Checklist Flow) --------------------------------------
#
# Visual checklist flow: SETUP → PLAN → BUILD → CONFIGURE → START
# Shows progress as checklist, grays out completed steps
complete_setup_flow() {
    log_title "Complete Setup"
    log_info "Starting complete linear setup flow"

    # Track completed phases
    local phase_names=("SETUP (storage, tools)" "PLAN (tier, services)" "BUILD (generate stack)" "CONFIGURE (vpn, domain, etc.)" "START (launch stack)")

    # Helper: show progress checklist
    show_checklist() {
        local current_phase=$1  # 0-based index of current phase
        local -a checklist_items=()
        for i in "${!phase_names[@]}"; do
            local status=" "
            local prefix="  "
            if [ "$i" -lt "$current_phase" ]; then
                status="✓"
                prefix="✓ "
            elif [ "$i" -eq "$current_phase" ]; then
                status="▶"
                prefix="▶ "
            else
                status=" "
                prefix="  "
            fi
            checklist_items+=("phase$i" "${prefix}${phase_names[i]}" "OFF")
        done

        # Use whiptail checklist as visual progress (read-only display)
        whiptail --backtitle "$BACKTITLE" --title "Complete Setup Progress" \
            --checklist "Setup Progress (▶ = current, ✓ = done)" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
            "${checklist_items[@]}" \
            3>&1 1>&2 2>&3 >/dev/null || true
    }

    log_title "Complete Setup"
    log_info "Starting complete linear setup flow"

    # ============================================================
    # PHASE 0: SETUP - Storage & Tools
    # ============================================================
    show_checklist 1

    # Phase 0: Storage setup (if blank devices available)
    refresh_detect
    if [ -n "$ALL_UNPROTECTED_DEVICES" ]; then
        if whiptail --backtitle "$BACKTITLE" --title "SETUP: Media Storage" --yesno \
            "Vulcan detected unprotected drives that can be provisioned as a media storage volume (RAID if 2+ drives).\n\nSet up media storage now? This will:\n  - Let you choose which drives to use\n  - Configure RAID level (RAID0/1/5/6/10)\n  - Create filesystem and mount at /mnt/media\n\nChoose No to skip and use an existing path instead." "$DLG_ROWS" "$DLG_COLS"; then
            log_title "SETUP: Media Storage"
            storage_setup_flow
            log_info "Storage setup completed"
        else
            log_info "User skipped media storage setup"
        fi
    else
        log_info "No unprotected drives detected, skipping storage setup"
    fi

    # Check/install Python if needed (handled by installer script)
    log_info "System tools check completed"

    # ============================================================
    # PHASE 1: PLAN - System Detection & Tier Selection
    # ============================================================
    show_checklist 2

    log_title "PLAN: System Detection & Tier"
    refresh_detect
    log_info "CPU: ${CPU_CORES_LOGICAL:-0} logical cores, RAM: ${RAM_TOTAL_GB:-0}GB, Disk free: ${DISK_FREE_GB:-0}GB"
    log_info "Docker: installed=$DOCKER_INSTALLED running=$DOCKER_RUNNING compose=$DOCKER_COMPOSE_V2"
    log_info "Recommended tier: ${RECOMMENDED_TIER:-none}"

    # Docker readiness is Phase 0's job (`./install` runs
    # `vulcan preflight --fix` before this menu launches).

    # Phase 2: Guided Setup (PLAN - tier, services, media path) - NO START
    log_title "PLAN: Guided Stack Configuration"
    guided_setup_no_start
    local guided_rc=$?

    if [ $guided_rc -ne 0 ]; then
        log_error "Guided setup failed or was cancelled (exit $guided_rc)"
        if whiptail --backtitle "$BACKTITLE" --title "Setup Incomplete" --yesno \
            "Guided setup was cancelled or failed. Storage may have been provisioned.\n\nReturn to main menu to retry or clean up?" "$DLG_ROWS" "$DLG_COLS"; then
            return 1
        fi
        return 1
    fi

    # ============================================================
    # PHASE 2: BUILD - Stack Generated (already done by guided_setup_no_start)
    # ============================================================
    show_checklist 3

    log_title "BUILD: Stack Generated"
    log_info "Stack configuration written to stack/docker-compose.yml"

    # ============================================================
    # PHASE 3: CONFIGURE - Services needing credentials
    # ============================================================
    show_checklist 4

    log_title "CONFIGURE: Service Credentials"

    # Phase 6: fill in credentials the enabled services still need -
    # `vulcan configure` reads stack/.env and prompts only for what's
    # actually missing (same call guided_setup uses).
    "$VULCAN_BIN" configure || true

    # ============================================================
    # PHASE 4: START - Launch Stack
    # ============================================================
    show_checklist 5

    log_title "START: Launch Stack"
    if whiptail --backtitle "$BACKTITLE" --title "START: Launch Stack" --yesno \
        "Stack is configured. Start it now?\n\nThis will pull images and start all enabled services." "$DLG_ROWS" "$DLG_COLS"; then
        confirm_and_run "START: Launch Stack" \
            "This will start stack/docker-compose.yml, reassigning any port already in use." \
            "$VULCAN_BIN" start
    fi

    # Final checklist - all done
    show_checklist 5

    log_info "Complete Setup finished"
}

# --- Stack Status -------------------------------------------------------
#
# Shows real-time container status with health checks.
stack_status_flow() {

    refresh_detect

    if [ ! -f "stack/docker-compose.yml" ]; then
        whiptail --backtitle "$BACKTITLE" --title "Stack Status" \
            --msgbox "No stack found. Run Guided Setup or Complete Setup first." "$DLG_ROWS" "$DLG_COLS"
        return 0
    fi

    local compose_file="stack/docker-compose.yml"

    # Get container status using docker compose ps --format json
    local status_output
    status_output=$(docker compose -f "$compose_file" ps --format json 2>/dev/null || echo "")

    if [ -z "$status_output" ]; then
        whiptail --backtitle "$BACKTITLE" --title "Stack Status" \
            --msgbox "No containers found for this stack. Run 'Start Stack' to begin." "$DLG_ROWS" "$DLG_COLS"
        return 0
    fi

    # Parse JSON output and build status table
    local -a status_lines=()
    while IFS= read -r line; do
        [ -z "$line" ] && continue
        local name status health ports
        name=$(echo "$line" | jq -r '.Name // .Service // "unknown"')
        status=$(echo "$line" | jq -r '.State // "unknown"')
        health=$(echo "$line" | jq -r '.Health // "none"')
        ports=$(echo "$line" | jq -r '.Publishers // [] | map(.URL) | join(", ")')

        local status_icon
        case "$status" in
            running)
                if [ "$health" = "healthy" ]; then
                    status_icon="✓"
                elif [ "$health" = "unhealthy" ]; then
                    status_icon="✗"
                elif [ "$health" = "starting" ]; then
                    status_icon="⟳"
                else
                    status_icon="●"
                fi
                ;;
            exited|dead) status_icon="✗" ;;
            created) status_icon="○" ;;
            restarting) status_icon="⟳" ;;
            *) status_icon="?" ;;
        esac

        local health_display=""
        [ "$health" != "none" ] && [ "$health" != "null" ] && health_display=" ($health)"

        local port_display=""
        [ -n "$ports" ] && [ "$ports" != "null" ] && [ "$ports" != "[]" ] && port_display=" → $ports"

        status_lines+=("$status_icon $name$health_display$port_display")
    done <<< "$status_output"

    if [ ${#status_lines[@]} -eq 0 ]; then
        whiptail --backtitle "$BACKTITLE" --title "Stack Status" \
            --msgbox "No containers found." "$DLG_ROWS" "$DLG_COLS"
        return 0
    fi

    # Build scrollable msgbox content
    local msg="Stack Status (from docker compose ps):\n\n"
    for line in "${status_lines[@]}"; do
        msg+="$line\n"
    done
    msg+="\nLegend: ✓ healthy ● running ⟳ starting/restarting ✗ failed/unhealthy ○ created\n\n"
    msg+="Tip: Run 'cd stack && docker compose logs <service>' for details."

    whiptail --backtitle "$BACKTITLE" --title "Stack Status" \
        --msgbox "$msg" "$DLG_ROWS" "$DLG_COLS" --scrolltext
}

# --- Media Storage Teardown ------------------------------------------
#
# The whiptail front end for `vulcan storage teardown`: reverses
# whatever Media Storage Setup provisioned at $STORAGE_MOUNT. Two real
# confirmation steps, not one - a typed mount-point match (equal to
# Media Storage Setup's own typed-device-list bar) followed by a final
# yesno via confirm_and_run - deliberately a stronger bar than Media
# Storage Setup's single yesno, since a teardown is destructive by
# definition (Media Storage Setup's own bar only gets that strict when
# a target device already has data). All the real safety gates
# (protected-device refusal, etc.) live in the CLI/engine, not
# re-implemented here.
storage_teardown_flow() {

    refresh_detect

    if [ -z "$STORAGE_MOUNT" ]; then
        whiptail --backtitle "$BACKTITLE" --title "Reset Media Storage" \
            --msgbox "Nothing is currently provisioned - there's nothing to tear down." "$DLG_ROWS" "$DLG_COLS"
        return 0
    fi

    TYPED_MOUNT=$(whiptail --backtitle "$BACKTITLE" --title "Reset Media Storage" \
        --inputbox "This permanently unmounts and wipes every filesystem/RAID signature on the storage at $STORAGE_MOUNT - there is no undo.\n\nType the mount point to confirm:" \
        "$DLG_ROWS" "$DLG_COLS" \
        3>&1 1>&2 2>&3) || return 0

    if [ "$TYPED_MOUNT" != "$STORAGE_MOUNT" ]; then
        whiptail --backtitle "$BACKTITLE" --title "Reset Media Storage" \
            --msgbox "Confirmation didn't match - nothing was executed." "$DLG_ROWS" "$DLG_COLS"
        return 0
    fi

    confirm_and_run "Reset Media Storage" \
        "Final confirmation: tear down the storage mounted at $STORAGE_MOUNT?" \
        "$VULCAN_BIN" storage teardown --mount-point "$STORAGE_MOUNT" --non-interactive --yes --confirm-wipe
}

# --- Configure Services -----------------------------------------------
#
# Post-install walkthrough for services that need extra configuration
# (VPN credentials, tunnel tokens, domain setup, etc.). Runs after the
# stack is generated and started, so the user can fill in .env values
# and restart affected services.
configure_services_flow() {

    while true; do
        refresh_detect

        if [ ! -f "stack/docker-compose.yml" ]; then
            whiptail --backtitle "$BACKTITLE" --title "Configure Services" \
                --msgbox "No stack found. Run Guided Setup first." "$DLG_ROWS" "$DLG_COLS"
            return 0
        fi

        # Load current .env to see what's already set
        local env_file="stack/.env"
        if [ -f "$env_file" ]; then
            # shellcheck disable=SC1090
            source "$env_file"
        fi

        # Check which services needing config are enabled
        local -a config_items=()

        # gluetun - needs VPN credentials
        if grep -q "gluetun" stack/docker-compose.yml; then
            local status="NOT CONFIGURED"
            # .env ships these as the literal "changeme" - only real once both are replaced
            [ "${VPN_SERVICE_PROVIDER:-changeme}" != "changeme" ] \
                && { [ "${WIREGUARD_PRIVATE_KEY:-changeme}" != "changeme" ] || [ -n "${OPENVPN_USER:-}" ]; } \
                && status="CONFIGURED"
            config_items+=("gluetun" "Gluetun VPN - $status (needs VPN provider credentials)")
        fi

        # cloudflared - needs a real TUNNEL_TOKEN in stack/.env (the var
        # name templates/env.j2 actually writes - not CLOUDFLARE_TUNNEL_TOKEN)
        if grep -q "cloudflared" stack/docker-compose.yml; then
            local status="NOT CONFIGURED"
            [ -n "${TUNNEL_TOKEN:-}" ] && [ "${TUNNEL_TOKEN:-}" != "changeme" ] && status="CONFIGURED"
            config_items+=("cloudflared" "Cloudflare Tunnel - $status (needs tunnel token from Cloudflare Zero Trust)")
        fi

        # tailscale - needs a real TS_AUTHKEY in stack/.env (the var name
        # templates/env.j2 actually writes - not TAILSCALE_AUTHKEY)
        if grep -q "tailscale" stack/docker-compose.yml; then
            local status="NOT CONFIGURED"
            [ -n "${TS_AUTHKEY:-}" ] && [ "${TS_AUTHKEY:-}" != "changeme" ] && status="CONFIGURED"
            config_items+=("tailscale" "Tailscale - $status (needs auth key from Tailscale admin console)")
        fi

        # traefik - domain is baked in at build time (`vulcan build --domain`),
        # not an .env value; here we just remind about the DNS + cert steps.
        if grep -q "traefik" stack/docker-compose.yml; then
            local status="NO DOMAIN"
            [ -n "${PREVIOUS_DOMAIN:-}" ] && status="DOMAIN: $PREVIOUS_DOMAIN"
            config_items+=("traefik" "Traefik - $status (needs DNS records pointing to this host)")
        fi

        # authelia - needs admin user (done in guided setup)
        if grep -q "authelia" stack/docker-compose.yml; then
            local status="CONFIGURED"
            [ ! -f "stack/config/authelia/users_database.yml" ] && status="NOT CONFIGURED"
            config_items+=("authelia" "Authelia SSO - $status (admin user created during setup)")
        fi

        # pihole - PIHOLE_WEBPASSWORD in stack/.env (the var name
        # templates/env.j2 actually writes - not PIHOLE_PASSWORD). Vulcan
        # pre-generates a random one, so this is really "change it if you want".
        if grep -q "pihole" stack/docker-compose.yml; then
            local status="AUTO-GENERATED"
            [ -z "${PIHOLE_WEBPASSWORD:-}" ] && status="NOT SET"
            config_items+=("pihole" "Pi-hole - $status (web admin password)")
        fi

        if [ ${#config_items[@]} -eq 0 ]; then
            whiptail --backtitle "$BACKTITLE" --title "Configure Services" \
                --msgbox "No configurable services found in the current stack." "$DLG_ROWS" "$DLG_COLS"
            return 0
        fi

        # Build menu
        local -a menu_items=()
        for ((i=0; i<${#config_items[@]}; i+=2)); do
            menu_items+=("${config_items[i]}" "${config_items[i+1]}")
        done
        menu_items+=("refresh" "⟳ Refresh Status - re-check all services")
        menu_items+=("done" "Done - return to main menu")

        local choice
        choice=$(whiptail --backtitle "$BACKTITLE" --title "Configure Services" \
            --menu "Select a service to configure (shows CONFIGURED/NOT CONFIGURED):" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
            "${config_items[@]}" \
            3>&1 1>&2 2>&3) || return 0

        [ "$choice" = "done" ] && break

        if [ "$choice" = "refresh" ]; then
            continue  # Loop will re-run with fresh .env
        fi

        case "$choice" in
            gluetun)
                if ! prompt_edit_then_restart "gluetun" \
                    "Gluetun VPN Setup" \
                    $'Gluetun needs your VPN provider credentials in stack/.env:\n\n1. Edit stack/.env and set:\n   VPN_SERVICE_PROVIDER=<your_provider> (e.g. protonvpn, mullvad, nordvpn)\n   VPN_TYPE=wireguard (or openvpn)\n\nFor WireGuard:\n   WIREGUARD_PRIVATE_KEY=<from provider>\n   WIREGUARD_ADDRESSES=<from provider>\n\nFor OpenVPN:\n   OPENVPN_USER=<username>\n   OPENVPN_PASSWORD=<password>\n\nFull provider list: https://github.com/qdm12/gluetun-wiki/tree/main/setup/providers\n\nAfter editing .env: cd stack && docker compose up -d gluetun'; then
                    continue
                fi
                ;;
            cloudflared)
                if ! prompt_edit_then_restart "cloudflared" \
                    "Cloudflare Tunnel Setup" \
                    $'Cloudflare Tunnel needs a tunnel token from the Cloudflare\nZero Trust dashboard (https://one.dash.cloudflare.com):\n\n1. Networks > Tunnels > Create a tunnel > "Cloudflared"\n2. On the "Install and run a connector" step, Docker tab:\n   copy just the token (the long "ey..." string in the\n   run command, not the whole command)\n3. Edit stack/.env and set:\n   TUNNEL_TOKEN=<your_token>\n4. Back in the tunnel, add a Public Hostname:\n   Subdomain "*", your domain, Service http://traefik:8081\n   (Traefik then routes each subdomain as normal.)'; then
                    continue
                fi
                ;;
            tailscale)
                if ! prompt_edit_then_restart "tailscale" \
                    "Tailscale Setup" \
                    $'Tailscale needs an auth key:\n\n1. Go to https://login.tailscale.com/admin/settings/keys\n2. Generate an auth key (reusable + pre-authorized is\n   easiest; ephemeral is fine too)\n3. Edit stack/.env and set:\n   TS_AUTHKEY=<your_auth_key>\n\nOnce connected, every host-published port in this stack\n(Jellyfin, Radarr, ...) is reachable at this host\'s\nTailscale address from any device on your tailnet - no\nper-service setup.'; then
                    continue
                fi
                ;;
            traefik)
                whiptail --backtitle "$BACKTITLE" --title "Traefik Domain Setup" --msgbox \
                    $'The routing domain is set when the stack is built, not in\nstack/.env. To change it, re-run Install > Guided Setup (or\n`vulcan build --domain <domain>`) and regenerate.\n\nWhat you still do yourself, outside Vulcan:\n\n1. DNS: point a wildcard record at this host -\n   *.<your-domain>  ->  this host\'s IP\n   (A record for a LAN/Tailscale IP, or use Cloudflare\n   Tunnel instead of opening ports - see that entry.)\n\n2. Real certificates (optional): if you built with\n   Cloudflare DNS, set these in stack/.env, then\n   restart traefik:\n   CF_DNS_API_TOKEN=<scoped token, Zone:DNS:Edit>\n   CLOUDFLARE_ACME_EMAIL=<your email>\n   Otherwise Traefik serves its own self-signed cert.' \
                    "$DLG_ROWS" "$DLG_COLS"
                ;;
            authelia)
                whiptail --backtitle "$BACKTITLE" --title "Authelia SSO Setup" --msgbox \
                    "Authelia was configured during Guided Setup:\n\
- Admin user: check stack/config/authelia/users_database.yml\n\
- Password was hashed during setup\n\n\
To add users: edit stack/config/authelia/users_database.yml\n\
and run: cd stack && docker compose restart authelia\n\n\
Access: https://authelia.${PREVIOUS_DOMAIN:-yourdomain.com}" \
                    "$DLG_ROWS" "$DLG_COLS"
                ;;
            pihole)
                if ! prompt_edit_then_restart "pihole" \
                    "Pi-hole Setup" \
                    $'Vulcan already generated a random Pi-hole admin password\n(PIHOLE_WEBPASSWORD in stack/.env). To set your own:\n\n1. Edit stack/.env and change:\n   PIHOLE_WEBPASSWORD=<your_admin_password>\n\nLog in at http://<this-host>/admin with that password.'; then
                    continue
                fi
                ;;
        esac
    done
}

# Helper: Show instructions, then offer to restart service after user edits .env
prompt_edit_then_restart() {
    local service="$1"
    local title="$2"
    local instructions="$3"

    while true; do
        whiptail --backtitle "$BACKTITLE" --title "$title" --msgbox \
            "$instructions"$'\n\n'"After editing .env, choose an option below:" "$DLG_ROWS" "$DLG_COLS"

        local action
        action=$(whiptail --backtitle "$BACKTITLE" --title "$title" \
            --menu "What would you like to do?" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
            "edit" "I've edited .env - restart $service now" \
            "recheck" "⟳ Re-check status (reload .env)" \
            "back" "Return to service menu" \
            3>&1 1>&2 2>&3) || return 1

        case "$action" in
            edit)
                # Reload .env and restart the service
                if [ -f "stack/.env" ]; then
                    # shellcheck disable=SC1090
                    source "stack/.env"
                fi
                # from inside stack/ so Compose also loads docker-compose.override.yml -
                # `-f docker-compose.yml` alone would recreate $service without the user's overrides
                if (cd stack && docker compose up -d "$service") 2>/dev/null; then
                    whiptail --backtitle "$BACKTITLE" --title "$title" --msgbox \
                        "$service restarted successfully."$'\n\n'"Re-checking status..." "$DLG_ROWS" "$DLG_COLS"
                else
                    whiptail --backtitle "$BACKTITLE" --title "$title - Error" --msgbox \
                        "Failed to restart $service. Check logs:"$'\n'"  cd stack && docker compose logs $service" "$DLG_ROWS" "$DLG_COLS"
                fi
                ;;
            recheck)
                continue  # Loop will re-check status
                ;;
            back)
                return 1
                ;;
        esac
    done

    return 0
}

# --- Restore --------------------------------------------------------
#
# The one maintenance item with a real second decision baked into the
# CLI itself (`vulcan restore --start/--no-start`) - mirrors
# RestoreScreen's own two-step shape, just via one extra yesno instead
# of a second screen.
restore_stack_flow() {

    local start_flag="--no-start"

    if whiptail --backtitle "$BACKTITLE" --title "Restore Stack" \
        --yesno "Start the restored stack immediately after restoring?" "$DLG_ROWS" "$DLG_COLS"; then
        start_flag="--start"
    fi

    confirm_and_run "Restore Stack" \
        "This will restore config/, docker-compose.yml, and .env in stack/ from the most recent backup, overwriting what's there now." \
        "$VULCAN_BIN" restore --non-interactive --yes "$start_flag"
}

# --- Uninstall -------------------------------------------------------

uninstall_flow() {

    local purge_flags=()
    local prune_flags=()

    if whiptail --backtitle "$BACKTITLE" --title "Uninstall Stack" \
        --yesno "Also delete backups/ and exports/? (default: No - leave your backup archives in place)" "$DLG_ROWS" "$DLG_COLS" --defaultno; then
        purge_flags=(--purge-artifacts)
    fi

    if whiptail --backtitle "$BACKTITLE" --title "Uninstall Stack" \
        --yesno "Also run 'docker system prune -a' afterward? Reclaims disk space, but affects the whole Docker host, not just vulcan's containers. (default: No)" "$DLG_ROWS" "$DLG_COLS" --defaultno; then
        prune_flags=(--prune-docker)
    fi

    confirm_and_run "Uninstall Stack" \
        "This will stop the running stack (if any) and permanently delete stack/ (containers, network, and all app config/data). Your media library is always left untouched." \
        "$VULCAN_BIN" uninstall --non-interactive --yes "${purge_flags[@]}" "${prune_flags[@]}"
}

# --- Guided Setup (No Start) ------------------------------------------
#
# Same as guided_setup but stops before starting the stack.
# Used by Complete Setup linear flow.
guided_setup_no_start() {

    # --- Welcome screen (Security Onion pattern) ---
    if ! whiptail --backtitle "$BACKTITLE" --title "Welcome" --yesno \
        "\n\n\n\nWelcome to the Vulcan Setup!\n\nVulcan will detect your hardware and recommend the best\nconfiguration for a self-hosted media stack.\n\nSetup uses keyboard navigation:\n  Arrow keys to move around\n  Enter to select\n  Tab to switch between buttons\n\nWould you like to continue?" "$DLG_ROWS" "$DLG_COLS"; then
        return 0
    fi
    log_title "Starting Guided Setup"
    log_info "User entered guided setup"

    # --- Phase 0: Media storage provisioning (optional) ---
    refresh_detect

    if [ -n "$ALL_UNPROTECTED_DEVICES" ]; then
        log_title "Phase 0: Media Storage Setup"
        storage_setup_flow
    fi

    log_title "Phase 1: System Detection"
    refresh_detect
    log_info "CPU: ${CPU_CORES_LOGICAL:-0} logical cores, RAM: ${RAM_TOTAL_GB:-0}GB, Disk free: ${DISK_FREE_GB:-0}GB"
    log_info "Docker: installed=$DOCKER_INSTALLED running=$DOCKER_RUNNING compose=$DOCKER_COMPOSE_V2"
    log_info "Recommended tier: ${RECOMMENDED_TIER:-none}"

    # Docker readiness is Phase 0's job now (`./install` runs
    # `vulcan preflight --fix` before this menu ever launches), so no
    # Docker-not-ready warning here.

    log_title "Phase 2: Configuration"

    local default_media_path default_tier default_puid_value default_pgid_value default_tz_value

    if [ -n "$PREVIOUS_TIER" ]; then
        default_media_path="$PREVIOUS_MEDIA_PATH"
        default_tier="$PREVIOUS_TIER"
        default_puid_value="$PREVIOUS_PUID"
        default_pgid_value="$PREVIOUS_PGID"
        default_tz_value="$PREVIOUS_TIMEZONE"
    else
        default_media_path="${STORAGE_MOUNT:-$HOME/media}"
        default_tier="$RECOMMENDED_TIER"
        default_puid_value="$DEFAULT_PUID"
        default_pgid_value="$DEFAULT_PGID"
        default_tz_value="$DEFAULT_TIMEZONE"
    fi

    MEDIA_PATH=$(whiptail --backtitle "$BACKTITLE" --title "Media Library" \
        --inputbox "Where should your media library live?" "$DLG_ROWS" "$DLG_COLS" "$default_media_path" \
        3>&1 1>&2 2>&3) || return
    [ -z "$MEDIA_PATH" ] && return

    local light_on medium_on heavy_on travel_on
    light_on="OFF"; medium_on="OFF"; heavy_on="OFF"; travel_on="OFF"
    case "$default_tier" in
        light) light_on="ON" ;;
        medium) medium_on="ON" ;;
        heavy) heavy_on="ON" ;;
        travel) travel_on="ON" ;;
    esac

    TIER=$(whiptail --backtitle "$BACKTITLE" --title "Choose a Tier" \
        --radiolist "Detected: $CPU_CORES_LOGICAL logical cores, ${RAM_TOTAL_GB}GB RAM, ${DISK_FREE_GB}GB free.\n${RECOMMENDED_TIER_EXPLANATION}" \
        "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
        "light"  "Light - low-resource baseline" "$light_on" \
        "medium" "Medium - the common case" "$medium_on" \
        "heavy"  "Heavy - full stack, GPU transcoding, more services" "$heavy_on" \
        "travel" "Travel - a small box you carry; plays with no internet" "$travel_on" \
        3>&1 1>&2 2>&3) || return

    local customize=false

    SERVICES_FLAG=()
    DOMAIN_FLAGS=()
    TOGGLE_FLAGS=()

    if [ "$TIER" = "travel" ]; then
        _guided_setup_travel_options || return
    else
        if whiptail --backtitle "$BACKTITLE" --title "Services" \
            --yesno "Customize the full service list? (adds Traefik/Authelia domain routing, CrowdSec, Tailscale, Decluttarr, Maintainerr, and more)\n\nChoose No for the common case - just the tier's usual services plus the toggles on the next screen." \
            "$DLG_ROWS" "$DLG_COLS" --defaultno; then
            customize=true
        fi

        if [ "$customize" = true ]; then
            _guided_setup_customize_services
        else
            _guided_setup_quick_toggles
        fi
    fi

    # If gluetun (VPN) was selected, prompt for credentials now
    if [[ " ${TOGGLE_FLAGS[*]:-} " =~ " --vpn " || " ${TOGGLE_FLAGS[*]:-} " =~ " --self-download " ]]; then
        if [ -z "${VPN_SERVICE_PROVIDER:-}" ] || [ -z "${VPN_TYPE:-}" ]; then
            if whiptail --backtitle "$BACKTITLE" --title "Gluetun VPN Required" --yesno \
                $'Gluetun VPN was selected but no VPN credentials were provided.\n\nYou must provide VPN credentials for the stack to start successfully.\n\nWould you like to configure VPN credentials now?' "$DLG_ROWS" "$DLG_COLS"; then
                VPN_SERVICE_PROVIDER=$(whiptail --backtitle "$BACKTITLE" --title "VPN Provider" \
                    --inputbox "VPN Service Provider (e.g. protonvpn, mullvad, nordvpn)" "$DLG_ROWS" "$DLG_COLS" "" \
                    3>&1 1>&2 2>&3) || return
                VPN_TYPE=$(whiptail --backtitle "$BACKTITLE" --title "VPN Type" \
                    --radiolist "Select VPN type:" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
                    "wireguard" "WireGuard (recommended)" "ON" \
                    "openvpn" "OpenVPN" "OFF" \
                    3>&1 1>&2 2>&3) || return
                
                if [ "$VPN_TYPE" = "wireguard" ]; then
                    WIREGUARD_PRIVATE_KEY=$(whiptail --backtitle "$BACKTITLE" --title "WireGuard Key" \
                        --passwordbox "WireGuard Private Key" "$DLG_ROWS" "$DLG_COLS" "" \
                        3>&1 1>&2 2>&3) || return
                    WIREGUARD_ADDRESSES=$(whiptail --backtitle "$BACKTITLE" --title "WireGuard Addresses" \
                        --inputbox "WireGuard Addresses (e.g. 10.0.0.2/24)" "$DLG_ROWS" "$DLG_COLS" "" \
                        3>&1 1>&2 2>&3) || return
                else
                    OPENVPN_USER=$(whiptail --backtitle "$BACKTITLE" --title "OpenVPN User" \
                        --inputbox "OpenVPN Username" "$DLG_ROWS" "$DLG_COLS" "" \
                        3>&1 1>&2 2>&3) || return
                    OPENVPN_PASSWORD=$(whiptail --backtitle "$BACKTITLE" --title "OpenVPN Password" \
                        --passwordbox "OpenVPN Password" "$DLG_ROWS" "$DLG_COLS" "" \
                        3>&1 1>&2 2>&3) || return
                fi
                
                export VPN_SERVICE_PROVIDER VPN_TYPE WIREGUARD_PRIVATE_KEY WIREGUARD_ADDRESSES OPENVPN_USER OPENVPN_PASSWORD
            else
                whiptail --backtitle "$BACKTITLE" --title "VPN Required" --msgbox \
                    $'Gluetun requires VPN credentials to function. Disabling VPN for this installation.' \
                    "$DLG_ROWS" "$DLG_COLS"
                TOGGLE_FLAGS=( "${TOGGLE_FLAGS[@]/--vpn/--no-vpn}" )
                TOGGLE_FLAGS=( "${TOGGLE_FLAGS[@]/--self-download/--no-self-download}" )
            fi
        fi
    fi


    PUID=$(whiptail --backtitle "$BACKTITLE" --title "User/Group" \
        --inputbox "PUID - user ID the containers run as (matters for file ownership on your media library)" "$DLG_ROWS" "$DLG_COLS" "$default_puid_value" \
        3>&1 1>&2 2>&3) || return

    PGID=$(whiptail --backtitle "$BACKTITLE" --title "User/Group" \
        --inputbox "PGID - group ID the containers run as" "$DLG_ROWS" "$DLG_COLS" "$default_pgid_value" \
        3>&1 1>&2 2>&3) || return

    TIMEZONE=$(whiptail --backtitle "$BACKTITLE" --title "Timezone" \
        --inputbox "Timezone (e.g. America/New_York, Europe/London)" "$DLG_ROWS" "$DLG_COLS" "$default_tz_value" \
        3>&1 1>&2 2>&3) || return

    # Build and run the vulcan command (generate only, never start)
    local vulcan_cmd=("$VULCAN_BIN" build --non-interactive --yes)

    vulcan_cmd+=(--tier "$TIER")
    vulcan_cmd+=(--media-path "$MEDIA_PATH")
    vulcan_cmd+=(--puid "$PUID")
    vulcan_cmd+=(--pgid "$PGID")
    vulcan_cmd+=(--timezone "$TIMEZONE")

    # Count guard, not `[ -n "$ARR" ]`: under `set -u`, "$SERVICES_FLAG"
    # expands to "${SERVICES_FLAG[0]}" which is UNBOUND when the array is
    # empty (the quick-toggles path never sets SERVICES_FLAG) and aborts
    # the whole script. And SERVICES_FLAG is a 2-element array
    # (--services <joined>), so it must expand with [@], not as a scalar.
    [ "${#SERVICES_FLAG[@]}" -gt 0 ] && vulcan_cmd+=("${SERVICES_FLAG[@]}")
    [ "${#DOMAIN_FLAGS[@]}" -gt 0 ] && vulcan_cmd+=("${DOMAIN_FLAGS[@]}")
    [ "${#TOGGLE_FLAGS[@]}" -gt 0 ] && vulcan_cmd+=("${TOGGLE_FLAGS[@]}")

    confirm_and_run "Generate Stack" \
        "This will generate stack/docker-compose.yml and .env with your choices. Stack will NOT be started." \
        "${vulcan_cmd[@]}"

log_info "Guided Setup (no start) completed"
}

# --- Guided Setup ------------------------------------------------------
#
# The main guided setup that includes the option to start the stack.
# Calls guided_setup_no_start (which generates the stack) and then
# optionally starts it based on user choice.
guided_setup() {
    # --- Welcome screen (Security Onion pattern) ---
    if ! whiptail --backtitle "$BACKTITLE" --title "Welcome" --yesno \
        "\n\n\n\nWelcome to the Vulcan Setup!\n\nVulcan will detect your hardware and recommend the best\nconfiguration for a self-hosted media stack.\n\nSetup uses keyboard navigation:\n  Arrow keys to move around\n  Enter to select\n  Tab to switch between buttons\n\nWould you like to continue?" "$DLG_ROWS" "$DLG_COLS"; then
        return 0
    fi
    log_title "Starting Guided Setup"
    log_info "User entered guided setup"

    # --- Phase 0: Media storage provisioning (optional) ---
    # First ask if user wants to set up media storage
    refresh_detect

    if [ -n "$ALL_UNPROTECTED_DEVICES" ]; then
        if whiptail --backtitle "$BACKTITLE" --title "Media Storage Setup" --yesno \
            "Vulcan detected unprotected drives that can be provisioned as a media storage volume (RAID if 2+ drives).\n\nWould you like to set up media storage now?\n\nThis will:\n  - Detect all available drives\n  - Let you choose which to use\n  - Configure RAID level (RAID0/1/5/6/10)\n  - Create filesystem and mount at /mnt/media\n\nChoose No to skip and use an existing path instead." "$DLG_ROWS" "$DLG_COLS"; then
            log_title "Phase 0: Media Storage Setup"
            storage_setup_flow
        else
            log_info "User skipped media storage setup"
        fi
    fi

    log_title "Phase 1: System Detection"
    refresh_detect
    log_info "CPU: ${CPU_CORES_LOGICAL:-0} logical cores, RAM: ${RAM_TOTAL_GB:-0}GB, Disk free: ${DISK_FREE_GB:-0}GB"
    log_info "Docker: installed=$DOCKER_INSTALLED running=$DOCKER_RUNNING compose=$DOCKER_COMPOSE_V2"
    log_info "Recommended tier: ${RECOMMENDED_TIER:-none}"

    # Docker readiness is Phase 0's job now (`./install` runs
    # `vulcan preflight --fix` before this menu ever launches), so no
    # Docker-not-ready warning here.

    log_title "Phase 2: Configuration"

    local default_media_path default_tier default_puid_value default_pgid_value default_tz_value

    if [ -n "$PREVIOUS_TIER" ]; then
        default_media_path="$PREVIOUS_MEDIA_PATH"
        default_tier="$PREVIOUS_TIER"
        default_puid_value="$PREVIOUS_PUID"
        default_pgid_value="$PREVIOUS_PGID"
        default_tz_value="$PREVIOUS_TIMEZONE"
    else
        default_media_path="${STORAGE_MOUNT:-$HOME/media}"
        default_tier="$RECOMMENDED_TIER"
        default_puid_value="$DEFAULT_PUID"
        default_pgid_value="$DEFAULT_PGID"
        default_tz_value="$DEFAULT_TIMEZONE"
    fi

    MEDIA_PATH=$(whiptail --backtitle "$BACKTITLE" --title "Media Library" \
        --inputbox "Where should your media library live?" "$DLG_ROWS" "$DLG_COLS" "$default_media_path" \
        3>&1 1>&2 2>&3) || return
    [ -z "$MEDIA_PATH" ] && return

    local light_on medium_on heavy_on travel_on
    light_on="OFF"; medium_on="OFF"; heavy_on="OFF"; travel_on="OFF"
    case "$default_tier" in
        light) light_on="ON" ;;
        medium) medium_on="ON" ;;
        heavy) heavy_on="ON" ;;
        travel) travel_on="ON" ;;
    esac

    TIER=$(whiptail --backtitle "$BACKTITLE" --title "Choose a Tier" \
        --radiolist "Detected: $CPU_CORES_LOGICAL logical cores, ${RAM_TOTAL_GB}GB RAM, ${DISK_FREE_GB}GB free.\n${RECOMMENDED_TIER_EXPLANATION}" \
        "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
        "light"  "Light - low-resource baseline" "$light_on" \
        "medium" "Medium - the common case" "$medium_on" \
        "heavy"  "Heavy - full stack, GPU transcoding, more services" "$heavy_on" \
        "travel" "Travel - a small box you carry; plays with no internet" "$travel_on" \
        3>&1 1>&2 2>&3) || return

    local customize=false

    SERVICES_FLAG=()
    DOMAIN_FLAGS=()
    TOGGLE_FLAGS=()

    if [ "$TIER" = "travel" ]; then
        _guided_setup_travel_options || return
    else
        if whiptail --backtitle "$BACKTITLE" --title "Services" \
            --yesno "Customize the full service list? (adds Traefik/Authelia domain routing, CrowdSec, Tailscale, Decluttarr, Maintainerr, and more)\n\nChoose No for the common case - just the tier's usual services plus the toggles on the next screen." \
            "$DLG_ROWS" "$DLG_COLS" --defaultno; then
            customize=true
        fi

        if [ "$customize" = true ]; then
            _guided_setup_customize_services
        else
            _guided_setup_quick_toggles
        fi
    fi

    PUID=$(whiptail --backtitle "$BACKTITLE" --title "User/Group" \
        --inputbox "PUID - user ID the containers run as (matters for file ownership on your media library)" "$DLG_ROWS" "$DLG_COLS" "$default_puid_value" \
        3>&1 1>&2 2>&3) || return

    PGID=$(whiptail --backtitle "$BACKTITLE" --title "User/Group" \
        --inputbox "PGID - group ID the containers run as" "$DLG_ROWS" "$DLG_COLS" "$default_pgid_value" \
        3>&1 1>&2 2>&3) || return

    TIMEZONE=$(whiptail --backtitle "$BACKTITLE" --title "Timezone" \
        --inputbox "IANA timezone name (e.g. America/New_York)" "$DLG_ROWS" "$DLG_COLS" "$default_tz_value" \
        3>&1 1>&2 2>&3) || return

    START_FLAG="--no-start"
    if whiptail --backtitle "$BACKTITLE" --title "Start Now" \
        --yesno "Start the stack now, right after generating it?" "$DLG_ROWS" "$DLG_COLS"; then
        START_FLAG="--start"
    fi

    local services_summary
    if [ "$customize" = true ]; then
        services_summary="${SERVICES_FLAG[1]:-none selected}"
    else
        services_summary="$TIER tier defaults"
        [ "${#TOGGLE_FLAGS[@]}" -gt 0 ] && services_summary+=" (${TOGGLE_FLAGS[*]})"
    fi

    # --- Phase 3: Review & Execute ---
    log_title "Phase 3: Review & Execute"
    log_info "Selected tier: $TIER"
    log_info "Media path: $MEDIA_PATH"
    log_info "PUID=$PUID PGID=$PGID TZ=$TIMEZONE"
    log_info "Services: $services_summary"
    log_info "Start: $START_FLAG"

    # Show a full settings summary before executing (Security Onion
    # pattern). Each line is truncated to the dialog's inner width so a
    # long services list can't push the Yes/No buttons off-screen - the
    # untruncated list is on the Setup Complete screen via
    # `vulcan install-summary`. No --scrolltext: the buttons stay put.
    local width=$(( DLG_COLS - 6 ))
    _rvline() { printf '%-.*s' "$width" "$1"; }

    local summary=""
    summary+="$(_rvline "Tier:        $TIER")"$'\n'
    summary+="$(_rvline "Media Path:  $MEDIA_PATH")"$'\n'
    summary+="$(_rvline "PUID/PGID:   $PUID / $PGID")"$'\n'
    summary+="$(_rvline "Timezone:    $TIMEZONE")"$'\n'
    summary+="$(_rvline "Services:    $services_summary")"$'\n'
    [ "${#DOMAIN_FLAGS[@]}" -gt 0 ] && summary+="$(_rvline "Domain/Auth: configured")"$'\n'
    summary+="$(_rvline "Auto-start:  $([ "$START_FLAG" = "--start" ] && echo "yes" || echo "no")")"$'\n'
    summary+=$'\n'"Press TAB to select yes or no."

    if ! whiptail --backtitle "$BACKTITLE" --title "Review Settings" \
        --yesno "$summary" "$DLG_ROWS" "$DLG_COLS"; then
        return 0
    fi

    # Detect -> ... -> Build -> Configure -> Start: generate the stack
    # first (never starts it), fill in credentials, then optionally
    # start - the same order run_install() follows.
    SKIP_RETURN_PROMPT=true confirm_and_run "Build Stack" \
        "Generate stack/docker-compose.yml + .env at $MEDIA_PATH (PUID=$PUID PGID=$PGID TZ=$TIMEZONE)." \
        "$VULCAN_BIN" build --non-interactive --yes \
            --tier "$TIER" --media-path "$MEDIA_PATH" \
            --puid "$PUID" --pgid "$PGID" --timezone "$TIMEZONE" \
            "${SERVICES_FLAG[@]}" "${TOGGLE_FLAGS[@]}" "${DOMAIN_FLAGS[@]}"
    local rc=$?
    [ "$rc" -ne 0 ] && return "$rc"

    # Phase 6: fill in credentials the enabled services still need.
    "$VULCAN_BIN" configure || true

    if [ "$START_FLAG" = "--start" ]; then
        confirm_and_run "Start Stack" \
            "Start stack/docker-compose.yml, reassigning any port already in use." \
            "$VULCAN_BIN" start
        rc=$?
    fi

    if [ "$rc" -eq 0 ]; then
        log_info "Guided setup completed successfully"

        # Real user feedback (2026-08-17): the live console output during
        # the run (detected hardware, itemized tier descriptions, per-
        # service warnings, the numbered setup order) scrolled by under
        # the live progress panel and was preferred less than this final
        # screen - so run_install() now suppresses that detail while the
        # panel is active (installer.panel.RunPanel.note()) and it's
        # surfaced here instead, via `vulcan install-summary` re-deriving
        # it from the just-written stack/.vulcan-state.json. Moved, not
        # dropped - see ROADMAP.md's "Guided Setup output redesign".
        local summary
        summary=$("$VULCAN_BIN" install-summary 2>/dev/null)

        # --- Setup Complete (Security Onion pattern) ---
        if [ "$START_FLAG" = "--start" ]; then

            local urls
            urls=$("$VULCAN_BIN" urls 2>/dev/null)

            local complete_msg="Vulcan setup is complete!\n\nYour stack is running."
            [ -n "$urls" ] && complete_msg+="\n\nService URLs:\n$urls"
            complete_msg+="\n\nTo manage your stack:\n  cd stack\n  docker compose ps\n  docker compose down"
            [ -n "$summary" ] && complete_msg+="\n\n$summary"

            whiptail --backtitle "$BACKTITLE" --title "Setup Complete" \
                --msgbox "$complete_msg" "$DLG_ROWS" "$DLG_COLS" --scrolltext
        else
            local complete_msg="Vulcan setup is complete!\n\nStack written to stack/docker-compose.yml (not started yet).\n\nStart it when ready:\n  cd stack && docker compose up -d"
            [ -n "$summary" ] && complete_msg+="\n\n$summary"

            whiptail --backtitle "$BACKTITLE" --title "Setup Complete" \
                --msgbox "$complete_msg" "$DLG_ROWS" "$DLG_COLS" --scrolltext
        fi
    else
        log_error "Guided setup failed (exit $rc)"
    fi

    return "$rc"
}

# Travel tier: its own short checklist instead of the home-tier toggles.
# Every item maps to a real `vulcan build` flag; the engine owns the rest
# (installer/tiers.py's TRAVEL_SELF_DOWNLOAD / TRAVEL_HOME_SYNC groups).
_guided_setup_travel_options() {

    local prev_optional=",${PREVIOUS_ENABLED_OPTIONAL},"
    local download_on="OFF" sync_on="OFF" kiosk_on="OFF" chosen

    [[ "$prev_optional" == *",gluetun,"* ]] && download_on="ON"
    [[ "$prev_optional" == *",tailscale,"* ]] && sync_on="ON"
    [ "${PREVIOUS_KIOSK:-false}" = "true" ] && kiosk_on="ON"

    chosen=$(whiptail --backtitle "$BACKTITLE" --title "Travel Options" \
        --checklist "Plays from this box's own drives, no internet needed. Add any of these:" \
        "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
        "download" "Self-download: Sonarr, Radarr, Prowlarr, qBittorrent behind a VPN" "$download_on" \
        "sync"     "Sync from home Vulcan over Tailscale" "$sync_on" \
        "kiosk"    "Kodi kiosk: Kodi full-screen on the TV at boot" "$kiosk_on" \
        3>&1 1>&2 2>&3) || return 1

    if [[ "$chosen" == *'"download"'* ]]; then TOGGLE_FLAGS+=(--self-download); else TOGGLE_FLAGS+=(--no-self-download); fi
    if [[ "$chosen" == *'"sync"'* ]]; then TOGGLE_FLAGS+=(--home-sync); else TOGGLE_FLAGS+=(--no-home-sync); fi
    if [[ "$chosen" == *'"kiosk"'* ]]; then TOGGLE_FLAGS+=(--kiosk); else TOGGLE_FLAGS+=(--no-kiosk); fi

    if [ -n "$GPU_VENDOR" ]; then
        if whiptail --backtitle "$BACKTITLE" --title "GPU Passthrough" \
            --yesno "Use the $GPU_VENDOR GPU for Jellyfin hardware transcoding (Intel Quick Sync on most mini PCs)?" "$DLG_ROWS" "$DLG_COLS"; then
            TOGGLE_FLAGS+=(--gpu)
        else
            TOGGLE_FLAGS+=(--no-gpu)
        fi
    fi
}

# Quick path: tier's own default services, plus the same individual
# opt-in/opt-out toggles TierConfigScreen's "Continue" button offered
# (no --services override, no domain/Traefik/Authelia - those need
# the customize path below, matching the old TUI's own split between
# TierConfigScreen and ServiceSelectionScreen exactly).
_guided_setup_quick_toggles() {

    local prev_optional=",${PREVIOUS_ENABLED_OPTIONAL},"

    _default_on() {
        local svc="$1" fresh_default_on="$2"
        if [ -n "$PREVIOUS_TIER" ]; then
            [[ "$prev_optional" == *",$svc,"* ]] && echo ON || echo OFF
        else
            [ "$fresh_default_on" = "on" ] && echo ON || echo OFF
        fi
    }

    local -a all_optional_keys=(gluetun sabnzbd recyclarr homepage metube downtify netdata vaultwarden dashy pihole tracearr threadfin cloudflared)

    if whiptail --backtitle "$BACKTITLE" --title "Optional Services - Select All?" \
        --yesno "Enable ALL optional services? (Gluetun, SABnzbd, Recyclarr, Homepage, MeTube, Downtify, Netdata, Vaultwarden, Dashy, Pi-hole, Tracearr, Threadfin)\n\nChoose No to pick individually instead." \
        "$DLG_ROWS" "$DLG_COLS" --defaultno; then

        SELECTED=("${all_optional_keys[@]}")
    else

        CHOSEN=$(whiptail --backtitle "$BACKTITLE" --title "Optional Services" \
            --checklist "Choose optional services to enable:" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
            "gluetun"     "VPN for torrent traffic (recommended)"  "$(_default_on gluetun off)" \
            "sabnzbd"     "SABnzbd - Usenet downloader"            "$(_default_on sabnzbd off)" \
            "recyclarr"   "Recyclarr - TRaSH Guides sync"          "$(_default_on recyclarr off)" \
            "homepage"    "Homepage dashboard"                     "$(_default_on homepage on)" \
            "metube"      "MeTube - video downloader"               "$(_default_on metube off)" \
            "downtify"    "Downtify - Spotify downloader"           "$(_default_on downtify off)" \
            "netdata"     "Netdata - system monitoring"             "$(_default_on netdata off)" \
            "vaultwarden" "Vaultwarden - password manager"          "$(_default_on vaultwarden off)" \
            "dashy"       "Dashy - second dashboard"                "$(_default_on dashy off)" \
            "pihole"      "Pi-hole + Unbound (DNS ad-blocker)"      "$(_default_on pihole off)" \
            "tracearr"    "Tracearr - stream analytics"             "$(_default_on tracearr off)" \
            "threadfin"   "Threadfin - IPTV proxy for live TV"     "$(_default_on threadfin off)" \
            "cloudflared" "Cloudflare Tunnel (needs tunnel token)" "$(_default_on cloudflared off)" \
            3>&1 1>&2 2>&3) || CHOSEN=""

        # whiptail's own --checklist output is a properly double-quoted,
        # space-separated tag list (e.g. `"gluetun" "homepage"`) - eval is
        # the standard, safe idiom for turning that into a real bash array,
        # since the quoting is whiptail's own, not unsanitized user input.
        # Static analysis can't trace an eval'd assignment, hence the disables below:
        # shellcheck disable=SC2034,SC2154
        eval "SELECTED=($CHOSEN)"
    fi

    _has() {
        local needle="$1" item
        for item in "${SELECTED[@]:-}"; do
            [ "$item" = "$needle" ] && return 0
        done
        return 1
    }

    _has gluetun     && TOGGLE_FLAGS+=(--vpn)        || TOGGLE_FLAGS+=(--no-vpn)
    _has sabnzbd     && TOGGLE_FLAGS+=(--sabnzbd)    || TOGGLE_FLAGS+=(--no-sabnzbd)
    _has recyclarr   && TOGGLE_FLAGS+=(--recyclarr)  || TOGGLE_FLAGS+=(--no-recyclarr)
    _has homepage    && TOGGLE_FLAGS+=(--homepage)   || TOGGLE_FLAGS+=(--no-homepage)
    _has metube      && TOGGLE_FLAGS+=(--metube)     || TOGGLE_FLAGS+=(--no-metube)
    _has downtify    && TOGGLE_FLAGS+=(--downtify)   || TOGGLE_FLAGS+=(--no-downtify)
    _has netdata     && TOGGLE_FLAGS+=(--netdata)    || TOGGLE_FLAGS+=(--no-netdata)
    _has vaultwarden && TOGGLE_FLAGS+=(--vaultwarden) || TOGGLE_FLAGS+=(--no-vaultwarden)
    _has dashy       && TOGGLE_FLAGS+=(--dashy)      || TOGGLE_FLAGS+=(--no-dashy)
    _has pihole      && TOGGLE_FLAGS+=(--pihole)     || TOGGLE_FLAGS+=(--no-pihole)
    _has tracearr    && TOGGLE_FLAGS+=(--tracearr)   || TOGGLE_FLAGS+=(--no-tracearr)
    _has threadfin   && TOGGLE_FLAGS+=(--threadfin)  || TOGGLE_FLAGS+=(--no-threadfin)
    _has cloudflared && TOGGLE_FLAGS+=(--cloudflared) || TOGGLE_FLAGS+=(--no-cloudflared)

    if [ "$TIER" = "heavy" ] && [ -n "$GPU_VENDOR" ]; then
        if whiptail --backtitle "$BACKTITLE" --title "GPU Passthrough" \
            --yesno "Enable GPU passthrough for Jellyfin hardware transcoding? Detected: $GPU_VENDOR" "$DLG_ROWS" "$DLG_COLS"; then
            TOGGLE_FLAGS+=(--gpu)
        else
            TOGGLE_FLAGS+=(--no-gpu)
        fi
    fi
}

# Customize path: the full ALL_SERVICES list via --services=, the
# bash-native version of ServiceSelectionScreen - the only path that
# can reach Traefik/Authelia/CrowdSec/Tailscale/Decluttarr/
# Maintainerr/Lidarr/Readarr, matching the CLI's own real gating
# (_gather_generation_config() only asks about --domain at all when
# "traefik" is in an explicit --services list, confirmed by reading
# installer/cli.py directly).
#
# Default checkbox state is a real simplification, noted honestly:
# defaults to each service's previous on/off state on a rerun, or (on
# a fresh install) ON only for the five services required at every
# tier (jellyfin/radarr/sonarr/prowlarr/qbittorrent) - not a full
# per-tier-aware default the way ServiceSelectionScreen's Python-side
# `chosen_tier.services` computation was. Nothing about *validity* is
# weakened by this - `vulcan`'s own --services parsing still rejects
# any unknown key - only the starting checkbox convenience is
# simpler here.
_guided_setup_customize_services() {

    local prev_custom=",${PREVIOUS_ENABLED_OPTIONAL},"
    local core=",jellyfin,radarr,sonarr,prowlarr,qbittorrent,"

    _svc_on() {
        local svc="$1"
        if [ -n "$PREVIOUS_TIER" ]; then
            [[ "$prev_custom" == *",$svc,"* ]] && echo ON || echo OFF
        else
            [[ "$core" == *",$svc,"* ]] && echo ON || echo OFF
        fi
    }

    # Services grouped by category (matches tiers.py ServiceDefinition.category)
    # Format: key:display_name:category
    local -a SERVICE_LIST=(
        "jellyfin:Jellyfin (media server):Media Server"
        "navidrome:Navidrome (music streaming):Media Server"
        "seerr:Seerr (media requests):Media Server"
        "komga:Komga (comic/manga reader + OPDS):Reading"
        "kavita:Kavita (manga/comics/ebook reader):Reading"
        "suwayomi:Suwayomi (browse + download manga):Reading"
        "mylar3:Mylar3 (comic/manga PVR):Reading"
        "lazylibrarian:LazyLibrarian (ebook/audiobook PVR):Reading"
        "calibre-web-automated:Calibre-Web-Automated (ebook library + web reader + auto-ingest):Reading"
        "radarr:Radarr (movies):Media Management"
        "sonarr:Sonarr (TV):Media Management"
        "lidarr:Lidarr (music):Media Management"
        "readarr:Readarr (books):Media Management"
        "prowlarr:Prowlarr (indexers):Media Management"
        "bazarr:Bazarr (subtitles):Media Management"
        "flaresolverr:FlareSolverr:Media Management"
        "byparr:Byparr (FlareSolverr alternative):Media Management"
        "whisper:Whisper (AI subtitles for Bazarr):Media Management"
        "recyclarr:Recyclarr (TRaSH sync):Media Management"
        "decluttarr:Decluttarr (download queue cleanup):Media Management"
        "maintainerr:Maintainerr (library cleanup):Media Management"
        "qbittorrent:qBittorrent:Downloaders"
        "sabnzbd:SABnzbd (Usenet):Downloaders"
        "slskd:slskd (Soulseek music client):Downloaders"
        "metube:MeTube (video downloader):Downloaders"
        "downtify:Downtify (Spotify downloader):Downloaders"
        "uptime-kuma:Uptime Kuma (monitoring):Monitoring"
        "tracearr:Tracearr (stream analytics):Monitoring"
        "netdata:Netdata (system monitoring):Monitoring"
        "glances:Glances (system monitor + Homepage widgets):Monitoring"
        "ntfy:ntfy (self-hosted push notifications):Monitoring"
        "lanxang:Lanxang (network map + ops assistant):Monitoring"
        "gluetun:Gluetun (VPN):Infrastructure"
        "pihole:Pi-hole + Unbound (DNS ad-blocker):Infrastructure"
        "adguardhome:AdGuard Home (DNS ad-blocker):Infrastructure"
        "guacamole:Guacamole (remote desktop gateway):Infrastructure"
        "traefik:Traefik (reverse proxy):Infrastructure"
        "cloudflared:Cloudflare Tunnel:Infrastructure"
        "tailscale:Tailscale (private remote access):Infrastructure"
        "authelia:Authelia (authentication):Security"
        "crowdsec:CrowdSec (intrusion protection):Security"
        "vaultwarden:Vaultwarden (password manager):Security"
        "homepage:Homepage/Homarr dashboard:Dashboards"
        "dashy:Dashy dashboard:Dashboards"
        "watchtower:Watchtower (auto-updates):Utilities"
        "filebrowser:FileBrowser (file manager):Utilities"
        "portainer:Portainer (container management):Utilities"
        "threadfin:Threadfin (IPTV proxy):Live TV"
    )

    # Single checklist covering every known service at once - each
    # item's label prefixed with its category tag (e.g. "[Media Server]
    # Jellyfin") so the grouping stays visible without a separate
    # pick-a-category screen first. Pre-checked exactly as the old
    # per-category flow was (previous install's selection, or the core
    # tier seed on a fresh run).
    local -a checklist=()
    local entry key display category
    for entry in "${SERVICE_LIST[@]}"; do
        IFS=':' read -r key display category <<< "$entry"
        checklist+=("$key" "[$category] $display" "$(_svc_on "$key")")
    done

    local chosen
    chosen=$(whiptail --backtitle "$BACKTITLE" --title "Customize Services" \
        --checklist "Select every service to include (space to toggle, ${#SERVICE_LIST[@]} available):" "$DLG_ROWS" "$DLG_COLS" "$DLG_ITEMS" \
        "${checklist[@]}" \
        3>&1 1>&2 2>&3) || return 1

    # whiptail's --checklist output is already properly double-quoted
    # space-separated tags, so eval is the standard idiom for splitting
    # it (same as storage_setup_flow's own checklist).
    local -a chosen_keys=()
    eval "chosen_keys=($chosen)"

    declare -A SELECTED_MAP
    for svc in "${chosen_keys[@]}"; do
        SELECTED_MAP["$svc"]=1
    done

    # Build final joined list
    local joined=""
    local item

    # Auto-enable dependencies before building final list
    # cloudflared requires traefik
    if [[ -n "${SELECTED_MAP[cloudflared]:-}" ]] && [[ -z "${SELECTED_MAP[traefik]:-}" ]]; then
        SELECTED_MAP[traefik]=1
    fi
    # authelia requires traefik
    if [[ -n "${SELECTED_MAP[authelia]:-}" ]] && [[ -z "${SELECTED_MAP[traefik]:-}" ]]; then
        SELECTED_MAP[traefik]=1
    fi
    # crowdsec requires traefik
    if [[ -n "${SELECTED_MAP[crowdsec]:-}" ]] && [[ -z "${SELECTED_MAP[traefik]:-}" ]]; then
        SELECTED_MAP[traefik]=1
    fi

    for item in "${!SELECTED_MAP[@]}"; do
        joined="${joined:+$joined,}$item"
    done

    SERVICES_FLAG=(--services "$joined")

    if [[ ",$joined," == *",traefik,"* ]]; then

        DOMAIN=$(whiptail --backtitle "$BACKTITLE" --title "Domain Routing" \
            --inputbox "Base domain for Traefik routing, e.g. media.example.com (leave blank to skip - Traefik uses a self-signed cert either way)" \
            "$DLG_ROWS" "$DLG_COLS" "$PREVIOUS_DOMAIN" \
            3>&1 1>&2 2>&3) || DOMAIN=""

        if [ -n "$DOMAIN" ]; then

            DOMAIN_FLAGS+=(--domain "$DOMAIN")

            if whiptail --backtitle "$BACKTITLE" --title "Cloudflare DNS" \
                --yesno "Is this domain's DNS managed by Cloudflare? (real Let's Encrypt certs via DNS-01, instead of Traefik's self-signed default)" "$DLG_ROWS" "$DLG_COLS"; then

                CF_EMAIL=$(whiptail --backtitle "$BACKTITLE" --title "Cloudflare DNS" \
                    --inputbox "Contact email for Let's Encrypt" "$DLG_ROWS" "$DLG_COLS" "$PREVIOUS_CLOUDFLARE_EMAIL" \
                    3>&1 1>&2 2>&3) || CF_EMAIL=""

                DOMAIN_FLAGS+=(--cloudflare-dns --cloudflare-email "$CF_EMAIL")
            fi
        fi
    fi

    if [[ ",$joined," == *",authelia,"* ]]; then

        AUTH_USER=$(whiptail --backtitle "$BACKTITLE" --title "Authelia" \
            --inputbox "Authelia admin username" "$DLG_ROWS" "$DLG_COLS" "admin" \
            3>&1 1>&2 2>&3) || AUTH_USER=""

        if [ -n "$AUTH_USER" ]; then

            AUTH_PASS=$(whiptail --backtitle "$BACKTITLE" --title "Authelia" \
                --passwordbox "Authelia admin password (won't be shown again)" "$DLG_ROWS" "$DLG_COLS" \
                3>&1 1>&2 2>&3) || AUTH_PASS=""

            if [ -n "$AUTH_PASS" ]; then
                DOMAIN_FLAGS+=(--auth-username "$AUTH_USER" --auth-password "$AUTH_PASS")
            fi
        fi
    fi
}

# --- Entry point -----------------------------------------------------
#
# Guarded so `tests/test_menu.bats` can `source` this file to unit
# test the argv-building functions (_guided_setup_quick_toggles,
# _guided_setup_customize_services, confirm_and_run) without
# triggering the whiptail-presence check or the interactive Main Menu
# loop - the same "keep logic out of the untestable shell" split this
# project's Python CLI/TUI code already follows.
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then

    # type -P, not command -v: this script defines its own `whiptail`
    # shell function a few dozen lines up (the --fullbuttons wrapper),
    # and `command -v` reports functions as a match too - it would
    # always "find" whiptail here even with the real binary missing.
    # -P forces a real PATH search, ignoring functions/aliases/builtins.
    if ! type -P whiptail >/dev/null 2>&1; then

        echo "whiptail not found - installing it (needed for this menu)..."
        SUDO=""
        [ "$EUID" -ne 0 ] && SUDO="sudo"

        if command -v apt-get >/dev/null 2>&1; then
            $SUDO apt-get update -qq && $SUDO apt-get install -y whiptail
        elif command -v dnf >/dev/null 2>&1; then
            $SUDO dnf install -y newt
        elif command -v pacman >/dev/null 2>&1; then
            $SUDO pacman -Sy --noconfirm libnewt
        elif command -v zypper >/dev/null 2>&1; then
            $SUDO zypper install -y newt
        elif command -v apk >/dev/null 2>&1; then
            $SUDO apk add --no-cache newt
        fi

        if ! type -P whiptail >/dev/null 2>&1; then
            echo "whiptail is required but could not be auto-installed. Install it manually (Debian/Ubuntu: whiptail, Fedora/RHEL: newt, Arch: libnewt, openSUSE: newt) and try again." >&2
            exit 1
        fi
    fi

    # Preserve old log on each run (Security Onion pattern).
    [ -f "$SETUP_LOG" ] && mv "$SETUP_LOG" "$SETUP_LOG.$(date +%Y%m%d%H%M%S)" 2>/dev/null

    # Trap unhandled errors - show the failed screen before exiting.
    trap 'log_error "Unhandled error on line $LINENO"; whiptail --backtitle "$BACKTITLE" --title "Error" --msgbox "Unexpected error. Check log:\n$SETUP_LOG" "$DLG_ROWS" "$DLG_COLS" 2>/dev/null; exit 1' ERR

    # First run (no stack yet) skips the Main Menu entirely and drops
    # straight into Guided Setup, matching Security Onion's so-setup -
    # a single linear wizard, not a menu to pick from. The Main Menu
    # only appears once a stack exists, for the real day-2 operations
    # (start/stop/status/update/backup) so-setup's own one-shot model
    # never needed.
    refresh_detect

    if [ "$STACK_EXISTS" = "true" ]; then
        main_menu
    else
        guided_setup
    fi
fi
