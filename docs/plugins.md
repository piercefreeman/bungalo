# Defining a Bungalo plugin

Define `PLUGIN` in its module under [bungalo/plugins](../bungalo/plugins) and add it to [the registry](../bungalo/plugins/registry.py). Give each service one owner in [Service](../bungalo/constants.py). The launcher and readiness check use the same enabled plugins.

## Choose how the service runs

- Use `Workload` for a non-root Bungalo child. Its `configure` function runs in the privileged launcher, selects mounts and returns the exact model that the child’s `run` function receives. Mounts default to read-only. See the [dashboard plugin](../bungalo/plugins/web.py).
- Use `Integration` for a service that manages its own image. The launcher owns Docker access. Keep the socket and full configuration out of child containers. [Home Assistant](../bungalo/plugins/home_assistant.py) declares Matter as a companion because it manages both processes.

## Define readiness

The default `container_names` includes the service and its companions. Override it for a dynamic set of containers, using the same naming function at startup and in the readiness check. Only include long-lived containers.

[The Barman integration](../bungalo/plugins/barman.py) starts one receiver per primary. Its readiness check requires a recent observation of active streaming for each job. The [supervisor](../bungalo/backups/barman/supervisor.py) invalidates that observation on a failed poll or shutdown. Temporary recovery drills run without network access and never participate in readiness.

Test enablement, startup failure, readiness and child credentials under [the plugin test suite](../bungalo/__tests__/plugins).
