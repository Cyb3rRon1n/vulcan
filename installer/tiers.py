"""
Deterministic tier scoring: given a SystemInfo, decide which home tier
(Light/Medium/Heavy) this machine qualifies for and why. Travel is a
fourth tier the user picks on purpose - it is never recommended and
never part of the Light -> Medium -> Heavy ladder. No subprocess
calls, no privilege concerns, no LLM involvement - pure decision logic
over numbers detect.py already collected.
"""

from dataclasses import dataclass

from installer.detect import SystemInfo


@dataclass
class ServiceDefinition:

    key: str
    display_name: str
    optional: bool = False
    category: str = "Other"


@dataclass
class TierDefinition:

    name: str
    display_name: str
    min_cores: int
    min_ram_gb: float
    min_disk_gb: float
    services: list[ServiceDefinition]


_LIGHT_SERVICES = [
    ServiceDefinition("jellyfin", "Jellyfin", category="Media Server"),
    ServiceDefinition("navidrome", "Navidrome (music streaming)", optional=True, category="Media Server"),
    ServiceDefinition("komga", "Komga (comic/manga reader + OPDS)", optional=True, category="Reading"),
    ServiceDefinition("kavita", "Kavita (manga/comics/ebook reader)", optional=True, category="Reading"),
    ServiceDefinition("suwayomi", "Suwayomi (self-hosted Tachiyomi/Mihon - browse + download manga)", optional=True, category="Reading"),
    ServiceDefinition("mylar3", "Mylar3 (comic/manga PVR)", optional=True, category="Reading"),
    ServiceDefinition("lazylibrarian", "LazyLibrarian (ebook/audiobook PVR)", optional=True, category="Reading"),
    ServiceDefinition("calibre-web-automated", "Calibre-Web-Automated (ebook library + web reader + auto-ingest)", optional=True, category="Reading"),
    ServiceDefinition("slskd", "slskd (Soulseek client - music, feeds Lidarr)", optional=True, category="Downloaders"),
    ServiceDefinition("radarr", "Radarr", category="Media Management"),
    ServiceDefinition("sonarr", "Sonarr", category="Media Management"),
    ServiceDefinition("prowlarr", "Prowlarr", category="Media Management"),
    ServiceDefinition("qbittorrent", "qBittorrent", category="Downloaders"),
    ServiceDefinition("filebrowser", "FileBrowser (file manager)", category="Utilities"),
    ServiceDefinition("gluetun", "Gluetun (VPN)", optional=True, category="Infrastructure"),
    ServiceDefinition("sabnzbd", "SABnzbd", optional=True, category="Downloaders"),
    ServiceDefinition("recyclarr", "Recyclarr", optional=True, category="Media Management"),
    ServiceDefinition("decluttarr", "Decluttarr (download queue cleanup)", optional=True, category="Media Management"),
    ServiceDefinition("maintainerr", "Maintainerr", optional=True, category="Media Management"),
    ServiceDefinition("homepage", "Homepage/Homarr dashboard", optional=True, category="Dashboards"),
    ServiceDefinition("dashy", "Dashy dashboard", optional=True, category="Dashboards"),
    ServiceDefinition("metube", "MeTube", optional=True, category="Downloaders"),
    ServiceDefinition("downtify", "Downtify", optional=True, category="Downloaders"),
    ServiceDefinition("netdata", "Netdata", optional=True, category="Monitoring"),
    ServiceDefinition("glances", "Glances (system monitor + Homepage widgets)", optional=True, category="Monitoring"),
    ServiceDefinition("ntfy", "ntfy (self-hosted push notifications)", optional=True, category="Monitoring"),
    ServiceDefinition("vaultwarden", "Vaultwarden", optional=True, category="Security"),
    ServiceDefinition("pihole", "Pi-hole + Unbound (DNS ad-blocker)", optional=True, category="Infrastructure"),
    ServiceDefinition("portainer", "Portainer", optional=True, category="Utilities"),
    ServiceDefinition("adguardhome", "AdGuard Home", optional=True, category="Infrastructure"),
    ServiceDefinition("guacamole", "Guacamole (remote desktop gateway)", optional=True, category="Infrastructure"),
    ServiceDefinition("lanxang", "Lanxang (network map + ops assistant)", optional=True, category="Monitoring"),
]

_MEDIUM_SERVICES = _LIGHT_SERVICES + [
    ServiceDefinition("seerr", "Seerr (media requests)", category="Media Server"),
    ServiceDefinition("bazarr", "Bazarr", category="Media Management"),
    ServiceDefinition("flaresolverr", "FlareSolverr", category="Media Management"),
    ServiceDefinition("byparr", "Byparr (FlareSolverr alternative)", optional=True, category="Media Management"),
    ServiceDefinition("whisper", "Whisper (AI subtitles for Bazarr)", optional=True, category="Media Management"),
    ServiceDefinition("tracearr", "Tracearr (stream analytics)", optional=True, category="Monitoring"),
    ServiceDefinition("uptime-kuma", "Uptime Kuma", optional=True, category="Monitoring"),
    ServiceDefinition("watchtower", "Watchtower", optional=True, category="Utilities"),
    ServiceDefinition("threadfin", "Threadfin (IPTV proxy)", optional=True, category="Live TV"),
]

_HEAVY_SERVICES = _MEDIUM_SERVICES + [
    ServiceDefinition("lidarr", "Lidarr", optional=True, category="Media Management"),
    ServiceDefinition("readarr", "Readarr", optional=True, category="Media Management"),
    ServiceDefinition("traefik", "Traefik", optional=True, category="Infrastructure"),
    ServiceDefinition("authelia", "Authelia", optional=True, category="Security"),
    ServiceDefinition("crowdsec", "Intrusion protection (CrowdSec)", optional=True, category="Security"),
    ServiceDefinition("tailscale", "Tailscale (private remote access)", optional=True, category="Infrastructure"),
    ServiceDefinition("cloudflared", "Cloudflare Tunnel", optional=True, category="Infrastructure"),
]

# Travel: its own short list, not cumulative with Light/Medium/Heavy. The
# core plays offline; each opt-in group switches on as a unit, so the
# self-download group always brings gluetun with qBittorrent.
TRAVEL_SELF_DOWNLOAD: tuple[str, ...] = ("sonarr", "radarr", "prowlarr", "qbittorrent", "gluetun")
TRAVEL_HOME_SYNC: tuple[str, ...] = ("tailscale",)

# Home-only services a travel stack never renders, even from --services.
TRAVEL_EXCLUDED: frozenset[str] = frozenset({"traefik", "authelia", "crowdsec", "cloudflared", "watchtower"})

_TRAVEL_SERVICES = [
    ServiceDefinition("jellyfin", "Jellyfin", category="Media Server"),
    ServiceDefinition("homepage", "Homepage/Homarr dashboard", category="Dashboards"),
    ServiceDefinition("filebrowser", "FileBrowser (file manager)", category="Utilities"),
    ServiceDefinition("sonarr", "Sonarr", optional=True, category="Media Management"),
    ServiceDefinition("radarr", "Radarr", optional=True, category="Media Management"),
    ServiceDefinition("prowlarr", "Prowlarr", optional=True, category="Media Management"),
    ServiceDefinition("qbittorrent", "qBittorrent", optional=True, category="Downloaders"),
    ServiceDefinition("gluetun", "Gluetun (VPN)", optional=True, category="Infrastructure"),
    ServiceDefinition("tailscale", "Tailscale (private remote access)", optional=True, category="Infrastructure"),
]

TIERS: dict[str, TierDefinition] = {
    "light": TierDefinition("light", "Light", 2, 4, 100, _LIGHT_SERVICES),
    "medium": TierDefinition("medium", "Medium", 4, 8, 500, _MEDIUM_SERVICES),
    "heavy": TierDefinition("heavy", "Heavy", 6, 16, 1000, _HEAVY_SERVICES),
    "travel": TierDefinition("travel", "Travel", 2, 4, 64, _TRAVEL_SERVICES),
}

ALL_SERVICES: list[ServiceDefinition] = _HEAVY_SERVICES

_ORDERED_HIGH_TO_LOW = ["heavy", "medium", "light"]


def tier_description(tier: TierDefinition) -> str:
    """
    Generated from the tier's real ServiceDefinition list, not
    hand-written - a hardcoded copy would have gone stale the moment
    a service was added.
    """

    core = [service.display_name for service in tier.services if not service.optional]
    optional = [service.display_name for service in tier.services if service.optional]

    description = ", ".join(core)

    if optional:
        description += " - optional: " + ", ".join(optional)

    return description


@dataclass
class Recommendation:

    tier: TierDefinition
    meets_minimum: bool
    explanation: str


def _shortfalls(cores: int, system_info: SystemInfo, tier: TierDefinition) -> list[str]:

    gaps = []

    if cores < tier.min_cores:
        gaps.append(f"{cores} cores (needs {tier.min_cores})")

    if system_info.ram_total_gb < tier.min_ram_gb:
        gaps.append(f"{system_info.ram_total_gb:.1f}GB RAM (needs {tier.min_ram_gb}GB)")

    if system_info.disk_free_gb < tier.min_disk_gb:
        gaps.append(f"{system_info.disk_free_gb:.1f}GB free disk (needs {tier.min_disk_gb}GB)")

    return gaps


def tier_shortfalls(system_info: SystemInfo, tier: TierDefinition) -> list[str]:
    """What this host is short of for `tier`'s minimums - empty when it meets them."""

    cores = system_info.cpu_cores_logical or system_info.cpu_cores_physical or 0

    return _shortfalls(cores, system_info, tier)


def _next_tier_up(tier: TierDefinition) -> TierDefinition | None:

    # Travel is chosen, never climbed to - it isn't on the ladder.
    if tier.name not in _ORDERED_HIGH_TO_LOW:
        return None

    index = _ORDERED_HIGH_TO_LOW.index(tier.name)

    if index == 0:
        return None

    return TIERS[_ORDERED_HIGH_TO_LOW[index - 1]]


def _explain(
    cores: int,
    system_info: SystemInfo,
    tier: TierDefinition,
    next_tier: TierDefinition | None
) -> str:

    if next_tier is None:
        return f"Qualifies for {tier.display_name} - the highest available tier."

    gaps = _shortfalls(cores, system_info, next_tier)

    if not gaps:
        return f"Qualifies for {tier.display_name}."

    return (
        f"Qualifies for {tier.display_name}. Short of {next_tier.display_name}: "
        f"{', '.join(gaps)}."
    )


def _explain_shortfall(cores: int, system_info: SystemInfo, light: TierDefinition) -> str:

    gaps = _shortfalls(cores, system_info, light)

    return (
        f"Below the recommended minimum for {light.display_name}: {', '.join(gaps)}. "
        f"{light.display_name} will still be set up, but expect it to be tight."
    )


def recommend_tier(system_info: SystemInfo) -> Recommendation:

    cores = system_info.cpu_cores_logical or system_info.cpu_cores_physical or 0

    for name in _ORDERED_HIGH_TO_LOW:

        tier = TIERS[name]

        if (
            cores >= tier.min_cores
            and system_info.ram_total_gb >= tier.min_ram_gb
            and system_info.disk_free_gb >= tier.min_disk_gb
        ):

            return Recommendation(
                tier=tier,
                meets_minimum=True,
                explanation=_explain(cores, system_info, tier, _next_tier_up(tier))
            )

    light = TIERS["light"]

    return Recommendation(
        tier=light,
        meets_minimum=False,
        explanation=_explain_shortfall(cores, system_info, light)
    )
