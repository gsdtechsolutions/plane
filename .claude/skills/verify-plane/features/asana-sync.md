# Asana comment sync direction

Each mapped Asana project has a Comment sync select with Both ways, Asana to Plane only, and Off. The setting controls comments without changing field or state sync.

## Sub-features

- ASANA-1: New mappings default to Both ways and accept all three choices.
- ASANA-2: Existing mappings save a choice and retain it after reload.
- ASANA-3: The project and workspace sync APIs return `comment_sync_direction`.
- ASANA-4: Legacy `sync_comments` boolean input maps true to `both` and false to `off`. An explicit new value takes precedence.
- ASANA-5: Full, incremental, webhook, targeted push, and retry paths pull comments for `both` and `asana_to_plane`. Only `both` pushes comments. Task fields and states continue to sync.
- ASANA-6: Migration 0193 maps old true values to `both` and false values to `off`, including inactive and deleted mappings.
- ASANA-7: Signed story webhooks import comments for linked tasks even when task `modified_at` is unchanged. Duplicate events and deliveries create one comment. Off, invalid signatures, non-task parents, and unlinked tasks import none. Mixed events retain comment pulls when a newer Plane issue wins the task conflict. Task pulls and story pulls can each fetch stories; existing comment links prevent duplicates. Push-only task direction imports no comments.

## How to get to it (user POV)

Sign in as the seeded workspace admin. Open `/verify/settings/integrations/`, expand Asana sync, and use a mapping created only for this isolated stack. The mapping form and each existing mapping show Comment sync.

## Driving it with HTTP and browser

Run the parent skill's build, up, doctor, and seed steps in a unique compose project. Do not use production credentials, projects, or mappings.

1. Seed a local, inactive Asana connection and project mapping. External Asana is an unavailable boundary unless a dedicated test account or stub is provided. Do not run a live synchronization.
2. Open the integrations route and capture the labeled select and its three options. The default for a new mapping is Both ways.
3. Change the existing mapping to Asana to Plane only. Capture the successful PATCH to `/api/workspaces/verify/projects/<project-id>/asana-sync/<sync-id>/` and GET `/api/workspaces/verify/asana-sync/syncs/`. Both responses must contain `comment_sync_direction: "asana_to_plane"` and no `sync_comments` output.
4. Reload the route. Capture a screenshot with the existing mapping still set to Asana to Plane only. Repeat with Off and Both ways.
5. PATCH the project sync with `{"sync_comments": false}` and then true. Read each result back through the project and workspace list APIs. Expect `off` and `both` respectively. PATCH an invalid enum and expect HTTP 400 with the stored value unchanged.
6. Check the isolated database with `stack.sh psql`. The enum must match the last response, while `direction`, `state_map`, and `sync_subtasks` retain their original values.
7. Run only the touched contract file by explicit path, `pytest plane/tests/contract/app/test_asana_sync.py --migrations --create-db`. Its mocked Asana boundary covers ASANA-5 and the real migration executor covers ASANA-6. Save the full output. These tests supplement the real API and browser proof.

For a backend-only ASANA-7 change, use isolated PostgreSQL and Redis with the current source and run from `apps/api`:

```bash
pytest plane/tests/contract/app/test_asana_sync.py -k 'story_webhook or comment_direction_controls_webhook_pull' --reuse-db --nomigrations
```

The story tests send signed POSTs over a real local HTTP socket to `/api/asana-sync/webhook/<sync-id>/` using `live_server`. They check stored Plane comments and links, unchanged task timestamps, deduplication, and negative cases. Asana is mocked. Celery dispatch runs the real processor synchronously, so broker delivery is not covered. This path needs no browser or rebuilt frontend images. Preserve the failing reproduction before changing the receiver, then save the passing output. The full stack steps above still apply to UI and configuration changes.

For broker proof, run a disposable Django HTTP server and Celery worker against the isolated PostgreSQL and Redis. Mock only AsanaClient. Send the signed story event twice for each comment direction, wait for task success, and check stored comment/link counts of one for each inbound mode and zero for Off. Verify the task timestamp stayed unchanged, then stop the server and worker.

## Gotchas

- A failed build or doctor makes this journey INCONCLUSIVE. Preserve the failure log.
- Task sync direction still limits which task paths run. This setting does not enable a task direction that was disabled.
- Task timestamp guards remain in place. Story webhooks fetch comments separately for existing links. Changing comment direction alone does not force unchanged tasks to backfill comments.
- Reverse migration maps `asana_to_plane` to true because the old boolean has no inbound-only state.
- Do not use a fixture page or a mocked frontend as proof of persisted UI behavior.
