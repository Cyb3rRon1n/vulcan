# Post-install walkthrough

Vulcan generates and starts your stack, but every app still needs its own
one-time setup - accounts, API keys, connecting apps to each other. This is
the order to do that in. Later steps depend on earlier ones being done
first, so working top to bottom avoids a lot of "why isn't this working"
detours (e.g. Radarr can't do anything useful until Prowlarr has indexers,
and qBittorrent needs a real login before anything else should touch it).

Skip any section for a service you didn't enable - your guided-menu/CLI run
also printed a copy of this same order, trimmed to just what you actually
enabled, right after the stack came up.

!!! note "About the screenshots"
    The form screenshots are real captures from a throwaway demo stack
    (dummy data, fake API keys - never a real install), filled with exactly
    the values each step tells you to use. A few overview images (the
    Vaultwarden signup, Gluetun log, Homepage and Cloudflare Tunnel route)
    are still hand-built mockups; app UIs change between versions, so yours
    may differ slightly in layout.

## What `./install` does

`./install` runs one **Phase 0** pass before anything else: it installs
missing system packages (`git`, `python3-venv`, `whiptail`, `mdadm`) and
Docker Engine + `docker compose` on Ubuntu/Debian/Fedora/Arch, adds your
user to the `docker` group, and escalates to root **once** (a heads-up
block, then `sudo`) if it needs to. On an unsupported distro it prints the
packages to install by hand and stops. Phase 0 is also its own command:
`vulcan preflight` reports, `vulcan preflight --fix` installs.

After Phase 0 the guided run is an explicit sequence:

1. **Preflight** - re-check Phase 0
2. **Detect** hardware
3. **Recommend** a tier
4. **Shape** - pick the tier and services
5. **Confirm** what's about to be generated
6. **Build** (`vulcan build`) - write `stack/docker-compose.yml` + `.env`,
   start nothing; works even with Docker down
7. **Configure** (`vulcan configure`) - prompt for the credentials the
   enabled services need (Gluetun VPN provider + WireGuard key, Cloudflare
   Tunnel `TUNNEL_TOKEN`, Tailscale `TS_AUTHKEY`, Pi-hole web password) and
   write them into `stack/.env`; not validated here
8. **Start** (`vulcan start`) - needs Docker; port/network check, then
   `docker compose up -d`, then a container-stayed-up check
9. **Report** - every enabled service's real URL

## DNS services and port 53

If you enabled **AdGuard Home** or **Pi-hole** (which runs with Unbound)
on Ubuntu, their DNS port `:53` collides with `systemd-resolved`. The
symptom: AdGuard/Unbound exits on start, and with Pi-hole you get a
cryptic `namespace path ... no such file or directory` because Pi-hole
shares Unbound's network namespace. Disable the stub listener **before**
starting the stack:

```
sudo mkdir -p /etc/systemd/resolved.conf.d
printf '[Resolve]\nDNSStubListener=no\n' | sudo tee /etc/systemd/resolved.conf.d/no-stub.conf
sudo systemctl restart systemd-resolved
```

## 1. Vaultwarden - do this first

If you enabled it: visit it and create your account before touching
anything else below. Every login, password, and API key you create for the
rest of this walkthrough goes here as you create it - it's much easier to
save each one in the moment than to try to gather them all after the fact.

<p align="center">
  <img src="images/screenshots/vaultwarden-signup.svg" alt="Vaultwarden account creation example" style="max-width: 100%; width: 820px;">
</p>

**Browser extension** (so it can save/fill credentials as you go through the
rest of this walkthrough) - official store listings, confirmed current via
`bitwarden.com/download`'s own outbound links:

- **Chrome / Brave / Vivaldi**: https://chromewebstore.google.com/detail/bitwarden-free-password-m/nngceckbapebfimnlniiiahkandclblb
- **Firefox**: https://addons.mozilla.org/en-US/firefox/addon/bitwarden-password-manager/
- **Edge**: https://microsoftedge.microsoft.com/addons/detail/jbkfoedolllekgbhcbcoahefnbanhhlh
- **Opera**: https://addons.opera.com/extensions/details/bitwarden-free-password-manager/
- **Safari**: no standalone extension listing - install the Bitwarden desktop app (Mac App Store, or `bitwarden.com/download`), which bundles the Safari extension and lets you enable it from Safari's own Extensions settings

After installing: Settings → gear icon → Self-hosted → set the Server URL to
`http://<your-ip>:8222` **before** logging in, then log in with the account
you just created.

Once you've created every account you need, set `VAULTWARDEN_SIGNUPS_ALLOWED=false`
in `stack/.env` and restart the container to stop accepting new signups.

Vaultwarden is deliberately **not** routed through Authelia even if you
enabled Authelia too - see "A note on Authelia" below for why. Its own
master password (and its own optional two-factor authentication, worth
turning on) is the real protection layer for this one service.

## 2. Authelia

If you enabled it: your admin login was already created during install -
you set the username/password yourself when Vulcan asked. Save that login
in Vaultwarden now.

Authelia protects every other Traefik-routed service in this stack with a
real login and brute-force lockout. If you added users with `--auth-users`,
the admin user (you) has full access to everything; users in the `media`
group can only reach Jellyfin and Seerr — management services like
Radarr, Sonarr, and the Traefik dashboard are blocked for them.

Jellyfin and Seerr are deliberately excluded from Authelia's own login
(see "A note on Authelia" below) — their native apps can't complete a
browser-redirect flow, so their own login is the real protection layer for
those two services.

You can add more users later by either:

- Re-running with `--auth-users "username:password:group,..."` (this never
  overwrites the admin account), or
- Editing `stack/config/authelia/users_database.yml` directly (same YAML
  format, restart the Authelia container to apply).

## 3. Prowlarr

If you enabled it: add your indexers first. Radarr, Sonarr, Lidarr, and
Readarr all search *through* Prowlarr, not on their own, so nothing else in
this stack can find anything until this step is done.

Settings > Indexers > Add Indexer, for each tracker/indexer you use.

**Connect the *arr apps here, in Prowlarr** - not the other way round.
Settings > **Apps** > + > Radarr (then Sonarr, Lidarr, Readarr as enabled):

- **Prowlarr Server:** `http://prowlarr:9696`
- **Radarr Server:** `http://radarr:7878` (Sonarr `http://sonarr:8989`,
  Lidarr `http://lidarr:8686`, Readarr `http://readarr:8787`)
- **API Key:** that app's key from its Settings > General (save it in
  Vaultwarden - Seerr, Bazarr, Recyclarr and Decluttarr need it too)

Prowlarr then pushes every indexer into each app and keeps them in sync -
you never add indexers inside Radarr/Sonarr directly. Container names work
as hostnames because every service shares the stack's Docker network.

<p align="center">
  <img src="images/screenshots/prowlarr-add-radarr.png" alt="Prowlarr Settings > Apps > Add Application - Radarr with Prowlarr Server http://prowlarr:9696 and Radarr Server http://radarr:7878" style="max-width: 100%; width: 720px;">
</p>

**FlareSolverr**, if you enabled it, needs no setup of its own - but
Prowlarr won't use it until you tell it to. Settings > Indexers > add an
**Indexer Proxy** > **FlareSolverr**: Host `http://flaresolverr:8191/`,
Request Timeout `60`, and give it a **tag** (e.g. `flaresolverr`). Then
open each indexer that sits behind Cloudflare's challenge page and add
that same tag - only tagged indexers route through FlareSolverr. Prowlarr
flags most of the ones that need it.

<p align="center">
  <img src="images/screenshots/prowlarr-flaresolverr-proxy.png" alt="Prowlarr Add Indexer Proxy - FlareSolverr with tag flaresolverr and host http://flaresolverr:8191/" style="max-width: 100%; width: 640px;">
</p>
 If FlareSolverr can't get past a
particular indexer's challenge, enable the optional **Byparr** service (a
drop-in replacement on the same API) and point this proxy at
`http://byparr:8191/` instead - see [integrations](integrations.md#tougher-cloudflare-solving-byparr).

## 4. Radarr / Sonarr / Lidarr / Readarr

For each one you enabled (indexers already arrive from Prowlarr, step 3):

1. **Settings > Media Management > Root Folders > Add** - the library
   folder inside the container. Every *arr app sees your whole media path
   at `/data`, so:

   | App | Root folder |
   |---|---|
   | Radarr | `/data/media/movies` |
   | Sonarr | `/data/media/tv` |
   | Lidarr | `/data/media/music` |
   | Readarr | `/data/media/books/ebooks` |

   Leave **Use Hardlinks instead of Copy** on: downloads (`/data/downloads`)
   and the library are on the same mount, so a finished download is linked
   into the library instantly instead of copied (no double disk usage while
   it seeds).
2. **Settings > Download Clients > + > qBittorrent** - Host **`gluetun`**
   if you enabled Gluetun (qBittorrent lives inside Gluetun's network, so
   `qbittorrent` doesn't resolve), otherwise `qbittorrent`; Port `8080`;
   your qBittorrent login (step 5); a **Category** per app (`radarr`,
   `tv-sonarr`, `lidarr`) so each app only imports its own downloads.

<p align="center">
  <img src="images/screenshots/radarr-qbittorrent-client.png" alt="Radarr Add Download Client - qBittorrent with Host gluetun, Port 8080, Category radarr" style="max-width: 100%; width: 640px;">
</p>
3. **Settings > Profiles** - pick what quality you actually want. The
   defaults grab almost anything; [Recyclarr](#11-recyclarr-decluttarr-maintainerr)
   can sync the well-known TRaSH Guides profiles for you instead.
4. **Settings > General** - copy the API key into Vaultwarden if you
   haven't already.

## 5. qBittorrent / SABnzbd

**First login:** the image prints a one-time password for the `admin`
user in its log - find it with

```
(cd stack && docker compose logs qbittorrent | grep -i "temporary password")
```

log in with it, then set your own under Tools > Options > WebUI >
Authentication (and save it in Vaultwarden). The temporary one changes
every restart until you do.

**Set a seeding limit** (Tools > Options > BitTorrent > Seeding Limits - a
ratio, a time, or both, with action *Pause*). Without one, nothing ever
counts as "done", so Decluttarr's cleanup never fires and finished
torrents sit in the client forever.

**Set the save path first.** qBittorrent's image defaults to `/downloads`,
which it doesn't have mounted - the *arr apps then can't follow completed
downloads ("this directory does not appear to exist inside the
container"). In qBittorrent **Tools > Options > Downloads** set **Default
Save Path** to `/data/downloads`. Every *arr app and qBittorrent all see
your media library at `/data`, so this one path lines up everywhere and
no "remote path mapping" is needed. SABnzbd: same idea, set its complete
folder to `/data/downloads` under Config > Folders.

<p align="center">
  <img src="images/screenshots/qbittorrent-save-path.png" alt="qBittorrent Options > Downloads > Saving Management with Default Save Path /data/downloads" style="max-width: 100%; width: 640px;">
</p>

Then connect each *arr app above to the client:
Settings > Download Clients > Add.

**A note on the LAN auth-bypass.** qBittorrent's image ships with
"Bypass authentication for clients on localhost/whitelisted subnets"
covering the Docker network, so the *arr apps reach it without the
password. Radarr/Sonarr/Lidarr handle that fine. The now-abandoned
Readarr does not (it hard-requires the pre-5.x login response and errors
with "Authentication failure" even when the password is right) - if you
need Readarr specifically, turn that bypass off in Options > WebUI and
give Readarr the real password. Everything else works either way.

If Gluetun is enabled, qBittorrent shares its network namespace - the
connection settings work the same either way, just confirm step 6 below is
actually connected first. With Traefik and a domain, qBittorrent's web UI is
still at `qbittorrent.<domain>`: Traefik can't see a container that shares
another's network, so that router is generated on the `gluetun` container
instead (the same trick routes Pi-hole via `unbound`).

SABnzbd additionally needs your Usenet provider's server details entered
through its own setup wizard before it can download anything.

## 6. Gluetun

If you enabled it, `stack/.env` has three placeholder values that need your
real VPN credentials before Gluetun can connect at all -
`VPN_SERVICE_PROVIDER`, `VPN_TYPE` (defaults to `wireguard`), and
`WIREGUARD_PRIVATE_KEY`. A fourth, `WIREGUARD_ADDRESSES`, is only required
by some providers (noted below) - leave it blank otherwise.

These two work with just `WIREGUARD_PRIVATE_KEY` (no `WIREGUARD_ADDRESSES`
needed):

- **ProtonVPN** - `VPN_SERVICE_PROVIDER=protonvpn`. Generate a config at
  [account.proton.me/u/0/vpn/WireGuard](https://account.proton.me/u/0/vpn/WireGuard)
  and copy the `PrivateKey` value shown - it works for all ProtonVPN
  servers, not just the one you generated it for.
- **NordVPN** - `VPN_SERVICE_PROVIDER=nordvpn`. Get your WireGuard private
  key from [my.nordaccount.com](https://my.nordaccount.com/dashboard/nordvpn/manual-configuration/service-credentials/)
  (NordVPN's manual/service credentials, not your regular account
  login).

These two also need `WIREGUARD_ADDRESSES` set (the IPv4 address from your
generated config's `Address` line, e.g. `10.64.222.21/32`):

- **Mullvad** - `VPN_SERVICE_PROVIDER=mullvad`. Generate a config at
  [mullvad.net/en/account/wireguard-config](https://mullvad.net/en/account/wireguard-config),
  download it, and pull `PrivateKey` and `Address` from the file - not the
  "Wireguard Key" shown on the Devices page, that's a different value.
- **Surfshark** - `VPN_SERVICE_PROVIDER=surfshark`. In your account:
  VPN → Manual Setup → Desktop or mobile → WireGuard → "I don't have a
  keypair" → generate one, then download the config for the `Address` value.

Other providers Gluetun supports (OpenVPN-only ones, or ones needing extra
env vars this stack doesn't wire up yet): see
[gluetun-wiki's provider list](https://github.com/qdm12/gluetun-wiki/tree/main/setup/providers) -
each page has the exact env vars and where to get them.

Once `stack/.env` is filled in, restart the stack (`sudo vulcan update`, or
`(cd stack && docker compose up -d --force-recreate gluetun)`
for just this container) and confirm the tunnel actually connected before
trusting qBittorrent's traffic -

```
(cd stack && docker compose logs gluetun)
```

qBittorrent has no network access at all if Gluetun can't connect (that's
the point - it fails closed, not open), so a stalled download queue here
usually means check this first.

**Port forwarding (ProtonVPN / PIA).** If the tunnel is clearly connected
but every torrent hangs at "downloading metadata" with 0 progress -
healthy peer counts, no data - Gluetun landed on a non-P2P server, which
silently drops BitTorrent traffic. Fix: uncomment the port-forwarding
block in the `gluetun:` service in `stack/docker-compose.yml` (set
`VPN_PORT_FORWARDING_PROVIDER` to match your provider), turn on
qBittorrent > Options > WebUI > "Bypass authentication for clients on
localhost", and `(cd stack && docker compose up -d
--force-recreate gluetun)`. `PORT_FORWARD_ONLY=on` then keeps Gluetun on
P2P-capable servers across every reconnect and the forwarded port
re-syncs into qBittorrent automatically. Mullvad has dropped port
forwarding; NordVPN and Surfshark have no Gluetun support for it - on
those, pick a provider with PF or accept slower/incoming-limited peering.

<p align="center">
  <img src="images/screenshots/gluetun-log.svg" alt="Gluetun connection log example" style="max-width: 100%; width: 820px;">
</p>

## 7. Bazarr

If you enabled it:

1. **Settings > Languages** - first pick your languages in **Languages
   Filter** (the profile table stays empty - "No Enabled Languages" - until
   you do), then **Add New Profile** (e.g. English), and set it as the
   default for both series and movies under *Default Language Profiles*.
   **Bazarr searches nothing until a profile exists and is assigned** -
   the most common "Bazarr isn't doing anything" cause.
<p align="center">
  <img src="images/screenshots/bazarr-language-profile.png" alt="Bazarr Edit Languages Profile named English with English added" style="max-width: 100%; width: 640px;">
</p>

2. **Settings > Providers** - add a few. OpenSubtitles.com (free account)
   covers most things; add others for your languages.
3. **Settings > Sonarr / Radarr** - Address `sonarr` / `radarr`, ports
   `8989` / `7878`, their API keys. Bazarr works against what's already in
   their libraries.
4. Optional: the **Whisper** service can *generate* subtitles when no
   provider has any - see [integrations](integrations.md#ai-subtitles-whisper-for-bazarr).

## 8. Jellyfin

The first visit runs Jellyfin's setup wizard - create your admin account
(strong, unique password; save it in Vaultwarden), then add libraries. Jellyfin
sees your media at `/data/media`:

| Library (content type) | Folder |
|---|---|
| Movies | `/data/media/movies` |
| Shows | `/data/media/tv` |
| Music | `/data/media/music` |
| Books | `/data/media/books` |
| YouTube (MeTube) | `/data/media/youtube` - content type *Mixed* or *Home videos* |

<p align="center">
  <img src="images/screenshots/jellyfin-add-library.png" alt="Jellyfin Add Media Library - content type Movies with folder /data/media/movies" style="max-width: 100%; width: 640px;">
</p>

A few settings worth changing right away:

- **Shows metadata:** Dashboard > Plugins > Catalog > install **TheTVDB**,
  restart, then enable it under the Shows library's metadata downloaders.
  Without it, shows that arrive without an `.nfo` file keep their raw
  folder name (`Name (2020) [tvdbid-12345]`) as their title.
- **Heavy scheduled tasks:** on a large library, *Extract Chapter Images*
  and *Generate Trickplay Images* run ffmpeg over every file and can
  exhaust the container's memory (seen at 4 GB on ~1,300 movies). In
  Dashboard > Scheduled Tasks, remove their triggers or schedule them for
  overnight if you want the thumbnails.
- **Transcoding:** if Vulcan detected a GPU, set Dashboard > Playback >
  Transcoding > Hardware acceleration to match it (Intel/AMD: VAAPI or QSV;
  NVIDIA: NVENC). Without a GPU, Vulcan already gives Jellyfin extra CPU.
- **Users:** Dashboard > Users > + for each household member. Their
  favorites, 👍/👎 and watch history can be backed up and restored -
  see step 15.

**Security - Jellyfin has no built-in two-factor authentication**
(it's a long-standing feature request; third-party plugins exist - vet
one before trusting it). Even with Authelia enabled, Jellyfin is
deliberately excluded from it (see "A note on Authelia" below), so its own
passwords are the real protection. Give every user a strong password, keep
CrowdSec enabled in front of it (step 14 shows how to confirm it's actually
working), and turn off **Allow remote connections** for accounts that only
ever watch at home (Dashboard > Users > the user > *Profile*).

**Tell Jellyfin which traffic is really remote** (Dashboard > Networking).
Everything reached through Traefik (or the Cloudflare Tunnel) arrives from a
private Docker address, so out of the box Jellyfin counts every viewer as
"on your LAN" - *Allow remote connections* and the per-user
*Internet streaming bitrate limit* then never take effect. Set **LAN
networks** to your home subnet (e.g. `192.168.1.0/24`) and **Known proxies**
to `traefik` (add `cloudflared` too if you use the tunnel), save, and restart
Jellyfin once - known proxies are only read at startup. Check it worked in
Dashboard > Activity: remote sessions should now show the viewer's real IP.

Last, **create an API key for user-data backups** (Dashboard > API Keys >
+, name it `vulcan`) and paste it after `JELLYFIN_API_KEY=` in
`stack/.env`. A config backup restores Jellyfin's settings, but every
user's favorites, 👍/👎, watched status and resume points are tied to
Jellyfin's internal item ids, which change if the library is ever rebuilt
or re-added. `vulcan userdata export` saves them keyed by TMDb/TVDb/IMDb
ids so `vulcan userdata restore` can put them back on any Jellyfin - see
[Maintaining a Stack](maintenance.md#jellyfin-user-data).

## 9. Seerr (requests)

If you enabled it, its setup wizard runs on the first visit:

1. **Sign in with Jellyfin** - server `http://jellyfin:8096`, your Jellyfin
   admin login. Select the libraries to sync (Movies, Shows) so Seerr knows
   what you already have.
2. **Settings > Services > Add Radarr** - Hostname `radarr`, Port `7878`,
   API key, then Test and pick the **Quality Profile** and **Root Folder**
   (`/data/media/movies`), tick **Default Server**. **Add Sonarr** the same
   way (`sonarr`, `8989`, `/data/media/tv`); if you keep anime separately,
   set the anime profile/root folder there too.

<p align="center">
  <img src="images/screenshots/seerr-add-radarr.png" alt="Seerr Add New Radarr Server - Default Server ticked, hostname radarr, port 7878" style="max-width: 100%; width: 640px;">
</p>
3. **Users > Import Jellyfin Users**, then decide each user's permissions -
   *Request* for everyone, *Auto-Approve* only for people whose requests
   you don't want to review.

A request now goes Seerr → Radarr/Sonarr → Prowlarr's indexers → the
download client → your library → Jellyfin, with no further clicks.

## 10. Threadfin

If you enabled it: Threadfin's web UI lives at `/web/` - the domain root
serves HDHomeRun tuner-discovery XML for Jellyfin instead. The Homepage tile
already links to `/web/`; if you type the address yourself, add it.

1. **Playlist tab** - add your M3U source (a paid IPTV subscription's M3U
   URL, or an HDHomeRun/ATSC tuner you own). Don't use pirated/free IPTV
   list sites - those are unauthorized redistributions of paid channels.
2. **XMLTV tab** - add the matching EPG/guide-data URL from the same
   source.
3. **Mapping tab** - pair each M3U channel to its XMLTV guide entry, assign
   channel numbers, toggle on the ones you want active, then Save - this is
   what turns "Active streams: 0" in its logs into a real count.
4. **Settings** - set compatibility mode to **Emby/Jellyfin** (this stack's
   client).
5. In **Jellyfin**: Dashboard > Live TV > Tuner Devices > add an
   **HDHomeRun** tuner at `http://threadfin:34400`, then Live TV > TV Guide
   Data Providers > add an **XMLTV** source at
   `http://threadfin:34400/xmltv/x.xml`.

## 11. Recyclarr / Decluttarr / Maintainerr

Configure these last, once Radarr/Sonarr are already connected to Prowlarr
and downloading successfully - all three sit on top of a working *arr
setup rather than replacing any part of it:

- **Recyclarr** is pre-wired to Radarr/Sonarr in
  `stack/config/recyclarr/recyclarr.yml`. Their API keys go in
  `secrets.yml` next to it: run `vulcan build` again once the stack has
  started and Vulcan reads each key from the app itself (or paste them
  in). It then connects but syncs nothing until you add custom formats or
  quality profiles - start from `docker exec recyclarr recyclarr config
  list templates`.
- **Decluttarr** was pre-seeded with real base URLs in
  `stack/config/decluttarr/config.yaml`. Each `api_key` starts as
  `CHANGEME`: run `vulcan build` again once the stack has started and
  Vulcan fills in each app's real key (only `CHANGEME` values are ever
  replaced). It starts in `test_run: true` (a dry run) - flip that once
  you've confirmed the config is right.
  - For qBittorrent specifically, you don't need an api_key at all -
    qBittorrent's own WebUI > Options > "Bypass authentication for
    clients in whitelisted IP subnets" already covers the docker
    network by default, just switch it on.
  - Its `remove_done_seeding` job needs a real seeding limit configured
    in qBittorrent (Options > BitTorrent > Seeding Limits - a ratio, a
    time limit, or both). With no limit set, nothing ever counts as
    "done seeding" and completed downloads sit in the client forever
    even with decluttarr running - the job silently never fires,
    found live on a real install.
- **Maintainerr** has no pre-seeded config - connect it to Jellyfin (or
  Plex/Emby), Radarr/Sonarr and Seerr through its own settings, then create
  library-cleanup rules. It deletes media, so be careful:
  - **Wait for real watch history.** Rules like "nobody watched it in a
    year" are meaningless on a new server - on one a month old, such a rule
    matched 918 of 1,317 movies. Give it months first.
  - **Start review-only:** leave *Take action after days* empty and attach
    no Radarr/Sonarr action, so matches only land in a collection you can
    look through. Switch deletion on later, per rule, once you trust it.
  - Exclude anything a user requested (Seerr *request date* doesn't exist)
    and anything someone favorited.

## 12. MeTube / Downtify

If you enabled either: paste a URL to start a download, then add a
Jellyfin library pointed at their output folder so the result shows up
there automatically:

- MeTube: `<media path>/media/youtube` on the host (`/data/media/youtube`
  in Jellyfin)
- Downtify: `<media path>/media/music/downtify` (inside your existing Music
  library, so no new Jellyfin library is needed for this one)

## 13. Music & reading

If you enabled any of these - each has its own full section in
[Optional Integrations](integrations.md); the short version:

- **Lidarr + slskd (Soulseek)** - set your Soulseek username/password in
  `stack/config/slskd/slskd.yml`, then in Lidarr install the slskd plugin
  and add slskd as both a download client and an indexer (host `slskd`,
  port `5030`, API key from `slskd.yml`). Vulcan already runs Lidarr on the
  `nightly` image the plugin needs.
  [Details](integrations.md#music-via-soulseek-slskd-lidarr-plugin)
- **Navidrome** - create the admin account on first visit; it reads
  `media/music` read-only, so everything Lidarr/slskd imports appears on
  its own. Any Subsonic app (phone, desktop) can stream from it.
  [Details](integrations.md#music-streaming-navidrome)
- **Reading** - Mylar3 (comics) and LazyLibrarian (ebooks/audiobooks)
  download, Suwayomi downloads manga, and **Komga** / **Kavita** /
  **Calibre-Web** are the readers. Everything lands under
  `media/books/{comics,manga,ebooks}`. Add Komga libraries at
  `/data/books/comics`, `/data/books/manga`, `/data/books/ebooks`; Kavita's
  are under `/books/...`.
  [Details](integrations.md#reading-comics-manga-ebooks-komga-kavita-suwayomi-mylar3-lazylibrarian-calibre-web-automated)

## 14. Dashboards & monitoring


Check these last - they only have something to show once the services
above are actually running.

- **Homepage** and **Dashy** were both pre-seeded with tiles for
  everything you enabled, including a link back to this page (under
  "Guides") - Dashy is a second, more visually customizable dashboard
  option alongside Homepage, not a replacement; enable one or both.
  Homepage also gets a tabbed dark `settings.yaml`, a `bookmarks.yaml`
  scaffold, and **`stack/config/homepage/GUIDE.md`** - an editing
  cheat-sheet sitting right next to the files it describes (open it in
  FileBrowser). To add live per-service stats (qBittorrent speeds, *arr
  queue counts), the top resources/network row, or Docker status dots,
  see **[Guide: Homepage Widgets](guides/homepage-widgets.md)** - there's
  no in-app editor, it's YAML in `stack/config/homepage/`. Dashy
  runs as a fixed container uid/gid (1000:1000, no PUID/PGID support) -
  if your own PUID/PGID differ, you may need `sudo` to edit
  `stack/config/dashy/conf.yml` directly on the host.
- **Uptime Kuma** asks you to create its admin account on first visit.
  Then add an **HTTP** monitor per service - internal URLs test the app
  itself, public ones test the whole path (DNS, Cloudflare, Traefik, login):
  - internal: `http://radarr:7878/ping`, `http://sonarr:8989/ping`,
    `http://prowlarr:9696/ping`, `http://jellyfin:8096/health`,
    `http://gluetun:8080/` (qBittorrent)
  - public: `https://jellyfin.<domain>/health`,
    `https://seerr.<domain>/api/v1/status`, `https://authelia.<domain>/api/health`

  and a notification (Settings > Notifications - ntfy, Discord, email,
  Signal...) so an outage actually reaches you. Interval 60 s with 2
  retries avoids alerts for a container that's just restarting.

<p align="center">
  <img src="images/screenshots/uptime-kuma-monitor.png" alt="Uptime Kuma Add New Monitor - HTTP(s) for http://radarr:7878/ping, interval 60, retries 2" style="max-width: 100%; width: 420px;">
</p>
- **CrowdSec** - confirm it's really reading traffic, not just running:

  ```
  docker exec crowdsec cscli metrics show acquisition   # "Lines read" must grow
  docker exec crowdsec cscli bouncers list              # recent last_pull
  ```

  If *Lines read* stays at 0, CrowdSec is protecting nothing - check that
  `stack/config/traefik/logs/access.log` is being written. `cscli decisions
  list` shows who's currently banned.
- **Watchtower** updates containers every 6 hours **except** the ones an
  unattended restart would hurt (Jellyfin, Authelia, Traefik, Vaultwarden,
  CrowdSec, Cloudflared, Gluetun, Pi-hole/Unbound) - update those with
  `vulcan update` at a quiet moment.
- **Guacamole** (remote desktop into your LAN machines): open
  `/guacamole/` on it, log in as `guacadmin` / `guacadmin`, and **replace
  that account first** - create your own admin, then delete `guacadmin`.
  Then add connections (RDP/VNC/SSH).
  [Details](integrations.md#remote-desktop-gateway-guacamole)
- **Lanxang** (network map + ops assistant): nothing to do for the map or device
  inventory - open its Homepage tile (or `/map`) and every container and LAN
  device is already there, refreshed every 15 minutes by `lanxang-scan`. Check
  the Triage tab for anything new or unrecognized. Add your other machines
  under `map.hosts`, and a Signal number under `notify.signal` for new/quiet
  device alerts, in `stack/config/lanxang/lanxang.yaml`. For `lanxang chat` (in a
  terminal: `docker exec -it lanxang lanxang chat`) set `LANXANG_OLLAMA_HOST` in
  `.env` to an Ollama server, then `docker compose up -d lanxang lanxang-scan`.
  [Details](integrations.md#network-map-and-ops-assistant-lanxang)
- **Tracearr** (stream stats), **ntfy** (push notifications) and
  **Glances** (host stats) need no setup beyond their first-visit account,
  where they have one - see [Optional Integrations](integrations.md).
- **Netdata** and the **Traefik dashboard** need no setup at all - both
  are ready to view as soon as their containers start. With a domain,
  Netdata is at `netdata.<domain>` (it runs on the host network, so vulcan
  routes it through a generated `config/traefik/dynamic/netdata.yml`). Netdata's Docker
  collector is switched off on purpose (it cost ~6 CPU cores of
  `dockerd`/`containerd` on a busy host); per-container charts still work -
  see [integrations](integrations.md#real-time-monitoring-netdata).

<p align="center">
  <img src="images/screenshots/homepage-dashboard.svg" alt="Homepage dashboard example" style="max-width: 100%; width: 820px;">
</p>

## 15. Backups

Do this once everything above works - it's what makes all of it
recoverable:

1. **Config:** `vulcan backup` archives every app's settings and databases
   (safe while running). Run it now, and nightly from cron.
2. **Users' watch data:** `vulcan userdata export` saves everyone's
   favorites, 👍/👎, watched status and resume points in a form that
   survives a Jellyfin rebuild (needs the API key from step 8).
3. **Off the machine:** a backup on the same disks as the stack dies with
   them. Set `BACKUP_OFFSITE_TARGET` in `stack/.env` to an rsync-over-SSH
   destination (a NAS, another server) and every `vulcan backup` copies
   itself there.

Commands, the cron lines, and hardening the off-box target:
[Maintaining a Stack](maintenance.md#off-box-backups).

## A note on Authelia

Authelia puts a real login in front of almost every routed service in this
stack - but not Jellyfin or Vaultwarden. Both are deliberately excluded,
for the same reason: Authelia's forward-auth login works by redirecting
your browser to a login page, and native apps (Jellyfin on a phone or
smart TV, the Bitwarden/Vaultwarden apps and browser extension) can't
complete that redirect - they expect to log in directly against the app's
own API instead. Putting Authelia in front of either one would just break
their native apps outright.

Everything else Vulcan routes (the *arr apps, download clients,
Seerr, Homepage, dashboards) is a plain browser-only web UI with no
native-app login of its own, so Authelia protects all of those cleanly.

## Reaching everything remotely

- **Tailscale**, if enabled, puts every host-published port in this stack
  on your private tailnet - reachable from any of your own devices with no
  further setup, and nothing exposed publicly at all.
- **Traefik + a domain + Cloudflare DNS**, if enabled, is what makes
  `jellyfin.yourdomain.com` (or any other `*.yourdomain.com`) work from
  anywhere - a phone on cellular data, a smart TV app, a browser at a
  friend's house. Three things Vulcan doesn't do for you:

  1. **Get a scoped Cloudflare API token.** [dash.cloudflare.com/profile/api-tokens](https://dash.cloudflare.com/profile/api-tokens/)
     → Create Token → "Edit zone DNS" template → restrict it to your one
     domain → Create Token, then copy it (shown once) into `stack/.env`'s
     `CF_DNS_API_TOKEN`. This is what lets Traefik prove domain ownership
     to Let's Encrypt without opening any port for the challenge itself.
  2. **Add a DNS record for each subdomain you're routing** (Jellyfin,
     Seerr, whatever else was in your `--services` list) - Cloudflare
     dashboard → your domain → DNS → Add record → type `A` → name
     `jellyfin` (etc.) → content = this host's public IP.
  3. **Decide proxy status per record** - this is the actual "hide my
     public IP" switch, not a DNS server choice: orange cloud (Proxied)
     routes through Cloudflare's edge, so your real IP never appears in a
     public DNS lookup; grey cloud (DNS only) publishes it directly.
     Either way, ports 80/443 still need to reach this host from your
     router (port forward, or your ISP already routes them) - Cloudflare's
     proxy hides *who* traffic came from publicly, it doesn't tunnel
     traffic in without a real path to the host. That's what Cloudflare
     Tunnel (below) is for.
- **Cloudflare Tunnel** (`cloudflared`, alongside `traefik`), if enabled, skips
  port-forwarding entirely - an outbound-only connection to Cloudflare's edge,
  no inbound port needed on your router at all.

  1. **Create the tunnel.** Zero Trust dashboard → Networks → Tunnels →
     Create a tunnel → name it → Docker environment → copy the token from
     the run command shown (just the token, not the whole command) into
     `stack/.env`'s `TUNNEL_TOKEN`.
  2. **Add a route** (newer dashboard) / **Public Hostname** (older):
     - **Subdomain:** `*` (one wildcard route covers every service; the
       dashboard rejects `*` on some plans - then add one route per
       subdomain, all pointing at the same service below).
     - **Domain:** your domain.
     - **Service:** `https://traefik:8081` - HTTPS, not HTTP. Traefik
       serves a self-signed cert on that internal entrypoint and every
       router requires TLS, so a plain `http://` URL 404s every request.
     - Expand **Additional application settings → TLS** and turn on
       **Disable TLS certificate verification** (older UI: "No TLS
       Verify"). Leave "Match SNI to host" and "Use HTTP/2 to origin"
       **off**.
     Cloudflare's edge still terminates the *public* TLS; this is only the
     internal hop.

     <p align="center">
       <img src="images/screenshots/cloudflare-tunnel-route.svg" alt="Cloudflare Tunnel route: subdomain *, service https://traefik:8081, Disable TLS certificate verification ON" style="max-width: 100%; width: 820px;">
     </p>

  3. **No manual DNS step** - saving the route creates its own proxied
     CNAME. If it errors with *"a record with that host already exists"*,
     an old A/CNAME is in the way: **DNS → Records**, delete the record at
     that exact name (anything that isn't the tunnel's own
     `<uuid>.cfargotunnel.com` CNAME), then save the route again.
  4. Once `TUNNEL_TOKEN` is in `stack/.env`, apply it to the running
     stack: `(cd stack && docker compose up -d)` (recreates the changed container - `vulcan update`
     pulls *new images*, which is not what you want here). Then
     `(cd stack && docker compose logs cloudflared)` should
     show `Registered tunnel connection`.

  Traefik's `80`/`443` ports stay published either way - this adds a
  second, port-forward-free path to the same Traefik, it doesn't replace
  the direct one.

Both can be enabled together - Tailscale for your own admin access
(Homepage, Traefik's dashboard, anything you'd rather keep off the public
internet entirely), Traefik+domain for the one or two services (Jellyfin,
Seerr) you actually want reachable by other people.

**Gluetun and Tailscale can also run side by side.** Gluetun is
container-scoped - only qBittorrent routes its traffic out through the
VPN - while Tailscale runs on the host for inbound access. The common
split: Gluetun for download privacy, Tailscale for reaching the
management UIs, Jellyfin/Seerr public via the tunnel. When Pi-hole or
AdGuard Home is also in the stack, Vulcan sets `TS_ACCEPT_DNS=false` so
Tailscale doesn't take the host resolver away from them.

## Changing settings after install

`vulcan build` is re-run-safe and keeps your `stack/.env`. To change the
domain, add/remove services, add Authelia users, etc.:

```
vulcan build --non-interactive --yes --domain newdomain.com   # (+ any other flags)
(cd stack && docker compose up -d)
```

The `build` step only rewrites `stack/` - the **`docker compose up -d`**
is what recreates containers with the new labels/config. A `--domain`
change also regenerates `stack/config/authelia/configuration.yml`; if
that file ended up root-owned (Authelia's image runs as its own root),
`build` warns and you fix it with
`sudo chown -R $(id -u):$(id -g) stack/config/authelia` then re-run.
After a domain change, also update the Cloudflare route's subdomain/domain
(above) and restart `crowdsec` + `traefik` + `authelia` so their plugins
reconnect.

### Keep your own changes in `stack/docker-compose.override.yml`

`vulcan build` rewrites `stack/docker-compose.yml` from the template every
time, so **anything you edit in that file by hand is lost on the next
build**. Put local changes - an extra service, a different image tag, a
higher CPU limit, extra labels - in `stack/docker-compose.override.yml`
instead. Vulcan never writes that file, `vulcan backup` archives it, and
Compose merges it on top of the generated file automatically:

```yaml
# stack/docker-compose.override.yml - only what differs from the generated file
services:
  jellyfin:
    deploy:
      resources:
        limits:
          cpus: "12.0"   # more transcoding headroom than the tier default
```

Compose only auto-loads the override when you **don't** pass `-f`, so run
your own compose commands from inside `stack/`:

```
(cd stack && docker compose up -d)
```

(A bare `docker compose -f stack/docker-compose.yml ...` silently skips the
override.) Vulcan's own commands - `start`, `update`, `restore`, `pull`, the
menu's per-service restart - and the start command `build` prints all add
`-f stack/docker-compose.override.yml` automatically when the file exists.
Merge rules worth knowing: `labels` and
`environment` entries are merged key by key, but a `command` list is
**replaced** wholesale - override a command by copying the whole list.

To see what a rebuild would actually change before applying it, compare the
merged config before and after:

```
cd stack && docker compose config > /tmp/before.yml
cd .. && vulcan build --non-interactive --yes && cd stack
docker compose config | diff /tmp/before.yml -    # empty = nothing changes
docker compose up -d --dry-run                    # which containers would restart
```

**Homepage / Dashy tiles keep the old domain.** `stack/config/homepage/services.yaml`
(and Dashy's config) are seeded once and never overwritten - by design, so
your edits survive. On a domain change they still point at the old
hostnames. Delete them and rebuild to re-seed:

```
rm stack/config/homepage/services.yaml stack/config/dashy/*.yml
vulcan build --non-interactive --yes
(cd stack && docker compose up -d homepage dashy)
```
(If `rm` is permission-denied, do it from a container:
`docker run --rm -v "$PWD/stack:/s" alpine rm -f /s/config/homepage/services.yaml`.)
