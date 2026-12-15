# bungalo

Control library for our home network. Bundles all of the logic our homelab needs into a single deployable Docker image.

Maybe even extendable enough for what you want it to do, too.

## Getting Started

### Hardware Setup

- The main `Bungalo` server should be connected directly to the UPS over USB. It should be accessibile via `lsusb`.
- The server should be in the same LAN as the network devices that we want to restart via ssh.
- The BIOS for the server should be updated to enable "always restart on power failure" so systemctl can bootup and re-launch our Docker worker.

### Docker Setup

We release the latest version as a docker container. On the remote server:

```bash
curl https://raw.githubusercontent.com/piercefreeman/bungalo/refs/heads/main/setup.sh | /bin/bash
```

## Features

### Graceful Shutdown

The `nut` module provides support for polling for the current status of UPS systems. It's a widely supported utility so should be supported by most devices; in our case a CyberPower CP1500PFCRM2U.

During bootstrapping we will write the necessary system files for NUT so the syscontrol daemons can launch and start polling. This has the added benefit of turning the server into a NUT server so supported NUT clients can access the UPS status over the network and/or trap commands instead of requiring the server to manage every operation itself.

During steady state operation, we poll for the UPS status from our locally running NUT daemon every 10s. When the total charge dips below the `nut_shutdown_threshold` threshold, we will perform an ssh shutdown into the network devices so they have time to shutdown gracefully without data loss.

### Data Backups

Our NAS is our network's source of truth for all files. For a full data backup, we conceptually have two separate steps:

1. Cloud -> NAS: Sync proprietary clouds like iCloud, Frame.io, and iPhoto into our local storage.
2. Syncing the full NAS contents to a remote cloud. We're currently architected with two redundancy zones, one in Virginia and one in Amsterdam. We use [`rclone sync`](https://rclone.org/commands/rclone_sync/) instead of "Cloud Replication" so we have more control over encryption keys and notification status. Sync makes the remote match the NAS, including removing remote files that were deleted locally; rclone suppresses destination deletes if the run encounters errors.

Backblaze B2 keeps deleted files as hidden versions by default. Each backup bucket must have a [lifecycle rule](https://www.backblaze.com/docs/cloud-storage-lifecycle-rules) with `daysFromHidingToDeleting` set to `30`, retaining deleted and overwritten versions for 30 days before permanent deletion. Do not set `daysFromUploadingToHiding`, which would also expire current files that still exist on the NAS. Rclone documents the B2 version and deletion behavior in its [B2 backend guide](https://rclone.org/b2/#versions).

Backups made to remote locations are encrypted via rclone's crypt provider:

```toml
[[endpoints.b2]]
  nickname = "b2-eu"
  key_id = "my_key"
  application_key = "my_app"
  encrypt_key = "custom_encryption_key"
```

Every five hours Bungalo samples up to 25 non-empty source files per backup. It prefers files modified 24–48 hours ago and falls back to older files on quiet shares. Each sample must yield a decrypted byte from the destination. An empty sample, failed listing, or unreadable object still raises an alert. This spot check does not verify full file contents.

#### Remote server → NAS

Remote servers can be pulled into a NAS folder through [rclone's SFTP backend](https://rclone.org/sftp/), using SSH key authentication. This runs through the existing `bungalo remote-backup` service (also included in `run-all`), with the same interval, dashboard status, and Slack notifications.

Store an unencrypted private key at `~/.bungalo/ssh/remote-server` on the Docker host and authorize its public key for the remote server's backup user. Restrict the directory to mode `700` and the private key to mode `600`. Put the server's verified host-key entry in `~/.bungalo/ssh/known_hosts`; verify its fingerprint with the server operator before trusting it. For a custom port, the known-hosts entry uses `[server.example.com]:2222`. Missing or mismatched host keys fail the sync.

`setup.sh` already mounts `~/.bungalo` at `/root/.bungalo`, so these files are available inside the container. Use their **container paths** in the config. To keep credentials outside that directory, add a read-only bind mount to your Docker command, for example `--mount type=bind,src=/absolute/ssh-directory,dst=/run/backup-ssh,readonly`, and use paths under `/run/backup-ssh` instead.

```toml
[[endpoints.sftp]]
  nickname = "remote-server"
  host = "server.example.com"
  username = "backup"
  port = 22
  key_file = "/root/.bungalo/ssh/remote-server"
  known_hosts_file = "/root/.bungalo/ssh/known_hosts"

[[backups.sync]]
  src = "sftp:remote-server:///srv/data"
  dst = "nas:unifi-nas://Common_Drive/remote-server"
```

The third slash in `sftp:remote-server:///srv/data` makes `/srv/data` absolute. Use `sftp:remote-server://data` for a directory relative to the SSH user's home. Directory contents land directly in the destination folder. The server must support SFTP; it does not need rclone or rsync installed. This uses file-level SFTP transfers, not rsync's block-level delta protocol.

Use a dedicated NAS destination: `sync` mirrors the source, including deleting destination files absent from the source. It does not preserve Unix ownership, permissions, or symlinks as a filesystem archive. This pair only writes to the NAS; it does not create a B2 backup. To include these files in your existing NAS → B2 backup, place this pair **before** the NAS → B2 pair in `backups.sync`, with its destination inside the NAS tree already backed up. Pairs run sequentially in configuration order; a failed pair is reported, and later pairs still run against the data available on the NAS.

#### PostgreSQL backups

Add one job per database. The example uses the `remote-server` SSH endpoint above and the NAS → B2 sync in `config.example.toml`.

```toml
[[backups.postgres]]
  name = "studio"
  ssh_endpoint = "remote-server"
  database = "studio"
  user = "postgres"
  container = "studio-db"
  output = "nas:unifi-nas://Common_Drive/postgres"
  restore_image = "postgres:16"
  check_sql = "SELECT EXISTS (SELECT 1 FROM public.projects)"
  interval = "PT6H"
  restore_interval = "P7D"
```

- The SSH user needs command access. With `container`, Bungalo runs the dump tools via `docker exec` on that host. Omit it to use the host's PostgreSQL clients. The database user needs permission to dump the entire database and read cluster globals. Configure noninteractive authentication there, for example with a private `.pgpass` file.
- Each job writes to its own subfolder, here `Common_Drive/postgres/studio`. Keep this outside the destination of any incoming sync. At least one NAS → B2 pair must cover the folder. Limit NAS access and set `encrypt_key` on each B2 endpoint before uploading sensitive data. Keep a separate safe copy of the key.
- Use a trusted PostgreSQL image with the source major version, extensions and locales. Choose a query that checks your application's data and returns a single PostgreSQL boolean. The example expects at least one project.

`bungalo run-all` starts a dump immediately and repeats every six hours by default. `bungalo postgres-backup` runs the dump and monitoring service alone. Keep `remote-backup` running separately in that case so the NAS files reach B2. A successful NAS dump can precede the next offsite sync by hours.

Bungalo stages a compressed `pg_dump -Fc` archive and exports cluster globals with `pg_dumpall`. Tablespace definitions go in a separate file so a drill can restore everything onto the container's default storage. Role passwords are omitted. Bungalo copies the three files to the NAS in one timestamped tar archive. Allow space for two copies of the dump on Bungalo plus a restored database in Docker. **Archives accumulate until you prune them.** Size storage for four full exports per day at the default interval. The B2 lifecycle for deleted versions leaves current files in place.

The dashboard shows dump status and the latest complete archive on the NAS and each B2 mirror. Bungalo checks timestamps and sizes every 15 minutes or sooner for shorter intervals. It alerts in Slack after two dump intervals without a fresh archive, allowing one extra sync interval for B2. An empty folder gets one dump interval on startup plus the B2 allowance. After a file has been seen, disappearance triggers an alert on the next check.

On the first fresh archive after startup and weekly thereafter, Bungalo downloads from each B2 mirror and restores the globals and database into a disposable container without network access or host mounts. Slack reports the duration and result. A failed check retries at the next poll. Keep existing backups until a drill succeeds. To run the local integration test with Docker and rclone, use `BUNGALO_TEST_POSTGRES=1 uv run pytest bungalo/__tests__/backups/test_postgres.py`.

For manual recovery, retrieve and decrypt a trusted archive with rclone. Extract it into a private folder and connect to a **fresh isolated cluster** initialized with a unique bootstrap superuser.

1. Run `psql -X -v ON_ERROR_STOP=1 -d postgres -f globals.sql`.
2. To preserve external tablespaces, prepare their directories and run `psql -X -v ON_ERROR_STOP=1 -d postgres -f tablespaces.sql`. With the original database name available, run `pg_restore --exit-on-error --create -d template1 database.dump`.
3. Alternatively, to use default storage as in the automated drill, skip step 2. Create an empty database and run `pg_restore --exit-on-error --no-tablespaces -d TARGET database.dump`. This skips database-level settings and ownership, which you can reapply separately.
4. Reset role passwords from your secret store and run the application check before switching clients. Each archive recovers one database as of its dump, without continuous WAL history.

#### Continuous PostgreSQL backups with Barman

Use one `[[backups.barman]]` entry per PostgreSQL cluster. Bungalo runs Barman, `pg_basebackup` and `pg_receivewal` together in a local container. It connects to the primary using PostgreSQL's streaming protocol. The primary needs no SSH access, backup agent, cloud credentials or `archive_command`. Keep logical dumps for single-table recovery. Physical backups cover the entire cluster and require a compatible PostgreSQL major version and architecture.

**Prepare the primary**

1. Use a private, authenticated network such as Tailscale. Permit only Bungalo's address to connect to the PostgreSQL port. Configure `wal_level = replica` or higher and leave capacity for the receiver and base backups in `max_wal_senders` and `max_replication_slots`. Keep `full_page_writes` enabled. Exclude Bungalo from `synchronous_standby_names`, including wildcard matches.
2. Set a positive `max_slot_wal_keep_size`. Measure peak WAL bytes per hour, multiply by the hours of disconnection to cover, and leave disk headroom for checkpoints, bursts and other WAL users. This setting applies to **all** slots and is enforced at checkpoints. Review existing replicas first. Bungalo refuses to create a slot with unlimited retention.
3. As an administrator in the `postgres` database, create a dedicated role. Protect it like a full database backup. Use the interactive `psql` password prompt and store the same password in Bungalo's private config.

```sql
CREATE ROLE bungalo_backup LOGIN REPLICATION;
GRANT pg_monitor TO bungalo_backup;
GRANT EXECUTE ON FUNCTION pg_control_system(), pg_switch_wal(),
  pg_backup_start(text, boolean), pg_backup_stop(boolean),
  pg_create_restore_point(text) TO bungalo_backup;
\password bungalo_backup
```

4. Allow both a control connection and physical replication in `pg_hba.conf`. Replace the example address with Bungalo's private IP and reload PostgreSQL. Restart when required by changed server settings.

```text
hostssl postgres    bungalo_backup 100.64.0.10/32 scram-sha-256
hostssl replication bungalo_backup 100.64.0.10/32 scram-sha-256
```

**Configure Bungalo**

Copy the commented Barman block from `config.example.toml` into `~/.bungalo/config.toml` (mode 600). Match `major` to the primary. The default `sslmode = "require"` requires encryption. Use the private network to authenticate the host. Only use `disable` on an authenticated, encrypted tunnel with corresponding HBA rules. Choose a `check_user` with login and read access in the recovered `database`. This role defaults to `postgres`. The isolated drill runs `check_sql` as this role and expects a single boolean true.

Run `bungalo barman-backup` alone or use `bungalo run-all`. First start builds a local image from the matching Debian PostgreSQL image and Barman 3.21.0. The receiver and its Docker volume are both named `bungalo-barman-<name>`. Preserve Bungalo's `/var/lib/docker` mount across upgrades.

**Monitor streaming and backups**

- Barman streams asynchronously. Defaults are a daily full backup starting when streaming is ready, a 30-day recovery window and at least two base backups.
- Bungalo checks every minute. The dashboard and backup Slack channel report disconnects, lag over 16 MiB, archiver errors, completed WAL waiting five minutes, overdue bases and failed jobs. An idle primary may keep a partial segment open.
- Investigate alerts for under 25% remaining WAL allowance on the primary or under 10% free space on the catalog disk. Allow room for a full temporary restore and any export.

**Handle interruptions and retire jobs**

The example reserves physical slot `bungalo_production`. Keep names stable. Bungalo refuses to adopt a pre-existing slot with a new catalog.

After an outage the receiver catches up with retained WAL. If the slot is missing or lost, Bungalo re-creates it, resets the receive position and requires a new complete base. **The gap cannot be replayed.** The new recovery window starts with the new base.

When retiring a job, stop the receiver. Have the administrator verify slot ownership and remove the inactive slot.

**Verify and recover**

Initial and weekly drills verify the WAL range, restore in a container with a read-only catalog and no network, replay through the latest archived WAL and run the SQL check. An open segment can contain newer commits. The drill image must have the extensions and locales the source needs.

- **Point-in-time recovery.** From the Bungalo container, inspect bases with `docker exec bungalo-barman-production barman -c /catalog/barman.conf list-backups primary`. Choose a base preceding the target. Restore to a fresh destination on separate storage using a timestamp with an explicit zone. Follow the [Barman recovery guide](https://docs.pgbarman.org/release/3.18.0/user_guide/recovery.html) for `restore --target-time`, tablespace mappings and promotion. Keep the cluster isolated until verified.
- **Offsite copies.** Optional `output` publishes a compressed recovery directory to `<NAS folder>/barman-<name>` after each successful drill. Include it in an encrypted NAS → B2 sync. These are periodic snapshots. Continuous WAL history stays local. Restrict access because physical backups include password hashes. Prune old exports separately. Do not mirror the active Docker volume.
- **NAS recovery.** Extract a trusted export as the PostgreSQL OS user into an empty `/tmp/recovery` on an isolated compatible system, preserving links. Staged WAL and tablespace mappings use that path. Start `/tmp/recovery/data` with network listeners and archiving disabled. Verify the application query before allowing clients.

### Authorized Keys

The `SSHManager` manages a local bungalo ssh credential that we place into the bungalo owned folder at `~/.bungalo`.

### Config

To configure the server behavior, add a config file to: `~/.bungalo/config.toml`. See `config.example.toml` for the expected format.

If you access the dashboard over a different interface (for example, through Tailscale), set the optional `root.self_ip` field so Slack links point at a reachable address:

```toml
[root]
self_ip = "100.68.0.12"
```

### Slack Integration

Invite the Bungalo bot to each destination channel. In `~/.bungalo/config.toml`, keep the shared credentials and default `channel` in `[slack]`. Set `slack_channel` inside any service that needs its own destination. Use a quoted public channel name or a Slack conversation ID.

```toml
[slack]
channel = "#home"
# Keep your existing app_token and bot_token here.

[backups]
slack_channel = "#backups"  # Sync progress, results and validation failures

[iphoto]
slack_channel = "#backups"  # Photo sync and dashboard links for verification

[home_assistant]
enabled = true
slack_channel = "#home"
```

`[nut]` and `[media_server]` support the same setting. In `[media_ingest]` it routes scan warnings and failures. Contact sheets, replies and commands stay in the default channel so changing where warnings go does not change who can control uploads or deletions.

Omitting `slack_channel` uses the default channel. If delivery fails, Bungalo logs the error and keeps the message out of other channels. Enter verification codes on the Bungalo dashboard. The app permissions are in [slack_manifest.json](slack_manifest.json).

### Dashboard

Launching `bungalo run-all` now boots two companion services:

- A FastAPI control plane (`bungalo/web_server.py`) that surfaces runtime state and accepts task responses.
- A Next.js dashboard in `frontend/` powered by shadcn components for a monochrome, serif UI.

Make sure Node.js is available and install dependencies once:

```bash
cd frontend
npm install
```

Environment variables allow overrides, but by default the API listens on `0.0.0.0:5006` and the dashboard on `0.0.0.0:80`.

Set `[root].self_ip` (or export `BUNGALO_EXTERNAL_HOST`) if you want Slack links and the dashboard itself to use a Tailscale or other reachable address; both FastAPI and Next.js bind to `0.0.0.0` inside the container, so advertising the correct hostname ensures browsers connect to the right place.

### Media Server

Define NAS shares that should be exposed to Jellyfin via the `media_server` configuration block. Bungalo will mount each NAS share and launch the Jellyfin container on demand:

```bash
bungalo jellyfin
```

Mounts are published to the container as read-only volumes so Jellyfin can index them without modifying source data. Provide a NAS-backed `transcode` path (writeable) so temporary transcoding artifacts land off-box; we mount it inside the container at `/cache`. We derive the Slack announcement URL from `[root].self_ip`, falling back to localhost if unset.

**Architecture:** Jellyfin runs via Docker-in-Docker (DinD). When the Bungalo container starts, it launches an inner Docker daemon that Jellyfin uses. This allows Jellyfin to access the NAS shares that Bungalo mounts (via SMB/FUSE) inside the container, solving the sibling-container volume mounting problem. The inner Docker daemon uses the `vfs` storage driver for simplicity and runs in privileged mode.

### Footage Ingest

Bungalo can watch the volumes mounted on a Mac and offer new videos for upload to Studio, with Slack as the whole interface. Every `interval`, it connects over SSH and looks through the volumes named in `volumes` for `.mp4`, `.mov`, `.mkv`, `.webm`, `.m4v`, `.avi`, and `.mxf` files it hasn't announced. Only those volumes are read, so anything else mounted on the Mac, like a large network share, is left alone. List volumes by the name you gave them: when two share a name and macOS mounts one at `/Volumes/CARD 1`, `CARD` still matches both, and each is tracked separately. A listed volume that isn't mounted is skipped until it appears. Each volume with new videos gets a Slack post with contact sheets in its thread, showing one numbered band of 5 frames sampled across each video.

To upload, reply in that thread with the numbers and a public upload link from the project's Footage page in Studio:

> 1 3 5-8 https://studio.example.com/public-upload/KEY

Use `all` instead of numbers to send everything. The link's origin must match `studio_url`, and a comment that selects videos without a valid link gets a reply explaining what's needed. Anyone who can post in the channel can request an upload if they have a valid link. Bungalo adds :eyes: to every comment as soon as it reads it, and its status message shows each video's percentage, speed and time left. Comments in one thread run in order, while different threads run side by side, so footage that needs no transcode starts straight away. Each volume is read for one video at a time, and only one transcode runs at a time, though a finished transcode uploads while the next one runs. A thread takes comments for 14 days. It then closes with a note, and any videos not uploaded are offered again in a new post the next time their volume is scanned.

After a video uploads, Bungalo asks in the same thread whether to remove it from the volume. Reply exactly `DELETE` after the latest list to permanently remove the videos on it. Each file is checked again on the Mac as it's removed, and left alone if it changed or its disk was swapped. Network shares have no disk ID to check, so Bungalo won't offer to delete from them. Only the video files are removed, so sidecar files stay. For a volume that's transcoded, Studio has the transcoded version, not the original. Anyone who can post in the channel can confirm a delete.

Frames are extracted on the Mac, and `curl` uploads directly from the Mac to Studio in parts, so video never passes through the Bungalo server. A part that fails is retried, and if an upload stops, even across a Bungalo restart, commenting again with the same link sends only the parts Studio doesn't have. Before each upload Bungalo confirms the same disk is mounted and the file is unchanged. Upload links are never written to its state file or logs, but they do stay visible in the Slack thread until they expire or are revoked in Studio.

```toml
[[endpoints.sftp]]
  nickname = "edit-mac"
  host = "edit-mac.local"
  username = "footage"
  key_file = "/root/.bungalo/ssh/edit-mac"
  known_hosts_file = "/root/.bungalo/ssh/known_hosts"

[media_ingest]
  ssh_endpoint = "edit-mac"
  studio_url = "https://studio.example.com"
  volumes = ["CARD", "EOS_DIGITAL"]
  interval = "PT5M"
```

On the Mac:

- Enable **System Settings → General → Sharing → Remote Login**, then under its info button turn on **Allow full disk access for remote users**. Without it, macOS blocks SSH sessions from reading removable volumes.
- Install ffmpeg with `brew install ffmpeg`.
- Authorize the public key for `key_file` for the SSH user.

To convert selected videos on the Mac before they upload, add a template:

```toml
[media_ingest.transcode]
  template = "/root/.bungalo/media_ingest/transcode.sh"
  output_suffix = "_HQ.mp4"
  work_dir = "/Volumes/Scratch/bungalo"
  volumes = ["NINJAV"]
```

`volumes` is optional and limits conversion to those names from `media_ingest.volumes`. Without it, every scanned volume is converted. Videos from any other volume upload as recorded, keeping their own filenames and resuming part by part.

The template is a shell script stored on the Bungalo server, so use its container path. It runs on the Mac under `/bin/sh -e` once per selected video, and is re-read for each request, so edits apply without a restart. Quote its variables so any filename is safe. `-progress` is optional, and is what lets the thread show how far a transcode has got:

```sh
ffmpeg -hide_banner -i "$INPUT" \
  -map 0:v:0 -map '0:a?' \
  -vf format=yuv420p10le \
  -c:v hevc_videotoolbox -profile:v main10 -tag:v hvc1 \
  -b:v 25M -maxrate 40M -bufsize 60M \
  -c:a aac -b:a 192k \
  -movflags +faststart \
  -progress "${PROGRESS:-/dev/null}" \
  "$OUTPUT"
```

`output_suffix` replaces the source's extension to name the upload, so `C0001.MOV` becomes `C0001_HQ.mp4`; Studio must accept the extension it ends in. `work_dir` needs room for the largest output, and defaults to `/tmp/bungalo-media-ingest` on the Mac's boot disk. Each output is deleted once its upload finishes or fails, so a transcoded video that fails starts over when requested again. If a transcode fails, that video is reported in the thread and the rest continue. A bad or missing template is reported in the thread and nothing is uploaded.

The Slack app needs the `files:write` and `reactions:write` scopes, which are in `slack_manifest.json`; reinstall the app after adding them. Run this on its own with `bungalo media-ingest`, or add `[media_ingest]` to include it in `run-all`. What has been announced is recorded in `~/.bungalo/media_ingest/state.json`. Delete it to have everything announced again.

### Home Assistant

Enable Home Assistant by setting `enabled = true` in your config:

```toml
[home_assistant]
  enabled = true
```

Bungalo launches Home Assistant Core and [Matter Server](https://github.com/matter-js/python-matter-server) with host networking. Matter Server accepts connections only over IPv4 and IPv6 loopback. Set Home Assistant's Matter URL to `ws://localhost:5580/ws`.

Bluetooth requires BlueZ on the host and a read-only bind mount of `/run/dbus` into both containers in the path from the host to Home Assistant. Recreate older Bungalo containers with the mount below when upgrading.

Each Bungalo release pins both images so restarts keep the same versions. To upgrade either image, update its version tag and multi-platform digest in [home_assistant.py](bungalo/plugins/home_assistant.py), then release and deploy Bungalo. Back up both `~/.bungalo/home_assistant/config/` and `~/.bungalo/home_assistant/matter/` before deploying to preserve the configuration and Matter pairings.

On first launch, Bungalo seeds a set of starter configuration files into `~/.bungalo/home_assistant/config/`, including a sunrise wake-up automation and a matching manual script. These are only written if the files don't already exist — your customizations are never overwritten.

The bundled automations reference a placeholder `light.bedroom` entity. You'll need to update them to match your actual devices, either by editing the YAML files directly in `~/.bungalo/home_assistant/config/` or through the Home Assistant UI under **Settings → Automations & Scenes**. The same applies for any new integrations (Hue, Zigbee, etc.) — configure those through the HA UI at **Settings → Devices & Services**.

#### Python automations

The front-door rule posts once when `lock.front_door_lock` has continuously reported `unlocked` for three minutes. A different state, including `unavailable`, cancels the timer. Battery updates leave it running. The rule never operates the lock. After a restart, timing starts from the state Home Assistant can observe.

1. Set `python_automations = true` in `[home_assistant]` in Bungalo's TOML. This mounts the bundled component read-only at `/config/custom_components/bungalo_automations`.
2. In Home Assistant's `secrets.yaml`, set `bungalo_slack_bot_token` to the existing bot token. Restrict access to this file and its backups.
3. Add the following to Home Assistant's `configuration.yaml` and restart Bungalo.

```yaml
bungalo_automations:
  bot_token: !secret bungalo_slack_bot_token
  front_door:
    slack_channel: "#home"
    signal_light: light.reading_lamp
```

Use the lamp's entity ID for `signal_light`. After Slack accepts the reminder, the lamp switches on, off, on, off and on at one-second intervals. It stays on without an explicit brightness change. Omit `signal_light` for Slack only.

Omit `slack_channel` to inherit the Home Assistant channel. Each Python rule gets its own optional block. See [Adding a Python automation](docs/home-automations.md) for an example.

#### Running Home Assistant separately

```bash
bungalo home-assistant
```

## Future Work

- Unifi devices don't support wake-on-lan, so once they're shutdown there's no way to remotely start them back up. We'll have to combine it with a remotely controllable Power Distribution Unit if we want to add the restart behavior.

## Running tests

All tests are run with pytest and can either be run explicitly or routed through our Makefile:

```bash
make test
```

To filter for a specific tests.

```bash
make test -- -k test_fully_parameterized_config
```

## Development

1. Build the Docker image:
   ```bash
   docker build -t bungalo .
   ```

2. Create your config file at `~/.bungalo/config.toml` (see Config section below)

3. Run the container in privileged mode to access USB devices. See `setup.sh` for the latest command that's run during auto-setup.

   ```bash
   docker rm -f bungalo
   docker run -d \
     --name bungalo \
     --restart=always \
     --privileged \
     --network host \
     --device=/dev/bus/usb \
     -v ~/.bungalo:/root/.bungalo \
     -v ~/.bungalo/docker:/var/lib/docker \
     -v /dev/bus/usb:/dev/bus/usb \
     -v /run/dbus:/run/dbus:ro \
     --cap-add=SYS_ADMIN \
     --device /dev/fuse \
     bungalo
   ```

   The flags explained:
   - `--privileged`: Required for USB device access and Docker-in-Docker
   - `--network host`: Allows direct access to host network for SSH operations
   - `-v /var/run/docker.sock:/var/run/docker.sock`: **No longer needed** - we use Docker-in-Docker for Jellyfin instead of the host daemon
   - `-v ~/.bungalo:/root/.bungalo`: Mounts your config directory
   - `-v ~/.bungalo/docker:/var/lib/docker`: Persists the inner Docker daemon's layer cache so container images (Jellyfin, Home Assistant) survive restarts
   - `-v /dev/bus/usb:/dev/bus/usb`: Mounts USB devices
   - `-v /run/dbus:/run/dbus:ro` lets Home Assistant communicate with BlueZ via the host system bus.
   - `--cap-add=SYS_ADMIN` and `--device /dev/fuse`: Required for FUSE mounts (NAS shares)

4. Sometimes you'll need to diagnose USB permissions from within Docker. Run with an interactive session:

    ```bash
    docker run \
        --privileged \
        --network host \
        --device=/dev/bus/usb \
        -v ~/.bungalo:/root/.bungalo \
        -v ~/.bungalo/docker:/var/lib/docker \
        -v /dev/bus/usb:/dev/bus/usb \
        -v /run/dbus:/run/dbus:ro \
        --cap-add=SYS_ADMIN \
        --device /dev/fuse \
        -it bungalo /bin/bash
    ```

   Note: The Docker-in-Docker daemon will start automatically via `/entrypoint.sh`. If you want to manually run commands, you can start the daemon with:
   
   ```bash
   dockerd --host=unix:///var/run/docker.sock --storage-driver=vfs &
   # Wait a few seconds for it to be ready
   docker ps  # Should work once daemon is running
   ```
