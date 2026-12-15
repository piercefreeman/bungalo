from bungalo.plugins.bungalo_automations.messages import notice


def test_service_and_alert_format():
    assert notice("UPS monitor", "Online") == "*UPS monitor* · Online"
    assert notice("Jellyfin", "Starting", url="http://media.test:8096") == (
        "*Jellyfin* · Starting · <http://media.test:8096|Open>"
    )
    assert notice("Backup", "Failed", "A & B <!channel>") == (
        "*Backup* · Failed\nA &amp; B &lt;!channel&gt;"
    )


def test_invalid_link_does_not_create_slack_markup():
    assert notice("Service", "Starting", url="https://host|fake>") == (
        "*Service* · Starting"
    )
    assert notice("Service", "Starting", "details", url="http://[broken") == (
        "*Service* · Starting\ndetails"
    )
