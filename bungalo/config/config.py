import re
from datetime import timedelta
from pathlib import PurePosixPath
from typing import Literal, Sequence
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings

from bungalo.config.endpoints import B2Endpoint, EndpointBase, NASEndpoint, SFTPEndpoint
from bungalo.config.paths import B2Path, FileLocation, NASPath, SFTPPath


class RootConfig(BaseSettings):
    """
    General-purpose configuration that applies to the whole Bungalo runtime.
    """

    self_ip: str | None = None


class ManagedHardware(BaseSettings):
    name: str
    local_ip: str
    username: str


class NutConfig(BaseSettings):
    shutdown_threshold: int = 20  # Shutdown when battery below 20%
    startup_threshold: int = 50  # Start back up when battery above 50%
    managed_hardware: list[ManagedHardware] = []
    bootstrap_retry_interval: timedelta = timedelta(
        minutes=5
    )  # Retry bootstrap every 5 minutes on failure


class iPhotoBackupConfig(BaseSettings):
    username: str
    password: str
    client_id: str | None = None
    photo_size: str = "original"

    # For the time being we only support NAS output. From there we use
    # rclone to sync to B2 or another remote location.
    output: NASPath

    interval: timedelta = timedelta(hours=24)


class SyncPair(BaseSettings):
    src: FileLocation
    dst: FileLocation


class PostgresBackup(BaseModel):
    name: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")
    ssh_endpoint: str
    database: str = Field(min_length=1, pattern=r"^[^=/\x00\r\n]+$")
    user: str = Field(default="postgres", min_length=1)
    container: str | None = Field(default=None, pattern=r"^[\w][\w.-]*$")
    output: NASPath
    restore_image: str = Field(pattern=r"^[\w][\w./:@-]*$")
    check_sql: str = Field(min_length=1)
    interval: timedelta = Field(default=timedelta(hours=6), gt=timedelta(0))
    restore_interval: timedelta = Field(default=timedelta(days=7), gt=timedelta(0))

    @property
    def folder(self) -> PurePosixPath:
        """Keep each job's archives in a dedicated NAS folder."""
        return PurePosixPath(self.output.full_path) / self.name

    def mirrors(self, pairs: list[SyncPair]) -> list[str]:
        """Resolve this folder's rclone path on every covering NAS to B2 sync."""
        targets = []
        for pair in pairs:
            src, dst = pair.src, pair.dst
            if (
                isinstance(src, NASPath)
                and isinstance(dst, B2Path)
                and src.endpoint_nickname == self.output.endpoint_nickname
                and self.folder.is_relative_to(src.full_path)
            ):
                path = PurePosixPath(dst.full_path) / self.folder.relative_to(
                    src.full_path
                )
                targets.append(f"{dst.endpoint_nickname}:{path}")
        return targets


class RemoteBackupConfig(BaseSettings):
    sync: list[SyncPair]
    interval: timedelta = timedelta(hours=6)
    postgres: list[PostgresBackup] = Field(default_factory=list)


class MediaServerMount(BaseModel):
    name: str
    path: NASPath
    container_path: str | None = None

    @field_validator("container_path")
    @classmethod
    def validate_container_path(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith("/"):
            raise ValueError(
                "container_path must be an absolute path starting with '/'"
            )
        return value


class MediaServerConfig(BaseSettings):
    plugin: Literal["jellyfin"]
    transcode: NASPath
    mounts: list[MediaServerMount] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_mounts(self):
        names = [mount.name for mount in self.mounts]
        if len(names) != len(set(names)):
            raise ValueError("Duplicate media server mount names are not allowed")

        container_paths: set[str] = set()
        for mount in self.mounts:
            container_path = mount.container_path or f"/data/{mount.name}"
            if container_path in container_paths:
                raise ValueError(
                    f"Duplicate container mount path detected: {container_path}"
                )
            container_paths.add(container_path)
        return self


class HomeAssistantConfig(BaseSettings):
    enabled: bool = False
    port: int = 8123


class MediaIngestTranscodeConfig(BaseModel):
    template: str
    """Path on the Bungalo server to a shell script using "$INPUT" and "$OUTPUT"."""

    output_suffix: str
    """Replaces the source's extension to name the output, like "_HQ.mp4"."""

    work_dir: str = "/tmp/bungalo-media-ingest"
    """Folder on the box for output while it waits to upload."""

    @field_validator("output_suffix")
    @classmethod
    def validate_output_suffix(cls, value: str) -> str:
        if not re.fullmatch(r"[^/\r\n]*\.[A-Za-z0-9]+", value):
            raise ValueError("output_suffix must end in an extension, like _HQ.mp4")
        return value

    @field_validator("work_dir")
    @classmethod
    def validate_work_dir(cls, value: str) -> str:
        if not value.startswith("/") or value.rstrip("/") == "":
            raise ValueError("work_dir must be an absolute folder below /")
        return value.rstrip("/")


class MediaIngestConfig(BaseModel):
    ssh_endpoint: str
    """Nickname of the [[endpoints.sftp]] entry for the Mac holding the footage."""

    studio_url: str
    """Origin of the Studio that upload links in Slack comments must belong to."""

    volumes: list[str] = Field(min_length=1)
    """Volume names to scan, like "CARD", however macOS suffixes their mount points."""

    interval: timedelta = Field(default=timedelta(minutes=5), gt=timedelta(0))
    """How often to SSH in and look through /Volumes for new videos."""

    reply_interval: timedelta = Field(default=timedelta(seconds=30), gt=timedelta(0))
    """How often to check open contact sheet threads for comments."""

    transcode: MediaIngestTranscodeConfig | None = None
    """Convert each selected video on the box before uploading it."""

    @field_validator("volumes")
    @classmethod
    def validate_volume_names(cls, value: list[str]) -> list[str]:
        for name in value:
            if (
                not name.strip()
                or name in (".", "..")
                or any(character in name for character in "/\t\r\n")
            ):
                raise ValueError(f"'{name}' is not a volume name under /Volumes")
        return value

    @field_validator("studio_url")
    @classmethod
    def validate_studio_url(cls, value: str) -> str:
        value = value.rstrip("/")
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc or parts.path:
            raise ValueError(
                "studio_url must be an origin, like https://studio.example.com"
            )
        return value


class EndpointConfig(BaseSettings):
    b2: list[B2Endpoint] = []
    nas: list[NASEndpoint] = []
    sftp: list[SFTPEndpoint] = []

    def get_all(self) -> Sequence[EndpointBase]:
        return self.b2 + self.nas + self.sftp


class SlackConfig(BaseSettings):
    app_token: str
    bot_token: str
    channel: str

    @field_validator("channel")
    @classmethod
    def validate_channel_format(cls, channel: str) -> str:
        # Check for hashtag prefix
        if channel.startswith("#"):
            return channel

        # Check for Slack conversation ID format
        if (
            len(channel) >= 9
            and channel[0] in ["C", "G", "D"]
            and channel[1:].isalnum()
        ):
            return channel

        raise ValueError(
            "Channel must either start with '#' or be a valid Slack conversation ID "
            "(starting with C, G, or D followed by alphanumeric characters)"
        )


class BungaloConfig(BaseSettings):
    # General ungrouped configuration
    root: RootConfig = RootConfig()

    # Notifications
    slack: SlackConfig

    # Power management
    nut: NutConfig = Field(default_factory=NutConfig)

    # Backups
    iphoto: iPhotoBackupConfig | None = None
    backups: RemoteBackupConfig

    # Storage locations
    endpoints: EndpointConfig = Field(default_factory=EndpointConfig)

    # Media servers (e.g., Jellyfin)
    media_server: MediaServerConfig | None = None

    # Home automation
    home_assistant: HomeAssistantConfig = Field(default_factory=HomeAssistantConfig)

    # Footage on a remote Mac, offered for upload through Slack
    media_ingest: MediaIngestConfig | None = None

    @model_validator(mode="after")
    def _validate_postgres(self):
        names = set()
        for job in self.backups.postgres:
            if job.name.casefold() in names:
                raise ValueError(f"Duplicate PostgreSQL job name: {job.name}")
            names.add(job.name.casefold())
            if not any(e.nickname == job.ssh_endpoint for e in self.endpoints.sftp):
                raise ValueError(f"Unknown PostgreSQL SSH endpoint: {job.ssh_endpoint}")
            if job.folder.is_absolute() or ".." in job.folder.parts:
                raise ValueError("PostgreSQL output must stay within the NAS share")
            for pair in self.backups.sync:
                if (
                    isinstance(pair.dst, NASPath)
                    and pair.dst.endpoint_nickname == job.output.endpoint_nickname
                    and job.folder.is_relative_to(pair.dst.full_path)
                ):
                    raise ValueError(
                        "A sync destination could erase PostgreSQL backups"
                    )
            if not job.mirrors(self.backups.sync):
                raise ValueError(
                    f"PostgreSQL job {job.name} needs a NAS to B2 sync covering its output"
                )
        return self

    @model_validator(mode="after")
    def _validate_media_ingest_endpoint(self):
        if self.media_ingest and not any(
            endpoint.nickname == self.media_ingest.ssh_endpoint
            for endpoint in self.endpoints.sftp
        ):
            raise ValueError(
                f"media_ingest.ssh_endpoint '{self.media_ingest.ssh_endpoint}' "
                "does not match any configured SFTP endpoint nickname"
            )
        return self

    @model_validator(mode="after")
    def _validate_file_locations(self):
        """
        Walk the *entire* model tree, find every remote path, and
        ensure at least one matching endpoint accepts it.
        """

        def walk(obj):
            """Yield every remote FileLocation object in `obj`."""
            if isinstance(obj, (B2Path, NASPath, SFTPPath)):
                yield obj
            elif isinstance(obj, BaseModel):
                for field in obj.__class__.model_fields:
                    yield from walk(getattr(obj, field))
            elif isinstance(obj, (list, tuple, set)):
                for item in obj:
                    yield from walk(item)
            elif isinstance(obj, dict):
                for val in obj.values():
                    yield from walk(val)

        endpoints = self.endpoints.get_all()
        for loc in walk(self):
            if not any(ep.validate_path(loc) for ep in endpoints):
                raise ValueError(
                    f"File location {loc!s} does not match any configured "
                    f"{str(loc).split(':', 1)[0].upper()} endpoint nickname"
                )

        return self
