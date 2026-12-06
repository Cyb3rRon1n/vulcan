import pytest
import json
import re
from unittest.mock import MagicMock, patch

import yaml

from installer.generate import (
    TEMPLATES_DIR,
    WALKTHROUGH_URL,
    WEB_FACING_SERVICES,
    GenerationConfig,
    _HOMEPAGE_GROUPS,
    default_puid_pgid,
    default_timezone,
    enabled_service_keys,
    export_plan,
    load_plan,
    load_previous_state,
    render_authelia_configuration,
    render_authelia_users_database,
    render_compose,
    render_decluttarr_config,
    render_env,
    render_dashy_config,
    render_homepage_bookmarks,
    render_homepage_guide,
    render_homepage_services,
    render_homepage_settings,
    render_homepage_widgets,
    render_setup_order,
    render_stack_summary,
    resolve_ports,
    save_state,
    write_stack,
)
from installer.tiers import ALL_SERVICES, TIERS


def make_config(
    tier_name: str,
    enabled_optional: set[str] | None = None,
    gpu_vendor: str | None = None,
    custom_services: set[str] | None = None,
    domain: str | None = None,
    cloudflare_dns: bool = False,
    cloudflare_email: str | None = None,
    auth_username: str | None = None,
    auth_password_hash: str | None = None,
    auth_users: list[dict] | None = None,
    port_overrides: dict[str, int] | None = None,
    homepage_private: bool = False,
    dashy_private: bool = False
) -> GenerationConfig:

    return GenerationConfig(
        tier=TIERS[tier_name],
        media_path="/mnt/media",
        puid=1000,
        pgid=1000,
        timezone="America/New_York",
        enabled_optional=enabled_optional or set(),
        gpu_vendor=gpu_vendor,
        custom_services=custom_services,
        domain=domain,
        cloudflare_dns=cloudflare_dns,
        cloudflare_email=cloudflare_email,
        auth_username=auth_username,
        auth_password_hash=auth_password_hash,
        auth_users=auth_users or [],
        port_overrides=port_overrides or {},
        homepage_private=homepage_private,
        dashy_private=dashy_private
    )


def test_default_puid_pgid_reads_real_ids():

    with patch("installer.generate.os.getuid", return_value=1001), patch(
        "installer.generate.os.getgid", return_value=1002
    ):

        assert default_puid_pgid() == (1001, 1002)


def test_enabled_service_keys_light_tier():

    keys = enabled_service_keys(make_config("light"))

    assert keys == {"jellyfin", "radarr", "sonarr", "prowlarr", "qbittorrent", "filebrowser"}


def test_enabled_service_keys_medium_without_gluetun():

    keys = enabled_service_keys(make_config("medium"))

    assert keys == {
        "jellyfin", "radarr", "sonarr", "prowlarr", "qbittorrent",
        "seerr", "bazarr", "flaresolverr", "filebrowser"
    }


def test_enabled_service_keys_medium_with_gluetun():

    keys = enabled_service_keys(make_config("medium", {"gluetun"}))

    assert "gluetun" in keys
    assert len(keys) == 10


def test_enabled_service_keys_light_with_sabnzbd():

    keys = enabled_service_keys(make_config("light", {"sabnzbd"}))

    assert "sabnzbd" in keys
    assert len(keys) == 7


def test_enabled_service_keys_light_with_recyclarr():

    keys = enabled_service_keys(make_config("light", {"recyclarr"}))

    assert "recyclarr" in keys
    assert len(keys) == 7


def test_enabled_service_keys_custom_services_overrides_tier_entirely():

    custom = {"jellyfin", "homepage", "watchtower"}
    keys = enabled_service_keys(make_config("light", custom_services=custom))

    assert keys == custom


def test_enabled_service_keys_custom_services_none_falls_back_to_tier():

    keys = enabled_service_keys(make_config("light", custom_services=None))

    assert keys == {"jellyfin", "radarr", "sonarr", "prowlarr", "qbittorrent", "filebrowser"}


def test_render_compose_light_only_includes_light_services():

    output = render_compose(make_config("light"))

    for name in ("jellyfin", "radarr", "sonarr", "prowlarr", "qbittorrent"):
        assert f"container_name: {name}" in output

    for name in ("seerr", "bazarr", "flaresolverr", "gluetun"):
        assert f"container_name: {name}" not in output


def test_render_compose_medium_without_gluetun_gives_qbittorrent_its_own_ports():

    output = render_compose(make_config("medium"))

    assert 'network_mode: "service:gluetun"' not in output
    assert "container_name: gluetun" not in output

    qbittorrent_block = output.split("qbittorrent:", 1)[1].split("seerr:", 1)[0]
    assert "8080:8080" in qbittorrent_block


def test_render_compose_medium_with_gluetun_routes_qbittorrent_through_it():

    output = render_compose(make_config("medium", {"gluetun"}))

    assert "container_name: gluetun" in output

    qbittorrent_block = output.split("qbittorrent:", 1)[1].split("seerr:", 1)[0]
    assert 'network_mode: "service:gluetun"' in qbittorrent_block
    assert "ports:" not in qbittorrent_block
    # Wait for gluetun's VPN to be up, not just its container to exist -
    # otherwise runc can't attach qbittorrent to the shared netns.
    assert "condition: service_healthy" in qbittorrent_block


def test_render_compose_medium_without_sabnzbd_omits_it():

    output = render_compose(make_config("medium"))

    assert "container_name: sabnzbd" not in output


def test_render_compose_medium_with_sabnzbd_uses_remapped_port():

    output = render_compose(make_config("medium", {"sabnzbd"}))

    assert "container_name: sabnzbd" in output

    sabnzbd_block = output.split("sabnzbd:", 1)[1].split("seerr:", 1)[0]
    assert '"8081:8080"' in sabnzbd_block
    assert "${MEDIA_PATH}:/data" in sabnzbd_block


def test_resolve_ports_returns_defaults_when_no_overrides():

    ports = resolve_ports(make_config("light"))

    assert ports["jellyfin"] == 8096
    assert ports["qbittorrent"] == 8080
    assert ports["sabnzbd"] == 8081


def test_resolve_ports_override_wins_over_default():

    ports = resolve_ports(make_config("light", port_overrides={"jellyfin": 9096}))

    assert ports["jellyfin"] == 9096
    # every other service's default is untouched by one override
    assert ports["radarr"] == 7878


def test_resolve_ports_has_no_traefik_entry():
    """
    Traefik's 80/443 are deliberately out of remap scope - see
    resolve_ports()'s own docstring - so it should never appear as a
    remappable key even with no overrides at all.
    """

    assert "traefik" not in resolve_ports(make_config("heavy"))


def test_render_compose_jellyfin_uses_port_override():

    output = render_compose(make_config("light", port_overrides={"jellyfin": 9096}))

    jellyfin_block = output.split("jellyfin:", 1)[1].split("radarr:", 1)[0]
    assert '"9096:8096"' in jellyfin_block
    assert "8096:8096" not in jellyfin_block


def test_render_compose_gluetun_port_follows_qbittorrent_override():
    """
    Gluetun's own ports block is qBittorrent's effective port when
    Gluetun is active - the override key is "qbittorrent", not
    "gluetun" (see check_ports_available()'s port_services mapping),
    and the compose template reuses ports['qbittorrent'] in both
    places for exactly that reason.
    """

    output = render_compose(make_config("medium", {"gluetun"}, port_overrides={"qbittorrent": 9080}))

    gluetun_block = output.split("gluetun:", 1)[1].split("lidarr:", 1)[0]
    assert '"9080:8080"' in gluetun_block


def test_render_compose_sabnzbd_port_override_leaves_container_port_fixed():

    output = render_compose(make_config("light", {"sabnzbd"}, port_overrides={"sabnzbd": 9081}))

    sabnzbd_block = output.split("sabnzbd:", 1)[1].split("recyclarr:", 1)[0]
    assert '"9081:8080"' in sabnzbd_block


def test_render_compose_no_override_keeps_default_port():

    output = render_compose(make_config("light"))

    jellyfin_block = output.split("jellyfin:", 1)[1].split("radarr:", 1)[0]
    assert '"8096:8096"' in jellyfin_block


def test_render_compose_medium_without_recyclarr_omits_it():

    output = render_compose(make_config("medium"))

    assert "container_name: recyclarr" not in output


def test_render_compose_medium_with_recyclarr_uses_pinned_image_and_user():

    output = render_compose(make_config("medium", {"recyclarr"}))

    assert "container_name: recyclarr" in output

    recyclarr_block = output.split("recyclarr:", 1)[1].split("seerr:", 1)[0]
    assert "image: ghcr.io/recyclarr/recyclarr:8" in recyclarr_block
    assert 'user: "${PUID}:${PGID}"' in recyclarr_block
    assert "PUID=${PUID}" not in recyclarr_block


def test_render_compose_medium_without_decluttarr_omits_it():

    output = render_compose(make_config("medium"))

    assert "container_name: decluttarr" not in output


def test_render_compose_medium_with_decluttarr_mounts_config():

    output = render_compose(make_config("medium", {"decluttarr"}))

    decluttarr_block = _service_block(output, "decluttarr", "seerr")
    assert "image: ghcr.io/manimatter/decluttarr:latest" in decluttarr_block
    assert "./config/decluttarr/config.yaml:/app/config/config.yaml" in decluttarr_block


def test_render_compose_medium_without_maintainerr_omits_it():

    output = render_compose(make_config("medium"))

    assert "container_name: maintainerr" not in output


def test_render_compose_medium_with_maintainerr_mounts_media_and_config():

    output = render_compose(make_config("medium", {"maintainerr"}))

    maintainerr_block = _service_block(output, "maintainerr", "seerr")
    assert "image: ghcr.io/maintainerr/maintainerr:latest" in maintainerr_block
    assert 'user: "${PUID}:${PGID}"' in maintainerr_block
    assert "./config/maintainerr:/opt/data" in maintainerr_block
    # Read-write, and at the same internal path Radarr/Sonarr/qBittorrent
    # already use - Maintainerr's leftover-folder cleanup needs to see
    # media at the same path those apps report it at, not a separate
    # read-only mount like Jellyfin/Bazarr get.
    assert "${MEDIA_PATH}:/data" in maintainerr_block
    assert '"8080:8080"' not in maintainerr_block


def test_render_compose_maintainerr_uses_port_override():

    output = render_compose(make_config("medium", {"maintainerr"}, port_overrides={"maintainerr": 7246}))

    maintainerr_block = _service_block(output, "maintainerr", "seerr")
    assert '"7246:6246"' in maintainerr_block


def test_render_compose_heavy_includes_all_new_services():

    output = render_compose(
        make_config("heavy", enabled_optional={
            "lidarr", "readarr", "traefik", "homepage", "uptime-kuma", "watchtower"
        })
    )

    for name in ("lidarr", "readarr", "traefik", "homepage", "uptime-kuma", "watchtower"):
        assert f"container_name: {name}" in output


def test_render_compose_readarr_uses_pinned_nightly_image():

    output = render_compose(make_config("heavy", enabled_optional={"readarr"}))

    assert "image: lscr.io/linuxserver/readarr:0.4.19-nightly" in output
    assert '"8787:8787"' in output


def test_render_compose_medium_excludes_heavy_only_services():

    output = render_compose(make_config("medium"))

    for name in ("lidarr", "traefik", "homepage", "uptime-kuma", "watchtower"):
        assert f"container_name: {name}" not in output


def test_render_compose_heavy_without_optional_extras_excludes_lidarr_traefik_and_homepage():

    output = render_compose(make_config("heavy"))

    assert "container_name: lidarr" not in output
    assert "container_name: readarr" not in output
    assert "container_name: traefik" not in output
    assert "container_name: homepage" not in output


def test_render_compose_homepage_allowed_hosts_always_includes_localhost():

    output = render_compose(make_config("heavy", enabled_optional={"homepage"}))

    assert "HOMEPAGE_ALLOWED_HOSTS=localhost:3000" in output


def test_render_compose_homepage_allowed_hosts_includes_real_host_ip_when_known():

    output = render_compose(
        make_config("heavy", enabled_optional={"homepage"}), host_ip="192.168.1.100"
    )

    assert "HOMEPAGE_ALLOWED_HOSTS=localhost:3000,192.168.1.100:3000" in output


def test_render_compose_homepage_allowed_hosts_includes_routed_domain():

    output = render_compose(
        make_config("heavy", enabled_optional={"homepage", "traefik"}, domain="media.example.com"),
        host_ip="192.168.1.100"
    )

    assert "HOMEPAGE_ALLOWED_HOSTS=localhost:3000,192.168.1.100:3000,homepage.media.example.com" in output


def test_render_compose_homepage_allowed_hosts_omits_domain_without_traefik_routing():

    output = render_compose(
        make_config("heavy", enabled_optional={"homepage"}, domain="media.example.com"),
        host_ip="192.168.1.100"
    )

    assert "homepage.media.example.com" not in output


def _jellyfin_block(output: str) -> str:

    return output.split("jellyfin:", 1)[1].split("  radarr:", 1)[0]


def _service_block(output: str, name: str, next_name: str) -> str:
    """
    Slices out one service's YAML block, from its own key up to the next
    service key. `next_name` must be an *enabled* service that actually
    renders after `name` in this specific output - if it isn't (e.g. left
    out of the test's enabled_optional set), split() finds no match and
    silently returns everything through EOF instead of just this block,
    so assertions end up checking unrelated services and can pass or fail
    for the wrong reason. Fail loudly instead.
    """

    remainder = output.split(f"{name}:", 1)
    assert len(remainder) == 2, f"{name!r} not found in rendered output"
    parts = remainder[1].split(f"{next_name}:", 1)
    assert len(parts) == 2, (
        f"end marker {next_name!r} not found after {name!r} - is it in "
        f"this test's enabled_optional/enabled_service_keys set?"
    )
    return parts[0]


def test_render_compose_no_domain_omits_traefik_labels_even_when_enabled():

    output = render_compose(make_config("heavy", enabled_optional={"traefik"}))

    assert "traefik.enable" not in output
    assert "traefik.http.routers" not in output


def test_render_compose_domain_without_traefik_omits_labels():

    output = render_compose(make_config("heavy", domain="media.example.com"))

    assert "traefik.enable" not in output


def test_render_compose_domain_adds_routing_labels_to_every_directly_networked_service():

    output = render_compose(
        make_config(
            "heavy",
            enabled_optional={"traefik", "lidarr", "readarr", "homepage", "uptime-kuma"},
            domain="media.example.com"
        )
    )

    expected_ports = {
        "jellyfin": 8096,
        "radarr": 7878,
        "sonarr": 8989,
        "prowlarr": 9696,
        "seerr": 5055,
        "bazarr": 6767,
        "lidarr": 8686,
        "readarr": 8787,
        "homepage": 3000,
        "uptime-kuma": 3001,
    }

    for name, port in expected_ports.items():

        assert f"traefik.http.routers.{name}.rule=Host(`{name}.media.example.com`)" in output
        assert f"traefik.http.services.{name}.loadbalancer.server.port={port}" in output


def test_render_compose_domain_does_not_route_internal_only_services():

    output = render_compose(
        make_config(
            "heavy",
            enabled_optional={"traefik", "flaresolverr", "lidarr"},
            domain="media.example.com"
        )
    )

    for name in ("flaresolverr", "recyclarr", "watchtower", "gluetun"):
        assert f"traefik.http.routers.{name}." not in output


def test_render_compose_qbittorrent_routed_when_gluetun_disabled():

    output = render_compose(
        make_config("heavy", enabled_optional={"traefik"}, domain="media.example.com")
    )

    qbittorrent_block = _service_block(output, "qbittorrent", "seerr")
    assert "traefik.http.routers.qbittorrent.rule=Host(`qbittorrent.media.example.com`)" in qbittorrent_block
    assert "traefik.http.services.qbittorrent.loadbalancer.server.port=8080" in qbittorrent_block


def test_render_compose_filebrowser_routes_on_its_service_key():
    # was Host(`files.<domain>`) - the only service whose route didn't
    # match its key, so the homepage tile / `vulcan urls`
    # (filebrowser.<domain>) 404'd.
    output = render_compose(
        make_config("heavy", custom_services={"filebrowser", "traefik"}, domain="media.example.com")
    )
    assert "traefik.http.routers.filebrowser.rule=Host(`filebrowser.media.example.com`)" in output
    assert "files.media.example.com" not in output
    # gtstef/filebrowser serves on :80, not :8080
    assert "traefik.http.services.filebrowser.loadbalancer.server.port=80" in output


def test_render_compose_filebrowser_exposes_homepage_config_only_when_both_enabled():
    with_homepage = render_compose(make_config("light", custom_services={"filebrowser", "homepage"}))
    assert "./config/homepage:/srv/homepage-config" in with_homepage
    # never all of ./config (Authelia secrets, VPN keys live there)
    assert "./config:/srv" not in with_homepage

    without = render_compose(make_config("light", custom_services={"filebrowser"}))
    assert "homepage-config" not in without


def test_render_compose_filebrowser_persists_its_database_dir():
    # Quantum's DB lives in /home/filebrowser/data; a /config mount left it in the
    # container, so every watchtower update reset the admin login.
    output = render_compose(make_config("light", custom_services={"filebrowser"}))
    assert "./config/filebrowser:/home/filebrowser/data" in output
    assert "./config/filebrowser:/config" not in output


def test_render_compose_qbittorrent_not_routed_when_gluetun_enabled():

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"traefik", "gluetun"}, domain="media.example.com"
        )
    )

    qbittorrent_block = _service_block(output, "qbittorrent", "seerr")
    assert "traefik" not in qbittorrent_block

    # every other enabled service still gets routed
    assert "traefik.http.routers.jellyfin.rule" in output


def test_render_compose_sabnzbd_uses_internal_port_not_remapped_host_port():

    output = render_compose(
        make_config("heavy", enabled_optional={"traefik", "sabnzbd"}, domain="media.example.com")
    )

    sabnzbd_block = _service_block(output, "sabnzbd", "seerr")
    assert "traefik.http.services.sabnzbd.loadbalancer.server.port=8080" in sabnzbd_block
    assert "loadbalancer.server.port=8081" not in sabnzbd_block


def test_render_compose_traefik_redirects_http_to_https_only_with_domain():

    without_domain = render_compose(make_config("heavy", enabled_optional={"traefik"}))
    with_domain = render_compose(
        make_config("heavy", enabled_optional={"traefik"}, domain="media.example.com")
    )

    assert "redirections.entrypoint.to=websecure" not in without_domain
    assert "redirections.entrypoint.to=websecure" in with_domain


def test_render_compose_traefik_api_flags_always_present_regardless_of_domain():
    """
    --api.dashboard=true just enables the feature - harmless with no
    domain, since nothing can route to it without one anyway. Only the
    routing labels themselves are domain-gated.
    """

    without_domain = render_compose(make_config("heavy", enabled_optional={"traefik"}))
    with_domain = render_compose(
        make_config("heavy", enabled_optional={"traefik"}, domain="media.example.com")
    )

    assert "--api=true" in without_domain
    assert "--api.dashboard=true" in without_domain
    assert "--api=true" in with_domain
    assert "--api.dashboard=true" in with_domain


def test_render_compose_traefik_dashboard_routed_with_domain():

    output = render_compose(
        make_config("heavy", enabled_optional={"traefik", "authelia"}, domain="media.example.com")
    )

    traefik_block = _service_block(output, "traefik", "authelia")

    assert (
        "traefik.http.routers.dashboard.rule=Host(`traefik.media.example.com`) && "
        "(PathPrefix(`/api`) || PathPrefix(`/dashboard`))"
    ) in traefik_block
    assert "traefik.http.routers.dashboard.service=api@internal" in traefik_block
    assert "traefik.http.routers.dashboard.entrypoints=websecure" in traefik_block
    assert "traefik.http.routers.dashboard.tls=true" in traefik_block


def test_render_compose_traefik_dashboard_omitted_without_domain():

    output = render_compose(make_config("heavy", enabled_optional={"traefik"}))

    assert "routers.dashboard" not in output
    assert "api@internal" not in output


def test_render_compose_traefik_dashboard_protected_by_authelia_when_enabled():

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"traefik", "authelia"}, domain="media.example.com"
        )
    )

    traefik_block = _service_block(output, "traefik", "authelia")
    assert "traefik.http.routers.dashboard.middlewares=authelia@docker" in traefik_block


def test_render_compose_traefik_dashboard_unprotected_without_authelia():

    output = render_compose(
        make_config("heavy", enabled_optional={"traefik"}, domain="media.example.com")
    )

    assert "dashboard.middlewares" not in output


def test_render_compose_crowdsec_creates_service_with_bouncer_middleware():

    output = render_compose(
        make_config("heavy", enabled_optional={"traefik", "crowdsec", "watchtower"}, domain="media.example.com")
    )

    crowdsec_block = _service_block(output, "crowdsec", "watchtower")

    assert "image: crowdsecurity/crowdsec:latest" in crowdsec_block
    assert "COLLECTIONS=crowdsecurity/traefik" in crowdsec_block
    assert "BOUNCER_KEY_TRAEFIK=${CROWDSEC_BOUNCER_KEY}" in crowdsec_block
    assert "traefik.http.middlewares.crowdsec.plugin.bouncer.enabled=true" in crowdsec_block
    assert "traefik.http.middlewares.crowdsec.plugin.bouncer.crowdseclapikey=${CROWDSEC_BOUNCER_KEY}" in crowdsec_block
    # without a service+port the docker provider discards the whole
    # container config and the middleware never registers (every route 404s)
    assert "traefik.http.services.crowdsec.loadbalancer.server.port=8080" in crowdsec_block

    traefik_block = _service_block(output, "traefik", "crowdsec")
    assert "--accesslog=true" in traefik_block
    assert "--accesslog.filepath=/var/log/traefik/access.log" in traefik_block
    assert "github.com/maxlerebourg/crowdsec-bouncer-traefik-plugin" in traefik_block
    assert "./config/traefik/logs:/var/log/traefik" in traefik_block


def test_vaultwarden_router_names_its_service_explicitly():
    # two services on one container (main + -ws) -> the main router
    # can't auto-link and the route is silently dropped without this.
    output = render_compose(make_config(
        "heavy", custom_services={"vaultwarden", "traefik", "recyclarr"}, domain="media.example.com"
    ))
    block = _service_block(output, "vaultwarden", "recyclarr")
    assert "traefik.http.routers.vaultwarden.service=vaultwarden" in block



def test_vaultwarden_admin_panel_sits_behind_authelia():
    # /admin is only guarded by ADMIN_TOKEN otherwise, and a tunnel
    # install exposes it publicly; the apps never call it, so SSO is fine.
    output = render_compose(make_config(
        "heavy", custom_services={"vaultwarden", "traefik", "authelia", "crowdsec", "recyclarr"}, domain="media.example.com"
    ))
    block = _service_block(output, "vaultwarden", "recyclarr")
    assert "routers.vaultwarden-admin.rule=Host(`vaultwarden.media.example.com`) && PathPrefix(`/admin`)" in block
    assert "routers.vaultwarden-admin.middlewares=crowdsec@docker,authelia@docker" in block
    assert "routers.vaultwarden-admin.service=vaultwarden" in block
    # the main router (used by the apps) stays off Authelia
    assert 'routers.vaultwarden.middlewares=crowdsec@docker"' in block


def test_vaultwarden_admin_router_absent_without_authelia():
    output = render_compose(make_config(
        "heavy", custom_services={"vaultwarden", "traefik", "recyclarr"}, domain="media.example.com"
    ))
    assert "vaultwarden-admin" not in _service_block(output, "vaultwarden", "recyclarr")

def test_render_compose_omits_crowdsec_when_disabled():

    output = render_compose(make_config("heavy", enabled_optional={"traefik"}, domain="media.example.com"))

    assert "container_name: crowdsec" not in output
    assert "--accesslog" not in output
    assert "crowdsec-bouncer-traefik-plugin" not in output


def test_render_compose_crowdsec_without_traefik_omits_bouncer_wiring():

    output = render_compose(make_config("heavy", enabled_optional={"crowdsec", "watchtower"}))

    # "watchtower" (not "authelia") as the end boundary - authelia isn't
    # enabled in this test, so it wouldn't appear in output at all and
    # the split would run to end-of-file instead of just this block.
    crowdsec_block = _service_block(output, "crowdsec", "watchtower")

    assert "plugin.bouncer" not in crowdsec_block
    assert "depends_on" not in crowdsec_block
    # The engine itself still renders (it's harmless standalone, just
    # has nothing to protect yet - see write_stack()'s own warning for
    # this exact case) - only the Traefik-specific wiring is gated.
    assert "image: crowdsecurity/crowdsec:latest" in crowdsec_block


def test_render_compose_radarr_gets_combined_crowdsec_and_authelia_middlewares():

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"traefik", "crowdsec", "authelia"},
            domain="media.example.com"
        )
    )

    assert "traefik.http.routers.radarr.middlewares=crowdsec@docker,authelia@docker" in output


def test_render_compose_radarr_gets_crowdsec_only_middleware_without_authelia():

    output = render_compose(
        make_config("heavy", enabled_optional={"traefik", "crowdsec"}, domain="media.example.com")
    )

    assert "traefik.http.routers.radarr.middlewares=crowdsec@docker" in output
    assert "authelia@docker" not in output


def test_render_compose_jellyfin_gets_crowdsec_middleware_despite_authelia_exclusion():
    """
    Jellyfin/Vaultwarden are deliberately excluded from authelia@docker
    (native-app browser-redirect conflict), but crowdsec@docker is
    IP-reputation blocking, not an auth challenge - it doesn't share
    that conflict, so both still get it.
    """

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"traefik", "crowdsec", "authelia"},
            domain="media.example.com"
        )
    )

    jellyfin_block = _service_block(output, "jellyfin", "radarr")

    assert "traefik.http.routers.jellyfin.middlewares=crowdsec@docker" in jellyfin_block
    assert "authelia@docker" not in jellyfin_block


def test_render_compose_tracearr_binds_data_not_app_data():
    # the :supervised image declares VOLUMEs at /data/* and refuses to
    # start without /data bind-mounted ("incorrect volume mounts detected")
    output = render_compose(make_config("heavy", custom_services={"tracearr", "jellyfin"}))
    assert "./config/tracearr:/data" in output
    assert "./config/tracearr:/app/data" not in output


def test_render_compose_tailscale_uses_host_networking():

    output = render_compose(make_config("heavy", enabled_optional={"tailscale", "homepage"}))

    tailscale_block = _service_block(output, "tailscale", "homepage")

    assert "network_mode: host" in tailscale_block
    assert "TS_AUTHKEY=${TS_AUTHKEY}" in tailscale_block
    assert "/dev/net/tun:/dev/net/tun" in tailscale_block
    assert "NET_ADMIN" in tailscale_block
    assert "NET_RAW" in tailscale_block


def test_tailscale_accept_dns_off_when_a_local_dns_server_is_in_the_stack():
    # network_mode: host - TS_ACCEPT_DNS=true would rewrite the host
    # resolver, taking it away from pihole/adguardhome.
    with_pihole = render_compose(make_config("heavy", custom_services={"tailscale", "pihole", "homepage"}))
    assert "TS_ACCEPT_DNS=false" in _service_block(with_pihole, "tailscale", "homepage")

    solo = render_compose(make_config("heavy", custom_services={"tailscale", "netdata"}))
    assert "TS_ACCEPT_DNS=true" in _service_block(solo, "tailscale", "netdata")


def test_gluetun_and_tailscale_coexist():
    # container-scoped egress VPN + host-mode ingress mesh - no longer
    # mutually exclusive (installer.cli._SERVICE_CONFLICTS).
    output = render_compose(make_config(
        "heavy", custom_services={"gluetun", "tailscale", "qbittorrent", "jellyfin"}
    ))
    assert "container_name: gluetun" in output
    assert "container_name: tailscale" in output
    assert "network_mode: \"service:gluetun\"" in output  # qbittorrent still routes through gluetun


def test_render_compose_omits_tailscale_when_disabled():

    output = render_compose(make_config("light"))

    assert "container_name: tailscale" not in output


def test_render_compose_cloudflared_points_at_traefik():

    output = render_compose(make_config(
        "heavy", enabled_optional={"traefik", "cloudflared", "crowdsec"}, domain="media.example.com"
    ))

    cloudflared_block = _service_block(output, "cloudflared", "crowdsec")

    assert "cloudflare/cloudflared:latest" in cloudflared_block
    assert "tunnel --no-autoupdate run --token ${TUNNEL_TOKEN}" in cloudflared_block
    assert "depends_on" in cloudflared_block
    assert "- traefik" in cloudflared_block
    assert "ports:" not in cloudflared_block

    assert "--entrypoints.tunnel.address=:8081" in output
    assert "traefik.http.routers.jellyfin.entrypoints=websecure,tunnel" in output


def test_render_compose_omits_tunnel_entrypoint_when_cloudflared_disabled():

    output = render_compose(make_config("heavy", enabled_optional={"traefik"}, domain="media.example.com"))

    assert "container_name: cloudflared" not in output
    assert "entrypoints.tunnel" not in output
    assert "traefik.http.routers.jellyfin.entrypoints=websecure\"" in output


def test_render_compose_metube_and_downtify_mount_into_media_library():

    output = render_compose(make_config("light", enabled_optional={"metube", "downtify", "recyclarr"}))

    metube_block = _service_block(output, "metube", "downtify")
    downtify_block = _service_block(output, "downtify", "recyclarr")

    assert "${MEDIA_PATH}/media/youtube:/downloads" in metube_block
    assert "PUID=${PUID}" in metube_block

    assert "${MEDIA_PATH}/media/music/downtify:/downloads" in downtify_block
    assert "./config/downtify:/data" in downtify_block


def test_render_compose_omits_metube_and_downtify_when_disabled():

    output = render_compose(make_config("light"))

    assert "container_name: metube" not in output
    assert "container_name: downtify" not in output


def test_render_compose_netdata_uses_host_networking_and_deep_host_access():

    output = render_compose(make_config("light", enabled_optional={"netdata", "homepage"}))

    netdata_block = _service_block(output, "netdata", "homepage")

    assert "network_mode: host" in netdata_block
    assert "pid: host" in netdata_block
    assert "SYS_PTRACE" in netdata_block
    assert "SYS_ADMIN" in netdata_block
    assert "apparmor:unconfined" in netdata_block
    assert "/var/run/docker.sock:/var/run/docker.sock:ro" in netdata_block
    assert "/proc:/host/proc:ro" in netdata_block


def test_render_compose_netdata_never_gets_traefik_labels():
    """
    Unlike every other web-facing service, netdata must never get a
    Traefik router block - network_mode: host means it has no Docker-
    network identity for Traefik's provider to discover (the compose
    template has no {% if 'traefik' in enabled %} block for it at all).
    """

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"netdata", "traefik"},
            domain="media.example.com"
        )
    )

    assert "traefik.http.routers.netdata" not in output


def test_render_compose_glances_web_mode_minimal_caps_and_docker_socket():
    output = render_compose(make_config("light", enabled_optional={"glances", "homepage"}))
    block = _service_block(output, "glances", "homepage")

    assert "nicolargo/glances" in block
    assert "GLANCES_OPT=-w" in block
    assert "pid: host" in block
    assert "/var/run/docker.sock:/var/run/docker.sock:ro" in block
    assert "61208" in block
    data = yaml.safe_load(output)
    assert data["services"]["glances"]["cap_drop"] == ["ALL"]
    assert data["services"]["glances"]["cap_add"] == ["DAC_READ_SEARCH", "SYS_PTRACE"]


def test_render_compose_glances_routes_through_traefik_when_domain_set():
    """Unlike netdata (host networking), glances has a normal ports:
    mapping and Docker-network identity, so it routes like any other
    service - and picks up the Authelia/CrowdSec middleware that gates
    every routed service, which is what you want in front of raw host
    metrics."""

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"glances", "traefik", "authelia"},
            domain="media.example.com",
        )
    )

    assert "traefik.http.routers.glances.rule=Host(`glances.media.example.com`)" in output
    assert "traefik.http.routers.glances.middlewares=" in output


def test_render_compose_navidrome_zero_caps_and_readonly_music_mount():
    output = render_compose(make_config("light", enabled_optional={"navidrome", "kavita"}))
    block = _service_block(output, "navidrome", "kavita")

    assert "deluan/navidrome" in block
    assert "ND_MUSICFOLDER=/music" in block
    assert "${MEDIA_PATH}/media/music:/music:ro" in block
    assert "4533" in block
    data = yaml.safe_load(output)
    assert data["services"]["navidrome"]["cap_drop"] == ["ALL"]
    assert "cap_add" not in data["services"]["navidrome"]


def test_render_compose_navidrome_never_gets_authelia_middleware():
    """
    Like Jellyfin, Navidrome is deliberately excluded from authelia@docker -
    every Subsonic-compatible mobile/desktop client authenticates directly
    against /rest/* with its own query-string token, not a browser login,
    and this template has no per-path middleware split to protect
    everything else while carving that path out. crowdsec@docker is
    unaffected (IP-reputation blocking, not an auth challenge).
    """

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"navidrome", "kavita", "traefik", "crowdsec", "authelia"},
            domain="media.example.com",
        )
    )

    navidrome_block = _service_block(output, "navidrome", "kavita")

    assert "traefik.http.routers.navidrome.middlewares=crowdsec@docker" in navidrome_block
    assert "authelia@docker" not in navidrome_block


def test_render_compose_kavita_standard_linuxserver_caps_and_readonly_books_mount():
    output = render_compose(make_config("heavy", enabled_optional={"kavita", "traefik"}))
    block = _service_block(output, "kavita", "traefik")

    assert "lscr.io/linuxserver/kavita" in block
    assert "${MEDIA_PATH}/media/books:/books:ro" in block
    assert "5000" in block
    data = yaml.safe_load(output)
    assert data["services"]["kavita"]["cap_drop"] == ["ALL"]
    assert data["services"]["kavita"]["cap_add"] == [
        "CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"
    ]


def test_render_compose_kavita_never_gets_authelia_middleware():
    """
    Like Komga, Kavita has its own mandatory multi-user auth plus an OPDS
    feed the mobile readers (Paperback, Panels, ...) authenticate against
    directly - a browser forward-auth redirect breaks both, so it's kept
    out of authelia@docker. crowdsec@docker (IP reputation) still applies.
    """

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"kavita", "komga", "traefik", "crowdsec", "authelia"},
            domain="media.example.com",
        )
    )

    block = _service_block(output, "kavita", "komga")

    assert "traefik.http.routers.kavita.rule=Host(`kavita.media.example.com`)" in block
    assert "traefik.http.routers.kavita.middlewares=crowdsec@docker" in block
    assert "authelia@docker" not in block


def test_render_compose_calibre_web_automated_caps_mounts_and_port():
    output = render_compose(make_config("heavy", enabled_optional={"calibre-web-automated", "traefik"}))
    block = _service_block(output, "calibre-web-automated", "traefik")

    assert "crocodilestick/calibre-web-automated" in block
    assert "${MEDIA_PATH}/media/books/ebooks:/calibre-library" in block
    assert "${MEDIA_PATH}/downloads/ebooks:/cwa-book-ingest" in block
    assert "8083" in block
    data = yaml.safe_load(output)
    svc = data["services"]["calibre-web-automated"]
    assert svc["cap_drop"] == ["ALL"]
    assert svc["cap_add"] == [
        "CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"
    ]
    assert svc["ports"] == ["8084:8083"]


def test_render_compose_calibre_web_automated_never_gets_authelia_middleware():
    """
    Like Komga and Kavita, CWA has its own multi-user auth (Calibre-Web +
    OAuth option), plus an OPDS feed the mobile readers authenticate against
    directly - a browser forward-auth redirect breaks both, so it's kept
    out of authelia@docker. crowdsec@docker (IP reputation) still applies.
    """

    output = render_compose(
        make_config(
            "heavy",
            enabled_optional={"calibre-web-automated", "komga", "kavita", "slskd", "traefik", "crowdsec", "authelia"},
            domain="media.example.com",
        )
    )

    block = _service_block(output, "calibre-web-automated", "slskd")

    assert "traefik.http.routers.calibre-web-automated.rule=Host(`calibre-web-automated.media.example.com`)" in block
    assert "traefik.http.routers.calibre-web-automated.middlewares=crowdsec@docker" in block
    assert "authelia@docker" not in block


@pytest.mark.parametrize("domain", [None, "media.example.com"])
def test_render_compose_stateful_services_opt_out_of_watchtower(domain):
    optional = {"gluetun", "vaultwarden", "cloudflared", "traefik", "crowdsec",
                "authelia", "watchtower", "unbound", "pihole"}
    kw = {"domain": domain} if domain else {}
    services = yaml.safe_load(render_compose(make_config("heavy", enabled_optional=optional, **kw)))["services"]

    opted_out = {n for n, s in services.items()
                 if "com.centurylinklabs.watchtower.enable=false" in (s.get("labels") or [])}

    assert opted_out == {"jellyfin", "vaultwarden", "gluetun", "traefik", "cloudflared",
                         "crowdsec", "authelia", "unbound", "pihole"}


def test_render_compose_routes_netns_sharing_qbittorrent_and_pihole_via_their_hosts():
    # qbittorrent (behind gluetun) and pihole (behind unbound) share another container's
    # network namespace; Traefik's docker provider skips them, so the routers live on the host.
    services = yaml.safe_load(render_compose(make_config(
        "heavy", enabled_optional={"gluetun", "pihole", "traefik", "crowdsec", "authelia"},
        domain="media.example.com"
    )))["services"]

    gluetun, unbound = services["gluetun"]["labels"], services["unbound"]["labels"]
    assert "traefik.http.routers.qbittorrent.rule=Host(`qbittorrent.media.example.com`)" in gluetun
    assert "traefik.http.services.qbittorrent.loadbalancer.server.port=8080" in gluetun
    assert "traefik.http.routers.qbittorrent.middlewares=crowdsec@docker,authelia@docker" in gluetun
    assert "traefik.http.routers.pihole.rule=Host(`pihole.media.example.com`)" in unbound
    assert "traefik.http.services.pihole.loadbalancer.server.port=80" in unbound
    assert "labels" not in services["qbittorrent"]


def test_render_compose_netns_routes_absent_without_domain():
    services = yaml.safe_load(render_compose(make_config(
        "heavy", enabled_optional={"gluetun", "pihole", "traefik"}
    )))["services"]

    assert not any("traefik" in l for l in services["gluetun"]["labels"] + services["unbound"]["labels"])


def test_render_compose_traefik_can_write_access_log_for_crowdsec():
    # cap_drop ALL alone left Traefik unable to open the PUID-owned access log - silently -
    # so CrowdSec had nothing to read. DAC_OVERRIDE only when there's a log to write.
    with_cs = yaml.safe_load(render_compose(make_config(
        "heavy", enabled_optional={"traefik", "crowdsec"}, domain="media.example.com")))["services"]
    without = yaml.safe_load(render_compose(make_config(
        "heavy", enabled_optional={"traefik"}, domain="media.example.com")))["services"]

    assert with_cs["traefik"]["cap_add"] == ["DAC_OVERRIDE"]
    assert "--accesslog.filepath=/var/log/traefik/access.log" in with_cs["traefik"]["command"]
    assert "cap_add" not in without["traefik"]


def test_render_compose_crowdsec_sees_real_client_ip_through_the_tunnel():
    services = yaml.safe_load(render_compose(make_config(
        "heavy", enabled_optional={"traefik", "crowdsec", "cloudflared"}, domain="media.example.com")))["services"]

    private = "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
    assert f"--entrypoints.tunnel.forwardedHeaders.trustedIPs={private}" in services["traefik"]["command"]
    bouncer = services["crowdsec"]["labels"]
    assert f"traefik.http.middlewares.crowdsec.plugin.bouncer.forwardedheaderstrustedips={private}" in bouncer
    assert "traefik.http.middlewares.crowdsec.plugin.bouncer.updatemaxfailure=2" in bouncer


def test_render_compose_tunnel_trust_only_with_cloudflared():
    services = yaml.safe_load(render_compose(make_config(
        "heavy", enabled_optional={"traefik", "crowdsec"}, domain="media.example.com")))["services"]

    assert not any("forwardedHeaders" in c for c in services["traefik"]["command"])
@pytest.mark.parametrize("cpus, gpu, expected", [
    (88, None, "12.0"),      # quarter of 88 = 22, capped at 12
    (32, None, "8.0"),       # quarter of 32
    (8, None, "4.0"),        # quarter of 8 = 2 < Heavy's 4.0 - never below the tier value
    (88, "intel", "4.0"),    # hardware transcoding: tier value as before
    (None, None, "4.0"),     # unknown host: tier value as before
])
def test_render_compose_jellyfin_cpu_scales_for_software_transcoding(cpus, gpu, expected):
    config = make_config("heavy", gpu_vendor=gpu)
    config.cpu_count = cpus

    services = yaml.safe_load(render_compose(config))["services"]

    assert services["jellyfin"]["deploy"]["resources"]["limits"]["cpus"] == expected


def test_watchtower_metrics_api_token_generated_and_preserved(tmp_path):
    config = make_config("heavy", enabled_optional={"watchtower"})
    config.media_path = str(tmp_path / "media-root")

    services = yaml.safe_load(render_compose(config))["services"]
    assert "WATCHTOWER_HTTP_API_TOKEN=${WATCHTOWER_API_TOKEN}" in services["watchtower"]["environment"]
    assert "WATCHTOWER_HTTP_API_METRICS=true" in services["watchtower"]["environment"]

    write_stack(config, output_dir=tmp_path / "stack")
    env = (tmp_path / "stack" / ".env").read_text()
    token = next(l.split("=", 1)[1] for l in env.splitlines() if l.startswith("WATCHTOWER_API_TOKEN="))
    assert len(token) == 48

    write_stack(config, output_dir=tmp_path / "stack")
    assert f"WATCHTOWER_API_TOKEN={token}" in (tmp_path / "stack" / ".env").read_text()


def test_render_compose_lidarr_uses_nightly_only_with_slskd():
    with_slskd = yaml.safe_load(render_compose(make_config("heavy", custom_services={"lidarr", "slskd"})))["services"]
    without = yaml.safe_load(render_compose(make_config("heavy", custom_services={"lidarr"})))["services"]

    assert with_slskd["lidarr"]["image"] == "lscr.io/linuxserver/lidarr:nightly"
    assert without["lidarr"]["image"] == "lscr.io/linuxserver/lidarr:latest"


def test_write_stack_routes_host_network_netdata_through_traefik_file_provider(tmp_path):
    config = make_config("heavy", enabled_optional={"netdata", "traefik", "crowdsec", "authelia", "cloudflared"},
                         domain="media.example.com")
    config.media_path = str(tmp_path / "media-root")

    services = yaml.safe_load(render_compose(config))["services"]
    assert "--providers.file.directory=/etc/traefik/dynamic" in services["traefik"]["command"]
    assert "host.docker.internal:host-gateway" in services["traefik"]["extra_hosts"]

    write_stack(config, output_dir=tmp_path / "stack")
    route = yaml.safe_load((tmp_path / "stack" / "config" / "traefik" / "dynamic" / "netdata.yml").read_text())
    router = route["http"]["routers"]["netdata"]
    assert router["rule"] == "Host(`netdata.media.example.com`)"
    assert router["entrypoints"] == ["websecure", "tunnel"]
    assert router["middlewares"] == ["crowdsec@docker", "authelia@docker"]
    assert route["http"]["services"]["netdata"]["loadBalancer"]["servers"] == [{"url": "http://host.docker.internal:19999"}]


def test_netdata_route_absent_without_domain(tmp_path):
    config = make_config("heavy", enabled_optional={"netdata", "traefik"})
    config.media_path = str(tmp_path / "media-root")

    services = yaml.safe_load(render_compose(config))["services"]
    assert not any("providers.file" in c for c in services["traefik"]["command"])

    write_stack(config, output_dir=tmp_path / "stack")
    assert not (tmp_path / "stack" / "config" / "traefik" / "dynamic" / "netdata.yml").exists()
def test_render_compose_suwayomi_prefers_byparr_over_flaresolverr():
    both = yaml.safe_load(render_compose(make_config(
        "heavy", custom_services={"suwayomi", "flaresolverr", "byparr"})))["services"]
    only_fs = yaml.safe_load(render_compose(make_config(
        "heavy", custom_services={"suwayomi", "flaresolverr"})))["services"]

    assert "FLARESOLVERR_URL=http://byparr:8191" in both["suwayomi"]["environment"]
    assert "FLARESOLVERR_URL=http://flaresolverr:8191" in only_fs["suwayomi"]["environment"]


def test_render_compose_byparr_and_whisper_are_internal_only():
    services = yaml.safe_load(render_compose(make_config(
        "heavy", custom_services={"byparr", "whisper", "bazarr"})))["services"]

    assert "ports" not in services["byparr"] and "ports" not in services["whisper"]
    assert services["byparr"]["shm_size"] == "2gb"
    assert "ASR_ENGINE=faster_whisper" in services["whisper"]["environment"]
    assert "./config/whisper:/data/whisper-models" in services["whisper"]["volumes"]


def test_render_compose_guacamole_shape():
    services = yaml.safe_load(render_compose(make_config(
        "heavy", custom_services={"guacamole", "traefik", "crowdsec", "authelia"}, domain="media.example.com")))
    svc = services["services"]

    assert {"guac-initdb", "guac-postgres", "guacd", "guacamole"} <= set(svc)
    assert services["networks"]["guac"]["internal"] is True
    assert svc["guac-postgres"]["networks"] == ["guac"]                  # database never on the stack network
    assert svc["guac-postgres"]["user"] == "${PUID}:${PGID}"             # files readable by vulcan backup
    assert svc["guac-postgres"]["depends_on"]["guac-initdb"]["condition"] == "service_completed_successfully"
    assert svc["guacamole"]["depends_on"]["guac-postgres"]["condition"] == "service_healthy"
    assert svc["guac-initdb"]["restart"] == "no"
    labels = svc["guacamole"]["labels"]
    assert "traefik.docker.network=stack_default" in labels
    assert "traefik.http.services.guacamole.loadbalancer.server.port=8080" in labels
    assert "traefik.http.routers.guacamole.middlewares=crowdsec@docker,authelia@docker" in labels
    assert svc["guacamole"]["ports"] == ["8087:8080"]


def test_guacamole_postgres_password_generated_and_preserved(tmp_path):
    config = make_config("light", custom_services={"guacamole"})
    config.media_path = str(tmp_path / "media-root")

    write_stack(config, output_dir=tmp_path / "stack")
    env = (tmp_path / "stack" / ".env").read_text()
    password = next(l.split("=", 1)[1] for l in env.splitlines() if l.startswith("GUAC_POSTGRES_PASSWORD="))
    assert len(password) == 48
    assert (tmp_path / "stack" / "config" / "guacamole" / "postgres").is_dir()
    assert (tmp_path / "stack" / "config" / "guacamole" / "initdb").is_dir()

    write_stack(config, output_dir=tmp_path / "stack")
    assert f"GUAC_POSTGRES_PASSWORD={password}" in (tmp_path / "stack" / ".env").read_text()


def test_homepage_links_include_app_subpaths():
    routed = render_homepage_services(make_config(
        "heavy", custom_services={"guacamole", "threadfin", "traefik"}, domain="media.example.com"), host_ip=None)
    local = render_homepage_services(make_config(
        "heavy", custom_services={"guacamole", "threadfin"}), host_ip="192.168.1.10")

    assert "https://guacamole.media.example.com/guacamole/" in routed
    assert "https://threadfin.media.example.com/web/" in routed
    assert "http://192.168.1.10:8087/guacamole/" in local


def test_render_compose_ntfy_caps_mounts_and_port():
    output = render_compose(make_config("light", enabled_optional={"ntfy", "homepage"}))
    block = _service_block(output, "ntfy", "homepage")

    assert "binwiederhier/ntfy" in block
    assert "command: serve" in block
    assert "./config/ntfy:/var/cache/ntfy" in block
    assert "NTFY_CACHE_FILE=/var/cache/ntfy/cache.db" in block
    assert "NTFY_BASE_URL" not in block
    data = yaml.safe_load(output)
    svc = data["services"]["ntfy"]
    assert svc["cap_drop"] == ["ALL"]
    assert "cap_add" not in svc
    assert svc["ports"] == ["8095:80"]


def test_render_compose_ntfy_sets_base_url_when_domain_configured():
    output = render_compose(
        make_config("heavy", enabled_optional={"ntfy", "traefik", "homepage"}, domain="media.example.com")
    )
    block = _service_block(output, "ntfy", "homepage")

    assert "NTFY_BASE_URL=https://ntfy.media.example.com" in block


def test_render_compose_ntfy_never_gets_authelia_middleware():
    """
    Other containers in the stack (Watchtower, Uptime Kuma, decluttarr,
    a smartd/zed hook) publish to ntfy with a plain unauthenticated POST,
    the same way they'd hit any webhook - Authelia's forward-auth login
    redirect can't be completed by a script, so ntfy is kept out of
    authelia@docker the same way Jellyfin is for native apps.
    crowdsec@docker (IP reputation) still applies.
    """

    output = render_compose(
        make_config(
            "heavy",
            enabled_optional={"ntfy", "homepage", "traefik", "crowdsec", "authelia"},
            domain="media.example.com",
        )
    )

    block = _service_block(output, "ntfy", "homepage")

    assert "traefik.http.routers.ntfy.rule=Host(`ntfy.media.example.com`)" in block
    assert "traefik.http.routers.ntfy.middlewares=crowdsec@docker" in block
    assert "authelia@docker" not in block


def test_render_compose_suwayomi_keeps_authelia_middleware():
    """
    Unlike Komga and Kavita, Suwayomi's own login is optional and off by
    default, so it stays behind authelia@docker. It also gets FLARESOLVERR_URL
    wired automatically when FlareSolverr is in the stack.
    """

    output = render_compose(
        make_config(
            "heavy",
            custom_services={"suwayomi", "flaresolverr", "traefik", "crowdsec", "authelia"},
            domain="media.example.com",
        )
    )

    assert "traefik.http.routers.suwayomi.middlewares=crowdsec@docker,authelia@docker" in output
    assert "FLARESOLVERR_URL=http://flaresolverr:8191" in output

    data = yaml.safe_load(output)
    assert data["services"]["suwayomi"]["user"] == "${PUID}:${PGID}"
    assert data["services"]["suwayomi"]["cap_drop"] == ["ALL"]
    assert "cap_add" not in data["services"]["suwayomi"]


def test_render_compose_suwayomi_omits_flaresolverr_env_when_not_enabled():

    output = render_compose(make_config("heavy", custom_services={"suwayomi"}))

    assert "FLARESOLVERR_URL" not in output


def test_render_compose_slskd_is_admin_gated_and_zero_cap():

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"slskd", "traefik", "crowdsec", "authelia"},
            domain="media.example.com",
        )
    )

    data = yaml.safe_load(output)
    slskd = data["services"]["slskd"]

    assert "authelia@docker" in output.split("routers.slskd.middlewares=")[1].splitlines()[0]
    assert slskd["user"] == "${PUID}:${PGID}"
    assert slskd["cap_drop"] == ["ALL"]
    assert "cap_add" not in slskd
    assert "./config/slskd:/app" in slskd["volumes"]


def test_write_stack_seeds_slskd_and_mylar_configs_and_books_subdirs(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"slskd", "mylar3", "komga"},
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    slskd_yml = tmp_path / "stack" / "config" / "slskd" / "slskd.yml"
    mylar_ini = tmp_path / "stack" / "config" / "mylar3" / "mylar" / "config.ini"

    assert slskd_yml.is_file()
    assert "username: CHANGEME" in slskd_yml.read_text()
    assert "password: admin" not in slskd_yml.read_text()  # web password is generated, not literal
    assert "http_host = 0.0.0.0" in mylar_ini.read_text()

    books = tmp_path / "media-root" / "media" / "books"
    assert (books / "comics").is_dir()
    assert (books / "manga").is_dir()
    assert (books / "ebooks").is_dir()

    assert any("soulseek.username" in w for w in result["warnings"])
    assert any("Mylar3 was pre-seeded" in w for w in result["warnings"])


def test_render_compose_homepage_private_omits_traefik_labels():

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"homepage", "traefik"},
            domain="media.example.com", homepage_private=True
        )
    )

    assert "traefik.http.routers.homepage" not in output


def test_render_compose_homepage_public_by_default_keeps_traefik_labels():

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"homepage", "traefik"},
            domain="media.example.com"
        )
    )

    assert "traefik.http.routers.homepage.rule=Host(`homepage.media.example.com`)" in output


def test_render_compose_dashy_creates_service_with_no_puid_pgid():

    output = render_compose(make_config("heavy", enabled_optional={"dashy", "uptime-kuma"}))
    block = _service_block(output, "dashy", "uptime-kuma")

    assert "image: lissy93/dashy:latest" in block
    assert "PUID" not in block
    assert "PGID" not in block
    assert "./config/dashy/conf.yml:/app/user-data/conf.yml" in block


def test_render_compose_dashy_gets_authelia_middleware_like_homepage():
    """
    Unlike Jellyfin/Vaultwarden, Dashy has no native mobile/desktop app
    of its own to conflict with Authelia's browser-redirect login -
    it's a plain web dashboard, same as Homepage, so it gets the normal
    authelia@docker middleware when both are enabled.
    """

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"dashy", "authelia", "traefik", "uptime-kuma"},
            domain="media.example.com"
        )
    )
    block = _service_block(output, "dashy", "uptime-kuma")

    assert "authelia@docker" in block


def test_render_compose_dashy_private_omits_traefik_labels():

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"dashy", "traefik"},
            domain="media.example.com", dashy_private=True
        )
    )

    assert "traefik.http.routers.dashy" not in output


def test_render_compose_dashy_public_by_default_keeps_traefik_labels():

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"dashy", "traefik"},
            domain="media.example.com"
        )
    )

    assert "traefik.http.routers.dashy.rule=Host(`dashy.media.example.com`)" in output


def test_render_compose_cloudflare_dns_adds_certresolver_flags_and_token():

    output = render_compose(
        make_config("heavy", enabled_optional={"traefik", "authelia"}, domain="media.example.com", cloudflare_dns=True)
    )

    traefik_block = _service_block(output, "traefik", "authelia")

    assert "--certificatesresolvers.cloudflare.acme.dnschallenge=true" in traefik_block
    assert "--certificatesresolvers.cloudflare.acme.dnschallenge.provider=cloudflare" in traefik_block
    assert "--certificatesresolvers.cloudflare.acme.storage=/etc/traefik/acme.json" in traefik_block
    assert "CF_DNS_API_TOKEN=${CF_DNS_API_TOKEN}" in traefik_block


def test_render_compose_cloudflare_dns_uses_real_email():

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"traefik"}, domain="media.example.com",
            cloudflare_dns=True, cloudflare_email="me@example.com"
        )
    )

    assert "--certificatesresolvers.cloudflare.acme.email=me@example.com" in output


def test_render_compose_cloudflare_dns_adds_certresolver_label_to_every_routed_service():

    output = render_compose(
        make_config(
            "heavy", enabled_optional={"traefik", "authelia"}, domain="media.example.com",
            cloudflare_dns=True
        )
    )

    jellyfin_block = _jellyfin_block(output)
    assert "traefik.http.routers.jellyfin.tls.certresolver=cloudflare" in jellyfin_block


def test_render_compose_omits_cloudflare_certresolver_when_disabled():

    output = render_compose(
        make_config("heavy", enabled_optional={"traefik"}, domain="media.example.com")
    )

    assert "certresolver" not in output
    assert "CF_DNS_API_TOKEN" not in output


def test_render_compose_amd_gpu_adds_device_and_group(tmp_path):

    with patch("installer.generate.detect_render_group_gid", return_value=105):
        output = render_compose(make_config("heavy", gpu_vendor="amd"))

    jellyfin_block = _jellyfin_block(output)

    assert "/dev/dri:/dev/dri" in jellyfin_block
    assert 'group_add' in jellyfin_block
    assert '"105"' in jellyfin_block
    assert "driver: nvidia" not in jellyfin_block


def test_render_compose_intel_gpu_adds_device_and_group(tmp_path):

    with patch("installer.generate.detect_render_group_gid", return_value=105):
        output = render_compose(make_config("heavy", gpu_vendor="intel"))

    jellyfin_block = _jellyfin_block(output)

    assert "/dev/dri:/dev/dri" in jellyfin_block
    assert '"105"' in jellyfin_block


def test_render_compose_nvidia_gpu_adds_reservation_under_same_deploy_key():

    output = render_compose(make_config("heavy", gpu_vendor="nvidia"))

    jellyfin_block = _jellyfin_block(output)

    assert jellyfin_block.count("deploy:") == 1
    assert "driver: nvidia" in jellyfin_block
    assert "reservations:" in jellyfin_block
    assert "/dev/dri" not in jellyfin_block


def test_render_compose_no_gpu_adds_neither():

    output = render_compose(make_config("heavy", gpu_vendor=None))

    jellyfin_block = _jellyfin_block(output)

    assert "/dev/dri" not in jellyfin_block
    assert "driver: nvidia" not in jellyfin_block
    assert "group_add" not in jellyfin_block


# --- security_opt: no-new-privileges hardening ---


def test_every_rendered_service_has_no_new_privileges():
    """
    Broad hardening pass (ODS-inspired: it applies this across every
    one of its own services) - no-new-privileges only blocks a process
    from gaining *new* privileges at exec time (e.g. via a setuid
    binary), it doesn't touch capabilities a container already has via
    cap_add/network_mode, so it's safe even for gluetun (NET_ADMIN),
    tailscale (NET_ADMIN/NET_RAW, host networking), and netdata
    (SYS_PTRACE/SYS_ADMIN, host networking) - confirmed by rendering
    every one of them here and parsing the result as real YAML, not
    just grepping the template.
    """

    all_keys = {s.key for s in ALL_SERVICES}
    config = make_config("heavy", custom_services=all_keys, gpu_vendor="nvidia", domain="example.com")

    output = render_compose(config)
    data = yaml.safe_load(output)

    assert set(data["services"].keys()) == all_keys | HELPER_CONTAINERS

    for name, service in data["services"].items():
        assert "no-new-privileges:true" in service.get("security_opt", []), (
            f"{name} is missing no-new-privileges"
        )


def test_netdata_keeps_apparmor_unconfined_alongside_no_new_privileges():
    """
    Regression lock: netdata already had its own security_opt entry
    (apparmor:unconfined, needed for its deep host-monitoring access) -
    the hardening pass must extend that list, not silently clobber it
    with a second security_opt: key (which real YAML would just let
    the second one win, silently dropping the first).
    """

    output = render_compose(make_config("heavy", {"netdata"}))
    data = yaml.safe_load(output)

    assert data["services"]["netdata"]["security_opt"] == [
        "apparmor:unconfined", "no-new-privileges:true"
    ]


# --- cap_drop: ALL on all 28 services ---
#
# ROADMAP.md's cap_drop entry: deliberately not attempted alongside the
# no-new-privileges pass above, since a blanket drop risks breaking a
# linuxserver.io image's s6-overlay root -> PUID/PGID handoff (or another
# image's own root-level init step), and doing it safely needed real
# container starts to verify, not a guess. Every one of the 28 services was
# tested for real: `docker run --cap-drop=ALL` against the real image
# first, then capabilities iterated back in one at a time until clean
# (checked via docker logs for permission/capability errors, not just
# "did it stay running"). Three shapes emerged:

# The 9 linuxserver.io s6-overlay images, plus 4 other PUID/PGID-style
# images that turned out to need the identical set: an ownership fixup
# (CHOWN/DAC_OVERRIDE/FOWNER) and a root -> PUID/PGID privilege drop
# (SETGID/SETUID).
FIVE_CAP_SERVICES = {
    "jellyfin", "radarr", "sonarr", "prowlarr", "qbittorrent",
    "sabnzbd", "bazarr", "lidarr", "readarr",
    "metube", "authelia", "homepage", "uptime-kuma", "filebrowser",
    "threadfin", "tracearr", "crowdsec",
    "kavita", "mylar3", "lazylibrarian", "calibre-web-automated",
}
FIVE_CAP_SET = ["CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"]

# Plain Go/Node/Python entrypoints that started and ran cleanly with zero
# added capabilities - no privilege-drop or ownership-fixup step to
# support, verified against the real image with no cap_add at all.
ZERO_CAP_SERVICES = {
    "byparr", "whisper", "guacamole", "guac-initdb", "guac-postgres", "guacd",
    "recyclarr", "decluttarr", "maintainerr",
    "seerr", "flaresolverr", "traefik", "cloudflared",
    "dashy", "watchtower",
    # ghcr.io/cyb3rron1n/lanxang - plain Python, run as PUID + docker group
    # (verified live on cyberpac under cap_drop: ALL): web view + scan loop.
    "lanxang", "lanxang-scan",
    # gotson/komga:latest - Java app run as `user: PUID:PGID`, so no
    # s6-overlay root->PUID drop and no ownership fixup. Verified live
    # (cyberpac) under cap_drop: ALL, zero cap_add: starts, migrates its
    # DB, serves, completes a library scan.
    "komga",
    # ghcr.io/suwayomi/suwayomi-server:stable - non-root JVM run as
    # `user: PUID:PGID`, same shape as Komga. Verified live (cyberpac)
    # under cap_drop: ALL, zero cap_add: starts, installs 200+ source
    # extensions, serves the web reader, downloads chapters.
    "suwayomi",
    # slskd/slskd:latest - .NET app run as `user: PUID:PGID` against its
    # bind mounts, no s6-overlay drop / ownership fixup. Verified live
    # (cyberpac) under cap_drop: ALL, zero cap_add: connects to the
    # Soulseek network, scans + serves shares, completes transfers.
    "slskd",
    # deluan/navidrome:latest - a single static Go binary, no s6-overlay/
    # root->PUID drop step, nothing to chown (runs as root against its
    # own bind mounts). Verified live: full library scan with zero
    # added capabilities under cap_drop: ALL.
    "navidrome",
    # binwiederhier/ntfy:latest - a single static Go binary, runs as root
    # in-container against its own bind-mounted cache dir, no s6-overlay/
    # root->PUID drop step. Verified live (cyberpac) under cap_drop: ALL,
    # zero cap_add: serves immediately, accepts and persists a published
    # message to its cache file.
    "ntfy",
}

# Special-cased services whose real, single-purpose cap_add already existed
# before this pass (VPN tunneling, host mesh networking, host process/cgroup
# monitoring) - each verified under cap_drop: ALL with that existing set,
# not researched from a blank slate.
SPECIAL_CAP_SERVICES = {
    # NET_ADMIN/NET_RAW: the tunnel + healthcheck ICMP. DAC_OVERRIDE:
    # write /tmp/gluetun/ip (root under cap_drop: ALL can't otherwise).
    # CHOWN: gluetun chowns /tmp/gluetun/forwarded_port - silences an
    # ERROR log line with port forwarding off, and is fatal for the PF
    # service when the (commented-out) PF block in the template is on.
    "gluetun": ["NET_ADMIN", "NET_RAW", "DAC_OVERRIDE", "CHOWN", "FOWNER"],
    # tailscaled runs as root; under cap_drop: ALL it needs DAC_OVERRIDE
    # to write its state store into the bind-mounted /var/lib/tailscale
    # ("state store is unhealthy", crash-loop) - alongside NET_ADMIN/
    # NET_RAW for the tun device. Same false-positive pattern as downtify.
    "tailscale": ["NET_ADMIN", "NET_RAW", "DAC_OVERRIDE", "FOWNER"],
    "unbound": ["NET_BIND_SERVICE", "SETGID", "SETUID"],
    "pihole": ["CHOWN", "DAC_OVERRIDE", "FOWNER", "NET_BIND_SERVICE", "NET_ADMIN", "SETGID", "SETUID"],
    # netdata's own apps.plugin/debugfs.plugin log wanting CAP_DAC_READ_SEARCH
    # directly ("should run with...") - without it they degrade silently
    # rather than crash, so adding it is a real functionality gain over the
    # pre-existing SYS_PTRACE/SYS_ADMIN alone, not just noise suppression.
    "netdata": [
        "CHOWN", "DAC_OVERRIDE", "DAC_READ_SEARCH", "FOWNER", "SETGID", "SETUID",
        "SYS_PTRACE", "SYS_ADMIN",
    ],
    # glances -w runs as root and does no privilege drop / ownership fixup
    # (nothing bind-mounted but the read-only docker socket), so it starts
    # clean with zero caps - except per-process I/O attribution for
    # non-root processes reads /proc/<pid>/io (0400) and is silently
    # zeroed under cap_drop: ALL. DAC_READ_SEARCH + SYS_PTRACE restore it,
    # same two caps netdata needed for the same reason. Verified live.
    "glances": ["DAC_READ_SEARCH", "SYS_PTRACE"],
    # AdGuard Home's binary carries file-based cap_net_bind_service/cap_net_raw
    # (dropped ALL blocks the exec), and its first-run data-dir setup needs
    # DAC_OVERRIDE once ALL is dropped - all three verified live against the
    # real image under cap_drop: ALL + no-new-privileges.
    "adguardhome": ["NET_BIND_SERVICE", "NET_RAW", "DAC_OVERRIDE"],
    # Portainer runs as root and only needs the ownership fixup for its
    # bind-mounted /data (no root->PUID drop, so no SETGID/SETUID) -
    # verified live against a real bind mount under cap_drop: ALL.
    "portainer": ["CHOWN", "DAC_OVERRIDE", "FOWNER"],
    # downtify runs its FastAPI app as root and writes its sqlite DB into
    # the bind-mounted /data - under cap_drop: ALL a root process loses
    # CAP_DAC_OVERRIDE and can't write a dir it doesn't own ("unable to
    # open database file", crash-loop). Verified live: DAC_OVERRIDE alone
    # is enough (it doesn't chown). Found on an Ubuntu homelab; the
    # earlier zero-cap claim had been tested against a managed volume.
    "downtify": ["DAC_OVERRIDE"],
    # vaultwarden runs as root, writes its sqlite DB + rsa_key.pem into
    # the bind-mounted /data - same DAC_OVERRIDE need as downtify, same
    # stale "zero caps" verification (a managed volume, not a bind mount).
    "vaultwarden": ["DAC_OVERRIDE"],
}

# Containers rendered alongside a service key rather than being one: pihole's resolver,
# Guacamole's schema writer / database / protocol proxy.
HELPER_CONTAINERS = {"unbound", "guac-initdb", "guac-postgres", "guacd", "lanxang-scan"}

ALL_CAPPED_SERVICES = FIVE_CAP_SERVICES | ZERO_CAP_SERVICES | set(SPECIAL_CAP_SERVICES)


def test_five_cap_services_drop_all_and_add_back_the_verified_minimal_set():
    config = make_config("heavy", custom_services=FIVE_CAP_SERVICES)
    output = render_compose(config)
    data = yaml.safe_load(output)

    assert set(data["services"].keys()) == FIVE_CAP_SERVICES

    for name, service in data["services"].items():
        assert service.get("cap_drop") == ["ALL"], f"{name} is missing cap_drop: ALL"
        assert service.get("cap_add") == FIVE_CAP_SET, f"{name} has an unexpected cap_add set"


def test_zero_cap_services_drop_all_with_no_cap_add():
    config = make_config("heavy", custom_services=ZERO_CAP_SERVICES, domain="example.com")
    output = render_compose(config)
    data = yaml.safe_load(output)

    assert set(data["services"].keys()) == ZERO_CAP_SERVICES

    for name, service in data["services"].items():
        assert service.get("cap_drop") == ["ALL"], f"{name} is missing cap_drop: ALL"
        assert "cap_add" not in service, f"{name} unexpectedly has a cap_add"


def test_special_cap_services_drop_all_and_keep_their_own_verified_set():
    config = make_config("heavy", custom_services=set(SPECIAL_CAP_SERVICES))
    output = render_compose(config)
    data = yaml.safe_load(output)

    assert set(data["services"].keys()) == set(SPECIAL_CAP_SERVICES)

    for name, expected_caps in SPECIAL_CAP_SERVICES.items():
        service = data["services"][name]
        assert service.get("cap_drop") == ["ALL"], f"{name} is missing cap_drop: ALL"
        assert service.get("cap_add") == expected_caps, f"{name} has an unexpected cap_add set"


def test_every_service_has_cap_drop_all():
    """
    Regression lock, all 38 services: this pass covers every service known
    to ALL_SERVICES, not a subset - a future service added without a
    cap_drop entry should fail here rather than silently ship unhardened.
    """
    assert ALL_CAPPED_SERVICES == {s.key for s in ALL_SERVICES} | HELPER_CONTAINERS

    all_keys = {s.key for s in ALL_SERVICES}
    config = make_config("heavy", custom_services=all_keys, gpu_vendor="nvidia", domain="example.com")
    output = render_compose(config)
    data = yaml.safe_load(output)

    assert set(data["services"].keys()) == all_keys | HELPER_CONTAINERS

    for name, service in data["services"].items():
        assert service.get("cap_drop") == ["ALL"], f"{name} is missing cap_drop: ALL"


def test_render_env_contains_core_values():

    output = render_env(make_config("light"))

    assert "MEDIA_PATH=/mnt/media" in output
    assert "PUID=1000" in output
    assert "PGID=1000" in output
    assert "TZ=America/New_York" in output
    assert "VPN_SERVICE_PROVIDER" not in output


def test_render_env_includes_vpn_placeholders_when_gluetun_enabled():

    output = render_env(make_config("medium", {"gluetun"}))

    assert "VPN_SERVICE_PROVIDER=changeme" in output
    assert "WIREGUARD_PRIVATE_KEY=changeme" in output


def test_render_env_gluetun_comment_points_to_real_provider_docs():

    output = render_env(make_config("medium", {"gluetun"}))

    assert "https://github.com/qdm12/gluetun-wiki/tree/main/setup/providers" in output
    assert "see docs" not in output


def test_render_env_includes_vpn_placeholders_when_gluetun_enabled_via_custom_mode():
    """
    Regression lock for a real, pre-existing bug found while adding
    Tailscale/Cloudflare support: this used to check
    config.enabled_optional directly, which custom mode never
    populates (it uses config.custom_services instead) - a custom-mode
    stack with Gluetun enabled rendered a compose file referencing
    ${VPN_SERVICE_PROVIDER}/etc. that .env never actually defined.
    """

    output = render_env(make_config("heavy", custom_services={"jellyfin", "gluetun"}))

    assert "VPN_SERVICE_PROVIDER=changeme" in output
    assert "WIREGUARD_PRIVATE_KEY=changeme" in output


def test_render_env_includes_tailscale_placeholder_when_enabled():

    output = render_env(make_config("heavy", {"tailscale"}))

    assert "TS_AUTHKEY=changeme" in output
    assert "https://login.tailscale.com/admin/settings/keys" in output


def test_render_env_omits_tailscale_when_disabled():

    output = render_env(make_config("light"))

    assert "TS_AUTHKEY" not in output


def test_render_env_tailscale_enabled_via_custom_mode():

    output = render_env(make_config("heavy", custom_services={"jellyfin", "tailscale"}))

    assert "TS_AUTHKEY=changeme" in output


def test_render_env_includes_cloudflare_placeholders_when_enabled():

    output = render_env(make_config("heavy", {"traefik"}, domain="media.example.com", cloudflare_dns=True))

    assert "CF_DNS_API_TOKEN=changeme" in output
    assert "CLOUDFLARE_ACME_EMAIL=changeme@example.com" in output
    assert "dash.cloudflare.com/profile/api-tokens" in output


def test_render_env_accepts_explicit_cloudflare_email():

    config = make_config("heavy", {"traefik"}, domain="media.example.com", cloudflare_dns=True)
    output = render_env(config, cloudflare_acme_email="me@example.com")

    assert "CLOUDFLARE_ACME_EMAIL=me@example.com" in output


def test_render_env_omits_cloudflare_when_disabled():

    output = render_env(make_config("heavy", {"traefik"}, domain="media.example.com"))

    assert "CF_DNS_API_TOKEN" not in output


def test_render_env_generates_random_crowdsec_bouncer_key_when_enabled():

    output = render_env(make_config("heavy", {"crowdsec"}))

    match = re.search(r"CROWDSEC_BOUNCER_KEY=([0-9a-f]{64})", output)
    assert match is not None


def test_render_env_accepts_explicit_crowdsec_bouncer_key():

    output = render_env(make_config("heavy", {"crowdsec"}), crowdsec_bouncer_key="a-real-preserved-key")

    assert "CROWDSEC_BOUNCER_KEY=a-real-preserved-key" in output


def test_render_env_omits_crowdsec_when_disabled():

    output = render_env(make_config("light"))

    assert "CROWDSEC_BOUNCER_KEY" not in output


def _homepage_groups(output: str) -> dict[str, dict[str, dict]]:

    parsed = yaml.safe_load(output)

    return {
        list(group.keys())[0]: {
            list(item.keys())[0]: list(item.values())[0] for item in list(group.values())[0]
        }
        for group in parsed
    }


def test_render_homepage_services_creates_tiles_for_enabled_services():

    output = render_homepage_services(
        make_config("heavy", custom_services={"jellyfin", "radarr", "qbittorrent", "homepage"}),
        host_ip=None
    )

    groups = _homepage_groups(output)

    assert groups["Media"]["Jellyfin"]["href"] == "http://localhost:8096"
    assert groups["Media"]["Jellyfin"]["icon"] == "jellyfin.png"
    assert groups["Media"]["Jellyfin"]["description"] == "Stream your movies, TV, and music"
    assert groups["Media Management"]["Radarr"]["href"] == "http://localhost:7878"
    assert groups["Downloads"]["qBittorrent"]["href"] == "http://localhost:8080"
    assert "Monitoring" not in groups


def test_render_homepage_services_reflects_port_override():
    """
    A remapped port has to change every real link to the service, not
    just the compose file - otherwise the Homepage tile (and the
    post-start summary/Uptime Kuma reference, which share the same
    _service_href()) would point at the old, now-wrong port.
    """

    output = render_homepage_services(
        make_config(
            "heavy",
            custom_services={"jellyfin", "homepage"},
            port_overrides={"jellyfin": 9096}
        ),
        host_ip=None
    )

    groups = _homepage_groups(output)

    assert groups["Media"]["Jellyfin"]["href"] == "http://localhost:9096"


def test_render_homepage_services_every_tile_has_a_real_description():
    """
    Every service that can ever get a tile needs a real, identifying
    one-liner - not just an icon and a sometimes-opaque name like
    "Prowlarr" or "Bazarr".
    """

    output = render_homepage_services(
        make_config(
            "heavy",
            custom_services={
                "jellyfin", "seerr", "radarr", "sonarr", "lidarr", "readarr",
                "prowlarr", "bazarr", "qbittorrent", "sabnzbd", "uptime-kuma",
                "authelia", "traefik"
            },
            domain="media.example.com"
        ),
        host_ip=None
    )

    groups = _homepage_groups(output)

    for services in groups.values():
        for tile in services.values():
            assert isinstance(tile["description"], str)
            assert len(tile["description"]) > 0


def test_render_homepage_services_creates_readarr_tile():

    output = render_homepage_services(
        make_config("heavy", custom_services={"readarr"}),
        host_ip=None
    )

    groups = _homepage_groups(output)

    assert groups["Media Management"]["Readarr"]["href"] == "http://localhost:8787"
    assert groups["Media Management"]["Readarr"]["icon"] == "readarr.png"


def test_render_homepage_services_creates_maintainerr_tile():

    output = render_homepage_services(
        make_config("light", {"maintainerr"}),
        host_ip=None
    )

    groups = _homepage_groups(output)
    tile = groups["Media Management"]["Maintainerr"]

    assert tile["href"] == "http://localhost:6246"
    assert tile["icon"] == "maintainerr.png"


def test_render_homepage_services_uses_host_ip_when_provided():

    output = render_homepage_services(
        make_config("light", custom_services={"jellyfin"}),
        host_ip="192.168.1.50"
    )

    assert "http://192.168.1.50:8096" in output


def test_render_homepage_services_sabnzbd_uses_host_published_port():

    output = render_homepage_services(
        make_config("light", custom_services={"sabnzbd"}),
        host_ip=None
    )

    assert "http://localhost:8081" in output
    assert ":8080" not in output


def test_render_homepage_services_qbittorrent_reachable_even_with_gluetun():

    output = render_homepage_services(
        make_config("medium", custom_services={"qbittorrent", "gluetun"}),
        host_ip=None
    )

    assert "http://localhost:8080" in output


def test_render_homepage_services_uses_traefik_domain_when_routed():

    output = render_homepage_services(
        make_config(
            "heavy",
            custom_services={"jellyfin", "traefik"},
            domain="media.example.com"
        ),
        host_ip=None
    )

    assert "https://jellyfin.media.example.com" in output
    assert "http://localhost" not in output


def test_render_homepage_services_creates_traefik_dashboard_tile_when_routed():

    output = render_homepage_services(
        make_config("heavy", custom_services={"traefik"}, domain="media.example.com"),
        host_ip=None
    )

    parsed = yaml.safe_load(output)
    group_names = [list(group.keys())[0] for group in parsed]

    assert "Infrastructure" in group_names
    assert "https://traefik.media.example.com" in output


def test_render_homepage_services_omits_traefik_tile_without_domain():
    """
    Traefik's dashboard has no independent host-published port (it's
    routing-only, no --api.insecure=true) - with no domain, there's
    nothing real to link to, so it shouldn't get a dead tile. The
    "Guides" group (a link back to the walkthrough doc) is always
    present regardless - documentation, not a service with an
    enabled/disabled state.
    """

    output = render_homepage_services(
        make_config("heavy", custom_services={"traefik"}),
        host_ip=None
    )

    parsed = yaml.safe_load(output)
    assert len(parsed) == 1
    assert list(parsed[0].keys()) == ["Guides"]


def test_render_homepage_services_qbittorrent_routed_via_gluetun_when_traefik_active():
    """
    qBittorrent behind Gluetun used to have no Traefik route at all, so its tile fell back to
    the host port. Since its router lives on the gluetun container it is routable, and the tile
    must use the domain like every other routed service.
    """

    output = render_homepage_services(
        make_config(
            "heavy",
            custom_services={"qbittorrent", "gluetun", "traefik"},
            domain="media.example.com"
        ),
        host_ip=None
    )

    assert "https://qbittorrent.media.example.com" in output


def test_render_homepage_services_omits_empty_groups():

    output = render_homepage_services(
        make_config("light", custom_services={"jellyfin"}),
        host_ip=None
    )

    parsed = yaml.safe_load(output)
    group_names = [list(group.keys())[0] for group in parsed]

    # "Guides" is always present too (a link back to the walkthrough
    # doc, not a service with an enabled/disabled state) - this test is
    # specifically about *service* groups being omitted when empty.
    assert group_names == ["Media", "Guides"]


def test_render_homepage_services_output_is_valid_yaml():

    output = render_homepage_services(
        make_config(
            "heavy",
            custom_services={
                "jellyfin", "radarr", "sonarr", "prowlarr", "qbittorrent",
                "sabnzbd", "seerr", "bazarr", "lidarr", "readarr", "uptime-kuma"
            }
        ),
        host_ip=None
    )

    parsed = yaml.safe_load(output)

    assert isinstance(parsed, list)
    assert len(parsed) == 5


def test_render_dashy_config_creates_tiles_for_enabled_services():

    output = render_dashy_config(
        make_config("heavy", custom_services={"jellyfin", "radarr"}),
        host_ip="192.168.1.50"
    )

    parsed = yaml.safe_load(output)

    assert parsed["pageInfo"]["title"]
    assert parsed["appConfig"]["theme"]

    media_section = next(section for section in parsed["sections"] if section["name"] == "Media")
    titles = [item["title"] for item in media_section["items"]]

    assert "Jellyfin" in titles

    jellyfin_item = next(item for item in media_section["items"] if item["title"] == "Jellyfin")

    assert jellyfin_item["url"] == "http://192.168.1.50:8096"
    assert jellyfin_item["icon"] == "favicon"


def test_render_dashy_config_never_self_tiles():

    output = render_dashy_config(
        make_config("heavy", custom_services={"jellyfin", "dashy"}),
        host_ip=None
    )

    parsed = yaml.safe_load(output)
    all_titles = {item["title"] for section in parsed["sections"] for item in section["items"]}

    assert "Dashy" not in all_titles


def test_render_dashy_config_always_includes_walkthrough_guide_tile():

    output = render_dashy_config(
        make_config("heavy", custom_services={"jellyfin"}),
        host_ip=None
    )

    parsed = yaml.safe_load(output)
    guides = next(section for section in parsed["sections"] if section["name"] == "Guides")

    assert guides["items"][0]["url"] == WALKTHROUGH_URL


def test_render_dashy_config_output_is_valid_yaml():

    output = render_dashy_config(
        make_config(
            "heavy",
            custom_services={
                "jellyfin", "radarr", "sonarr", "prowlarr", "qbittorrent",
                "sabnzbd", "seerr", "bazarr", "lidarr", "readarr", "uptime-kuma"
            }
        ),
        host_ip=None
    )

    parsed = yaml.safe_load(output)

    assert isinstance(parsed, dict)
    assert isinstance(parsed["sections"], list)
    assert len(parsed["sections"]) == 5


def test_write_stack_writes_files_and_creates_directories(tmp_path):

    media_path = tmp_path / "media-root"
    output_dir = tmp_path / "stack"

    config = GenerationConfig(
        tier=TIERS["medium"],
        media_path=str(media_path),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set()
    )

    result = write_stack(config, output_dir=output_dir)

    assert result["success"] is True
    assert any("Seerr" in w for w in result["warnings"])

    compose_path = output_dir / "docker-compose.yml"
    env_path = output_dir / ".env"

    assert compose_path.read_text() == render_compose(config)
    assert env_path.read_text() == render_env(config)

    for key in ("jellyfin", "radarr", "sonarr", "prowlarr", "qbittorrent",
                "seerr", "bazarr", "flaresolverr", "filebrowser"):
        assert (output_dir / "config" / key).is_dir()

    assert (media_path / "downloads").is_dir()
    assert (media_path / "media" / "movies").is_dir()
    assert (media_path / "media" / "tv").is_dir()
    assert (media_path / "media" / "music").is_dir()
    assert (media_path / "media" / "books").is_dir()


def test_pihole_unbound_dns_wiring(tmp_path):
    """pihole shares unbound's netns; both want :53. unbound must be
    moved to :5335 (a config file write_stack drops in) and pihole's
    v6 upstream must point at it - shipped once as an empty string,
    which broke every lookup."""
    output_dir = tmp_path / "stack"
    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "m"),
        puid=1000, pgid=1000, timezone="UTC",
        enabled_optional=set(),
        custom_services={"pihole"},
    )

    write_stack(config, output_dir=output_dir)

    conf = output_dir / "config" / "pihole" / "unbound" / "99-pihole-port.conf"
    assert conf.is_file()
    assert "port: 5335" in conf.read_text()

    services = yaml.safe_load((output_dir / "docker-compose.yml").read_text())["services"]
    pihole_env = services["pihole"]["environment"]
    assert "FTLCONF_dns_upstreams=127.0.0.1#5335" in pihole_env
    assert "FTLCONF_dns_upstreams=" not in pihole_env  # not the empty-string form
    # v6 sets the web/API password from FTLCONF_webserver_api_password;
    # the v5 name (WEBPASSWORD) is silently ignored by the v6 image
    assert "FTLCONF_webserver_api_password=${PIHOLE_WEBPASSWORD}" in pihole_env
    assert not any(e.startswith("WEBPASSWORD=") for e in pihole_env)

    # hand-edited override survives a regenerate
    conf.write_text("server:\n    port: 9999\n")
    write_stack(config, output_dir=output_dir)
    assert "port: 9999" in conf.read_text()


def test_write_stack_warns_when_tailscale_enabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"tailscale"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any("TS_AUTHKEY" in warning for warning in result["warnings"])


def test_write_stack_no_tailscale_warning_when_disabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set()
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert not any("TS_AUTHKEY" in warning for warning in result["warnings"])


def test_write_stack_warns_cloudflared_without_traefik(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"cloudflared"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any(
        "Cloudflare Tunnel is enabled but Traefik isn't" in warning
        for warning in result["warnings"]
    )


def test_write_stack_warns_cloudflared_needs_real_token(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik", "cloudflared"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any("TUNNEL_TOKEN" in warning for warning in result["warnings"])


def test_write_stack_no_cloudflared_warning_when_disabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set()
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert not any("Cloudflare Tunnel" in warning for warning in result["warnings"])


def test_write_stack_warns_when_netdata_enabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"netdata"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any("SYS_PTRACE" in warning or "SYS_ADMIN" in warning for warning in result["warnings"])
    assert any("19999" in warning for warning in result["warnings"])


def test_write_stack_no_netdata_warning_when_disabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set()
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert not any("SYS_PTRACE" in warning for warning in result["warnings"])


def test_write_stack_warns_when_metube_and_downtify_enabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"metube", "downtify"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any("media/youtube" in warning for warning in result["warnings"])
    assert any("media/music/downtify" in warning for warning in result["warnings"])


def test_write_stack_creates_youtube_and_downtify_media_directories(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set()
    )

    write_stack(config, output_dir=tmp_path / "stack")

    assert (tmp_path / "media-root" / "media" / "youtube").is_dir()
    assert (tmp_path / "media-root" / "media" / "music" / "downtify").is_dir()


def test_write_stack_warns_when_cloudflare_dns_enabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik"},
        domain="media.example.com",
        cloudflare_dns=True
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any("CF_DNS_API_TOKEN" in warning for warning in result["warnings"])


def test_write_stack_warns_when_cloudflare_dns_enabled_without_domain(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik"},
        cloudflare_dns=True
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any(
        "isn't routing with a domain configured" in warning for warning in result["warnings"]
    )
    assert not any("CF_DNS_API_TOKEN" in warning for warning in result["warnings"])


def test_write_stack_creates_acme_json_with_correct_permissions(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik"},
        domain="media.example.com",
        cloudflare_dns=True
    )

    output_dir = tmp_path / "stack"
    write_stack(config, output_dir=output_dir)

    acme_path = output_dir / "config" / "traefik" / "acme.json"

    assert acme_path.exists()
    assert oct(acme_path.stat().st_mode)[-3:] == "600"


def test_write_stack_never_overwrites_existing_acme_json(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik"},
        domain="media.example.com",
        cloudflare_dns=True
    )

    output_dir = tmp_path / "stack"
    acme_dir = output_dir / "config" / "traefik"
    acme_dir.mkdir(parents=True)
    acme_path = acme_dir / "acme.json"
    acme_path.write_text('{"real": "certificate data"}')
    acme_path.chmod(0o600)

    write_stack(config, output_dir=output_dir)

    assert acme_path.read_text() == '{"real": "certificate data"}'


def test_write_stack_no_acme_json_without_cloudflare_dns(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik"},
        domain="media.example.com"
    )

    output_dir = tmp_path / "stack"
    write_stack(config, output_dir=output_dir)

    assert not (output_dir / "config" / "traefik" / "acme.json").exists()


def test_write_stack_warns_for_readarr(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set(),
        custom_services={"readarr"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any("pre-release nightly build" in warning for warning in result["warnings"])
    assert any("Recyclarr does not support Readarr" in warning for warning in result["warnings"])


def test_write_stack_warns_for_nvidia_gpu(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set(),
        gpu_vendor="nvidia"
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any("nvidia-container-toolkit" in warning for warning in result["warnings"])
    assert any(
        "https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html" in warning
        for warning in result["warnings"]
    )


def test_write_stack_no_gpu_warning_for_amd(tmp_path):

    with patch("installer.generate.detect_render_group_gid", return_value=105):

        config = GenerationConfig(
            tier=TIERS["heavy"],
            media_path=str(tmp_path / "media-root"),
            puid=1000,
            pgid=1000,
            timezone="UTC",
            enabled_optional=set(),
            gpu_vendor="amd"
        )

        result = write_stack(config, output_dir=tmp_path / "stack")

    assert not any("nvidia" in warning.lower() for warning in result["warnings"])


def test_write_stack_warns_when_gluetun_enabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["medium"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"gluetun"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert result["warnings"] != []
    assert "gluetun" in result["warnings"][0].lower()


def test_write_stack_warns_when_sabnzbd_enabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"sabnzbd"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert result["warnings"] != []
    assert any("sabnzbd" in warning.lower() for warning in result["warnings"])
    assert (tmp_path / "stack" / "config" / "sabnzbd").is_dir()


def test_write_stack_warns_when_sabnzbd_enabled_via_custom_services(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set(),
        custom_services={"jellyfin", "sabnzbd"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any("sabnzbd" in warning.lower() for warning in result["warnings"])


def test_write_stack_no_sabnzbd_warning_when_disabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set()
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert result["warnings"] == []


def test_write_stack_warns_when_recyclarr_enabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"recyclarr"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert result["warnings"] != []
    assert any("recyclarr" in warning.lower() for warning in result["warnings"])
    assert (tmp_path / "stack" / "config" / "recyclarr").is_dir()


def test_write_stack_warns_when_recyclarr_enabled_via_custom_services(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set(),
        custom_services={"jellyfin", "radarr", "sonarr", "recyclarr"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any("recyclarr" in warning.lower() for warning in result["warnings"])


def test_write_stack_no_recyclarr_warning_when_disabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set()
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert result["warnings"] == []


def test_write_stack_creates_decluttarr_config_on_first_generate(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"decluttarr"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    config_path = tmp_path / "stack" / "config" / "decluttarr" / "config.yaml"
    assert config_path.is_file()
    assert any("CHANGEME" in warning for warning in result["warnings"])
    assert any("test_run: true" in warning for warning in result["warnings"])


def test_write_stack_warns_when_decluttarr_enabled_via_custom_services(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set(),
        custom_services={"jellyfin", "radarr", "sonarr", "decluttarr"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any("decluttarr" in warning.lower() for warning in result["warnings"])


def test_write_stack_no_decluttarr_warning_when_disabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set()
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert result["warnings"] == []


def test_write_stack_never_overwrites_existing_decluttarr_config(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"decluttarr"}
    )

    write_stack(config, output_dir=tmp_path / "stack")

    config_path = tmp_path / "stack" / "config" / "decluttarr" / "config.yaml"
    config_path.write_text("# hand-edited, real API keys filled in\n")

    write_stack(config, output_dir=tmp_path / "stack")

    assert config_path.read_text() == "# hand-edited, real API keys filled in\n"


def test_write_stack_warns_when_maintainerr_enabled(tmp_path):
    """
    Unlike Decluttarr/Recyclarr, Maintainerr has no config file for
    Vulcan to pre-seed at all - the warning is purely a "go do the
    one-time setup wizard" pointer, the same shape the Uptime Kuma
    reference warning already established.
    """

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"maintainerr"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    warning = next(w for w in result["warnings"] if "maintainerr" in w.lower())
    assert "one-time setup" in warning
    assert "http://" in warning
    assert not (tmp_path / "stack" / "config" / "maintainerr" / "config.yaml").exists()


def test_write_stack_no_maintainerr_warning_when_disabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set()
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert result["warnings"] == []


def test_write_stack_warns_when_traefik_domain_configured(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik"},
        domain="media.example.com"
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any("media.example.com" in warning for warning in result["warnings"])
    assert any("self-signed certificate" in warning for warning in result["warnings"])
    assert not any("isn't routed through Traefik" in warning for warning in result["warnings"])


def test_write_stack_no_traefik_warning_without_domain(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert not any("traefik" in warning.lower() for warning in result["warnings"])


def test_write_stack_warns_about_qbittorrent_when_traefik_domain_and_gluetun_combined(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik", "gluetun"},
        domain="media.example.com"
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any("qbittorrent" in warning.lower() for warning in result["warnings"])
    assert any("network_mode" in warning for warning in result["warnings"])


def test_write_stack_creates_homepage_services_yaml_on_first_generate(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"homepage"}
    )

    with patch("installer.generate.detect_host_ip", return_value="192.168.1.50"):
        result = write_stack(config, output_dir=tmp_path / "stack")

    services_yaml_path = tmp_path / "stack" / "config" / "homepage" / "services.yaml"

    assert services_yaml_path.is_file()
    assert "192.168.1.50" in services_yaml_path.read_text()
    assert any("pre-seeded" in warning for warning in result["warnings"])

    # widgets.yaml is seeded too, disk widget pointed at the /media mount
    widgets_yaml_path = tmp_path / "stack" / "config" / "homepage" / "widgets.yaml"
    assert widgets_yaml_path.is_file()
    text = widgets_yaml_path.read_text()
    assert "disk: /media" in text
    assert yaml.safe_load(text)  # valid YAML
    # info-row widgets only - calendar / glances-metric blocks are
    # service widgets and render "Missing ..." if put here
    assert "- calendar:" not in text
    assert "metric:" not in text
    assert "glances:" not in text  # no glances in this config
    # and the homepage container gets the read-only media mount
    compose = (tmp_path / "stack" / "docker-compose.yml").read_text()
    assert "${MEDIA_PATH}:/media:ro" in compose


def test_render_homepage_widgets_without_glances_is_a_plain_resources_row():
    text = render_homepage_widgets(make_config("light", enabled_optional=set(), custom_services=set()))
    data = yaml.safe_load(text)

    assert "disk: /media" in text
    assert not any("glances" in block for block in data)
    assert not any("calendar" in block for block in data)
    # info widgets never carry a metric: field
    assert "metric:" not in text


def test_render_homepage_widgets_uses_the_glances_info_widget_when_glances_enabled():
    config = make_config("light", custom_services={"homepage", "glances"})
    text = render_homepage_widgets(config, host_ip="192.168.1.50")
    data = yaml.safe_load(text)

    glances = next(block["glances"] for block in data if "glances" in block)
    # dual-purpose url (data fetch + the widget's click-through link) must
    # be browser-reachable - detected host IP + published port
    assert glances["url"] == "http://192.168.1.50:61208"
    assert glances["version"] == 4
    assert glances["cputemp"] is True
    # the info widget has no metric: - that's the service widget only
    assert "metric" not in glances


def test_render_homepage_widgets_glances_falls_back_to_container_name_without_host_ip():
    config = make_config("light", custom_services={"homepage", "glances"})
    text = render_homepage_widgets(config, host_ip=None)
    data = yaml.safe_load(text)

    glances = next(block["glances"] for block in data if "glances" in block)
    assert glances["url"] == "http://glances:61208"


def test_render_homepage_settings_is_a_tabbed_dark_layout():
    config = make_config("heavy", custom_services={"homepage", "glances", "jellyfin", "radarr"})
    data = yaml.safe_load(render_homepage_settings(config, host_ip=None))

    assert data["theme"] == "dark"
    layout = data["layout"]
    # populated groups land on their mapped tab
    assert layout["Media"]["tab"] == "Media"
    assert layout["Monitoring"]["tab"] == "System"
    assert layout["Reference"]["tab"] == "Admin"
    # the wide *arr row keeps its 4 columns
    assert layout["Media Management"]["columns"] == 4
    assert layout["Media"]["columns"] == 3


def test_render_homepage_settings_omits_groups_with_no_enabled_services():
    # a light base stack has no monitoring services -> no System tab / group
    config = make_config("light", enabled_optional=set(), custom_services=set())
    data = yaml.safe_load(render_homepage_settings(config, host_ip=None))

    assert "Monitoring" not in data["layout"]
    assert not any(g["tab"] == "System" for g in data["layout"].values())
    # Guides + Reference are always present
    assert "Guides" in data["layout"]
    assert "Reference" in data["layout"]


def test_render_homepage_bookmarks_has_reference_and_quick_links_with_icons():
    data = yaml.safe_load(render_homepage_bookmarks())

    groups = {name for entry in data for name in entry}
    assert groups == {"Reference", "Quick Links"}

    ref = next(entry["Reference"] for entry in data if "Reference" in entry)
    trash = next(item["TRaSH Guides"][0] for item in ref if "TRaSH Guides" in item)
    assert "icon" in trash and "href" in trash and "abbr" in trash


def test_render_homepage_guide_is_markdown_naming_the_real_files():
    text = render_homepage_guide()

    assert text.startswith("# Homepage")
    for f in ("services.yaml", "settings.yaml", "bookmarks.yaml", "widgets.yaml"):
        assert f in text


def test_write_stack_seeds_all_homepage_files(tmp_path):
    config = GenerationConfig(
        tier=TIERS["medium"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set(),
        custom_services={"homepage", "jellyfin", "radarr"},
    )

    write_stack(config, output_dir=tmp_path / "stack")

    hp = tmp_path / "stack" / "config" / "homepage"
    for name in ("services.yaml", "widgets.yaml", "settings.yaml", "bookmarks.yaml", "GUIDE.md"):
        assert (hp / name).exists(), name


def test_write_stack_no_homepage_services_yaml_when_disabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set()
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    services_yaml_path = tmp_path / "stack" / "config" / "homepage" / "services.yaml"

    assert not services_yaml_path.exists()
    assert not any("pre-seeded" in warning for warning in result["warnings"])


def test_write_stack_never_overwrites_existing_homepage_services_yaml(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"homepage"}
    )

    with patch("installer.generate.detect_host_ip", return_value="192.168.1.50"):
        write_stack(config, output_dir=tmp_path / "stack")

    services_yaml_path = tmp_path / "stack" / "config" / "homepage" / "services.yaml"
    services_yaml_path.write_text("# hand-edited by the user\n- My Group: []\n")

    with patch("installer.generate.detect_host_ip", return_value="192.168.1.50"):
        result = write_stack(config, output_dir=tmp_path / "stack")

    assert services_yaml_path.read_text() == "# hand-edited by the user\n- My Group: []\n"
    assert not any("pre-seeded" in warning for warning in result["warnings"])


def test_write_stack_creates_dashy_conf_yml_on_first_generate(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"dashy"}
    )

    with patch("installer.generate.detect_host_ip", return_value="192.168.1.50"):
        result = write_stack(config, output_dir=tmp_path / "stack")

    conf_yml_path = tmp_path / "stack" / "config" / "dashy" / "conf.yml"

    assert conf_yml_path.is_file()
    assert "192.168.1.50" in conf_yml_path.read_text()
    assert any("Dashy was pre-seeded" in warning for warning in result["warnings"])


def test_write_stack_no_dashy_conf_yml_when_disabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set()
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    conf_yml_path = tmp_path / "stack" / "config" / "dashy" / "conf.yml"

    assert not conf_yml_path.exists()
    assert not any("Dashy was pre-seeded" in warning for warning in result["warnings"])


def test_write_stack_never_overwrites_existing_dashy_conf_yml(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"dashy"}
    )

    with patch("installer.generate.detect_host_ip", return_value="192.168.1.50"):
        write_stack(config, output_dir=tmp_path / "stack")

    conf_yml_path = tmp_path / "stack" / "config" / "dashy" / "conf.yml"
    conf_yml_path.write_text("# hand-edited by the user\npageInfo:\n  title: Mine\n")

    with patch("installer.generate.detect_host_ip", return_value="192.168.1.50"):
        result = write_stack(config, output_dir=tmp_path / "stack")

    assert conf_yml_path.read_text() == "# hand-edited by the user\npageInfo:\n  title: Mine\n"
    assert not any("Dashy was pre-seeded" in warning for warning in result["warnings"])


def test_write_stack_uptime_kuma_reference_lists_enabled_services(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"uptime-kuma"}
    )

    with patch("installer.generate.detect_host_ip", return_value="192.168.1.50"):
        result = write_stack(config, output_dir=tmp_path / "stack")

    kuma_warnings = [w for w in result["warnings"] if "one-time setup" in w]
    assert len(kuma_warnings) == 1

    reference = kuma_warnings[0]
    assert "http://192.168.1.50:3001" in reference
    assert "Radarr: http://192.168.1.50:7878" in reference
    assert "Sonarr: http://192.168.1.50:8989" in reference
    assert "Uptime Kuma: " not in reference


def test_write_stack_uptime_kuma_reference_uses_traefik_domain(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik", "uptime-kuma"},
        domain="media.example.com"
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    kuma_warnings = [w for w in result["warnings"] if "one-time setup" in w]
    assert len(kuma_warnings) == 1

    reference = kuma_warnings[0]
    assert "https://uptime-kuma.media.example.com" in reference
    assert "Radarr: https://radarr.media.example.com" in reference
    assert "http://" not in reference


def test_write_stack_no_uptime_kuma_reference_when_disabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional=set()
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert not any("one-time setup" in warning for warning in result["warnings"])


def test_render_stack_summary_lists_homepage_first_when_enabled():

    output = render_stack_summary(
        make_config("heavy", custom_services={"homepage", "jellyfin", "radarr"}),
        host_ip="192.168.1.50"
    )

    lines = output.splitlines()

    assert lines[0] == "  Homepage (dashboard): http://192.168.1.50:3000"
    assert "  Jellyfin: http://192.168.1.50:8096" in lines
    assert "  Radarr: http://192.168.1.50:7878" in lines


def test_render_stack_summary_lists_each_service_once():
    """radarr and sonarr each sit in two _HOMEPAGE_GROUPS buckets (Events
    and Media Processing), and homepage is emitted explicitly *and* sits
    in a group - the summary must still list every service exactly once."""

    output = render_stack_summary(
        make_config("heavy", custom_services={"homepage", "radarr", "sonarr", "jellyfin"}),
        host_ip="192.168.1.50",
    )

    lines = [line for line in output.splitlines() if line.strip()]

    assert len(lines) == len(set(lines))
    assert sum("Radarr:" in line for line in lines) == 1
    assert sum("Sonarr:" in line for line in lines) == 1
    assert sum(line.startswith("  Homepage") for line in lines) == 1


def test_render_stack_summary_omits_homepage_when_disabled():

    output = render_stack_summary(
        make_config("heavy", custom_services={"jellyfin", "radarr"}),
        host_ip="192.168.1.50"
    )

    assert "Homepage" not in output
    assert "  Jellyfin: http://192.168.1.50:8096" in output
    assert "  Radarr: http://192.168.1.50:7878" in output


def test_render_stack_summary_uses_traefik_domain():

    output = render_stack_summary(
        make_config(
            "heavy",
            custom_services={"homepage", "jellyfin", "traefik"},
            domain="media.example.com"
        ),
        host_ip="192.168.1.50"
    )

    assert "Homepage (dashboard): https://homepage.media.example.com" in output
    assert "Jellyfin: https://jellyfin.media.example.com" in output
    assert "http://" not in output


def test_render_stack_summary_netdata_always_direct_host_link_even_with_traefik_domain():
    """
    Unlike every other web-facing service, netdata's link must stay a
    direct http://<host>:19999 URL even when Traefik+domain routing is
    active for everything else - network_mode: host means it's never
    actually routed (see the compose-template test for the same real
    reason), so a routed https://netdata.<domain> link would be dead.
    """

    output = render_stack_summary(
        make_config(
            "heavy",
            custom_services={"netdata", "homepage", "traefik"},
            domain="media.example.com"
        ),
        host_ip="192.168.1.50"
    )

    assert "Netdata: http://192.168.1.50:19999" in output
    assert "netdata.media.example.com" not in output


def test_render_stack_summary_excludes_non_web_facing_services():

    output = render_stack_summary(
        make_config(
            "heavy",
            custom_services={"jellyfin", "recyclarr", "watchtower", "gluetun", "flaresolverr"}
        ),
        host_ip="192.168.1.50"
    )

    assert "Recyclarr" not in output
    assert "Watchtower" not in output
    assert "Gluetun" not in output
    assert "FlareSolverr" not in output
    assert "  Jellyfin: http://192.168.1.50:8096" in output


def test_render_setup_order_empty_when_nothing_enabled():

    output = render_setup_order(
        make_config("heavy", custom_services={"watchtower"}),
        host_ip=None
    )

    assert output == ""


def test_render_setup_order_puts_vaultwarden_first_and_links_walkthrough():

    output = render_setup_order(
        make_config(
            "heavy",
            custom_services={"vaultwarden", "jellyfin", "authelia", "prowlarr"}
        ),
        host_ip="192.168.1.50"
    )

    assert output.startswith("Suggested setup order")
    assert "1. Vaultwarden (http://192.168.1.50:8222)" in output
    assert output.index("1. Vaultwarden") < output.index("Prowlarr")
    assert WALKTHROUGH_URL in output


def test_render_setup_order_jellyfin_step_mentions_authelia_exclusion_only_when_authelia_enabled():

    with_authelia = render_setup_order(
        make_config("heavy", custom_services={"jellyfin", "authelia"}),
        host_ip=None
    )
    without_authelia = render_setup_order(
        make_config("heavy", custom_services={"jellyfin"}),
        host_ip=None
    )

    assert "not behind Authelia" in with_authelia
    assert "not behind Authelia" not in without_authelia


def test_render_setup_order_numbers_are_gapless_when_steps_are_skipped():

    output = render_setup_order(
        make_config("heavy", custom_services={"jellyfin", "homepage"}),
        host_ip=None
    )

    assert "1. Jellyfin" in output
    assert "2. Homepage" in output


def test_render_homepage_services_always_includes_walkthrough_guide_tile():

    output = render_homepage_services(
        make_config("heavy", custom_services={"jellyfin"}),
        host_ip=None
    )

    parsed = yaml.safe_load(output)
    guides = next(group["Guides"] for group in parsed if "Guides" in group)

    assert guides[0]["Setup Walkthrough"]["href"] == WALKTHROUGH_URL


def test_default_timezone_reads_etc_timezone():

    with patch("installer.generate.Path") as mock_path_cls:

        mock_path_cls.return_value.read_text.return_value = "America/New_York\n"

        assert default_timezone() == "America/New_York"


def test_default_timezone_falls_back_to_localtime_symlink():

    def path_side_effect(arg):

        mock = MagicMock()

        if arg == "/etc/timezone":
            mock.read_text.side_effect = OSError("no such file")
        elif arg == "/etc/localtime":
            mock.resolve.return_value = MagicMock(
                __str__=lambda self: "/usr/share/zoneinfo/Europe/London"
            )

        return mock

    with patch("installer.generate.Path", side_effect=path_side_effect):

        assert default_timezone() == "Europe/London"


def test_default_timezone_falls_back_to_utc():

    def path_side_effect(arg):

        mock = MagicMock()

        if arg == "/etc/timezone":
            mock.read_text.side_effect = OSError("no such file")
        elif arg == "/etc/localtime":
            mock.resolve.side_effect = OSError("no such file")

        return mock

    with patch("installer.generate.Path", side_effect=path_side_effect):

        assert default_timezone() == "UTC"


def test_save_and_load_previous_state_round_trip(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path="/mnt/media",
        puid=1000,
        pgid=1000,
        timezone="America/New_York",
        enabled_optional={"lidarr", "readarr", "traefik"},
        gpu_vendor="amd"
    )

    save_state(config, tmp_path)
    state = load_previous_state(tmp_path)

    assert state["tier"] == "heavy"
    assert state["media_path"] == "/mnt/media"
    assert state["puid"] == 1000
    assert state["pgid"] == 1000
    assert state["timezone"] == "America/New_York"
    assert sorted(state["enabled_optional"]) == ["lidarr", "readarr", "traefik"]
    assert state["gpu_vendor"] == "amd"
    assert state["custom_services"] is None
    assert "generated_at" in state


def test_save_and_load_previous_state_round_trips_port_overrides(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path="/mnt/media",
        puid=1000,
        pgid=1000,
        timezone="UTC",
        port_overrides={"jellyfin": 9096, "qbittorrent": 9080}
    )

    save_state(config, tmp_path)
    state = load_previous_state(tmp_path)

    assert state["port_overrides"] == {"jellyfin": 9096, "qbittorrent": 9080}


def test_save_and_load_previous_state_round_trips_custom_services(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path="/mnt/media",
        puid=1000,
        pgid=1000,
        timezone="UTC",
        custom_services={"jellyfin", "homepage", "watchtower"}
    )

    save_state(config, tmp_path)
    state = load_previous_state(tmp_path)

    assert sorted(state["custom_services"]) == ["homepage", "jellyfin", "watchtower"]


def test_load_previous_state_missing_file_returns_none(tmp_path):

    assert load_previous_state(tmp_path) is None


def test_load_previous_state_corrupt_json_returns_none(tmp_path):

    (tmp_path / ".vulcan-state.json").write_text("{not valid json")

    assert load_previous_state(tmp_path) is None


def test_load_previous_state_unknown_tier_returns_none(tmp_path):

    (tmp_path / ".vulcan-state.json").write_text('{"tier": "ultra"}')

    assert load_previous_state(tmp_path) is None


def test_export_plan_strips_warnings_and_generated_at_but_keeps_everything_else(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path="/mnt/media",
        puid=1000,
        pgid=1000,
        timezone="America/New_York",
        custom_services={"jellyfin", "traefik", "authelia"},
        domain="media.example.com",
    )

    save_state(config, tmp_path, warnings=["some warning"])
    state = load_previous_state(tmp_path)

    plan_path = tmp_path / "plan.json"
    export_plan(state, plan_path)
    plan = json.loads(plan_path.read_text())

    assert plan["tier"] == "heavy"
    assert sorted(plan["custom_services"]) == ["authelia", "jellyfin", "traefik"]
    assert plan["domain"] == "media.example.com"
    assert plan["plan_version"] == 1
    assert "warnings" not in plan
    assert "generated_at" not in plan


def test_load_plan_round_trips_and_is_a_valid_previous_state(tmp_path):

    config = GenerationConfig(
        tier=TIERS["medium"], media_path="/mnt/media", puid=1000, pgid=1000, timezone="UTC",
        enabled_optional={"homepage", "recyclarr"},
    )
    save_state(config, tmp_path)
    plan_path = tmp_path / "plan.json"
    export_plan(load_previous_state(tmp_path), plan_path)

    plan = load_plan(plan_path)

    assert plan["tier"] == "medium"
    assert sorted(plan["enabled_optional"]) == ["homepage", "recyclarr"]
    # every key _config_from_previous_state() reads is present
    for key in ("media_path", "puid", "pgid", "timezone", "enabled_optional", "custom_services"):
        assert key in plan


def test_load_plan_missing_or_invalid_returns_none(tmp_path):

    assert load_plan(tmp_path / "nope.json") is None

    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json")
    assert load_plan(bad) is None

    unknown_tier = tmp_path / "unknown.json"
    unknown_tier.write_text('{"tier": "ultra"}')
    assert load_plan(unknown_tier) is None


def test_render_env_defaults_match_original_placeholders():

    output = render_env(make_config("medium", {"gluetun"}))

    assert "VPN_SERVICE_PROVIDER=changeme" in output
    assert "VPN_TYPE=wireguard" in output
    assert "WIREGUARD_PRIVATE_KEY=changeme" in output


def test_render_env_accepts_preserved_vpn_values():

    output = render_env(
        make_config("medium", {"gluetun"}),
        vpn_service_provider="mullvad",
        vpn_type="wireguard",
        wireguard_private_key="real-secret-key-value"
    )

    assert "VPN_SERVICE_PROVIDER=mullvad" in output
    assert "WIREGUARD_PRIVATE_KEY=real-secret-key-value" in output
    assert "changeme" not in output


def test_render_env_cloudflared_token_default_placeholder():

    output = render_env(make_config("heavy", {"traefik", "cloudflared"}))

    assert "TUNNEL_TOKEN=changeme" in output


def test_render_env_omits_tunnel_token_when_cloudflared_disabled():

    output = render_env(make_config("heavy", {"traefik"}))

    assert "TUNNEL_TOKEN" not in output


def test_render_env_accepts_preserved_tunnel_token():

    output = render_env(
        make_config("heavy", {"traefik", "cloudflared"}),
        tunnel_token="a-real-tunnel-token"
    )

    assert "TUNNEL_TOKEN=a-real-tunnel-token" in output


def test_render_env_wireguard_addresses_defaults_empty():

    output = render_env(make_config("medium", {"gluetun"}))

    assert "WIREGUARD_ADDRESSES=\n" in output


def test_render_env_accepts_preserved_wireguard_addresses():

    output = render_env(
        make_config("medium", {"gluetun"}),
        wireguard_addresses="10.64.222.21/32"
    )

    assert "WIREGUARD_ADDRESSES=10.64.222.21/32" in output


def test_write_stack_preserves_real_vpn_credentials_on_regenerate(tmp_path):

    media_path = tmp_path / "media-root"
    output_dir = tmp_path / "stack"
    output_dir.mkdir()

    (output_dir / ".env").write_text(
        "MEDIA_PATH=/old/path\n"
        "PUID=1000\n"
        "PGID=1000\n"
        "TZ=UTC\n"
        "VPN_SERVICE_PROVIDER=mullvad\n"
        "VPN_TYPE=wireguard\n"
        "WIREGUARD_PRIVATE_KEY=a-real-private-key\n"
    )

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(media_path),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"gluetun"}
    )

    write_stack(config, output_dir=output_dir)

    env_content = (output_dir / ".env").read_text()

    assert "VPN_SERVICE_PROVIDER=mullvad" in env_content
    assert "WIREGUARD_PRIVATE_KEY=a-real-private-key" in env_content

    state = load_previous_state(output_dir)
    assert state["tier"] == "heavy"


def test_write_stack_does_not_preserve_placeholder_vpn_values(tmp_path):

    media_path = tmp_path / "media-root"
    output_dir = tmp_path / "stack"
    output_dir.mkdir()

    (output_dir / ".env").write_text(
        "MEDIA_PATH=/old/path\n"
        "PUID=1000\n"
        "PGID=1000\n"
        "TZ=UTC\n"
        "VPN_SERVICE_PROVIDER=changeme\n"
        "VPN_TYPE=wireguard\n"
        "WIREGUARD_PRIVATE_KEY=changeme\n"
    )

    config = GenerationConfig(
        tier=TIERS["medium"],
        media_path=str(media_path),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"gluetun"}
    )

    write_stack(config, output_dir=output_dir)

    env_content = (output_dir / ".env").read_text()

    assert "VPN_SERVICE_PROVIDER=changeme" in env_content
    assert "WIREGUARD_PRIVATE_KEY=changeme" in env_content


def test_write_stack_writes_state_file(tmp_path):

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC"
    )

    write_stack(config, output_dir=tmp_path / "stack")

    state = load_previous_state(tmp_path / "stack")

    assert state is not None
    assert state["tier"] == "light"


def test_write_stack_persists_warnings_into_state_file(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        gpu_vendor="nvidia",
    )

    result = write_stack(config, output_dir=tmp_path / "stack")
    state = load_previous_state(tmp_path / "stack")

    assert result["warnings"]
    assert state["warnings"] == result["warnings"]


def test_write_stack_regenerate_clears_stale_warnings(tmp_path):

    nvidia_config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        gpu_vendor="nvidia",
    )
    write_stack(nvidia_config, output_dir=tmp_path / "stack")

    no_gpu_config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
    )
    write_stack(no_gpu_config, output_dir=tmp_path / "stack")

    state = load_previous_state(tmp_path / "stack")

    assert state["warnings"] == []


def test_render_authelia_users_database_output_shape():

    output = render_authelia_users_database("admin", "admin", "$argon2id$fake$hash")
    parsed = yaml.safe_load(output)

    assert parsed["users"]["admin"]["password"] == "$argon2id$fake$hash"
    assert parsed["users"]["admin"]["displayname"] == "admin"
    assert parsed["users"]["admin"]["disabled"] is False
    assert parsed["users"]["admin"]["groups"] == ["admin"]


def test_render_authelia_configuration_uses_domain_for_session_cookie():

    output = render_authelia_configuration(
        make_config("heavy", custom_services={"authelia", "traefik"}, domain="media.example.com"),
        host_ip="192.168.1.100"
    )
    parsed = yaml.safe_load(output)

    cookie = parsed["session"]["cookies"][0]
    assert cookie["domain"] == "media.example.com"
    assert cookie["authelia_url"] == "https://authelia.media.example.com"
    assert "default_redirection_url" not in cookie
    assert parsed["access_control"]["default_policy"] == "one_factor"
    # RBAC: traefik is in ADMIN_ONLY_SERVICES, so a rule is generated
    rules = parsed["access_control"].get("rules", [])
    traefik_rules = [r for r in rules if r.get("subject") and "traefik." in r["domain"]]
    assert len(traefik_rules) == 1
    assert traefik_rules[0]["subject"] == ["group:admin"]
    assert "jwt_secret" not in parsed.get("identity_validation", {}).get("reset_password", {})
    assert "secret" not in parsed["session"]
    assert "encryption_key" not in parsed["storage"]


def test_render_authelia_configuration_falls_back_to_host_ip_without_domain():

    # Real bug found via a live ARM64 verification run: rendering `domain`
    # verbatim with no domain configured produced a literal "domain: 'None'",
    # which Authelia's own config validator fatally rejects (a cookie domain
    # needs a period or to be a real IP) - it crash-looped instead of
    # starting, contradicting write_stack()'s own warning that it "starts
    # but does nothing useful" without Traefik + a domain. `authelia_url` is
    # a separate, *required* field (confirmed by re-testing against a real
    # container after first trying to omit it) - it falls back to Authelia's
    # own container port directly rather than a fictional "authelia.<ip>"
    # subdomain, which wouldn't resolve to anything.
    output = render_authelia_configuration(
        make_config("heavy", custom_services={"authelia"}, domain=None),
        host_ip="192.168.1.100"
    )
    parsed = yaml.safe_load(output)

    cookie = parsed["session"]["cookies"][0]
    assert cookie["domain"] == "192.168.1.100"
    assert cookie["authelia_url"] == "https://192.168.1.100:9091"
    assert "default_redirection_url" not in cookie


def test_render_authelia_configuration_falls_back_to_loopback_without_domain_or_host_ip():

    output = render_authelia_configuration(
        make_config("heavy", custom_services={"authelia"}, domain=None),
        host_ip=None
    )
    parsed = yaml.safe_load(output)

    assert parsed["session"]["cookies"][0]["domain"] == "127.0.0.1"


def test_render_decluttarr_config_includes_only_enabled_arr_instances():

    output = render_decluttarr_config(
        make_config("light", custom_services={"decluttarr", "radarr", "sonarr"})
    )
    parsed = yaml.safe_load(output)

    assert "radarr" in parsed["instances"]
    assert "sonarr" in parsed["instances"]
    assert "lidarr" not in parsed["instances"]
    assert "readarr" not in parsed["instances"]
    assert parsed["instances"]["radarr"][0]["base_url"] == "http://radarr:7878"
    assert parsed["instances"]["radarr"][0]["api_key"] == "CHANGEME"


def test_render_decluttarr_config_defaults_to_dry_run():

    output = render_decluttarr_config(make_config("light", {"decluttarr"}))
    parsed = yaml.safe_load(output)

    assert parsed["general"]["test_run"] is True


def test_render_decluttarr_config_removes_done_seeding():

    # Without this job, decluttarr cleans up bad/failed/stalled downloads
    # but a normal successful download just sits in the client forever -
    # found live on a real install (see the template's own comment).
    output = render_decluttarr_config(make_config("light", {"decluttarr"}))
    parsed = yaml.safe_load(output)

    assert "remove_done_seeding" in parsed["jobs"]
    assert parsed["jobs"]["remove_done_seeding"] is True


def test_render_decluttarr_config_qbittorrent_uses_gluetun_hostname_when_active():

    output = render_decluttarr_config(
        make_config("light", custom_services={"decluttarr", "radarr", "sonarr", "qbittorrent", "gluetun"})
    )
    parsed = yaml.safe_load(output)

    assert parsed["download_clients"]["qbittorrent"][0]["base_url"] == "http://gluetun:8080"


def test_render_decluttarr_config_qbittorrent_uses_own_hostname_without_gluetun():

    output = render_decluttarr_config(
        make_config("light", custom_services={"decluttarr", "radarr", "sonarr", "qbittorrent"})
    )
    parsed = yaml.safe_load(output)

    assert parsed["download_clients"]["qbittorrent"][0]["base_url"] == "http://qbittorrent:8080"


def test_render_decluttarr_config_includes_sabnzbd_when_enabled():

    output = render_decluttarr_config(
        make_config("light", custom_services={"decluttarr", "radarr", "sonarr", "sabnzbd"})
    )
    parsed = yaml.safe_load(output)

    assert parsed["download_clients"]["sabnzbd"][0]["base_url"] == "http://sabnzbd:8080"
    assert parsed["download_clients"]["sabnzbd"][0]["api_key"] == "CHANGEME"


def test_render_decluttarr_config_omits_download_clients_when_none_enabled():

    output = render_decluttarr_config(
        make_config("light", custom_services={"decluttarr", "radarr", "sonarr"})
    )
    parsed = yaml.safe_load(output)

    assert "download_clients" not in parsed


def test_render_authelia_configuration_redirects_to_homepage_when_enabled():

    output = render_authelia_configuration(
        make_config(
            "heavy",
            custom_services={"authelia", "traefik", "homepage"},
            domain="media.example.com"
        ),
        host_ip="192.168.1.100"
    )
    parsed = yaml.safe_load(output)

    assert parsed["session"]["cookies"][0]["default_redirection_url"] == "https://homepage.media.example.com"


def test_render_authelia_configuration_rbac_rules_for_admin_only_services():

    output = render_authelia_configuration(
        make_config(
            "heavy",
            custom_services={"authelia", "traefik", "radarr", "sonarr", "prowlarr",
                              "jellyfin", "seerr"},
            domain="media.example.com"
        ),
        host_ip="192.168.1.100"
    )
    parsed = yaml.safe_load(output)

    rules = parsed["access_control"].get("rules", [])
    allow, deny = rules[:-1], rules[-1]
    allow_domains = {r["domain"] for r in allow}

    # Admin-only services: an admin-group allow rule each...
    for svc in ("radarr", "sonarr", "prowlarr", "traefik"):
        assert f"{svc}.media.example.com" in allow_domains
    for rule in allow:
        assert rule["policy"] == "one_factor"
        assert rule["subject"] == ["group:admin"]

    # ...then one trailing deny for the same domains, so a logged-in non-admin
    # doesn't fall through to default_policy (rules match top-down)
    assert deny["policy"] == "deny"
    assert "subject" not in deny
    assert set(deny["domain"]) == allow_domains

    # Media services have no rules at all (default_policy applies)
    for svc in ("jellyfin", "seerr"):
        assert f"{svc}.media.example.com" not in allow_domains
        assert f"{svc}.media.example.com" not in deny["domain"]


def test_render_authelia_configuration_no_rules_without_domain():

    output = render_authelia_configuration(
        make_config(
            "heavy",
            custom_services={"authelia", "traefik", "radarr"},
            domain=None
        ),
        host_ip="192.168.1.100"
    )
    parsed = yaml.safe_load(output)

    assert "rules" not in parsed["access_control"]


def test_render_authelia_users_database_multiple_users():

    additional = [
        {"username": "friend", "password_hash": "$argon2id$fake$hash2", "groups": ["media"]},
        {"username": "guest", "password_hash": "$argon2id$fake$hash3", "groups": ["media"]},
    ]
    output = render_authelia_users_database(
        "admin", "Admin User", "$argon2id$fake$hash1",
        additional_users=additional
    )
    parsed = yaml.safe_load(output)

    assert len(parsed["users"]) == 3
    assert parsed["users"]["admin"]["groups"] == ["admin"]
    assert parsed["users"]["friend"]["groups"] == ["media"]
    assert parsed["users"]["guest"]["groups"] == ["media"]


def test_render_authelia_users_database_admin_only():

    output = render_authelia_users_database("admin", "admin", "$argon2id$fake$hash")
    parsed = yaml.safe_load(output)

    assert len(parsed["users"]) == 1
    assert parsed["users"]["admin"]["groups"] == ["admin"]


def test_write_stack_creates_authelia_files_on_first_generate(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"authelia", "traefik"},
        domain="media.example.com",
        auth_username="admin",
        auth_password_hash="$argon2id$fake$hash"
    )

    write_stack(config, output_dir=tmp_path / "stack")

    authelia_dir = tmp_path / "stack" / "config" / "authelia"

    assert (authelia_dir / "configuration.yml").is_file()
    assert (authelia_dir / "users_database.yml").is_file()
    assert (authelia_dir / "secrets" / "JWT_SECRET").is_file()
    assert (authelia_dir / "secrets" / "SESSION_SECRET").is_file()
    assert (authelia_dir / "secrets" / "STORAGE_ENCRYPTION_KEY").is_file()

    parsed = yaml.safe_load((authelia_dir / "users_database.yml").read_text())
    assert parsed["users"]["admin"]["password"] == "$argon2id$fake$hash"


def test_write_stack_preserves_authelia_users_and_secrets_but_regenerates_config(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"authelia", "traefik"},
        domain="media.example.com",
        auth_username="admin",
        auth_password_hash="$argon2id$fake$hash"
    )

    write_stack(config, output_dir=tmp_path / "stack")

    authelia_dir = tmp_path / "stack" / "config" / "authelia"
    users_database_path = authelia_dir / "users_database.yml"
    configuration_path = authelia_dir / "configuration.yml"
    jwt_secret_path = authelia_dir / "secrets" / "JWT_SECRET"

    users_database_path.write_text("# hand-edited\nusers: {}\n")
    configuration_path.write_text("# stale\n")
    original_secret = jwt_secret_path.read_text()

    # A regenerate with a CHANGED domain - the exact case that used to
    # leave Authelia rejecting every forward-auth request.
    second_config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"authelia", "traefik"},
        domain="newdomain.example.com"
    )

    write_stack(second_config, output_dir=tmp_path / "stack")

    # users + secrets: preserved (real hashed passwords live in users_database)
    assert users_database_path.read_text() == "# hand-edited\nusers: {}\n"
    assert jwt_secret_path.read_text() == original_secret
    # configuration.yml: regenerated for the new domain
    config_text = configuration_path.read_text()
    assert "# stale" not in config_text
    assert "newdomain.example.com" in config_text
    assert "media.example.com" not in config_text


def test_write_stack_warns_when_authelia_enabled_without_traefik_domain(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"authelia"},
        auth_username="admin",
        auth_password_hash="$argon2id$fake$hash"
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any("nothing is actually protected" in warning for warning in result["warnings"])


def test_write_stack_no_authelia_warning_when_traefik_and_domain_active(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"authelia", "traefik"},
        domain="media.example.com",
        auth_username="admin",
        auth_password_hash="$argon2id$fake$hash"
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert not any("nothing is actually protected" in warning for warning in result["warnings"])


def test_write_stack_warns_about_unprotected_traefik_dashboard_without_authelia(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik"},
        domain="media.example.com"
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any(
        "traefik.media.example.com" in warning and "no login" in warning
        for warning in result["warnings"]
    )


def test_write_stack_no_dashboard_warning_when_authelia_also_enabled(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik", "authelia"},
        domain="media.example.com",
        auth_username="admin",
        auth_password_hash="$argon2id$fake$hash"
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert not any("no login in front of it" in warning for warning in result["warnings"])


def test_write_stack_creates_crowdsec_acquis_file_on_first_generate(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik", "crowdsec"},
        domain="media.example.com"
    )

    write_stack(config, output_dir=tmp_path / "stack")

    acquis_path = tmp_path / "stack" / "config" / "crowdsec" / "etc" / "acquis.yaml"
    assert acquis_path.is_file()

    parsed = yaml.safe_load(acquis_path.read_text())
    assert parsed["filenames"] == ["/var/log/traefik/access.log"]
    assert parsed["labels"]["type"] == "traefik"


def test_write_stack_disables_netdata_docker_collector_on_first_generate(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"netdata"}
    )

    write_stack(config, output_dir=tmp_path / "stack")

    go_d_path = tmp_path / "stack" / "config" / "netdata" / "config" / "go.d.conf"
    assert yaml.safe_load(go_d_path.read_text()) == {"modules": {"docker": False}}


def test_write_stack_never_overwrites_existing_netdata_go_d(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"netdata"}
    )

    write_stack(config, output_dir=tmp_path / "stack")

    go_d_path = tmp_path / "stack" / "config" / "netdata" / "config" / "go.d.conf"
    go_d_path.write_text("# hand-edited\n")

    write_stack(config, output_dir=tmp_path / "stack")

    assert go_d_path.read_text() == "# hand-edited\n"


def test_write_stack_never_overwrites_existing_crowdsec_acquis(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik", "crowdsec"},
        domain="media.example.com"
    )

    write_stack(config, output_dir=tmp_path / "stack")

    acquis_path = tmp_path / "stack" / "config" / "crowdsec" / "etc" / "acquis.yaml"
    acquis_path.write_text("# hand-edited\n")

    write_stack(config, output_dir=tmp_path / "stack")

    assert acquis_path.read_text() == "# hand-edited\n"


def test_write_stack_warns_when_crowdsec_enabled_without_traefik_domain(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"crowdsec"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert any("no traffic for it to protect yet" in warning for warning in result["warnings"])


def test_write_stack_no_crowdsec_unrouted_warning_when_traefik_and_domain_active(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik", "crowdsec"},
        domain="media.example.com"
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert not any("no traffic for it to protect yet" in warning for warning in result["warnings"])
    assert any("watching Traefik's access log" in warning for warning in result["warnings"])


def test_write_stack_no_dashboard_warning_without_domain(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik"}
    )

    result = write_stack(config, output_dir=tmp_path / "stack")

    assert not any("no login in front of it" in warning for warning in result["warnings"])


def test_render_homepage_services_creates_authelia_tile_when_routed():

    output = render_homepage_services(
        make_config(
            "heavy",
            custom_services={"authelia", "traefik"},
            domain="media.example.com"
        ),
        host_ip=None
    )

    groups = _homepage_groups(output)

    assert groups["Security"]["Authelia"]["href"] == "https://authelia.media.example.com"


def test_homepage_groups_match_web_facing_services():
    """_HOMEPAGE_GROUPS's flattened membership must stay exactly
    WEB_FACING_SERVICES minus Homepage and Dashy themselves (neither
    dashboard tiles itself), plus one real, documented exception:
    netdata gets a tile (network_mode: host means it has a real
    reachable web UI) but is deliberately never in WEB_FACING_SERVICES,
    since that set specifically means "gets Homepage/Dashy AND Traefik
    routing" and netdata can never get the latter (no Docker-network
    identity for Traefik's provider to discover under host networking)
    - see _service_href()'s own netdata special-case. Every other drift
    risk (see WEB_FACING_SERVICES's own comment in generate.py) is
    still caught here."""

    flattened = {key for keys in _HOMEPAGE_GROUPS.values() for key in keys}

    assert flattened - {"netdata"} == WEB_FACING_SERVICES - {"homepage", "dashy"}


def test_traefik_template_routes_match_web_facing_services():
    """The Traefik template's per-service label blocks are the other
    half of the same drift risk - every WEB_FACING_SERVICES member
    except Traefik itself (routed via its own separate dashboard block,
    not the per-service pattern) must have a
    `traefik.http.routers.<key>.rule=Host` line in the real template."""

    template_text = (TEMPLATES_DIR / "docker-compose.yml.j2").read_text()
    routed = set(re.findall(r"traefik\.http\.routers\.([\w-]+)\.rule=Host", template_text))
    routed.discard("dashboard")  # Traefik's own router, not a per-service key
    routed.discard("vaultwarden-ws")  # Vaultwarden's secondary websocket router, not a separate service
    routed.discard("vaultwarden-admin")  # Vaultwarden /admin behind Authelia, same service

    assert routed == WEB_FACING_SERVICES - {"traefik"}


# --- Lanxang (network map + ops assistant) ---------------------------------

def test_lanxang_renders_web_and_scan_containers_with_docker_group():

    config = make_config("heavy", custom_services={"lanxang", "jellyfin", "traefik", "authelia"}, domain="media.example.com")

    with patch("installer.generate.detect_docker_group_gid", return_value=975):
        services = yaml.safe_load(render_compose(config))["services"]

    web, scan = services["lanxang"], services["lanxang-scan"]
    assert web["image"] == scan["image"] == "ghcr.io/cyb3rron1n/lanxang:latest"
    assert web["group_add"] == scan["group_add"] == ["975"]
    assert web["user"] == "${PUID}:${PGID}"
    assert "/var/run/docker.sock:/var/run/docker.sock" in web["volumes"]
    assert "./config/lanxang/notes:/notes:ro" in web["volumes"]
    assert "traefik.http.routers.lanxang.middlewares=authelia@docker" in web["labels"]
    assert scan["network_mode"] == "host"
    assert "networks" not in scan
    command = scan["command"][-1]
    assert "lanxang scan" in command
    assert "lanxang map" in command and "LANXANG_SCAN_MINUTES" in command
    assert "LANXANG_OLLAMA_HOST=${LANXANG_OLLAMA_HOST:-}" in web["environment"]


def test_lanxang_without_docker_group_renders_no_group_add():

    with patch("installer.generate.detect_docker_group_gid", return_value=None):
        services = yaml.safe_load(render_compose(make_config("light", custom_services={"lanxang"})))["services"]

    assert "group_add" not in services["lanxang"]


def test_lanxang_port_is_localhost_only_with_traefik_and_domain():

    config = make_config("heavy", custom_services={"lanxang", "traefik"}, domain="media.example.com")

    services = yaml.safe_load(render_compose(config))["services"]

    assert services["lanxang"]["ports"] == ["127.0.0.1:8420:8420"]


def test_lanxang_port_is_lan_published_without_traefik_domain():

    services = yaml.safe_load(render_compose(make_config("light", custom_services={"lanxang"})))["services"]

    assert services["lanxang"]["ports"] == ["8420:8420"]


def test_lanxang_homepage_tile_opens_map_with_summary_widget():

    config = make_config("heavy", custom_services={"lanxang", "homepage", "traefik"}, domain="media.example.com")

    groups = yaml.safe_load(render_homepage_services(config, "192.168.1.5"))
    tile = next(item["Lanxang (network map + ops assistant)"]
                for group in groups for items in group.values() for item in items
                if "Lanxang (network map + ops assistant)" in item)

    assert tile["href"] == "https://lanxang.media.example.com/map"
    assert tile["icon"] == "mdi-radar"
    assert tile["widget"]["type"] == "customapi"
    assert tile["widget"]["url"] == "http://lanxang:8420/api/summary"
    assert tile["widget"]["mappings"] == [
        {"field": "to_triage", "label": "To triage"},
        {"field": "devices_quiet", "label": "Quiet"},
        {"field": "hosts_up", "label": "Hosts up"},
        {"field": "containers_running", "label": "Containers"},
    ]


def test_lanxang_is_admin_only_behind_authelia():

    config = make_config("heavy", custom_services={"lanxang", "authelia", "traefik"}, domain="media.example.com")

    rules = yaml.safe_load(render_authelia_configuration(config, host_ip="192.168.1.5"))["access_control"]["rules"]

    assert any(r.get("domain") == "lanxang.media.example.com" and r.get("subject") == ["group:admin"] for r in rules)


def test_lanxang_config_seeded_once_with_env_references_and_env_keys_preserved(tmp_path):

    config = make_config("light", custom_services={"lanxang", "jellyfin"})
    config.media_path = str(tmp_path / "media-root")
    stack = tmp_path / "stack"

    write_stack(config, output_dir=stack)

    lanxang_yaml = stack / "config" / "lanxang" / "lanxang.yaml"
    seeded = lanxang_yaml.read_text()
    parsed = yaml.safe_load(seeded)
    assert parsed["jellyfin"]["enabled"] is True
    assert parsed["jellyfin"]["api_key"] == "${JELLYFIN_API_KEY}"
    assert parsed["intelligence"]["ollama_host"].startswith("${LANXANG_OLLAMA_HOST")
    for sub in ("inventory", "reports", "logs", "notes"):
        assert (stack / "config" / "lanxang" / sub).is_dir()
    assert (stack / "config" / "lanxang" / "notes" / "README.md").exists()

    env_path = stack / ".env"
    env_path.write_text(env_path.read_text().replace("LANXANG_OLLAMA_HOST=\n", "LANXANG_OLLAMA_HOST=http://gpu:11434\n"))
    lanxang_yaml.write_text(seeded + "# my edit\n")

    write_stack(config, output_dir=stack)

    assert "LANXANG_OLLAMA_HOST=http://gpu:11434" in env_path.read_text()
    assert lanxang_yaml.read_text().endswith("# my edit\n")


def test_lanxang_config_seeded_with_scan_and_notify_sections(tmp_path):

    config = make_config("light", custom_services={"lanxang"})
    config.media_path = str(tmp_path / "media-root")
    stack = tmp_path / "stack"

    write_stack(config, output_dir=stack)

    parsed = yaml.safe_load((stack / "config" / "lanxang" / "lanxang.yaml").read_text())

    assert parsed["scan"]["enabled"] is True
    assert parsed["scan"]["subnets"] == []
    assert parsed["notify"]["signal"]["url"] == ""
    assert parsed["notify"]["signal"]["number"] == ""
    assert parsed["notify"]["signal"]["recipients"] == []


def test_write_stack_migrates_atlas_refresh_minutes_to_lanxang_scan_minutes(tmp_path):

    media_path = tmp_path / "media-root"
    output_dir = tmp_path / "stack"
    output_dir.mkdir()

    (output_dir / ".env").write_text(
        "MEDIA_PATH=/old/path\n"
        "PUID=1000\n"
        "PGID=1000\n"
        "TZ=UTC\n"
        "ATLAS_REFRESH_MINUTES=45\n"
    )

    config = GenerationConfig(
        tier=TIERS["light"],
        media_path=str(media_path),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        custom_services={"lanxang"}
    )

    write_stack(config, output_dir=output_dir)

    env_content = (output_dir / ".env").read_text()

    assert "LANXANG_SCAN_MINUTES=45" in env_content
    assert "ATLAS_" not in env_content


def test_write_stack_reads_atlas_env_values_before_lanxang_2(tmp_path):

    stack = tmp_path / "stack"
    stack.mkdir()
    (stack / ".env").write_text(
        "ATLAS_OLLAMA_HOST=http://gpu:11434\nATLAS_MODEL=qwen3:4b\nATLAS_SCAN_MINUTES=30\n"
    )
    config = make_config("light", custom_services={"lanxang"})
    config.media_path = str(tmp_path / "media-root")

    write_stack(config, output_dir=stack)

    env_content = (stack / ".env").read_text()
    assert "LANXANG_OLLAMA_HOST=http://gpu:11434\n" in env_content
    assert "LANXANG_MODEL=qwen3:4b\n" in env_content
    assert "LANXANG_SCAN_MINUTES=30\n" in env_content
    assert "ATLAS_" not in env_content

    # The new name wins once it's there.
    (stack / ".env").write_text("LANXANG_MODEL=gemma4:12b\nATLAS_MODEL=qwen3:4b\n")
    write_stack(config, output_dir=stack)
    assert "LANXANG_MODEL=gemma4:12b\n" in (stack / ".env").read_text()


def test_write_stack_moves_atlas_folder_to_lanxang(tmp_path):

    stack = tmp_path / "stack"
    old = stack / "config" / "atlas"
    (old / "inventory").mkdir(parents=True)
    (old / "inventory" / "atlas.db").write_text("data")
    (old / "notes").mkdir()
    (old / "notes" / "HOSTS.md").write_text("my hosts")
    original = 'model: "${ATLAS_MODEL:-qwen3:8b}"\nproxmox:\n  user: atlas@pve\n'
    (old / "atlas.yaml").write_text(original)
    config = make_config("light", custom_services={"lanxang"})
    config.media_path = str(tmp_path / "media-root")

    result = write_stack(config, output_dir=stack)

    new = stack / "config" / "lanxang"
    assert not old.exists()
    # Lanxang itself renames atlas.db on first start.
    assert (new / "inventory" / "atlas.db").read_text() == "data"
    assert (new / "notes" / "HOSTS.md").read_text() == "my hosts"
    assert (new / "lanxang.yaml").read_text() == (
        'model: "${LANXANG_MODEL:-qwen3:8b}"\nproxmox:\n  user: atlas@pve\n'
    )
    assert (new / "atlas.yaml.bak").read_text() == original
    assert not (new / "atlas.yaml").exists()
    assert not (new / "notes" / "README.md").exists()   # not re-seeded
    assert any("docker rm -f atlas atlas-scan" in w for w in result["warnings"])


def test_write_stack_leaves_atlas_folder_when_lanxang_folder_exists(tmp_path):

    stack = tmp_path / "stack"
    (stack / "config" / "atlas").mkdir(parents=True)
    (stack / "config" / "atlas" / "atlas.yaml").write_text("old\n")
    (stack / "config" / "lanxang").mkdir(parents=True)
    config = make_config("light", custom_services={"lanxang"})
    config.media_path = str(tmp_path / "media-root")

    result = write_stack(config, output_dir=stack)

    assert (stack / "config" / "atlas" / "atlas.yaml").read_text() == "old\n"
    assert not any("docker rm -f atlas" in w for w in result["warnings"])


def test_saved_atlas_selection_loads_as_lanxang(tmp_path):

    state = {"tier": "light", "enabled_optional": ["atlas", "gluetun"], "custom_services": ["atlas", "jellyfin"]}
    (tmp_path / ".vulcan-state.json").write_text(json.dumps(state))
    (tmp_path / "plan.json").write_text(json.dumps(state))

    for loaded in (load_previous_state(tmp_path), load_plan(tmp_path / "plan.json")):
        assert loaded["enabled_optional"] == ["gluetun", "lanxang"]
        assert loaded["custom_services"] == ["jellyfin", "lanxang"]

    state["custom_services"] = None
    (tmp_path / ".vulcan-state.json").write_text(json.dumps(state))
    assert load_previous_state(tmp_path)["custom_services"] is None


def test_write_stack_seeds_crowdsec_jellyfin_whitelist(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik", "crowdsec"},
        domain="media.example.com"
    )

    write_stack(config, output_dir=tmp_path / "stack")

    path = (
        tmp_path / "stack" / "config" / "crowdsec" / "etc" / "parsers" / "s02-enrich"
        / "jellyfin-browsing-whitelist.yaml"
    )
    parsed = yaml.safe_load(path.read_text())
    assert parsed["name"] == "local/jellyfin-browsing-whitelist"
    assert "jellyfin@docker" in parsed["whitelist"]["expression"][0]

    path.write_text("# hand-edited\n")
    write_stack(config, output_dir=tmp_path / "stack")
    assert path.read_text() == "# hand-edited\n"


def test_write_stack_seeds_bouncer_403_and_seerr_whitelists(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik", "crowdsec"},
        domain="media.example.com"
    )

    write_stack(config, output_dir=tmp_path / "stack")

    enrich = tmp_path / "stack" / "config" / "crowdsec" / "etc" / "parsers" / "s02-enrich"
    bouncer = yaml.safe_load((enrich / "bouncer-403-whitelist.yaml").read_text())
    assert "traefik_server_url == '-'" in bouncer["whitelist"]["expression"][0]
    seerr = yaml.safe_load((enrich / "seerr-browsing-whitelist.yaml").read_text())
    assert "seerr@docker" in seerr["whitelist"]["expression"][0]
    assert "auth" not in seerr["whitelist"]["expression"][0]
    # expr string literal needs the doubled backslash to reach the regex engine as \?
    assert "(/|\\\\?|$)" in seerr["whitelist"]["expression"][0]


def test_write_stack_skips_crowdsec_whitelists_without_crowdsec(tmp_path):

    config = GenerationConfig(
        tier=TIERS["heavy"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"traefik"},
        domain="media.example.com"
    )

    write_stack(config, output_dir=tmp_path / "stack")

    assert not (tmp_path / "stack" / "config" / "crowdsec").exists()


def test_travel_state_round_trips_options(tmp_path):

    config = make_config("travel", enabled_optional={"sonarr", "radarr", "prowlarr", "qbittorrent", "gluetun"})
    config.hostname, config.travel_ip, config.kiosk = "trip", "192.168.8.50", True

    save_state(config, tmp_path)
    state = load_previous_state(tmp_path)

    assert state["tier"] == "travel"
    assert (state["hostname"], state["travel_ip"], state["kiosk"]) == ("trip", "192.168.8.50", True)
    assert set(state["enabled_optional"]) == {"sonarr", "radarr", "prowlarr", "qbittorrent", "gluetun"}


from installer.generate import link_host
from installer.services import TRAVEL_IMAGES
from installer.tiers import TRAVEL_HOME_SYNC, TRAVEL_SELF_DOWNLOAD

TRAVEL_ALL = set(TRAVEL_SELF_DOWNLOAD) | set(TRAVEL_HOME_SYNC)


def travel_config(enabled_optional=None, custom_services=None, **fields):

    config = make_config("travel", enabled_optional=enabled_optional, custom_services=custom_services)

    for key, value in fields.items():
        setattr(config, key, value)

    return config


def test_travel_compose_core_services_pinned_and_offline_safe():

    services = yaml.safe_load(render_compose(travel_config()))["services"]

    assert set(services) == {"jellyfin", "homepage", "filebrowser"}

    for name, service in services.items():
        assert service["pull_policy"] == "missing", name
        assert service["image"] == TRAVEL_IMAGES[name], name


def test_travel_compose_every_option_pinned_and_no_watchtower():

    services = yaml.safe_load(render_compose(travel_config(enabled_optional=TRAVEL_ALL)))["services"]

    assert set(services) == {"jellyfin", "homepage", "filebrowser", *TRAVEL_ALL}
    assert all(service["image"] == TRAVEL_IMAGES[name] for name, service in services.items())
    assert all(not service["image"].endswith(":latest") for service in services.values())


def test_travel_custom_mode_still_drops_home_only_services():

    config = travel_config(custom_services={"jellyfin", "homepage", "watchtower", "traefik"})

    assert enabled_service_keys(config) == {"jellyfin", "homepage"}
    assert "watchtower" not in yaml.safe_load(render_compose(config))["services"]


def test_home_tier_compose_is_not_pinned():

    compose_text = render_compose(make_config("light"))

    assert "pull_policy" not in compose_text
    assert "image: lscr.io/linuxserver/jellyfin:latest" in compose_text


def test_travel_jellyfin_published_url_uses_dot_local():

    services = yaml.safe_load(render_compose(travel_config(hostname="trip")))["services"]

    assert "JELLYFIN_PublishedServerUrl=http://trip.local:8096" in services["jellyfin"]["environment"]


def test_home_tier_jellyfin_has_no_published_url():

    services = yaml.safe_load(render_compose(make_config("light")))["services"]

    assert not any(e.startswith("JELLYFIN_PublishedServerUrl") for e in services["jellyfin"]["environment"])


def test_link_host_is_dot_local_on_travel_and_detected_ip_elsewhere():

    assert link_host(travel_config(hostname="trip"), "10.0.0.5") == "trip.local"
    assert link_host(make_config("light"), "10.0.0.5") == "10.0.0.5"


def _hrefs(groups_yaml):

    return [tile["href"] for group in yaml.safe_load(groups_yaml)
            for items in group.values() for item in items for tile in item.values()]


def test_travel_homepage_tiles_link_to_dot_local():

    config = travel_config(hostname="trip")
    hrefs = _hrefs(render_homepage_services(config, link_host(config, "10.0.0.5")))

    assert "http://trip.local:8096" in hrefs
    assert not any("10.0.0.5" in href for href in hrefs)


def test_travel_ip_adds_a_by_ip_group_tab_and_summary_link():

    config = travel_config(hostname="trip", travel_ip="192.168.8.50")
    host = link_host(config, None)
    groups = yaml.safe_load(render_homepage_services(config, host))
    by_ip = next(group["By IP"] for group in groups if "By IP" in group)

    assert {"Jellyfin (by IP)", "FileBrowser (file manager) (by IP)"} == {name for item in by_ip for name in item}
    assert "http://192.168.8.50:8096" in [tile["href"] for item in by_ip for tile in item.values()]
    assert yaml.safe_load(render_homepage_settings(config, host))["layout"]["By IP"]["tab"] == "By IP"
    assert "http://trip.local:8096  (by IP: http://192.168.8.50:8096)" in render_stack_summary(config, host)


def test_no_by_ip_group_without_travel_ip():

    config = travel_config(hostname="trip")

    assert not any("By IP" in group for group in yaml.safe_load(render_homepage_services(config, "trip.local")))


def test_travel_homepage_allows_dot_local_and_travel_ip_hosts():

    config = travel_config(hostname="trip", travel_ip="192.168.8.50")
    services = yaml.safe_load(render_compose(config, host_ip=link_host(config, None)))["services"]
    allowed = next(e for e in services["homepage"]["environment"] if e.startswith("HOMEPAGE_ALLOWED_HOSTS="))

    assert "trip.local:3000" in allowed
    assert "192.168.8.50:3000" in allowed


def test_travel_gluetun_tolerates_no_internet():

    services = yaml.safe_load(render_compose(travel_config(enabled_optional=set(TRAVEL_SELF_DOWNLOAD))))["services"]

    assert "HEALTH_RESTART_VPN=off" in services["gluetun"]["environment"]
    assert services["qbittorrent"]["depends_on"]["gluetun"]["condition"] == "service_started"


def test_home_tier_gluetun_keeps_its_health_gate():

    services = yaml.safe_load(render_compose(make_config("light", enabled_optional={"gluetun"})))["services"]

    assert "HEALTH_RESTART_VPN=off" not in services["gluetun"]["environment"]
    assert services["qbittorrent"]["depends_on"]["gluetun"]["condition"] == "service_healthy"


def test_travel_tailscale_gets_its_own_node_name():

    services = yaml.safe_load(render_compose(travel_config(enabled_optional={"tailscale"}, hostname="trip")))["services"]

    assert "TS_HOSTNAME=trip-travel" in services["tailscale"]["environment"]


def test_travel_env_has_sync_settings_on_every_travel_build_home_tiers_never():

    assert "TRAVEL_SYNC_FROM=" in render_env(travel_config(enabled_optional={"tailscale"}))
    assert "TRAVEL_SYNC_MAX_GB=200" in render_env(travel_config(enabled_optional={"tailscale"}))
    assert "TRAVEL_SYNC_FROM" in render_env(travel_config())  # kept for a later --home-sync
    assert "TRAVEL_SYNC_FROM" not in render_env(make_config("heavy", enabled_optional={"tailscale"}))
    assert "TRAVEL_SYNC_FROM" not in render_env(make_config("light"))


def test_travel_env_always_has_a_kiosk_password_home_tiers_never():

    assert re.search(r"^KIOSK_JELLYFIN_PASSWORD=\S{20,}$", render_env(travel_config(kiosk=True)), re.M)
    assert "KIOSK_JELLYFIN_PASSWORD=" in render_env(travel_config())
    assert "KIOSK_JELLYFIN_PASSWORD" not in render_env(make_config("heavy"))


def test_kiosk_password_survives_kiosk_off_and_on(tmp_path):

    stack = tmp_path / "stack"
    values = []

    for kiosk in (True, False, True):
        write_stack(travel_config(kiosk=kiosk, media_path=str(tmp_path / "media")), output_dir=stack)
        values.append(re.search(r"^KIOSK_JELLYFIN_PASSWORD=(\S+)$", (stack / ".env").read_text(), re.M).group(1))

    assert values[0] == values[1] == values[2]


def test_home_compose_with_gluetun_has_no_travel_comment():

    for tier in ("light", "heavy"):
        compose = render_compose(make_config(tier, {"gluetun"}))
        assert "gluetun:" in compose and "service_healthy" in compose
        assert "Travel:" not in compose

    assert "Travel:" in render_compose(travel_config(enabled_optional=set(TRAVEL_SELF_DOWNLOAD)))


def test_travel_sync_values_survive_a_no_home_sync_then_home_sync_rebuild(tmp_path):

    stack = tmp_path / "stack"
    media = str(tmp_path / "media")
    write_stack(travel_config(enabled_optional={"tailscale"}, media_path=media), output_dir=stack)
    env = stack / ".env"
    env.write_text(env.read_text().replace("TRAVEL_SYNC_FROM=", "TRAVEL_SYNC_FROM=you@home-box"))

    write_stack(travel_config(media_path=media), output_dir=stack)
    assert "TRAVEL_SYNC_FROM=you@home-box" in env.read_text()

    write_stack(travel_config(enabled_optional={"tailscale"}, media_path=media), output_dir=stack)
    assert "TRAVEL_SYNC_FROM=you@home-box" in env.read_text()


def _recyclarr_config(tmp_path, apps=("sonarr", "radarr")):

    return GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"recyclarr"},
        custom_services={"jellyfin", "recyclarr", *apps}
    )


def test_write_stack_seeds_recyclarr_with_container_urls_and_secret_refs(tmp_path):

    # Recyclarr's own first-start scaffold points at http://localhost:8989,
    # which inside its container is Recyclarr itself - found live on a real
    # install that had failed "Connection refused" every night for months.
    result = write_stack(_recyclarr_config(tmp_path), output_dir=tmp_path / "stack")

    recyclarr_dir = tmp_path / "stack" / "config" / "recyclarr"
    seeded = yaml.safe_load(
        (recyclarr_dir / "recyclarr.yml").read_text().replace("!secret", "")
    )
    assert seeded["sonarr"]["sonarr"]["base_url"] == "http://sonarr:8989"
    assert seeded["radarr"]["radarr"]["base_url"] == "http://radarr:7878"
    assert "localhost" not in (recyclarr_dir / "recyclarr.yml").read_text()
    assert "!secret sonarr_api_key" in (recyclarr_dir / "recyclarr.yml").read_text()

    secrets_yml = yaml.safe_load((recyclarr_dir / "secrets.yml").read_text())
    assert secrets_yml == {"sonarr_api_key": "CHANGEME", "radarr_api_key": "CHANGEME"}
    assert (recyclarr_dir / "secrets.yml").stat().st_mode & 0o077 == 0
    assert any("vulcan build" in w and "secrets.yml" in w for w in result["warnings"])


def test_write_stack_recyclarr_only_seeds_enabled_arrs(tmp_path):

    write_stack(_recyclarr_config(tmp_path, apps=("sonarr",)), output_dir=tmp_path / "stack")

    seeded = (tmp_path / "stack" / "config" / "recyclarr" / "recyclarr.yml").read_text()
    assert "sonarr:" in seeded
    assert "radarr" not in seeded


def test_write_stack_fills_recyclarr_keys_from_started_arrs_on_rebuild(tmp_path):

    stack = tmp_path / "stack"
    write_stack(_recyclarr_config(tmp_path), output_dir=stack)

    # Sonarr has started and written its key; Radarr hasn't yet.
    (stack / "config" / "sonarr" / "config.xml").write_text(
        "<Config>\n  <ApiKey>abc123</ApiKey>\n</Config>\n"
    )
    result = write_stack(_recyclarr_config(tmp_path), output_dir=stack)

    secrets_yml = yaml.safe_load((stack / "config" / "recyclarr" / "secrets.yml").read_text())
    assert secrets_yml == {"sonarr_api_key": "abc123", "radarr_api_key": "CHANGEME"}
    assert any("radarr" in w.lower() and "secrets.yml" in w for w in result["warnings"])


def test_write_stack_never_overwrites_recyclarr_user_values(tmp_path):

    stack = tmp_path / "stack"
    recyclarr_dir = stack / "config" / "recyclarr"
    recyclarr_dir.mkdir(parents=True)
    (recyclarr_dir / "recyclarr.yml").write_text("# hand-written\n")
    (recyclarr_dir / "secrets.yml").write_text("sonarr_api_key: typed-by-user\n")
    (stack / "config" / "sonarr").mkdir(parents=True)
    (stack / "config" / "sonarr" / "config.xml").write_text("<ApiKey>other</ApiKey>")

    write_stack(_recyclarr_config(tmp_path), output_dir=stack)

    assert (recyclarr_dir / "recyclarr.yml").read_text() == "# hand-written\n"
    assert (recyclarr_dir / "secrets.yml").read_text() == "sonarr_api_key: typed-by-user\n"


def _decluttarr_config(tmp_path):

    return GenerationConfig(
        tier=TIERS["light"],
        media_path=str(tmp_path / "media-root"),
        puid=1000,
        pgid=1000,
        timezone="UTC",
        enabled_optional={"decluttarr"},
        custom_services={"jellyfin", "decluttarr", "radarr", "sonarr", "sabnzbd"}
    )


def test_write_stack_fills_decluttarr_keys_from_started_apps_on_rebuild(tmp_path):

    stack = tmp_path / "stack"
    write_stack(_decluttarr_config(tmp_path), output_dir=stack)

    config_path = stack / "config" / "decluttarr" / "config.yaml"
    config_path.write_text(config_path.read_text() + "# my own note\n")
    (stack / "config" / "radarr" / "config.xml").write_text("<Config><ApiKey>radkey</ApiKey></Config>")
    (stack / "config" / "sabnzbd" / "sabnzbd.ini").write_text("[misc]\napi_key = sabkey\n")

    result = write_stack(_decluttarr_config(tmp_path), output_dir=stack)

    seeded = yaml.safe_load(config_path.read_text())
    assert seeded["instances"]["radarr"][0]["api_key"] == "radkey"
    assert seeded["instances"]["sonarr"][0]["api_key"] == "CHANGEME"
    assert seeded["download_clients"]["sabnzbd"][0]["api_key"] == "sabkey"
    assert "# my own note" in config_path.read_text()
    assert any("sonarr" in w and "CHANGEME" in w for w in result["warnings"])
    assert not any("radarr" in w and "CHANGEME" in w for w in result["warnings"])


def test_write_stack_never_overwrites_decluttarr_user_keys(tmp_path):

    stack = tmp_path / "stack"
    write_stack(_decluttarr_config(tmp_path), output_dir=stack)

    config_path = stack / "config" / "decluttarr" / "config.yaml"
    config_path.write_text(config_path.read_text().replace(
        'base_url: "http://radarr:7878"\n      api_key: "CHANGEME"',
        'base_url: "http://radarr:7878"\n      api_key: "typed-by-user"'
    ))
    (stack / "config" / "radarr" / "config.xml").write_text("<ApiKey>other</ApiKey>")

    write_stack(_decluttarr_config(tmp_path), output_dir=stack)

    assert yaml.safe_load(config_path.read_text())["instances"]["radarr"][0]["api_key"] == "typed-by-user"
