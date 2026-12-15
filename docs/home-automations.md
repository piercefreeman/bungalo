# Adding a Python automation

Start with the [front-door rule](../bungalo/plugins/bungalo_automations/front_door.py). A `StateAlert` watches one entity for a continuous period in a specific state.

For example, to send a reminder when a freezer door stays open, create `freezer.py` in `bungalo/plugins/bungalo_automations/`. Check the entity ID and raw state in Home Assistant's developer tools.

```python
from datetime import timedelta

from .state import StateAlert

freezer = StateAlert(
    entity_id="binary_sensor.freezer_door",
    state="on",
    duration=timedelta(minutes=2),
    message="The freezer door has been open for two minutes.",
)
```

Import the rule in [the integration](../bungalo/plugins/bungalo_automations/__init__.py) and add it to the existing registry.

```python
from .freezer import freezer

ALERTS = {"front_door": front_door, "freezer": freezer}
```

The registry key names the optional block in Home Assistant's `configuration.yaml`. Omitting a block inherits the Home Assistant channel and leaves the rule enabled.

```yaml
bungalo_automations:
  bot_token: !secret bungalo_slack_bot_token
  freezer:
    slack_channel: "#kitchen"
```

Use the [simulated door test](../bungalo/__tests__/plugins/bungalo_automations/test_front_door.py) as a model. Check cancellation before the deadline and a second alert after the state resets. Rebuild Bungalo to include the new module in the read-only mount.
