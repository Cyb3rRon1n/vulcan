"""
Jinja2 rendering: takes the chosen tier + configuration answers and
renders templates/docker-compose.yml.j2 and templates/env.j2 into a
real stack/docker-compose.yml and stack/.env for the user's machine.
Pure-ish: write_stack() does real file I/O but never prompts or
confirms - that's the CLI layer's job (Phase 1 slice 5), the same
split Lanxang keeps between config/writer.py and the lanxang init command.
"""

import json
import os
import re
import secrets
import socket
from dataclasses import dataclass, field
from datetime import datetime
from datetime import timezone as dt_timezone
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader

from installer.auth import generate_authelia_secrets
from installer.detect import detect_docker_group_gid, detect_host_ip, detect_render_group_gid
from installer.services import TRAVEL_IMAGES, resource_limits_for
from installer.tiers import ALL_SERVICES, TIERS, TRAVEL_EXCLUDED, TierDefinition


TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
STACK_DIR = Path("stack")
STATE_FILENAME = ".vulcan-state.json"

# Raw GitHub URL, not a mkdocs/GitHub Pages site - no such site exists yet
# for this project, and standing one up (a docs build, CI workflow, Pages
# config) is a separate real decision, not implied by adding a doc file.
# A raw blob URL renders as real Markdown in-browser (GitHub does that
# automatically) and needs no extra infrastructure, so every link below
# points here until/unless a real docs site is built.
WALKTHROUGH_URL = "https://github.com/Cyb3rRon1n/vulcan/blob/main/docs/walkthrough.md"

# CrowdSec's own acquis.yaml, telling it what log to read and how to
# label it - real content confirmed against the crowdsec-bouncer-
# traefik-plugin's own example acquis.yaml, not guessed. Completely
# static (no per-install variable ever belongs in it - the log path is
# fixed by the compose template's own volume mount, not user-chosen),
# so this is a plain constant rather than a .j2 template like Decluttarr's
# config.yaml, which genuinely has per-install values to fill in.
_CROWDSEC_ACQUIS = "filenames:\n  - /var/log/traefik/access.log\nlabels:\n  type: traefik\n"

# Jellyfin clients (Roku especially) load a whole row of posters at once, and every item with
# no Primary image answers 404 - one screen is 10+ 404s in a second, which is exactly what
# crowdsecurity/http-probing bans. Measured live: a new user was banned 6s before pressing
# play. Narrow on purpose: only the jellyfin router, only GETs, only Jellyfin's library API
# paths (case-insensitive - clients send /Items and /shows alike). Login is a POST and stays
# covered; scanner GETs like /.env or /wp-admin on the Jellyfin host still ban.
_CROWDSEC_JELLYFIN_WHITELIST = """name: local/jellyfin-browsing-whitelist
description: "Don't ban people for browsing Jellyfin"
whitelist:
  reason: "Jellyfin library browsing"
  expression:
    - >-
      evt.Parsed.traefik_router_name == 'jellyfin@docker'
      && evt.Parsed.verb == 'GET'
      && any(['/items/', '/shows/', '/users/', '/videos/', '/audio/', '/persons/', '/artists/'], { lower(evt.Meta.http_path) startsWith # })
"""

# Ban-loop fix. Once someone is banned, the Traefik bouncer answers every request with 403 itself
# (no backend involved, so Traefik logs the server URL as "-"). Their open Jellyfin app or dashboard
# tab keeps polling, those 403s feed http-probing, and each new alert re-bans them for another 4h -
# measured live: a 4h ban became indefinite (192 bouncer 403s, three fresh alerts). Ignoring only
# 403s no backend produced can't hide an attack: the request never reached anything, and the
# sender is already banned.
_CROWDSEC_BOUNCER_403_WHITELIST = """name: local/bouncer-403-whitelist
description: "Don't extend a ban with the bouncer's own 403s"
whitelist:
  reason: "403 from the CrowdSec bouncer, not a backend"
  expression:
    - evt.Meta.http_status == '403' && evt.Parsed.traefik_server_url == '-'
"""

# Browsing Seerr fires dozens of /api/v1/tv|movie|request calls per page, some answered 403/404
# (a request that isn't yours, a title TMDB lacks) - trips http-crawl-non_statics and http-probing.
# Only the seerr router's catalog/request reads; /api/v1/auth/* (login) still bans.
_CROWDSEC_SEERR_WHITELIST = r"""name: local/seerr-browsing-whitelist
description: "Don't ban people for browsing Jellyseerr"
whitelist:
  reason: "Jellyseerr catalog browsing"
  expression:
    - >-
      evt.Parsed.traefik_router_name == 'seerr@docker'
      && evt.Parsed.verb == 'GET'
      && evt.Meta.http_path matches '^/api/v1/(tv|movie|person|collection|request|search|discover|media|genres|keyword|network|studio)(/|\\?|$)'
"""

# netdata's go.d docker collector polls the Docker API every second and, measured on a live
# 45-container host, kept dockerd+containerd at ~6 cores around the clock (6.3 -> 0.2 with it
# off). Per-container CPU/RAM/net charts don't need it - those come from cgroups. Seeded once;
# netdata's own entrypoint copies its stock config in with `cp -an`, so this file survives.
_NETDATA_GO_D = "modules:\n  docker: no\n"

def render_homepage_widgets(config: "GenerationConfig", host_ip: str | None = None) -> str:
    """
    Seeded once into config/homepage/widgets.yaml (Homepage's top info
    row), never overwritten. These are Homepage "info widgets" only:

    - `resources` reads a path INSIDE the homepage container (`/media` is
      the array, mounted :ro - without that mount it reports the container
      rootfs), so it's real array free space.
    - the `glances` info widget (when Glances is in the stack) adds a
      CPU/RAM/temp/uptime view. It has NO `metric:` field - that belongs
      to the glances *service* widget (services.yaml), which is
      per-metric. Likewise `calendar` is a service widget, not an info
      widget - putting either here just renders a "Missing ..." error.

    The glances info-widget's `url` is dual-purpose: Homepage fetches
    data through it server-side AND makes the whole widget a link to it
    (info-widgets have no separate `href`). So it must be reachable from
    a real browser, not just from inside the homepage container - hence
    the detected host IP + published port, not `http://glances:61208`.
    Glances publishes :61208 on the host for exactly this. Falls back to
    the container name only when host-IP detection failed (data still
    works; the click-through link is the casualty).

    Adding per-service widgets and the release calendar is a
    fill-in-your-API-keys step the operator does by hand - see
    docs/guides/homepage-widgets.md (easiest via FileBrowser).
    """

    if "glances" in enabled_service_keys(config):
        glances_url = f"http://{host_ip}:61208" if host_ip else "http://glances:61208"
        blocks = [
            "- resources:\n    label: Array\n    disk: /media\n    cpu: false\n    memory: false\n",
            f"- glances:\n    label: Host\n    url: {glances_url}\n    version: 4\n"
            "    cpu: true\n    mem: true\n    cputemp: true\n    uptime: true\n    expanded: true\n",
        ]
    else:
        blocks = [
            "- resources:\n    label: System\n    cpu: true\n    memory: true\n    disk: /media\n    uptime: true\n",
        ]

    blocks.append("- search:\n    provider: duckduckgo\n    target: _blank\n")

    return "".join(blocks)

# Every service with its own routable web UI - the single source of
# truth both Homepage's tile groups (below) and the Traefik template's
# per-service labels (templates/docker-compose.yml.j2) draw from,
# closing a real drift risk this project has hit before (the "17 known
# services" count going stale, twice - see CLAUDE.md). "traefik",
# "homepage", and "dashy" all appear here despite none of them routing/
# tiling itself the normal way: Traefik gets a tile (pointing at its own
# dashboard) but no per-service label block of its own, Homepage and
# Dashy each get a label block (routable like anything else) but no
# tile of themselves - two independent dashboards, neither self-tiling,
# same as Homepage never tiled itself before Dashy existed. So each
# consumer below derives its own view by excluding just itself -
# WEB_FACING_SERVICES - {"traefik"} is exactly the set of services with
# a `{% if 'traefik' in enabled and domain %}` label block in the
# template, and WEB_FACING_SERVICES - {"homepage", "dashy"} is exactly
# the flat union of _HOMEPAGE_GROUPS's values - both checked by
# tests/test_generate.py so the two can't silently drift apart again.
WEB_FACING_SERVICES: frozenset[str] = frozenset({
    "jellyfin", "radarr", "sonarr", "prowlarr", "qbittorrent", "sabnzbd",
    "seerr", "bazarr", "lidarr", "readarr", "maintainerr", "authelia",
    "uptime-kuma", "traefik", "homepage", "metube", "downtify", "vaultwarden",
    "dashy", "filebrowser", "tracearr", "threadfin", "portainer",
    "adguardhome", "glances", "navidrome", "komga", "kavita", "suwayomi",
    "mylar3", "lazylibrarian", "slskd", "calibre-web-automated", "ntfy",
    "pihole", "guacamole", "lanxang",
})

# Services that require admin-group membership when Authelia RBAC is active.
# Jellyfin and Seerr are deliberately excluded: Jellyfin because
# forward-auth breaks native apps (jellyfin/jellyfin#16956), Seerr
# because it's the media request UI that non-admin users need to access.
# Authelia itself is always accessible for login. Vaultwarden is excluded
# for the same native-app reason as Jellyfin.
ADMIN_ONLY_SERVICES: frozenset[str] = frozenset({
    "radarr", "sonarr", "prowlarr", "qbittorrent", "sabnzbd",
    "bazarr", "lidarr", "readarr", "maintainerr", "traefik",
    "homepage", "dashy", "metube", "downtify", "uptime-kuma",
    "netdata", "vaultwarden", "decluttarr", "recyclarr", "filebrowser",
    # mylar3 and lazylibrarian are management/PVR tools, not readers -
    # Komga, Kavita and Suwayomi (the reader UIs users actually browse,
    # each with its own login) are not here. slskd is an admin download
    # tool with its own auth, same shape as the *arrs.
    "mylar3", "lazylibrarian", "slskd",
    # A remote-desktop gateway into the LAN - admin only, never the media group.
    "guacamole",
    # Sees every container/host and can propose restarts - admin only.
    "lanxang",
})

# Homepage tile groups - grouping/ordering is presentation-specific and
# stays hand-written, but its flattened membership is cross-checked
# against WEB_FACING_SERVICES above by test_generate.py.
_HOMEPAGE_GROUPS: dict[str, list[str]] = {
    "Media": ["jellyfin", "seerr", "navidrome"],
    "Reading": ["komga", "kavita", "suwayomi", "mylar3", "lazylibrarian", "calibre-web-automated"],
    "Media Management": ["radarr", "sonarr", "lidarr", "readarr", "prowlarr", "bazarr", "maintainerr"],
    "Downloads": ["qbittorrent", "sabnzbd", "slskd", "metube", "downtify"],
    "Live TV": ["threadfin"],
    "Monitoring": ["lanxang", "uptime-kuma", "tracearr", "netdata", "glances", "ntfy"],
    "Security": ["authelia", "vaultwarden"],
    "Infrastructure": ["traefik", "filebrowser", "portainer", "adguardhome", "pihole", "guacamole"],
}

# Which tab each Homepage group lands on in the generated settings.yaml
# `layout:`. A tabbed dashboard beats one long scroll once a stack has
# more than a handful of services. Only groups with at least one enabled
# service get a layout entry (Homepage renders an empty header for a
# group it can't find tiles for). Column counts: 3 everywhere except the
# wide *arr row. All of this is a starting point - settings.yaml is
# seeded once and never overwritten, same as services.yaml.
_HOMEPAGE_TABS: dict[str, str] = {
    "By IP": "By IP",
    "Media": "Media",
    "Reading": "Media",
    "Media Management": "Media",
    "Downloads": "Media",
    "Live TV": "Media",
    "Monitoring": "System",
    "Security": "Admin",
    "Infrastructure": "Admin",
    "Guides": "Admin",
    "Reference": "Admin",
}
_HOMEPAGE_COLUMNS: dict[str, int] = {"Media Management": 4}

_HOMEPAGE_PORTS: dict[str, int] = {
    "jellyfin": 8096,
    "radarr": 7878,
    "sonarr": 8989,
    "prowlarr": 9696,
    "qbittorrent": 8080,
    "sabnzbd": 8081,
    "seerr": 5055,
    "bazarr": 6767,
    "lidarr": 8686,
    "readarr": 8787,
    "uptime-kuma": 3001,
    "homepage": 3000,
    "authelia": 9091,
    "maintainerr": 6246,
    "lanxang": 8420,
    "metube": 8081,
    "downtify": 8000,
    "vaultwarden": 8222,
    "dashy": 4000,
    "filebrowser": 8082,
    "pihole": 8053,
    "tracearr": 3002,
    "threadfin": 34400,
    "portainer": 9000,
    "adguardhome": 3000,
    "guacamole": 8087,
    "recyclarr": 9898,
    "decluttarr": 9899,
    "flaresolverr": 8191,
    "netdata": 19999,
    "glances": 61208,
    "navidrome": 4533,
    "komga": 25600,
    "kavita": 5000,
    "suwayomi": 4567,
    "mylar3": 8090,
    "lazylibrarian": 5299,
    "slskd": 5030,
    "calibre-web-automated": 8084,
    "ntfy": 8095,
    "watchtower": 8080,
    "gluetun": 8888,
    "tailscale": 41641,
    "cloudflared": 8080,
    "crowdsec": 8080,
    # Deliberately no "traefik" entry - its dashboard has no
    # independent host-published port (see _service_href()'s
    # api.insecure security note), so it has no non-routed fallback
    # the way every other service here does.
}

# One real, plain-language sentence per service - gethomepage.dev's own
# documented `description:` field, shown under the tile name so a tile
# is identifiable by what it does, not just its (sometimes opaque, e.g.
# "Prowlarr") name. Covers every key that can ever appear in
# _HOMEPAGE_GROUPS above - a KeyError here means a group was extended
# without adding the matching description, same "every real key stays
# in sync" discipline _HOMEPAGE_PORTS already follows.
_HOMEPAGE_DESCRIPTIONS: dict[str, str] = {
    "jellyfin": "Stream your movies, TV, and music",
    "seerr": "Request new movies and shows",
    "radarr": "Automatically finds and manages your movie library",
    "sonarr": "Automatically finds and manages your TV library",
    "lidarr": "Automatically finds and manages your music library",
    "readarr": "Automatically finds and manages your book library",
    "prowlarr": "Indexer manager shared by every *arr app",
    "bazarr": "Automatically finds and manages subtitles",
    "qbittorrent": "Torrent download client",
    "sabnzbd": "Usenet download client",
    "uptime-kuma": "Uptime monitoring for your services",
    "authelia": "Login protecting every routed service",
    "traefik": "Reverse proxy routing and dashboard",
    "maintainerr": "Automatically cleans up unwatched or unwanted media",
    "lanxang": "Network map, device triage and ops assistant",
    "metube": "Download videos from YouTube, Facebook, and hundreds of other sites straight into your library",
    "downtify": "Download Spotify tracks/playlists straight into your library",
    "netdata": "Real-time CPU, RAM, disk, network, and temperature monitoring",
    "glances": "Lightweight system monitor - CPU, RAM, per-mount disk I/O, network, sensors, top processes (also powers Homepage's Glances widgets)",
    "ntfy": "Self-hosted push notifications - a simple webhook target for Watchtower, Uptime Kuma, backup scripts, or anything else that can POST a message",
    "navidrome": "Self-hosted music streaming server, Subsonic-API compatible with most mobile/desktop clients",
    "komga": "Comic, manga, and ebook library server with a polished web reader and OPDS for mobile apps",
    "kavita": "Self-hosted manga, comics, and ebook reader server",
    "suwayomi": "Self-hosted Tachiyomi/Mihon - browse online manga sources, read in the browser, download chapters to disk as CBZ",
    "mylar3": "Comic/manga PVR - tracks series and auto-downloads new issues through Prowlarr and your torrent client",
    "lazylibrarian": "Ebook and audiobook PVR - tracks authors/series and auto-downloads through Prowlarr; the maintained Readarr alternative",
    "calibre-web-automated": "Calibre ebook library with auto-ingest, format conversion, and a web reader (often pairs with LazyLibrarian)",
    "slskd": "Soulseek client for music - searchable from Lidarr via the slskd plugin, or browse and download by hand",
    "vaultwarden": "Password manager for every service login this stack creates",
    "filebrowser": "Web-based file manager for browsing and managing your media folders",
    "pihole": "DNS-level ad blocker with recursive DNS resolver (Unbound)",
    "tracearr": "Real-time stream analytics for Jellyfin/Plex/Emby (Tautulli/Jellystat replacement)",
    "threadfin": "M3U/IPTV proxy - emulates HDHomeRun tuner for Jellyfin/Plex/Emby live TV",
    "portainer": "Container management UI - deploy, monitor, and manage Docker containers",
    "adguardhome": "Network-wide ad blocking & DNS filtering with per-client stats",
    "guacamole": "Browser-based remote desktop (RDP/VNC/SSH) into machines on your LAN",
    "recyclarr": "TRaSH Guides sync for Radarr/Sonarr",
    "decluttarr": "Download queue cleanup for Radarr/Sonarr",
    "flaresolverr": "CAPTCHA solver for indexers",
    "byparr": "Cloudflare challenge solver - drop-in FlareSolverr replacement (same API), actively maintained",
    "whisper": "Speech-to-text subtitle generator for Bazarr when no subtitles exist anywhere",
    "watchtower": "Automatic container updates",
    "gluetun": "VPN client for WireGuard/OpenVPN",
    "tailscale": "Private network mesh VPN",
    "cloudflared": "Cloudflare Tunnel for secure remote access",
    "crowdsec": "Intrusion protection for your services",
    "homepage": "Homarr dashboard - customizable start page for all your services",
    "dashy": "Dashy dashboard - beautiful, customizable service dashboard",
}


@dataclass
class GenerationConfig:

    tier: TierDefinition
    media_path: str
    puid: int
    pgid: int
    timezone: str
    enabled_optional: set[str] = field(default_factory=set)
    gpu_vendor: str | None = None
    custom_services: set[str] | None = None
    # Logical CPUs of the host the stack is generated for (None = don't scale). Only used to
    # give software (no-GPU) Jellyfin transcoding more headroom than the tier default.
    cpu_count: int | None = None
    domain: str | None = None
    auth_username: str | None = None
    auth_password_hash: str | None = None
    auth_users: list[dict] = field(default_factory=list)
    cloudflare_dns: bool = False
    cloudflare_email: str | None = None
    port_overrides: dict[str, int] = field(default_factory=dict)
    homepage_private: bool = False
    dashy_private: bool = False
    # VPN (gluetun) configuration
    vpn_service_provider: str | None = None
    vpn_type: str | None = None
    wireguard_private_key: str | None = None
    wireguard_addresses: str | None = None
    openvpn_user: str | None = None
    openvpn_password: str | None = None

    # Travel tier only (ignored by every other tier).
    ram_gb: float | None = None
    hostname: str = "vulcan"
    travel_ip: str | None = None
    kiosk: bool = False


def resolve_ports(config: GenerationConfig) -> dict[str, int]:
    """
    _HOMEPAGE_PORTS is already the single real registry of every
    service's default host port (used for Homepage tiles/the
    post-start summary/the Uptime Kuma reference) - port remapping
    reuses it rather than inventing a second table that could drift
    out of sync. config.port_overrides wins per-key when present; a
    conflict-remediation flow (CLI/TUI) is the only real caller that
    ever sets it. Deliberately no "traefik" key - see _HOMEPAGE_PORTS's
    own comment for why it was never in that table to begin with, and
    80/443 aren't safely remappable the same way (Let's Encrypt HTTP-01
    assumptions, and every routed https://service.domain URL scheme
    already assumes standard ports).
    """

    return {**_HOMEPAGE_PORTS, **config.port_overrides}


def _detect_port_conflicts() -> dict[str, int] | None:
    """
    Scans _HOMEPAGE_PORTS for duplicate port values (two services
    configured to use the same host port) and returns a
    port_overrides dict remapping the second-occurring service to
    the next available port above 3000, so the generated compose
    file never has two services binding to the same port. Returns
    None when there are no conflicts.
    """

    port_to_service: dict[int, str] = {}
    conflicts: dict[str, int] = {}

    for service, port in _HOMEPAGE_PORTS.items():
        if port in port_to_service:
            conflicts[service] = port
        else:
            port_to_service[port] = service

    if not conflicts:
        return None

    overrides: dict[str, int] = {}
    used_ports = set(_HOMEPAGE_PORTS.values())

    for service, port in sorted(conflicts.items(), key=lambda item: list(_HOMEPAGE_PORTS.keys()).index(item[0])):
        new_port = find_next_available_port(port, used_ports)
        if new_port is not None:
            overrides[service] = new_port
            used_ports.add(new_port)

    return overrides if overrides else None


def find_next_available_port(excluded_port: int, used_ports: set[int]) -> int | None:
    """
    Find the next available port starting from excluded_port + 1,
    skipping any already in use. No leading underscore (unlike most of
    this module's helpers) because cli.py needs it directly for live
    conflict resolution against another host process, not just this
    module's own self-contained default-table dedup.
    """

    port = excluded_port + 1
    max_port = 65535

    while port <= max_port:
        if port not in used_ports:
            return port
        port += 1

    return None


def default_puid_pgid() -> tuple[int, int]:

    return os.getuid(), os.getgid()


def default_timezone() -> str:

    try:
        return Path("/etc/timezone").read_text().strip()
    except OSError:
        pass

    try:
        target = Path("/etc/localtime").resolve()
        return str(target).split("zoneinfo/", 1)[1]
    except (OSError, IndexError):
        return "UTC"


def enabled_service_keys(config: GenerationConfig) -> set[str]:

    if config.custom_services is not None:
        keys = config.custom_services
    else:
        keys = {
            service.key for service in config.tier.services
            if not service.optional or service.key in config.enabled_optional
        }

    # One choke point for every path in (flags, --services, --from-plan).
    if config.tier.name == "travel":
        return keys - TRAVEL_EXCLUDED

    return keys


def link_host(config: GenerationConfig, detected_ip: str | None) -> str | None:
    """Host part of every generated link. A travel box moves between networks,
    so it gets <hostname>.local (Avahi answers it anywhere) instead of the IP
    it happened to have at build time."""

    if config.tier.name == "travel":
        return f"{config.hostname}.local"

    return detected_ip


def save_state(
    config: GenerationConfig, output_dir: Path, warnings: list[str] | None = None
) -> None:

    state = {
        "tier": config.tier.name,
        "media_path": config.media_path,
        "puid": config.puid,
        "pgid": config.pgid,
        "timezone": config.timezone,
        "enabled_optional": sorted(config.enabled_optional),
        "gpu_vendor": config.gpu_vendor,
        "custom_services": (
            sorted(config.custom_services) if config.custom_services is not None else None
        ),
        "domain": config.domain,
        "cloudflare_dns": config.cloudflare_dns,
        "cloudflare_email": config.cloudflare_email,
        "port_overrides": config.port_overrides,
        "homepage_private": config.homepage_private,
        "dashy_private": config.dashy_private,
        "hostname": config.hostname,
        "travel_ip": config.travel_ip,
        "kiosk": config.kiosk,
        # Only ever the *last* generate's warnings, not accumulated
        # across regenerates - `vulcan install-summary` reads this back
        # to show them once, in "Setup Complete", instead of them
        # scrolling by live under a whiptail progress panel. Empty list
        # (not omitted) when write_stack() hasn't finished computing
        # them yet - see write_stack()'s own second save_state() call.
        "warnings": warnings if warnings is not None else [],
        "generated_at": datetime.now(dt_timezone.utc).isoformat()
    }

    (output_dir / STATE_FILENAME).write_text(json.dumps(state, indent=2))


def _rename_old_service_keys(state: dict) -> dict:
    """Before Lanxang 2.0 its service key was "atlas" - a saved selection keeps working."""

    for field_name in ("enabled_optional", "custom_services"):

        if state.get(field_name) is not None:
            state[field_name] = sorted({"lanxang" if key == "atlas" else key for key in state[field_name]})

    return state


def load_previous_state(output_dir: Path) -> dict | None:
    """
    Never raises - missing file, corrupt JSON, or an unknown tier name
    (e.g. hand-edited) all just mean "no usable previous state."
    """

    try:

        state = json.loads((output_dir / STATE_FILENAME).read_text())
        assert state["tier"] in TIERS
        return _rename_old_service_keys(state)

    except (OSError, json.JSONDecodeError, KeyError, AssertionError, TypeError):
        return None


def export_plan(state: dict, path: Path) -> None:
    """
    A "plan" is the portable subset of saved state: every field
    _gather_generation_config()/_config_from_previous_state() read to
    rebuild a GenerationConfig, minus `warnings`/`generated_at` (purely
    informational, not a choice). Never contains secrets - those live
    only in stack/.env, generated separately by `vulcan configure` -
    so a plan is safe to commit to a repo or hand to someone else.
    """

    plan = {k: v for k, v in state.items() if k not in ("warnings", "generated_at")}
    plan["plan_version"] = 1
    path.write_text(json.dumps(plan, indent=2))


def load_plan(path: Path) -> dict | None:
    """
    Same defensive shape as load_previous_state() - a plan is meant to
    be hand-edited or come from someone else's machine, so a missing
    file, corrupt JSON, or unknown tier name is a clean None, not a
    crash. Unlike load_previous_state(), a caller that was explicitly
    given a plan path should treat None as an error to report, not
    silently fall back to "no previous state".
    """

    try:

        plan = json.loads(path.read_text())
        assert plan["tier"] in TIERS
        return _rename_old_service_keys(plan)

    except (OSError, json.JSONDecodeError, KeyError, AssertionError, TypeError):
        return None


def _move_old_lanxang_folder(output_dir: Path) -> bool:
    """
    Before Lanxang 2.0 its folder was config/atlas with atlas.yaml in it, and the
    seeded file referenced ${ATLAS_*}. Move it once so the inventory database and
    notes carry over; the original atlas.yaml stays beside it as atlas.yaml.bak.
    """

    old_dir = output_dir / "config" / "atlas"
    new_dir = output_dir / "config" / "lanxang"

    if not old_dir.is_dir() or new_dir.exists():
        return False

    old_dir.rename(new_dir)

    old_yaml = new_dir / "atlas.yaml"
    new_yaml = new_dir / "lanxang.yaml"

    if old_yaml.is_file() and not new_yaml.exists():

        new_yaml.write_text(old_yaml.read_text().replace("${ATLAS_", "${LANXANG_"))
        old_yaml.rename(new_dir / "atlas.yaml.bak")

    return True


def _preserved_vpn_value(output_dir: Path, key: str, default: str) -> str:

    try:
        existing = (output_dir / ".env").read_text()
    except OSError:
        return default

    for line in existing.splitlines():

        if line.startswith(f"{key}="):

            value = line.split("=", 1)[1]
            return value if value != "changeme" else default

    return default


def _jinja_env() -> Environment:

    return Environment(
        loader=FileSystemLoader(TEMPLATES_DIR),
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
        autoescape=False
    )


def _homepage_allowed_hosts(config: GenerationConfig, enabled: set[str], host_ip: str | None) -> str:
    """
    Recent Homepage images reject any request whose Host header isn't
    explicitly allowlisted (HOMEPAGE_ALLOWED_HOSTS) - found by actually
    starting a real container against a generated config, not assumed;
    without this, Homepage refuses every request outright regardless of
    how it's reached. Covers every real way Vulcan itself can put
    Homepage in front of a user: the bare host-published port (both
    "localhost" for local access and the real detected LAN IP for
    another device on the network), plus the routed Traefik hostname
    when domain routing is active.
    """

    hosts = ["localhost:3000"]

    if host_ip:
        hosts.append(f"{host_ip}:3000")

    if "traefik" in enabled and config.domain and not config.homepage_private:
        hosts.append(f"homepage.{config.domain}")

    if config.travel_ip:
        hosts.append(f"{config.travel_ip}:3000")

    return ",".join(hosts)


JELLYFIN_CPU_CAP = 12.0


def _limits_for(config: GenerationConfig) -> dict[str, dict[str, str]]:
    """Tier limits, except Jellyfin on a host with no GPU: software transcoding is CPU-bound, and
    the flat tier value (4 on Heavy) ran a 1080p x265->h264 transcode at 0.82x realtime on an
    88-thread host. Give it a quarter of the host's threads, never below the tier value, capped
    at JELLYFIN_CPU_CAP (12 measured 2.03x on that same file)."""

    limits = resource_limits_for(config.tier.name, config.cpu_count, config.ram_gb)

    if config.cpu_count and not config.gpu_vendor and "jellyfin" in limits:

        base = float(limits["jellyfin"]["cpus"])
        limits["jellyfin"]["cpus"] = f"{min(max(base, config.cpu_count // 4), JELLYFIN_CPU_CAP):.1f}"

    return limits


def render_netdata_route(config: GenerationConfig) -> str:
    """Traefik file-provider route for netdata (host network, invisible to the docker provider).
    Same entrypoints/TLS/middlewares every label-routed service gets."""

    enabled = enabled_service_keys(config)
    router = {
        "rule": f"Host(`netdata.{config.domain}`)",
        "entrypoints": ["websecure"] + (["tunnel"] if "cloudflared" in enabled else []),
        "tls": {"certResolver": "cloudflare"} if config.cloudflare_dns else True,
        "service": "netdata",
    }
    middlewares = [f"{m}@docker" for m in ("crowdsec", "authelia") if m in enabled]

    if middlewares:

        router["middlewares"] = middlewares

    route = {"http": {
        "routers": {"netdata": router},
        "services": {"netdata": {"loadBalancer": {"servers": [{"url": "http://host.docker.internal:19999"}]}}},
    }}

    return "# Generated by vulcan on every build - edits are overwritten.\n" + yaml.safe_dump(route, sort_keys=False)


def pin_travel_images(compose: str) -> str:
    """Swap each travel service's :latest image for its pinned tag and add
    `pull_policy: missing` to every service, so an offline `up -d` never tries
    to reach a registry."""

    for ref in TRAVEL_IMAGES.values():
        compose = compose.replace(f"image: {ref.rsplit(':', 1)[0]}:latest\n", f"image: {ref}\n")

    return re.sub(r"^(    image: \S+)$", r"\1\n    pull_policy: missing", compose, flags=re.M)


def render_compose(config: GenerationConfig, host_ip: str | None = None) -> str:

    template = _jinja_env().get_template("docker-compose.yml.j2")
    enabled = enabled_service_keys(config)
    travel = config.tier.name == "travel"
    ports = resolve_ports(config)

    rendered = template.render(
        enabled=enabled,
        limits=_limits_for(config),
        gpu_vendor=config.gpu_vendor,
        render_gid=(
            detect_render_group_gid() if config.gpu_vendor in ("amd", "intel") else None
        ),
        domain=config.domain,
        homepage_allowed_hosts=_homepage_allowed_hosts(config, enabled, host_ip),
        homepage_private=config.homepage_private,
        dashy_private=config.dashy_private,
        cloudflare_dns=config.cloudflare_dns,
        cloudflare_email=config.cloudflare_email,
        tunnel_entrypoints=",tunnel" if "cloudflared" in enabled else "",
        ports=ports,
        docker_gid=detect_docker_group_gid() if "lanxang" in enabled else None,
        travel=travel,
        jellyfin_published_url=f"http://{config.hostname}.local:{ports['jellyfin']}" if travel else None,
        tailscale_hostname=f"{config.hostname}-travel",
    )

    return pin_travel_images(rendered) if travel else rendered


def render_env(
    config: GenerationConfig,
    vpn_service_provider: str = "changeme",
    vpn_type: str = "wireguard",
    wireguard_private_key: str = "changeme",
    wireguard_addresses: str = "",
    tailscale_authkey: str = "changeme",
    cloudflare_dns_api_token: str = "changeme",
    cloudflare_acme_email: str = "changeme@example.com",
    vaultwarden_admin_token: str | None = None,
    vaultwarden_signups_allowed: str = "true",
    crowdsec_bouncer_key: str | None = None,
    watchtower_api_token: str | None = None,
    guac_postgres_password: str | None = None,
    tunnel_token: str = "changeme",
    pihole_webpassword: str | None = None,
    jellyfin_api_key: str = "",
    backup_offsite_target: str = "",
    backup_offsite_ssh_key: str = "",
    lanxang_ollama_host: str = "",
    lanxang_model: str = "qwen3:8b",
    lanxang_scan_minutes: str = "15",
    travel_sync_from: str = "",
    travel_sync_path: str = "/mnt/media/media",
    travel_sync_max_gb: str = "200",
    travel_sync_min_free_gb: str = "20",
    kiosk_jellyfin_password: str | None = None
) -> str:

    template = _jinja_env().get_template("env.j2")
    enabled = enabled_service_keys(config)

    return template.render(
        media_path=config.media_path,
        puid=config.puid,
        pgid=config.pgid,
        timezone=config.timezone,
        # Real, pre-existing bug fixed here: this used to check
        # config.enabled_optional directly, which custom mode never
        # populates (custom mode uses config.custom_services instead -
        # see enabled_service_keys()) - a custom-mode stack with
        # Gluetun enabled rendered a compose file referencing
        # ${VPN_SERVICE_PROVIDER}/etc. that .env never actually
        # defined. enabled_service_keys(config) is correct for both
        # the tier+enabled_optional path and the custom_services path,
        # matching what render_compose() already uses.
        gluetun_enabled="gluetun" in enabled,
        vpn_service_provider=vpn_service_provider,
        vpn_type=vpn_type,
        wireguard_private_key=wireguard_private_key,
        wireguard_addresses=wireguard_addresses,
        tailscale_enabled="tailscale" in enabled,
        tailscale_authkey=tailscale_authkey,
        cloudflare_dns_enabled=config.cloudflare_dns,
        cloudflare_dns_api_token=cloudflare_dns_api_token,
        cloudflare_acme_email=cloudflare_acme_email,
        vaultwarden_enabled="vaultwarden" in enabled,
        # Unlike Gluetun/Tailscale/Cloudflare's credentials, Vulcan can
        # generate a real admin token itself instead of a "changeme"
        # placeholder - same reasoning as Authelia's own JWT_SECRET/
        # SESSION_SECRET (installer/auth.py's generate_authelia_secrets).
        vaultwarden_admin_token=vaultwarden_admin_token or secrets.token_hex(32),
        vaultwarden_signups_allowed=vaultwarden_signups_allowed,
        crowdsec_enabled="crowdsec" in enabled,
        # Same reasoning as vaultwarden_admin_token above: this is a
        # shared secret between Traefik's bouncer plugin and CrowdSec's
        # own BOUNCER_KEY_TRAEFIK env var (which self-registers the
        # bouncer - no manual `cscli bouncers add` step needed), not a
        # credential for an external service, so Vulcan can generate a
        # real value instead of a "changeme" placeholder.
        crowdsec_bouncer_key=crowdsec_bouncer_key or secrets.token_hex(32),
        guacamole_enabled="guacamole" in enabled,
        # Guacamole's own Postgres - internal-only network, but a real random password anyway.
        guac_postgres_password=guac_postgres_password or secrets.token_hex(24),
        watchtower_enabled="watchtower" in enabled,
        # Bearer token for Watchtower's metrics API (Homepage's watchtower widget reads it).
        watchtower_api_token=watchtower_api_token or secrets.token_hex(24),
        cloudflared_enabled="cloudflared" in enabled,
        tunnel_token=tunnel_token,
        pihole_enabled="pihole" in enabled,
        pihole_webpassword=pihole_webpassword or secrets.token_hex(16),
        jellyfin_api_key=jellyfin_api_key,
        backup_offsite_target=backup_offsite_target,
        backup_offsite_ssh_key=backup_offsite_ssh_key,
        lanxang_enabled="lanxang" in enabled,
        lanxang_ollama_host=lanxang_ollama_host,
        lanxang_model=lanxang_model,
        lanxang_scan_minutes=lanxang_scan_minutes,
        travel_sync=config.tier.name == "travel",
        travel_sync_from=travel_sync_from,
        travel_sync_path=travel_sync_path,
        travel_sync_max_gb=travel_sync_max_gb,
        travel_sync_min_free_gb=travel_sync_min_free_gb,
        kiosk=config.tier.name == "travel",
        kiosk_jellyfin_password=kiosk_jellyfin_password or secrets.token_urlsafe(18)
    )


_LANXANG_NOTES_README = """\
# Notes for Lanxang

Lanxang searches everything in this folder (Markdown, text, scripts) and attaches the
best-matching parts to every `lanxang chat` question - so it answers from how *your*
setup works, not generic advice.

Good things to put here:

- `HOSTS.md` - your machines, IPs and what runs where (add it to
  `knowledge.pinned_paths` in lanxang.yaml so every question sees it).
- `incidents/` - one short file per problem you've solved: symptom, cause, how
  you found it, the fix. Files under `incidents/` rank first.
- Runbooks, restore steps, the scripts you run by hand.
"""


def render_lanxang_config(config: GenerationConfig) -> str:
    """
    Seeded once into config/lanxang/lanxang.yaml, never overwritten. ${VAR}
    references are expanded by Lanxang from the container environment
    (compose passes them in from .env), so no secret lands in this file.
    """

    enabled = enabled_service_keys(config)
    jellyfin = "true" if "jellyfin" in enabled else "false"

    return f"""\
# Lanxang - network map, inventory and `lanxang chat`. Seeded by vulcan once;
# edit freely, a regenerate won't overwrite it. Docs: github.com/Cyb3rRon1n/lanxang
name: {socket.gethostname() or "vulcan"}

intelligence:
  provider: ollama
  model: "${{LANXANG_MODEL:-qwen3:8b}}"
  ollama_host: "${{LANXANG_OLLAMA_HOST:-http://ollama:11434}}"   # set LANXANG_OLLAMA_HOST in .env

jellyfin:                      # playback diagnosis in chat (key from .env JELLYFIN_API_KEY)
  enabled: {jellyfin}
  url: http://jellyfin:8096
  api_key: "${{JELLYFIN_API_KEY}}"

knowledge:
  notes_paths: [/notes]        # = stack/config/lanxang/notes
  pinned_paths: []             # e.g. [/notes/HOSTS.md]
  auto_context: 3

proxmox:                       # a Proxmox host: create an API token, then enable
  enabled: false
  host: ""
  user: lanxang@pve
  token_name: lanxang
  token_value: ""
  verify_ssl: false

map:
  hosts: []                    # other machines to show on the map, e.g.
  #  - {{name: nas, address: 192.168.1.10, role: NAS, ports: [22, 5000]}}

scan:                          # LAN discovery by the lanxang-scan container (every LANXANG_SCAN_MINUTES)
  enabled: true
  subnets: []                  # empty = the host's LAN; e.g. [192.168.1.0/24]

notify:                        # Signal alerts for new devices / important devices going quiet
  signal:
    url: ""                    # signal-cli-rest-api, e.g. http://127.0.0.1:8080 (lanxang-scan uses host networking)
    number: ""
    recipients: []
"""


_HREF_PATHS = {"guacamole": "/guacamole/", "threadfin": "/web/", "lanxang": "/map"}

# dashboard-icons has no entry for these - fall back to Material Design Icons.
_HOMEPAGE_ICONS = {"lanxang": "mdi-radar"}

# Live widgets vulcan can wire with no API key to fill in.
_HOMEPAGE_WIDGETS = {
    # Lanxang's own read-only summary of its latest network map.
    "lanxang": {
        "type": "customapi",
        "url": "http://lanxang:8420/api/summary",
        "refreshInterval": 60000,
        "mappings": [
            {"field": "to_triage", "label": "To triage"},
            {"field": "devices_quiet", "label": "Quiet"},
            {"field": "hosts_up", "label": "Hosts up"},
            {"field": "containers_running", "label": "Containers"},
        ],
    },
}


def _service_href(key: str, config: GenerationConfig, host_ip: str | None) -> str | None:

    if key == "netdata":

        # network_mode: host (see the compose template) - never routed
        # through Traefik (no Docker-network identity for its provider
        # to discover) and never remappable via port_overrides (the
        # image binds 19999 directly on the host, not a `ports:`
        # mapping Vulcan renders) - always a direct host-port link,
        # unconditionally, unlike every other service's routed/
        # host-port branching below.
        return f"http://{host_ip or 'localhost'}:19999"

    enabled = enabled_service_keys(config)


    # A direct user request: Homepage (and only Homepage) stays off the
    # public routed set even with Traefik+domain active for every other
    # service - the point is that a stranger who reaches the bare
    # domain lands on Jellyfin, not a dashboard listing every other
    # service running. Still reachable via its own host-published port
    # (Tailscale/LAN), just never gets a public homepage.<domain> route.
    homepage_kept_private = key == "homepage" and config.homepage_private

    # Same reasoning, same opt-out-by-default question, for Dashy -
    # a second dashboard means a second "shouldn't be the thing a
    # stranger lands on" decision, asked independently of Homepage's.
    dashy_kept_private = key == "dashy" and config.dashy_private

    routed = (
        "traefik" in enabled and config.domain
        and not homepage_kept_private and not dashy_kept_private
    )

    # Apps whose web UI isn't at "/" - a tile pointing at the root lands on a 404 (Guacamole's
    # Tomcat has no ROOT context) or on machine-facing XML (Threadfin's HDHomeRun endpoint).
    path = _HREF_PATHS.get(key, "")

    if routed:
        return f"https://{key}.{config.domain}{path}"

    ports = resolve_ports(config)

    if key not in ports:

        # No non-routed fallback exists for this service - e.g.
        # Traefik's own dashboard, which is only ever reachable
        # through Traefik's routing itself, never a plain host port
        # (see the "--api.insecure=true" security note this project
        # deliberately avoided).
        return None

    return f"http://{host_ip or 'localhost'}:{ports[key]}{path}"


def render_homepage_services(config: GenerationConfig, host_ip: str | None) -> str:

    enabled = enabled_service_keys(config)
    display_names = {service.key: service.display_name for service in ALL_SERVICES}

    groups = []

    for group_name, keys in _HOMEPAGE_GROUPS.items():

        items = []

        for key in keys:

            if key not in enabled:
                continue

            href = _service_href(key, config, host_ip)

            if href is None:
                continue

            tile = {
                "href": href,
                "icon": _HOMEPAGE_ICONS.get(key, f"{key}.png"),
                "description": _HOMEPAGE_DESCRIPTIONS[key]
            }

            if key in _HOMEPAGE_WIDGETS:
                tile["widget"] = _HOMEPAGE_WIDGETS[key]

            items.append({display_names[key]: tile})

        if items:
            groups.append({group_name: items})

    # Travel: a Homepage tile carries one link, so the "by IP" twins (for
    # devices that can't resolve .local) get their own group and tab.
    if config.travel_ip:

        by_ip = []

        for key in dict.fromkeys(k for keys in _HOMEPAGE_GROUPS.values() for k in keys):

            href = _service_href(key, config, config.travel_ip) if key in enabled else None

            if href:
                by_ip.append({f"{display_names[key]} (by IP)": {
                    "href": href,
                    "icon": _HOMEPAGE_ICONS.get(key, f"{key}.png"),
                    "description": f"Same as above, at {config.travel_ip}",
                }})

        if by_ip:
            groups.append({"By IP": by_ip})

    # Always present, regardless of what's enabled - documentation, not
    # a service with an enabled/disabled state. Points at the real
    # walkthrough doc in the repo (a raw GitHub URL - GitHub renders
    # Markdown blobs in-browser automatically, no mkdocs/Pages site
    # needed for this to work today).
    groups.append({
        "Guides": [{
            "Setup Walkthrough": {
                "href": WALKTHROUGH_URL,
                "icon": "github.png",
                "description": "Suggested order to configure every service after install"
            }
        }]
    })

    return yaml.safe_dump(groups, sort_keys=False)


def _homepage_populated_groups(config: GenerationConfig, host_ip: str | None) -> list[str]:
    """Group names that render_homepage_services() will actually put a
    tile in, in order - plus 'Guides', which is always present."""

    enabled = enabled_service_keys(config)

    populated = [
        group_name
        for group_name, keys in _HOMEPAGE_GROUPS.items()
        if any(key in enabled and _service_href(key, config, host_ip) for key in keys)
    ]
    if config.travel_ip and any(key in enabled for keys in _HOMEPAGE_GROUPS.values() for key in keys):
        populated.append("By IP")
    populated.append("Guides")

    return populated


def render_homepage_settings(config: GenerationConfig, host_ip: str | None = None) -> str:
    """
    Seeded once into config/homepage/settings.yaml, never overwritten. A
    tabbed dark dashboard rather than Homepage's default single
    untabbed light page - which is a long scroll the moment a stack has
    more than a handful of services.

    `layout:` only lists groups that actually have tiles - Homepage
    renders a bare header for a group it can't find any tile for. The
    Reference group (bookmarks.yaml) is always listed since bookmarks
    are always seeded.
    """

    layout: dict[str, dict] = {}

    for group in [*_homepage_populated_groups(config, host_ip), "Reference"]:
        entry: dict = {"tab": _HOMEPAGE_TABS.get(group, "Admin"), "style": "row"}
        entry["columns"] = _HOMEPAGE_COLUMNS.get(group, 3)
        layout[group] = entry

    settings = {
        "title": "Homepage",
        "theme": "dark",
        "color": "slate",
        "headerStyle": "boxedWidgets",
        "useEqualHeights": True,
        "hideVersion": True,
        "disableUpdateCheck": True,
        "target": "_blank",
        "layout": layout,
    }

    return yaml.safe_dump(settings, sort_keys=False)


def render_homepage_bookmarks() -> str:
    """
    Seeded once into config/homepage/bookmarks.yaml, never overwritten.
    A Reference group (docs the operator will actually open) plus an
    empty-ish Quick Links group as a scaffold to add frequently-visited
    sites to. `icon:` accepts a dashboard-icons name (`github.png`),
    `mdi-<name>`, `si-<name>`, or a URL.
    """

    data = [
        {"Reference": [
            {"TRaSH Guides": [
                {"abbr": "TR", "icon": "mdi-tune-variant", "href": "https://trash-guides.info/"}]},
            {"Servarr Wiki": [
                {"abbr": "SW", "icon": "servarr.png", "href": "https://wiki.servarr.com/"}]},
            {"Vulcan": [
                {"abbr": "VU", "icon": "github.png",
                 "href": "https://github.com/Cyb3rRon1n/vulcan"}]},
        ]},
        {"Quick Links": [
            {"Example": [
                {"abbr": "EX", "icon": "mdi-bookmark-outline", "href": "https://example.com/"}]},
        ]},
    ]

    return yaml.safe_dump(data, sort_keys=False)


_HOMEPAGE_GUIDE = """\
# Homepage - Editing Guide

Edit these files through **FileBrowser** (`filebrowser.<your-domain>` ->
`homepage-config/`, or over SSH). Click a file, edit, **Save**. Homepage
reloads in ~2s - no restart. If the dashboard goes blank or a tile shows
an error after an edit, you almost certainly broke YAML **indentation**
(2 spaces per level, **never tabs**). Undo, re-save. Vulcan seeds every
file below once and then never touches it again.

## The files (most-edited first)

| File | What it controls |
|---|---|
| `services.yaml` | Every **tile** - apps, widgets, calendars |
| `settings.yaml` | **Tabs**, which group is on which tab, **column count**, order, title, theme, background |
| `bookmarks.yaml` | **Link tiles** (Quick Links, Reference) |
| `widgets.yaml` | The **top info row** (Array disk, Host stats, search) |
| `custom.css` / `custom.js` | Inject your own styling / scripts (both empty) |
| `docker.yaml`, `proxmox.yaml` | Auto-discovery credentials - leave alone |
| `logs/` | Runtime logs - ignore |

## services.yaml - the tiles

A list of **groups**, each a list of **tiles**. **Order in the file =
order on screen.** To move a tile, cut-and-paste its block.

### Plain link tile

```yaml
- Media:
    - Plex:
        href: https://plex.example.com
        icon: plex.png
        description: Streaming
```

### Tile with a live widget (the *arr pattern)

```yaml
    - Radarr:
        href: https://radarr.<your-domain>       # where clicking goes (browser-reachable)
        icon: radarr.png
        widget:
          type: radarr
          url: http://radarr:7878                 # internal address for data (container name)
          key: PUT_API_KEY_HERE                    # Radarr > Settings > General
```

**`href` = external HTTPS** (what your browser opens).
**`widget.url` = internal** `http://<container>:<port>` (Homepage fetches
data server-side, skipping the login).

### Icons

- `radarr.png` etc -> auto-pulled from dashboard-icons (just the app name)
- `mdi-calendar-month` -> Material Design Icons (pictogrammers.com/library/mdi)
- `si-spotify` -> Simple Icons (brand logos)
- a full `https://...` URL also works

### Weather tile (customapi + Open-Meteo, no API key)

```yaml
    - Weather:
        icon: mdi-weather-partly-cloudy
        widget:
          type: customapi
          url: https://api.open-meteo.com/v1/forecast?latitude=27.95&longitude=-82.46&current=temperature_2m,apparent_temperature&temperature_unit=fahrenheit
          refreshInterval: 600000
          mappings:
            - field: current.temperature_2m
              label: Temp
              format: number
              suffix: "F"
            - field: current.apparent_temperature
              label: Feels like
              format: number
              suffix: "F"
```

Set your own `latitude=` / `longitude=` in the URL. For two locations,
pass comma-separated pairs and prefix the fields with the index:
`latitude=27.95,36.74` then `field: "0.current.temperature_2m"` /
`field: "1.current.temperature_2m"`. **The default tile view shows only
the first 4 mappings.**

### "Recently Added" list (customapi dynamic-list, needs Jellyfin)

```yaml
    - Recently Added:
        icon: mdi-new-box
        widget:
          type: customapi
          url: http://jellyfin:8096/Users/PUT_JELLYFIN_USER_ID/Items/Latest?Limit=8&IncludeItemTypes=Movie,Series,Episode&api_key=PUT_KEY
          display: dynamic-list
          refreshInterval: 300000
          mappings:            # an object here, not a list
            name: Name
            label: Type
            limit: 8
            target: https://jellyfin.<your-domain>/web/#/details?id={Id}
```

Get the user id from `http://jellyfin:8096/Users?api_key=KEY`.

### Release calendar tile

```yaml
    - Release Calendar:
        icon: mdi-calendar-month
        widget:
          type: calendar
          view: monthly           # or: agenda
          integrations:
            - type: radarr
              service_group: Media Management   # must exactly match the group +
              service_name: Radarr              # tile name of a working Radarr tile
            - type: sonarr
              service_group: Media Management
              service_name: Sonarr
```

## settings.yaml - tabs & layout

`layout:` decides which **tab** each group is on and how many
**columns** it uses. A group here **must exist** in `services.yaml` or
`bookmarks.yaml` with the **exact same name**.

```yaml
layout:
  Media:
    tab: Media            # omit `tab:` = shows on every tab
    style: row
    columns: 3            # tiles per row
```

- **Move a group to another tab**: change its `tab:`.
- **New tab**: just use a new `tab:` name - the tab appears automatically.
- **Reorder groups on a tab**: reorder them in this block.
- **Background image / page title / theme**: top of this file.

## widgets.yaml - the top info row

Order in the file = left-to-right. Add a timezone clock by copying a
`- datetime:` block and changing `timeZone:`. **Gotchas**: the
`datetime` widget has **no `label` field**, and you **cannot** combine
`timeStyle` with `timeZoneName` - use `hour: numeric` +
`minute: "2-digit"`. The Host (Glances) widget's `url` is both the data
source **and** the click target, so it must be a browser-reachable
address (host LAN IP + `:61208`), not `http://glances:61208`.

## Recovery

Homepage broke after an edit? It's almost always YAML indentation. Undo
the change, re-save. Docs: gethomepage.dev/configs and
gethomepage.dev/widgets.
"""


def render_homepage_guide() -> str:
    """The GUIDE.md dropped into config/homepage/ so the operator can
    self-serve the files above without re-reading upstream docs."""

    return _HOMEPAGE_GUIDE


def render_dashy_config(config: GenerationConfig, host_ip: str | None) -> str:
    """
    Dashy's second-dashboard-alongside-Homepage counterpart to
    render_homepage_services() - a direct owner request for the same
    real pre-seeded-tile treatment Homepage already gets, not a lesser
    second-class option. Reuses the exact same _HOMEPAGE_GROUPS/
    _HOMEPAGE_DESCRIPTIONS tables (one real source of truth for what
    each service's tile says, not two that could drift apart) - only
    the output shape differs, since Dashy's real config schema
    (confirmed by reading a real container's own default
    /app/user-data/conf.yml, not assumed from docs) is `sections: [{name,
    icon, items: [{title, description, url, icon}]}]`, not Homepage's
    `[{group: [{title: {href, icon, description}}]}]`. `icon: favicon`
    is a real, documented Dashy feature (auto-fetches each site's own
    favicon) - used here instead of Homepage's dashboard-icons pack
    filenames, which Dashy doesn't read the same way.
    """

    enabled = enabled_service_keys(config)
    display_names = {service.key: service.display_name for service in ALL_SERVICES}

    sections = []

    for group_name, keys in _HOMEPAGE_GROUPS.items():

        items = []

        for key in keys:

            if key not in enabled:
                continue

            href = _service_href(key, config, host_ip)

            if href is None:
                continue

            items.append({
                "title": display_names[key],
                "description": _HOMEPAGE_DESCRIPTIONS[key],
                "url": href,
                "icon": "favicon"
            })

        if items:
            sections.append({"name": group_name, "items": items})

    sections.append({
        "name": "Guides",
        "items": [{
            "title": "Setup Walkthrough",
            "description": "Suggested order to configure every service after install",
            "url": WALKTHROUGH_URL,
            "icon": "favicon"
        }]
    })

    return yaml.safe_dump({
        "pageInfo": {"title": "Vulcan"},
        "appConfig": {"theme": "colorful"},
        "sections": sections
    }, sort_keys=False)


def render_authelia_users_database(
    username: str, displayname: str, password_hash: str,
    additional_users: list[dict] | None = None
) -> str:

    users = {
        username: {
            "disabled": False,
            "displayname": displayname,
            "password": password_hash,
            "email": f"{username}@localhost",
            "groups": ["admin"]
        }
    }

    for user in (additional_users or []):
        users[user["username"]] = {
            "disabled": False,
            "displayname": user.get("displayname", user["username"]),
            "password": user["password_hash"],
            "email": f"{user['username']}@localhost",
            "groups": user.get("groups", ["media"])
        }

    return yaml.safe_dump({"users": users}, sort_keys=False)


def render_authelia_configuration(config: GenerationConfig, host_ip: str | None) -> str:

    template = _jinja_env().get_template("authelia-configuration.yml.j2")

    cookie_domain = config.domain or host_ip or "127.0.0.1"

    enabled = enabled_service_keys(config)
    admin_only = sorted(ADMIN_ONLY_SERVICES & enabled) if config.domain else []

    return template.render(
        domain=config.domain,
        cookie_domain=cookie_domain,
        homepage_enabled="homepage" in enabled,
        admin_only_services=admin_only
    )

    # Authelia's own config validator fatally rejects a session cookie
    # domain that isn't a real domain (needs a period) or a real IP address -
    # rendering config.domain verbatim produced a literal "domain: 'None'"
    # whenever Authelia was enabled without one configured, which crash-loops
    # instead of the "starts but does nothing useful" the write_stack()
    # warning promises. Falling back to the real detected host IP (or the
    # loopback address if even that's unavailable) is a valid cookie domain
    # either way, so the container genuinely starts - it just can't be
    # reached usefully without Traefik + a real domain, same as documented.
    cookie_domain = config.domain or host_ip or "127.0.0.1"

    return template.render(
        domain=config.domain,
        cookie_domain=cookie_domain,
        homepage_enabled="homepage" in enabled_service_keys(config)
    )


_RECYCLARR_APPS = {"sonarr": 8989, "radarr": 7878}


def read_app_api_key(output_dir: Path, app: str) -> str | None:
    """An app's own API key from its config dir, or None before it first starts.

    The *arrs write <ApiKey> to config.xml on first start; SABnzbd writes
    `api_key = ...` to sabnzbd.ini.
    """

    if app == "sabnzbd":
        path, pattern = "sabnzbd.ini", r"(?m)^api_key = (\S+)"
    else:
        path, pattern = "config.xml", r"<ApiKey>([^<]+)</ApiKey>"

    try:
        match = re.search(pattern, (output_dir / "config" / app / path).read_text())
    except OSError:
        return None

    return match.group(1) if match else None


def fill_decluttarr_keys(output_dir: Path) -> list[str]:
    """Replace "CHANGEME" api_keys in decluttarr's config with each app's real key.

    Decluttarr has no env/secret substitution, so keys must be literal in
    config.yaml. Edits in place (comments and user edits survive) and only
    ever replaces CHANGEME. Returns the apps still on CHANGEME.
    """

    config_path = output_dir / "config" / "decluttarr" / "config.yaml"

    if not config_path.exists():
        return []

    text = config_path.read_text()
    original = text

    for app in ("radarr", "sonarr", "lidarr", "readarr", "sabnzbd"):

        key = read_app_api_key(output_dir, app)

        if key:
            text = re.sub(
                rf'(base_url: "http://{app}:\d+"\s*\n\s*api_key: )"CHANGEME"',
                lambda m: f'{m.group(1)}"{key}"',
                text
            )

    if text != original:
        config_path.write_text(text)

    return re.findall(r'base_url: "http://(\w+):\d+"\s*\n\s*api_key: "CHANGEME"', text)


def seed_recyclarr(output_dir: Path, enabled: set[str]) -> list[str]:
    """Pre-wire Recyclarr to the enabled *arrs and fill in their API keys.

    Recyclarr's own first-start scaffold points at http://localhost:8989,
    which inside its container is Recyclarr itself, so it fails nightly
    with "Connection refused" (found live on a real install). Keys live in
    secrets.yml; a CHANGEME placeholder is replaced by the app's real key
    once its config.xml exists (i.e. on any `vulcan build` after first
    start). Never touches a recyclarr.yml or a key the user wrote.
    Returns the apps still without a key.
    """

    recyclarr_dir = output_dir / "config" / "recyclarr"
    config_path = recyclarr_dir / "recyclarr.yml"
    secrets_path = recyclarr_dir / "secrets.yml"
    apps = [app for app in _RECYCLARR_APPS if app in enabled]

    if not apps:
        return []

    if not config_path.exists():

        recyclarr_dir.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            "# Seeded by Vulcan. Add custom_formats / quality_profiles per instance:\n"
            "# docker exec recyclarr recyclarr config list templates\n"
            + "".join(
                f"{app}:\n  {app}:\n    base_url: http://{app}:{_RECYCLARR_APPS[app]}\n"
                f"    api_key: !secret {app}_api_key\n"
                for app in apps
            )
        )
        secrets_path.write_text("".join(f"{app}_api_key: CHANGEME\n" for app in apps))
        secrets_path.chmod(0o600)

    if not secrets_path.exists():
        return []

    keys = yaml.safe_load(secrets_path.read_text()) or {}
    filled = False

    for app in apps:

        key = read_app_api_key(output_dir, app)

        if key and keys.get(f"{app}_api_key") == "CHANGEME":
            keys[f"{app}_api_key"] = key
            filled = True

    if filled:
        secrets_path.write_text("".join(f"{k}: {v}\n" for k, v in keys.items()))

    return [app for app in apps if keys.get(f"{app}_api_key") == "CHANGEME"]


def render_decluttarr_config(config: GenerationConfig) -> str:

    template = _jinja_env().get_template("decluttarr-config.yaml.j2")
    enabled = enabled_service_keys(config)

    return template.render(
        enabled=enabled,
        # Decluttarr's own config schema has no environment-variable
        # substitution mechanism (confirmed by reading the real,
        # current config_example.yaml directly, not assumed - api_key
        # values are always literal strings) - so unlike every other
        # credential in this project, a real key can't live in .env.
        # qBittorrent specifically needs its real container DNS name
        # when Gluetun owns its network namespace (network_mode:
        # service:gluetun), same reasoning _service_href() already
        # applies for Homepage - "qbittorrent" isn't a resolvable
        # hostname on the Docker network in that case, "gluetun" is.
        qbittorrent_base_url=(
            "http://gluetun:8080" if "gluetun" in enabled else "http://qbittorrent:8080"
        )
    )


def _uptime_kuma_reference(config: GenerationConfig, host_ip: str | None) -> str:

    enabled = enabled_service_keys(config)
    display_names = {service.key: service.display_name for service in ALL_SERVICES}

    lines = [
        f"  {display_names[key]}: {href}"
        for keys in _HOMEPAGE_GROUPS.values()
        for key in keys
        if key in enabled and key != "uptime-kuma"
        for href in [_service_href(key, config, host_ip)]
        if href is not None
    ]

    kuma_href = _service_href("uptime-kuma", config, host_ip)

    return (
        f"Uptime Kuma needs one-time setup: visit {kuma_href}, create an account, "
        "then add a monitor for each service you want to track. Your enabled services:\n"
        + "\n".join(lines)
    )


def render_stack_summary(config: GenerationConfig, host_ip: str | None) -> str:

    enabled = enabled_service_keys(config)
    display_names = {service.key: service.display_name for service in ALL_SERVICES}

    def line(label: str, key: str) -> str:

        href = _service_href(key, config, host_ip)

        if config.travel_ip and href:
            href += f"  (by IP: {_service_href(key, config, config.travel_ip)})"

        return f"  {label}: {href}"

    lines = []
    # A service can appear in more than one _HOMEPAGE_GROUPS bucket
    # (radarr in Events + Media Processing, gluetun in Network +
    # Infrastructure, ...), and homepage/dashy are emitted explicitly
    # below as well as sitting in a group - list each exactly once.
    seen: set[str] = set()

    if "homepage" in enabled:
        lines.append(line("Homepage (dashboard)", "homepage"))
        seen.add("homepage")

    if "dashy" in enabled:
        lines.append(line("Dashy (dashboard)", "dashy"))
        seen.add("dashy")

    for keys in _HOMEPAGE_GROUPS.values():
        for key in keys:
            if key in enabled and key not in seen:
                lines.append(line(display_names[key], key))
                seen.add(key)

    return "\n".join(lines)


def render_setup_order(config: GenerationConfig, host_ip: str | None) -> str:
    """
    A dependency-ordered "what to configure first" walkthrough, built
    from only the services this stack actually has enabled - real
    sequencing advice, not render_stack_summary()'s flat link list
    reordered. Config order matters here: Prowlarr's indexers before
    the *arr apps that query it, a working download client before
    anything expects one, Jellyfin's libraries before Seerr can
    request into them, dashboards last since they've nothing to show
    until everything above them is already running. Steps are numbered
    dynamically (not hardcoded "1./2./3.") so skipping a disabled
    service's step never leaves a gap in the sequence.
    """

    enabled = enabled_service_keys(config)
    display_names = {service.key: service.display_name for service in ALL_SERVICES}
    steps = []

    if "vaultwarden" in enabled:

        steps.append(
            f"Vaultwarden ({_service_href('vaultwarden', config, host_ip)}): create your "
            "account first - save every login below here as you create it, so nothing gets "
            "lost."
        )

    if "authelia" in enabled:

        steps.append(
            "Authelia: your admin login was already created during install - save it in "
            "Vaultwarden now if you enabled it above."
        )

    if "prowlarr" in enabled:

        steps.append(
            f"Prowlarr ({_service_href('prowlarr', config, host_ip)}): add your indexers "
            "first - Radarr/Sonarr/Lidarr/Readarr all query through it, so nothing else can "
            "search until this is done."
        )

    arr_apps = [key for key in ("radarr", "sonarr", "lidarr", "readarr") if key in enabled]

    if arr_apps:

        arr_list = ", ".join(
            f"{display_names[key]} ({_service_href(key, config, host_ip)})" for key in arr_apps
        )
        steps.append(
            f"{arr_list}: connect each to Prowlarr (Settings > Indexers) and set root "
            "folders, then save each app's own API key (Settings > General) into Vaultwarden."
        )

    download_clients = [key for key in ("qbittorrent", "sabnzbd") if key in enabled]

    if download_clients:

        dl_list = ", ".join(display_names[key] for key in download_clients)
        steps.append(
            f"{dl_list}: set a real login (not the image's default), set the save/complete "
            "path to /data/downloads (the image default /downloads isn't mounted, so the "
            "*arr apps can't follow finished downloads), then connect it to each *arr app "
            "above (Settings > Download Clients)."
        )

    if "gluetun" in enabled:

        steps.append(
            "Gluetun: if qBittorrent's web UI won't load at all (connection refused), "
            "this is why - Gluetun's firewall acts as a kill switch and blocks ALL "
            "traffic through it, including qBittorrent's own WebUI port, until the VPN "
            "actually connects. With the default VPN_SERVICE_PROVIDER/WIREGUARD_PRIVATE_KEY "
            "placeholders still in stack/.env, it never will. Set real VPN credentials, "
            "then check `docker compose logs gluetun` to confirm it connected."
        )

    if "bazarr" in enabled:

        steps.append(
            f"Bazarr ({_service_href('bazarr', config, host_ip)}): connect it to "
            "Radarr/Sonarr for subtitles once they have content to work with."
        )

    if "jellyfin" in enabled:

        authelia_note = (
            " - it's deliberately not behind Authelia even though other services are (see "
            "the warning above), so this is its real protection"
            if "authelia" in enabled else ""
        )
        steps.append(
            f"Jellyfin ({_service_href('jellyfin', config, host_ip)}): create libraries "
            "pointed at your media folders, then enable its own built-in two-factor "
            f"authentication (Dashboard > My Profile){authelia_note}."
        )

    if "seerr" in enabled:

        steps.append(
            f"Seerr ({_service_href('seerr', config, host_ip)}): connect it to "
            "Jellyfin and Radarr/Sonarr so requests can actually be fulfilled."
        )

    automation = [key for key in ("recyclarr", "decluttarr", "maintainerr") if key in enabled]

    if automation:

        auto_list = ", ".join(display_names[key] for key in automation)
        steps.append(
            f"{auto_list}: automation on top of the *arr apps - configure these last, once "
            "Radarr/Sonarr are already working correctly."
        )

    downloaders = [key for key in ("metube", "downtify") if key in enabled]

    if downloaders:

        dl_list = ", ".join(
            f"{display_names[key]} ({_service_href(key, config, host_ip)})" for key in downloaders
        )
        steps.append(
            f"{dl_list}: point a Jellyfin library at their download folders (see the "
            "warnings above for exact paths)."
        )

    dashboards = [
        key for key in ("homepage", "dashy", "uptime-kuma", "netdata", "glances", "traefik") if key in enabled
    ]

    if dashboards:

        steps.append(
            "Homepage/Dashy/Uptime Kuma/Netdata/Glances/Traefik dashboard: check these last - they "
            "only have something to show once the services above are actually running."
        )

    if not steps:
        return ""

    numbered = "\n".join(f"{index}. {step}" for index, step in enumerate(steps, start=1))

    return (
        "Suggested setup order (do these roughly in sequence - later steps depend on "
        f"earlier ones being done first):\n{numbered}"
        f"\n\nFull walkthrough with more detail: {WALKTHROUGH_URL}"
    )


def write_stack(config: GenerationConfig, output_dir: Path = STACK_DIR) -> dict:

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    compose_path = output_dir / "docker-compose.yml"
    env_path = output_dir / ".env"

    # Computed once, up front - render_compose() needs it now too
    # (HOMEPAGE_ALLOWED_HOSTS), not just the warnings/Homepage-tile
    # logic further down that already used to be its first use.
    host_ip = link_host(config, detect_host_ip())

    # Auto-resolve port conflicts before generating the compose file -
    # if two services (e.g. SABnzbd + MeTube) are configured to use the
    # same host port, remap the second-occurring one to the next available
    # port so the generated stack never fails on `docker compose up -d`
    # with "Bind for ... port is already allocated".
    conflicts = _detect_port_conflicts()
    if conflicts is not None:
        config.port_overrides = conflicts

    # Read any existing .env before it gets overwritten - a real Gluetun
    # VPN credential the user already filled in must survive a regenerate,
    # not get reset back to a placeholder.
    env_content = render_env(
        config,
        vpn_service_provider=_preserved_vpn_value(output_dir, "VPN_SERVICE_PROVIDER", "changeme"),
        vpn_type=_preserved_vpn_value(output_dir, "VPN_TYPE", "wireguard"),
        wireguard_private_key=_preserved_vpn_value(output_dir, "WIREGUARD_PRIVATE_KEY", "changeme"),
        wireguard_addresses=_preserved_vpn_value(output_dir, "WIREGUARD_ADDRESSES", ""),
        tailscale_authkey=_preserved_vpn_value(output_dir, "TS_AUTHKEY", "changeme"),
        cloudflare_dns_api_token=_preserved_vpn_value(output_dir, "CF_DNS_API_TOKEN", "changeme"),
        cloudflare_acme_email=_preserved_vpn_value(
            output_dir, "CLOUDFLARE_ACME_EMAIL", config.cloudflare_email or "changeme@example.com"
        ),
        # None (not a placeholder default) so render_env() only
        # generates a fresh random token when .env genuinely has none
        # yet - a real existing token, or a user's own turned-off
        # signups, must survive a regenerate the same way Gluetun's
        # real VPN credentials already do above.
        vaultwarden_admin_token=(
            _preserved_vpn_value(output_dir, "VAULTWARDEN_ADMIN_TOKEN", "") or None
        ),
        vaultwarden_signups_allowed=_preserved_vpn_value(
            output_dir, "VAULTWARDEN_SIGNUPS_ALLOWED", "true"
        ),
        crowdsec_bouncer_key=(
            _preserved_vpn_value(output_dir, "CROWDSEC_BOUNCER_KEY", "") or None
        ),
        watchtower_api_token=(
            _preserved_vpn_value(output_dir, "WATCHTOWER_API_TOKEN", "") or None
        ),
        # Must survive rebuilds: the database was initialised with it on first start.
        guac_postgres_password=(
            _preserved_vpn_value(output_dir, "GUAC_POSTGRES_PASSWORD", "") or None
        ),
        tunnel_token=_preserved_vpn_value(output_dir, "TUNNEL_TOKEN", "changeme"),
        pihole_webpassword=(
            _preserved_vpn_value(output_dir, "PIHOLE_WEBPASSWORD", "") or None
        ),
        # User-filled, optional - must survive a rebuild (unknown .env keys are dropped).
        jellyfin_api_key=_preserved_vpn_value(output_dir, "JELLYFIN_API_KEY", ""),
        backup_offsite_target=_preserved_vpn_value(output_dir, "BACKUP_OFFSITE_TARGET", ""),
        backup_offsite_ssh_key=_preserved_vpn_value(output_dir, "BACKUP_OFFSITE_SSH_KEY", ""),
        # Before Lanxang 2.0 these were ATLAS_* (and before that ATLAS_REFRESH_MINUTES):
        # read the old name when .env doesn't have the new one yet.
        lanxang_ollama_host=_preserved_vpn_value(
            output_dir, "LANXANG_OLLAMA_HOST", _preserved_vpn_value(output_dir, "ATLAS_OLLAMA_HOST", "")
        ),
        lanxang_model=_preserved_vpn_value(
            output_dir, "LANXANG_MODEL", _preserved_vpn_value(output_dir, "ATLAS_MODEL", "qwen3:8b")
        ),
        lanxang_scan_minutes=_preserved_vpn_value(
            output_dir, "LANXANG_SCAN_MINUTES",
            _preserved_vpn_value(
                output_dir, "ATLAS_SCAN_MINUTES",
                _preserved_vpn_value(output_dir, "ATLAS_REFRESH_MINUTES", "15")
            )
        ),
        # User-filled travel sync settings - must survive a rebuild.
        travel_sync_from=_preserved_vpn_value(output_dir, "TRAVEL_SYNC_FROM", ""),
        travel_sync_path=_preserved_vpn_value(output_dir, "TRAVEL_SYNC_PATH", "/mnt/media/media"),
        travel_sync_max_gb=_preserved_vpn_value(output_dir, "TRAVEL_SYNC_MAX_GB", "200"),
        travel_sync_min_free_gb=_preserved_vpn_value(output_dir, "TRAVEL_SYNC_MIN_FREE_GB", "20"),
        # The kiosk's Jellyfin user was created with it - keep it.
        kiosk_jellyfin_password=(
            _preserved_vpn_value(output_dir, "KIOSK_JELLYFIN_PASSWORD", "") or None
        )
    )

    compose_path.write_text(render_compose(config, host_ip))
    env_path.write_text(env_content)
    save_state(config, output_dir)

    # Before the config/<key> folders below are created - a fresh empty
    # config/lanxang would stop the old folder from moving.
    moved_lanxang = _move_old_lanxang_folder(output_dir)

    for key in enabled_service_keys(config):
        (output_dir / "config" / key).mkdir(parents=True, exist_ok=True)

    if "pihole" in enabled_service_keys(config):

        unbound_dir = output_dir / "config" / "pihole" / "unbound"
        unbound_dir.mkdir(parents=True, exist_ok=True)

        # klutchell/unbound listens on :53 out of the box. pihole runs in
        # unbound's network namespace (network_mode: service:unbound) and
        # pihole-FTL also wants :53 - so without this, FTL fails to bind
        # ("failed to create listening socket for port 53: Address in
        # use") and DNS is dead. The compose env already points pihole's
        # upstream at 127.0.0.1#5335; this is the other half. The image's
        # own unbound.conf `include`s custom.conf.d/*.conf, and `port:`
        # is last-wins, so this file alone moves it. Written once - a
        # hand-edited override survives a regenerate.
        unbound_conf = unbound_dir / "99-pihole-port.conf"

        if not unbound_conf.exists():
            unbound_conf.write_text("server:\n    port: 5335\n")

    if config.cloudflare_dns and "traefik" in enabled_service_keys(config):

        # Traefik requires acme.json to be mode 600, and refuses to
        # start (or silently can't obtain certs) if it's more open
        # than that - a well-documented real gotcha, not obscure.
        # Docker auto-creating a missing bind-mounted *file* is a
        # separate known trap this sidesteps entirely: this reuses the
        # existing ./config/traefik directory mount rather than a
        # dedicated acme.json file mount, so the directory always
        # exists by the time this runs. Only touched if missing -
        # never overwrite real, already-issued certificate data on a
        # regenerate.
        acme_path = output_dir / "config" / "traefik" / "acme.json"

        if not acme_path.exists():

            acme_path.write_text("{}")
            acme_path.chmod(0o600)

    media_path = Path(config.media_path)
    (media_path / "downloads").mkdir(parents=True, exist_ok=True)
    (media_path / "media" / "movies").mkdir(parents=True, exist_ok=True)
    (media_path / "media" / "tv").mkdir(parents=True, exist_ok=True)
    (media_path / "media" / "music").mkdir(parents=True, exist_ok=True)
    (media_path / "media" / "books").mkdir(parents=True, exist_ok=True)
    (media_path / "media" / "youtube").mkdir(parents=True, exist_ok=True)
    (media_path / "media" / "music" / "downtify").mkdir(parents=True, exist_ok=True)

    # The reading stack keeps one tree under media/books: comics/ (Mylar3),
    # manga/ (Suwayomi + hand-added), ebooks/ (LazyLibrarian). Komga reads
    # all three, Jellyfin's book library sees the lot.
    if any(k in enabled_service_keys(config) for k in ("komga", "mylar3", "suwayomi", "lazylibrarian", "calibre-web-automated")):
        (media_path / "media" / "books" / "comics").mkdir(parents=True, exist_ok=True)
        (media_path / "media" / "books" / "manga").mkdir(parents=True, exist_ok=True)
        (media_path / "media" / "books" / "ebooks").mkdir(parents=True, exist_ok=True)

    if "slskd" in enabled_service_keys(config):
        (media_path / "downloads" / "slskd" / "complete").mkdir(parents=True, exist_ok=True)
        (media_path / "downloads" / "slskd" / "incomplete").mkdir(parents=True, exist_ok=True)

    if "calibre-web-automated" in enabled_service_keys(config):
        (media_path / "downloads" / "ebooks").mkdir(parents=True, exist_ok=True)

    warnings = []

    if "homepage" in enabled_service_keys(config):

        services_yaml_path = output_dir / "config" / "homepage" / "services.yaml"

        if not services_yaml_path.exists():

            services_yaml_path.write_text(render_homepage_services(config, host_ip))

            warnings.append(
                "Homepage was pre-seeded at stack/config/homepage/ - tiles "
                "(services.yaml), a tabbed dark layout (settings.yaml), a top "
                "info row (widgets.yaml), a bookmarks scaffold (bookmarks.yaml), "
                "and an editing guide (GUIDE.md). Edit them directly to customize; "
                "Vulcan won't overwrite them on a later regenerate. Add per-service "
                "widgets and API keys in services.yaml - GUIDE.md and "
                "docs/guides/homepage-widgets.md walk through it."
            )

        # A minimal top-of-page widget set: real host resources (disk
        # points at the media array via the /media:ro mount) + a search
        # box. Seeded once, never overwritten - same as services.yaml.
        widgets_yaml_path = output_dir / "config" / "homepage" / "widgets.yaml"

        if not widgets_yaml_path.exists():
            widgets_yaml_path.write_text(render_homepage_widgets(config, host_ip))

        # Tabbed dark layout + a bookmarks scaffold + an editing guide.
        # All seeded once, never overwritten.
        settings_yaml_path = output_dir / "config" / "homepage" / "settings.yaml"

        if not settings_yaml_path.exists():
            settings_yaml_path.write_text(render_homepage_settings(config, host_ip))

        bookmarks_yaml_path = output_dir / "config" / "homepage" / "bookmarks.yaml"

        if not bookmarks_yaml_path.exists():
            bookmarks_yaml_path.write_text(render_homepage_bookmarks())

        guide_path = output_dir / "config" / "homepage" / "GUIDE.md"

        if not guide_path.exists():
            guide_path.write_text(render_homepage_guide())

    if "dashy" in enabled_service_keys(config):

        dashy_config_path = output_dir / "config" / "dashy" / "conf.yml"

        if not dashy_config_path.exists():

            dashy_config_path.write_text(render_dashy_config(config, host_ip))

            warnings.append(
                "Dashy was pre-seeded with tiles for your enabled services at "
                "stack/config/dashy/conf.yml - edit it directly to customize further "
                "(themes, layout, more tiles); Vulcan won't overwrite it on a later "
                "regenerate. Runs as a fixed uid/gid 1000:1000 inside its container "
                "(no PUID/PGID support) - if your own PUID/PGID differ, you may need "
                "sudo to edit this file directly on the host."
            )

    if "uptime-kuma" in enabled_service_keys(config):
        warnings.append(_uptime_kuma_reference(config, host_ip))

    if "gluetun" in enabled_service_keys(config):

        # Real, pre-existing bug fixed here too, same root cause as
        # render_env()'s gluetun_enabled fix above: checking
        # config.enabled_optional directly meant a custom-mode stack
        # with Gluetun enabled never got this warning at all, even
        # though .env genuinely needed real credentials filled in.
        warnings.append(
            "Gluetun requires real VPN provider credentials in stack/.env "
            "before it will connect - see the TODO comments there."
        )

    if "tailscale" in enabled_service_keys(config):

        warnings.append(
            "Tailscale requires a real auth key in stack/.env (TS_AUTHKEY) before it will "
            "join your tailnet - generate one at "
            "https://login.tailscale.com/admin/settings/keys. Once connected, every "
            "host-published port in this stack (Jellyfin, Radarr, etc.) is reachable from "
            "any device on your tailnet at this host's Tailscale address, with no "
            "additional per-service setup."
        )

    if config.cloudflare_dns and not ("traefik" in enabled_service_keys(config) and config.domain):

        warnings.append(
            "Cloudflare DNS is enabled but Traefik isn't routing with a domain configured, "
            "so there's no certificate resolver actually in use - enable Traefik with a "
            "domain too for this to do anything."
        )

    elif config.cloudflare_dns:

        warnings.append(
            "Cloudflare DNS requires a real scoped API token in stack/.env "
            "(CF_DNS_API_TOKEN, needs Zone:DNS:Edit on your domain's zone) and a real "
            "contact email (CLOUDFLARE_ACME_EMAIL) before Traefik can request real "
            "Let's Encrypt certificates - see the TODO comments there. Until then, "
            "Traefik will fail to obtain a certificate and fall back to its self-signed "
            "default."
        )

    if "cloudflared" in enabled_service_keys(config) and "traefik" not in enabled_service_keys(config):

        warnings.append(
            "Cloudflare Tunnel is enabled but Traefik isn't - the tunnel has nothing to "
            "route to without it. Enable Traefik too."
        )

    elif "cloudflared" in enabled_service_keys(config):

        warnings.append(
            "Cloudflare Tunnel requires a real Tunnel token in stack/.env (TUNNEL_TOKEN) - "
            "create one at the Zero Trust dashboard's Networks > Tunnels > Create a tunnel > "
            "Docker tab. Then add a Public Hostname: subdomain '*' (or one per service), "
            "your domain, Service type HTTPS, URL 'traefik:8081', and under Additional "
            "application settings > TLS turn ON 'No TLS Verify' (Traefik serves its own "
            "self-signed cert on that entrypoint). HTTP (not HTTPS) 404s - every router "
            "requires TLS."
        )

        if config.domain and "authelia" in enabled_service_keys(config):

            warnings.append(
                f"After the tunnel is working, lock down admin endpoints in Zero Trust: "
                f"Access > Applications > Add an application for each management subdomain "
                f"(e.g. radarr.{config.domain}, homepage.{config.domain}) with an email OTP "
                f"or Google policy. Do NOT protect jellyfin.{config.domain} or "
                f"seerr.{config.domain} - native Jellyfin apps can't complete the "
                f"browser redirect, and Seerr uses Jellyfin's own auth. For family "
                f"access, create a second, hard-to-guess Jellyfin subdomain (e.g. "
                f"jellyfin-abc123.{config.domain}) with no Cloudflare Access policy."
            )

    if "traefik" in enabled_service_keys(config) and config.domain and "authelia" not in enabled_service_keys(config):

        warnings.append(
            f"Traefik's own dashboard is now reachable at https://traefik.{config.domain} "
            "with no login in front of it - enable Authelia too if you want that locked down, "
            "the same as every other routed service without it."
        )

    if "authelia" in enabled_service_keys(config):

        authelia_dir = output_dir / "config" / "authelia"
        generate_authelia_secrets(authelia_dir / "secrets")

        # Always regenerated, like docker-compose.yml itself - it is
        # fully derived from `config` (session cookie domain, authelia_url,
        # the per-service access_control rules, RBAC groups). Guarding it
        # with `if not exists()` meant a re-run that changed the domain
        # or the service list left Authelia rejecting every forward-auth
        # request ("no configured session cookie domain matches the url").
        # users_database.yml below stays guarded - that one holds real
        # hashed passwords a user may have hand-added.
        configuration_path = authelia_dir / "configuration.yml"
        rendered_authelia_config = render_authelia_configuration(config, host_ip)

        try:
            configuration_path.write_text(rendered_authelia_config)
        except PermissionError:
            # Authelia's official image runs as its own internal root and
            # can leave config/authelia/ root-owned - don't let one
            # un-writable file abort the whole regenerate (compose + .env
            # are already written). Warn loudly with the fix instead.
            if configuration_path.read_text() != rendered_authelia_config:
                warnings.append(
                    "Could not update stack/config/authelia/configuration.yml - it's "
                    "root-owned (Authelia's image runs as its own root). Authelia will "
                    "keep using the old domain/rules until you fix it: "
                    "`sudo chown -R $(id -u):$(id -g) stack/config/authelia` then "
                    "re-run the generate step."
                )

        users_database_path = authelia_dir / "users_database.yml"

        if not users_database_path.exists() and config.auth_username and config.auth_password_hash:

            users_database_path.write_text(
                render_authelia_users_database(
                    config.auth_username, config.auth_username, config.auth_password_hash,
                    additional_users=config.auth_users
                )
            )

        routed = "traefik" in enabled_service_keys(config) and config.domain

        if not routed:

            warnings.append(
                "Authelia is enabled but Traefik isn't routing with a domain configured, "
                "so nothing is actually protected and the login portal isn't reachable - "
                "Authelia will start but do nothing useful until Traefik and a domain are "
                "also enabled."
            )

        if config.auth_users and routed:

            warnings.append(
                f"Authelia RBAC is active: admin user '{config.auth_username}' has full access "
                f"to all services. {len(config.auth_users)} additional user(s) restricted to "
                "Jellyfin and Seerr only. Add more users by re-running with --auth-users "
                "or by editing stack/config/authelia/users_database.yml directly."
            )

    if moved_lanxang:

        warnings.append(
            "Lanxang's folder moved from stack/config/atlas to stack/config/lanxang (its "
            "data comes along; atlas.yaml is now lanxang.yaml, the original kept as "
            "atlas.yaml.bak). The containers are now lanxang and lanxang-scan - remove "
            "the old ones before starting: `docker rm -f atlas atlas-scan`, then "
            "`docker compose up -d`."
        )

    if "lanxang" in enabled_service_keys(config):

        lanxang_dir = output_dir / "config" / "lanxang"

        # Bind-mount targets must exist before `compose up`, or Docker creates
        # them root-owned and Lanxang (running as PUID) can't write its database.
        for sub in ("inventory", "reports", "logs", "notes"):
            (lanxang_dir / sub).mkdir(parents=True, exist_ok=True)

        lanxang_yaml = lanxang_dir / "lanxang.yaml"

        if not lanxang_yaml.exists():

            lanxang_yaml.write_text(render_lanxang_config(config))

            (lanxang_dir / "notes" / "README.md").write_text(_LANXANG_NOTES_README)

            warnings.append(
                "Lanxang was pre-seeded at stack/config/lanxang/lanxang.yaml - its map "
                "and Homepage tile work right away. For `lanxang chat`, set "
                "LANXANG_OLLAMA_HOST in .env; add your other machines under map.hosts "
                "and your own notes under config/lanxang/notes/. Vulcan won't overwrite it."
            )

    if "netdata" in enabled_service_keys(config):

        go_d_path = output_dir / "config" / "netdata" / "config" / "go.d.conf"

        if not go_d_path.exists():

            go_d_path.parent.mkdir(parents=True, exist_ok=True)
            go_d_path.write_text(_NETDATA_GO_D)

    if "netdata" in enabled_service_keys(config) and config.domain:

        # Regenerated every build (vulcan-owned, follows domain/middleware changes) - netdata runs
        # with network_mode: host, so it's routed through Traefik's file provider instead of labels.
        dynamic_dir = output_dir / "config" / "traefik" / "dynamic"
        dynamic_dir.mkdir(parents=True, exist_ok=True)
        (dynamic_dir / "netdata.yml").write_text(render_netdata_route(config))

    if "crowdsec" in enabled_service_keys(config):

        acquis_path = output_dir / "config" / "crowdsec" / "etc" / "acquis.yaml"

        if not acquis_path.exists():

            acquis_path.parent.mkdir(parents=True, exist_ok=True)
            acquis_path.write_text(_CROWDSEC_ACQUIS)

        # Each written once and never overwritten, like acquis.yaml - a hand-tuned whitelist survives
        # a regen. Only for services that are actually enabled.
        enrich_dir = output_dir / "config" / "crowdsec" / "etc" / "parsers" / "s02-enrich"
        whitelists = {
            "bouncer-403-whitelist.yaml": (_CROWDSEC_BOUNCER_403_WHITELIST, True),
            "jellyfin-browsing-whitelist.yaml": (
                _CROWDSEC_JELLYFIN_WHITELIST, "jellyfin" in enabled_service_keys(config)
            ),
            "seerr-browsing-whitelist.yaml": (
                _CROWDSEC_SEERR_WHITELIST, "seerr" in enabled_service_keys(config)
            ),
        }

        for name, (content, wanted) in whitelists.items():

            path = enrich_dir / name

            if wanted and not path.exists():

                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)

        routed = "traefik" in enabled_service_keys(config) and config.domain

        if not routed:

            warnings.append(
                "CrowdSec is enabled but Traefik isn't routing with a domain configured, so "
                "there's no traffic for it to protect yet - CrowdSec will start but block "
                "nothing until Traefik and a domain are also enabled."
            )

        else:

            warnings.append(
                "CrowdSec is watching Traefik's access log and will block IPs Traefik's "
                "bouncer plugin flags as malicious, on every routed service - including "
                "Jellyfin and Vaultwarden, which skip Authelia but not this. A real, "
                "randomly generated CROWDSEC_BOUNCER_KEY in stack/.env ties the two "
                "together automatically; nothing to fill in yourself. First requests after "
                "a fresh start may take a few seconds while CrowdSec finishes pulling its "
                "community blocklist collections. Traefik downloads the bouncer plugin from "
                "its own plugin catalog on first start (needs internet access, separate from "
                "the CrowdSec engine itself) - if requests aren't being filtered, check "
                "`docker compose logs traefik` for a \"Plugins are disabled\" error; this is "
                "a Traefik-side catalog issue, not something CrowdSec or Vulcan controls, and "
                "has been seen to fail even for Traefik's own official demo plugin. "
                "CrowdSec's own container has no PUID/PGID support - files under "
                "stack/config/crowdsec/ are root-owned, same as Authelia's and Dashy's."
            )

    if "sabnzbd" in enabled_service_keys(config):

        warnings.append(
            "SABnzbd needs your Usenet provider's server details entered through "
            "its own setup wizard on first login before it can download anything. "
            "Set its complete folder to /data/downloads (Config > Folders) so the "
            "*arr apps can follow finished downloads."
        )

    if "flaresolverr" in enabled_service_keys(config):

        warnings.append(
            "FlareSolverr needs no setup of its own, but nothing uses it until you "
            "wire it into Prowlarr: Settings > Indexers > add an Indexer Proxy > "
            "FlareSolverr, Host http://flaresolverr:8191/, give it a tag, then add "
            "that tag to each indexer that sits behind a Cloudflare challenge. "
            "FlareSolverr is only lightly maintained now - if it can't solve a "
            "given indexer, enable the optional Byparr service (a drop-in replacement "
            "with the same API) and point the proxy at http://byparr:8191/ instead."
        )

    if "guacamole" in enabled_service_keys(config):

        # Pre-create as the user: Postgres runs as PUID:PGID so its files stay readable by
        # `vulcan backup`, and Docker would otherwise create missing bind mounts as root.
        for sub in ("postgres", "initdb"):
            (output_dir / "config" / "guacamole" / sub).mkdir(parents=True, exist_ok=True)

        warnings.append(
            "Guacamole's first login is guacadmin / guacadmin - log in and change it immediately "
            "(Settings > Preferences), or better: create your own admin user, then delete guacadmin. "
            "The web UI is under /guacamole/ (the domain root 404s by design)."
        )

    if "byparr" in enabled_service_keys(config):

        warnings.append(
            "Byparr is a drop-in FlareSolverr replacement on the same API. Point Prowlarr at it: "
            "Settings > Indexers > add an Indexer Proxy > FlareSolverr, Host http://byparr:8191/, "
            "give it a tag, and add that tag to each indexer behind a Cloudflare challenge. "
            "Suwayomi is wired to it automatically."
        )

    if "whisper" in enabled_service_keys(config):

        warnings.append(
            "Whisper generates subtitles when no provider has any. Enable it in Bazarr: Settings > "
            "Providers > Whisper, Endpoint http://whisper:9000, timeout 3600. It is CPU-heavy - "
            "each episode takes minutes - so Bazarr only uses it as a last resort."
        )

    if "mylar3" in enabled_service_keys(config):

        mylar_config = output_dir / "config" / "mylar3" / "mylar" / "config.ini"

        if not mylar_config.exists():

            # LSIO mylar3 writes `http_host = localhost` on first run, so
            # CherryPy binds 127.0.0.1 only and the published port / a
            # Homepage tile / Prowlarr can't reach it. Seed just that one
            # key before first start; mylar fills in every other default
            # itself and never touches this file again once it owns it.
            mylar_config.parent.mkdir(parents=True, exist_ok=True)
            mylar_config.write_text("[Interface]\nhttp_host = 0.0.0.0\n")

        warnings.append(
            "Mylar3 was pre-seeded so it listens on all interfaces. Wire it up: "
            "Prowlarr > Settings > Apps > add Mylar (Prowlarr http://prowlarr:9696, "
            "Mylar http://mylar3:8090, API key from Mylar > Configuration), and set "
            "Mylar's download client + Comic Location (/data/media/books/comics) in "
            "its own Configuration. GetComics DDL (Configuration > Download Settings) "
            "is Mylar's best free source and needs no indexer."
        )

    if "suwayomi" in enabled_service_keys(config):

        warnings.append(
            "Suwayomi has no sources until you add an extension repo: Settings > "
            "Browse > Extension Repos > add "
            "https://raw.githubusercontent.com/keiyoushi/extensions/repo/index.min.json "
            "then install sources under Browse > Extensions. Downloaded chapters land "
            "in media/books/manga (Komga serves them too). It keeps Authelia in front "
            "by default - to run it as a public reader, set "
            "server.authMode = \"UI_LOGIN\" in stack/config/suwayomi/server.conf and "
            "drop authelia@docker via an override (see docs/integrations.md)."
        )

    if "slskd" in enabled_service_keys(config):

        slskd_config = output_dir / "config" / "slskd" / "slskd.yml"

        if not slskd_config.exists():

            slskd_config.parent.mkdir(parents=True, exist_ok=True)
            slskd_web_password = secrets.token_urlsafe(16)
            slskd_api_key = secrets.token_hex(24)
            slskd_config.write_text(
                "# slskd - fill in soulseek.username / soulseek.password with a\n"
                "# Soulseek account (any unused username auto-registers on first\n"
                "# connect). The web UI login and the Lidarr-plugin API key below\n"
                "# are pre-generated - keep them or change them.\n"
                "remote_configuration: false\n"
                "remote_file_management: true\n"
                "directories:\n"
                "  downloads: /data/downloads/slskd/complete\n"
                "  incomplete: /data/downloads/slskd/incomplete\n"
                "shares:\n"
                "  directories:\n"
                "    - /data/media/music\n"
                "soulseek:\n"
                "  username: CHANGEME\n"
                "  password: CHANGEME\n"
                "  listen_port: 50300\n"
                "transfers:\n"
                "  download:\n"
                "    destination:\n"
                "      permissions:\n"
                '        mode: "777"\n'
                "web:\n"
                "  authentication:\n"
                "    username: admin\n"
                f"    password: {slskd_web_password}\n"
                "    api_keys:\n"
                "      lidarr_plugin:\n"
                f"        key: {slskd_api_key}\n"
                "        cidr: 0.0.0.0/0,::/0\n"
                "        role: readwrite\n"
                "feature:\n"
                "  swagger: false\n"
            )

        warnings.append(
            "slskd was pre-seeded at stack/config/slskd/slskd.yml - open it and set "
            "soulseek.username / soulseek.password to a Soulseek account (any unused "
            "username registers itself on first connect). The web login is admin + the "
            "password in that file. To let Lidarr search Soulseek: pin Lidarr to the "
            "'nightly' image tag (plugins branch - one-way DB migration, back up "
            "stack/config/lidarr first), install "
            "https://github.com/allquiet-hub/Lidarr.Plugin.Slskd from System > Plugins, "
            "then add slskd as both a download client and an indexer (host slskd, port "
            "5030, the api_keys key from slskd.yml). See docs/integrations.md."
        )

    if "recyclarr" in enabled_service_keys(config):

        missing = seed_recyclarr(output_dir, enabled_service_keys(config))

        if missing:

            warnings.append(
                "Recyclarr is pre-wired to " + ", ".join(missing) + " at "
                "stack/config/recyclarr/recyclarr.yml, but no API key yet: start the stack, "
                "then run `vulcan build` again and the key is read from each app automatically "
                "(or paste it from the app's Settings > General into "
                "stack/config/recyclarr/secrets.yml). It syncs nothing until you add custom "
                "formats - `docker exec recyclarr recyclarr config list templates`."
            )

    if "decluttarr" in enabled_service_keys(config):

        decluttarr_config_path = output_dir / "config" / "decluttarr" / "config.yaml"

        if not decluttarr_config_path.exists():

            decluttarr_config_path.parent.mkdir(parents=True, exist_ok=True)
            decluttarr_config_path.write_text(render_decluttarr_config(config))

        missing = fill_decluttarr_keys(output_dir)
        warnings.append(
            "Decluttarr is pre-wired at stack/config/decluttarr/config.yaml. "
            + (
                "Still \"CHANGEME\" api_key for " + ", ".join(missing) + ": start the stack, then "
                "run `vulcan build` again and each key is read from the app automatically (or "
                "paste it from the app's Settings > General). "
                if missing else ""
            )
            + "It starts in test_run: true (a dry run - nothing is actually removed) - flip "
            "that to false once you've confirmed the config is right."
        )

    if "maintainerr" in enabled_service_keys(config):

        # Unlike Decluttarr/Recyclarr, Maintainerr has no config file
        # for Vulcan to pre-seed at all - Plex/Jellyfin/Emby
        # credentials, Radarr/Sonarr API keys, and cleanup rules are
        # all entered through its own web UI setup wizard on first
        # visit. Same "needs one-time setup, no secret to invent"
        # treatment as the Uptime Kuma reference warning, just without
        # that one's per-service URL list - Maintainerr's setup wizard
        # itself is where each *arr connection gets configured, so
        # there's nothing else useful to enumerate here.
        maintainerr_href = _service_href("maintainerr", config, host_ip)

        warnings.append(
            f"Maintainerr needs one-time setup: visit {maintainerr_href}, connect it to "
            "Jellyfin (or Plex/Emby) and Radarr/Sonarr through its own setup wizard, then "
            "create your library-cleanup rules there - nothing is pre-configured."
        )

    if "metube" in enabled_service_keys(config):

        metube_href = _service_href("metube", config, host_ip)

        warnings.append(
            f"MeTube downloads land in stack/media/youtube on the host - to see them in "
            f"Jellyfin, add a library there (Dashboard > Libraries > Add Media Library, "
            f"any content type works) pointed at /data/media/youtube. Paste a video or "
            f"playlist URL at {metube_href} to start a download."
        )

    if "downtify" in enabled_service_keys(config):

        downtify_href = _service_href("downtify", config, host_ip)

        warnings.append(
            f"Downtify downloads land in stack/media/music/downtify on the host, inside "
            f"your existing Music library path so Jellyfin picks them up automatically "
            f"(no new library needed) - if Lidarr is also enabled, it may flag this "
            f"subfolder as unmapped files on its own library scans; that's cosmetic, not "
            f"destructive, since Lidarr never auto-imports or deletes anything without "
            f"confirmation. Downtify's own image has no documented PUID/PGID support, so "
            f"downloaded files may land owned by root rather than PUID/PGID like every "
            f"other service here - Jellyfin's read-only mount is unaffected, but you may "
            f"need sudo to move/delete them directly on the host. Paste a track, album, or "
            f"playlist URL at {downtify_href} - no Spotify account or API key needed."
        )

    if "netdata" in enabled_service_keys(config):

        netdata_href = _service_href("netdata", config, host_ip)

        warnings.append(
            f"Netdata has real, meaningfully deeper host access than anything else in this "
            f"stack - SYS_PTRACE/SYS_ADMIN capabilities, read-only access to most of the "
            f"host filesystem, the Docker socket, and network_mode: host (so it's reachable "
            f"directly at {netdata_href}, not through Traefik or PUID/PGID like every other "
            f"service). This is what real-time system/temperature monitoring genuinely needs, "
            f"not excessive by accident - but it's a real tradeoff worth knowing about, not "
            f"hidden. No dashboard/login is pre-configured; it's ready to view as soon as the "
            f"container starts."
        )

    if "vaultwarden" in enabled_service_keys(config):

        vaultwarden_href = _service_href("vaultwarden", config, host_ip)

        warnings.append(
            f"Vaultwarden needs one-time setup: create your account at {vaultwarden_href} "
            f"first (this is also the best first stop after any install - save every other "
            f"service's login here as you create it), then set VAULTWARDEN_SIGNUPS_ALLOWED=false "
            f"in stack/.env and restart the container to stop accepting new signups. A real, "
            f"random VAULTWARDEN_ADMIN_TOKEN was already generated into stack/.env for its "
            f"admin panel at {vaultwarden_href}/admin. Like Jellyfin, Vaultwarden is "
            f"deliberately not routed through Authelia - its own official apps (browser "
            f"extension, mobile, desktop) log in directly and can't complete a browser SSO "
            f"redirect; its own master password (plus its own optional two-factor "
            f"authentication) is the real protection layer here."
        )

    if (
        "navidrome" in enabled_service_keys(config)
        and "authelia" in enabled_service_keys(config)
        and "traefik" in enabled_service_keys(config)
        and config.domain
    ):

        warnings.append(
            "Like Jellyfin, Navidrome is deliberately not routed through Authelia - every "
            "Subsonic-compatible mobile/desktop client (DSub, Substreamer, play:Sub, ...) "
            "authenticates directly against /rest/* with its own query-string token, not a "
            "browser login, and Navidrome's own docs call out excluding that path from "
            "forward-auth for exactly this reason. Its own login (created on first visit) is "
            "the real protection layer here instead."
        )

    if (
        "jellyfin" in enabled_service_keys(config)
        and "authelia" in enabled_service_keys(config)
        and "traefik" in enabled_service_keys(config)
        and config.domain
    ):

        warnings.append(
            "Jellyfin is deliberately not routed through Authelia, even though other "
            "services are - forward-auth's browser-redirect login breaks native Jellyfin "
            "apps on phones and TVs, which can't complete that redirect. Relying on "
            "Jellyfin's own login is the standard workaround; consider enabling Jellyfin's "
            "own built-in two-factor authentication (Dashboard > My Profile) for real "
            "protection on this one exposed service."
        )

    if (
        "seerr" in enabled_service_keys(config)
        and "jellyfin" in enabled_service_keys(config)
    ):

        warnings.append(
            "Seerr uses Jellyfin for login - any Jellyfin user can sign in with their "
            "Jellyfin credentials (Settings > General > Enable Jellyfin Sign-In). Set default "
            "new-user permissions to REQUEST only (Settings > Users > Default Permissions) so "
            "family can request movies/shows but can't manage libraries or settings. You can "
            "also set global request limits (e.g. 3 movies/week) in the same page."
        )

    if "readarr" in enabled_service_keys(config):

        warnings.append(
            "Readarr is pinned to a pre-release nightly build (lscr.io/linuxserver/readarr:0.4.19-nightly) "
            "since the project has never cut a stable release and LinuxServer's floating develop/nightly "
            "tags are currently dead - expect rougher edges than the rest of the stack. Recyclarr does not "
            "support Readarr, so its config isn't synced by Recyclarr even if you have it enabled."
        )

    if "traefik" in enabled_service_keys(config) and config.domain:

        warnings.append(
            f"Traefik is configured to route *.{config.domain} to your services, but Vulcan "
            f"doesn't create any DNS records for you - point each subdomain (e.g. "
            f"jellyfin.{config.domain}) at this host yourself. HTTPS uses Traefik's own "
            f"self-signed certificate by default (browsers will warn on first visit) - "
            f"Vulcan doesn't configure Let's Encrypt/ACME."
        )

        if "gluetun" in enabled_service_keys(config):

            warnings.append(
                "qBittorrent isn't routed through Traefik - it shares Gluetun's network "
                "namespace (network_mode: service:gluetun), which Traefik's Docker service "
                "discovery can't reliably resolve. Access it directly instead."
            )

    if config.gpu_vendor == "nvidia":

        warnings.append(
            "NVIDIA hardware transcoding requires the nvidia-container-toolkit "
            "to be installed and registered with Docker on this host - Vulcan "
            "doesn't install it automatically. Install guide: "
            "https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html"
        )

    # Re-save with the now-fully-computed warnings - the first
    # save_state() call above ran before this function even knew what
    # they'd be. Cheap (a small JSON rewrite) and safe to always do,
    # not just when warnings is non-empty, so a regenerate that fixed
    # every warning also clears the stale list from a previous run.
    save_state(config, output_dir, warnings=warnings)

    return {
        "success": True,
        "compose_path": str(compose_path),
        "env_path": str(env_path),
        "warnings": warnings
    }
