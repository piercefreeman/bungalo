import pytest
from pydantic import SecretStr

from bungalo.backups.barman.receiver import ReceiverStatus
from bungalo.config.config import BarmanBackup


@pytest.fixture
def job() -> BarmanBackup:
    return BarmanBackup(
        name="app",
        host="db.example.net",
        password=SecretStr("private-password"),
        major=16,
        check_sql="SELECT true",
    )


@pytest.fixture
def status() -> ReceiverStatus:
    return ReceiverStatus(
        major=16,
        standby=False,
        system="123",
        kind="physical",
        client="bungalo_app",
        active=False,
        sync_state=None,
        sync="",
        limit_mb=256,
        status="reserved",
        lag=0,
        remaining=200 * 1024**2,
        size=1000,
        free=900,
    )
