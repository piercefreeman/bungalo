import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import batched
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from time import monotonic
from traceback import format_exc
from typing import Iterator

from foundation.core import identity
from icloudpd import download, exif_datetime
from icloudpd.paths import clean_filename
from pyicloud_ipd.base import PyiCloudService
from pyicloud_ipd.exceptions import PyiCloudFailedLoginException
from pyicloud_ipd.file_match import FileMatchPolicy
from pyicloud_ipd.item_type import AssetItemType
from pyicloud_ipd.raw_policy import RawTreatmentPolicy
from pyicloud_ipd.services.photos import PhotoAlbum, PhotoAsset
from pyicloud_ipd.version_size import AssetVersionSize
from tzlocal import get_localzone

from bungalo.app_manager import AppManager
from bungalo.backups.nas import mount_smb
from bungalo.config import BungaloConfig
from bungalo.config.endpoints import NASEndpoint
from bungalo.constants import DEFAULT_PYICLOUD_COOKIE_PATH
from bungalo.logger import CONSOLE, LOGGER
from bungalo.slack import SlackClient

FOLDER_STRUCTURE = "{:%Y/%m/%d}"


class _PhotoService(PyiCloudService):
    def _get_auth_headers(
        self, overrides: dict[str, str] | None = None
    ) -> dict[str, str]:
        # Apple rejects sign-in without the frame ID (icloudpd PR #1559).
        headers = super()._get_auth_headers(overrides)
        headers["X-Apple-Frame-Id"] = self.client_id
        return headers


@dataclass
class PhotoContext:
    photo: PhotoAsset
    created_date: datetime
    output_path: Path


class iPhotoSync:
    """
    Syncer from remote iCloud photo library to local directory.

    Downloads photos from a specified iCloud album with proper date-based
    organization, EXIF metadata preservation, and concurrent operations.
    """

    def __init__(
        self,
        username: str,
        password: str,
        client_id: str | None,
        photo_size: AssetVersionSize,
        output_path: Path,
        slack_client: SlackClient,
        cookie_path: Path,
        concurrency: int = 4,
    ) -> None:
        """
        Initialize the iPhoto sync engine.

        :param username: iCloud account username/email
        :param password: iCloud account password
        :param client_id: Client identifier for iCloud API
        :param photo_size: Size/quality of photos to download (e.g., "original")
        :param output_path: Base directory where photos will be saved
        :param concurrency: Number of concurrent download operations. We've observed
            that higher numbers of workers here will saturate the network connection
            and DNS resolution layer so slack requests time out. 4 seems workable.

        """
        self.username = username
        self.password = password
        self.client_id = client_id
        self.photo_size = photo_size
        self.output_path = output_path
        self.concurrency = concurrency
        self.slack_client = slack_client
        self.cookie_path = cookie_path

    async def sync(self) -> None:
        """Process bounded batches so skipped items cannot stall completion."""
        icloud = await self.icloud_login()
        photos = await asyncio.to_thread(lambda: icloud.photos.all)
        batches = batched(self.iter_photos(photos), self.concurrency)
        core_status = await self.slack_client.create_status("Starting iPhoto sync...")
        progress = await self.slack_client.create_status(
            "Reading photo metadata...", parent_ts=core_status
        )
        processed = failed = 0
        last_report = monotonic()
        while batch := await asyncio.to_thread(next, batches, None):
            results = await asyncio.gather(
                *(asyncio.to_thread(self.sync_photo, icloud, item) for item in batch),
                return_exceptions=True,
            )
            for item, result in zip(batch, results, strict=True):
                if isinstance(result, BaseException):
                    failed += 1
                    LOGGER.error(
                        "Error processing %s: %s", item.output_path.name, result
                    )
            processed += len(batch)
            if monotonic() - last_report >= 30:
                await self.slack_client.update_status(
                    progress, f"Processed {processed} photos ({failed} failed)"
                )
                last_report = monotonic()
        if failed:
            raise RuntimeError(f"{failed} of {processed} photos failed to sync")
        await self.slack_client.update_status(
            progress, f"✅ Completed processing {processed} photos!"
        )

    def iter_photos(self, photos: PhotoAlbum) -> Iterator[PhotoContext]:
        """
        Generate PhotoContext objects for each relevant photo.

        :param photos: Collection of photo objects from iCloud
        :return: Iterator yielding PhotoContext objects for each photo with proper paths

        Skips non-photo/video items and handles timezone conversion.
        """
        for photo in photos:
            filename = clean_filename(photo.filename)

            if photo.item_type not in {AssetItemType.IMAGE, AssetItemType.MOVIE}:
                CONSOLE.print(
                    f"Skipping {filename}, only downloading photos and videos. "
                    f"(Item type was: {photo.item_type})"
                )
                continue

            try:
                created_date = photo.created.astimezone(get_localzone())
            except (ValueError, OSError):
                CONSOLE.print(
                    f"Could not convert photo created date to local timezone ({photo.created})"
                )
                created_date = photo.created

            # The remote path should be prefixed with the date
            date_path = FOLDER_STRUCTURE.format(created_date)

            yield PhotoContext(
                photo=photo,
                created_date=created_date,
                output_path=self.output_path / date_path / filename,
            )

    def sync_photo(self, icloud: PyiCloudService, photo_payload: PhotoContext) -> None:
        """
        Download and save a single photo to its destination.

        :param icloud: Authenticated iCloud service instance
        :param photo_payload: Photo metadata and destination information

        Skips photos that already exist at the destination path.
        Downloads to a temporary location before copying to final destination.
        """
        # Check if this photo has already been added to the remote
        if photo_payload.output_path.exists():
            return

        # Create parent directory if it doesn't exist
        photo_payload.output_path.parent.mkdir(parents=True, exist_ok=True)

        with TemporaryDirectory() as download_root:
            download_path = Path(download_root) / "content"
            version = photo_payload.photo.versions[self.photo_size]

            start_time = datetime.now()
            download_result = download.download_media(
                logger=LOGGER,
                dry_run=False,
                icloud=icloud,
                photo=photo_payload.photo,
                download_path=str(download_path),
                version=version,
                size=AssetVersionSize.ORIGINAL,
            )
            LOGGER.debug("Download duration: %s", datetime.now() - start_time)
            if not download_result:
                raise RuntimeError("iCloud download failed")

            # Process EXIF data directly
            self.inject_exif(
                photo_payload.photo,
                download_path,
                photo_payload.created_date,
            )

            # A partial NAS copy must not look like a completed photo on retry.
            with TemporaryDirectory(dir=photo_payload.output_path.parent) as staging:
                staged = Path(staging) / "content"
                copyfile(download_path, staged)
                staged.replace(photo_payload.output_path)

    def inject_exif(
        self,
        photo: PhotoAsset,
        download_path: Path,
        created_date: datetime,
        set_exif_datetime: bool = True,
    ) -> None:
        """
        Add EXIF metadata to downloaded photos.

        :param photo: Photo object from iCloud
        :param download_path: Path to the downloaded file
        :param created_date: Original creation date to set
        :param set_exif_datetime: Whether to set the EXIF datetime

        Sets creation date in EXIF metadata for JPEGs and
        updates file modification time to match original.
        """

        if (
            set_exif_datetime
            and (clean_filename(photo.filename).lower().endswith((".jpg", ".jpeg")))
            and not exif_datetime.get_photo_exif(logger=LOGGER, path=str(download_path))
        ):
            exif_datetime.set_photo_exif(
                logger=LOGGER,
                path=str(download_path),
                date=created_date.strftime("%Y:%m:%d %H:%M:%S"),
            )
        download.set_utime(str(download_path), created_date)

    async def icloud_login(self) -> PyiCloudService:
        """
        Authenticate with iCloud services.

        :param cookie_directory: Directory to store authentication cookies
        :return: Authenticated iCloud service instance
        :raises Exception: If authentication fails
        """
        LOGGER.debug("Authenticating...")

        try:
            icloud = await asyncio.to_thread(
                _PhotoService,
                filename_cleaner=clean_filename,
                lp_filename_generator=identity,
                domain="com",
                raw_policy=RawTreatmentPolicy.AS_IS,
                file_match_policy=FileMatchPolicy.NAME_SIZE_DEDUP_WITH_SUFFIX,
                apple_id=self.username,
                password=self.password,
                cookie_directory=str(self.cookie_path),
                client_id=self.client_id,
            )
            if icloud.requires_2fa:
                LOGGER.info("Two-factor authentication is required")
                await self.request_2fa(icloud)
            elif icloud.requires_2sa:
                raise Exception(
                    "Two-step authentication is not supported, 2FA with Apple devices is the more modern approach"
                )

            return icloud

        except PyiCloudFailedLoginException as e:
            if "503" in str(e):
                raise RuntimeError("Apple sign-in service unavailable (503)") from e
            raise

    async def request_2fa(self, icloud: PyiCloudService) -> None:
        """
        Request and validate two-factor authentication through Slack interaction.
        With the modern 2FA approach, a code is automatically sent to trusted devices.
        We just need to get the code from the user and validate it.

        :param icloud: Authenticated iCloud service instance
        :raises Exception: If 2FA validation fails
        """
        app_manager = AppManager.get()
        task = await app_manager.create_task(
            title="iCloud Two-Factor Authentication",
            prompt="Enter the six-digit code sent to your trusted devices.",
            metadata={"type": "icloud_2fa"},
        )

        await self.slack_client.create_status(
            "🔐 Two-factor authentication required\n\n"
            f"Visit {task.url} to submit the verification code.",
        )

        while True:
            verification_code = (await task.wait()).strip()

            if len(verification_code) != 6 or not verification_code.isdigit():
                await task.request_retry("Please enter a 6-digit numeric code.")
                continue

            if not await asyncio.to_thread(icloud.validate_2fa_code, verification_code):
                await self.slack_client.create_status(
                    "❌ Invalid verification code submitted via dashboard. Please try again."
                )
                await task.request_retry("Invalid verification code. Please try again.")
                continue

            await task.mark_completed()
            await self.slack_client.create_status(
                "✅ Two-factor authentication completed successfully!"
            )
            return


async def main(config: BungaloConfig) -> None:
    """
    Main entry point for iPhoto backup process.

    :param config: Bungalo configuration containing NAS connection details

    Mounts NAS drive using SMB and performs photo synchronization.
    """
    if not config.iphoto:
        CONSOLE.print("iPhoto backup not configured, skipping")
        return

    slack_client = SlackClient(
        app_token=config.slack.app_token,
        bot_token=config.slack.bot_token,
        channel_id=config.slack.channel,
    )

    endpoint = next(
        (
            e
            for e in config.endpoints.get_all()
            if isinstance(e, NASEndpoint)
            and e.nickname == config.iphoto.output.endpoint_nickname
        ),
        None,
    )
    if not endpoint:
        raise ValueError("No NAS endpoint found in config")

    app_manager = AppManager.get()
    service_name = "iphoto_sync"
    interval_seconds = config.iphoto.interval.total_seconds()

    await app_manager.update_service(
        service_name,
        state="idle",
        detail="Waiting to start iCloud photo sync",
        next_run_at=datetime.now(timezone.utc),
    )

    while True:
        start_time = datetime.now(timezone.utc)
        await app_manager.update_service(
            service_name,
            state="running",
            detail="Syncing iCloud photo library",
            last_run_at=start_time,
        )
        try:
            with mount_smb(
                server=endpoint.ip_address,
                share=config.iphoto.output.drive_name,
                username=endpoint.username,
                password=endpoint.password.get_secret_value(),
                domain=endpoint.domain,
            ) as mount_dir:
                CONSOLE.print(f"SMB share mounted at: {mount_dir}")

                iphoto_sync = iPhotoSync(
                    username=config.iphoto.username,
                    password=config.iphoto.password,
                    client_id=config.iphoto.client_id,
                    photo_size=AssetVersionSize(config.iphoto.photo_size),
                    slack_client=slack_client,
                    cookie_path=Path(DEFAULT_PYICLOUD_COOKIE_PATH).expanduser(),
                    # Re-define the output location relative to the mount point
                    output_path=Path(mount_dir) / config.iphoto.output.path,
                )

                await iphoto_sync.sync()
        except Exception as e:
            CONSOLE.print(f"Error syncing iPhoto library: {e} {format_exc()}")
            await slack_client.create_status(f"Error syncing iPhoto: {e}")
            completed_at = datetime.now(timezone.utc)
            await app_manager.update_service(
                service_name,
                state="error",
                detail=f"Last sync failed: {e}",
                last_run_at=completed_at,
                next_run_at=completed_at + config.iphoto.interval,
            )
        else:
            completed_at = datetime.now(timezone.utc)
            await app_manager.update_service(
                service_name,
                state="idle",
                detail="Last sync completed successfully",
                last_run_at=completed_at,
                next_run_at=completed_at + config.iphoto.interval,
            )

        # Run every 24 hours
        await asyncio.sleep(interval_seconds)
