# Foreman Content View toolkit

These scripts target Foreman 3.13 / Katello 4.15 and use the `hammer`
configuration already present on the Foreman server. They require no external
Python packages.

## Sequential Content View publication

`publish_content_views.py` publishes and promotes selected Content Views.

### Behavior

- Discovers Content Views and component relationships directly from Katello.
  No Content View or composite names are embedded in the script.
- When a non-composite Content View is requested, includes the composites that
  depend on it and all components required by those composites.
- When a composite is requested, includes all of its dependencies without
  pulling in sibling composites that merely share a component.
- Publishes all non-composite Content Views before any composite.
- Publishes and promotes one Content View at a time. The script never uses
  `--async`; the next operation starts only after Hammer confirms that the
  previous task has finished.
- Requires lifecycle environments as command-line arguments. Their names and
  promotion order are never embedded in the code.
- Retrieves complete inventories with numeric Hammer pagination. Use
  `--page-size` to override the default batch size if required by the server.
  Composite component listings are intentionally not paginated because the
  Foreman 3.13 / Katello 4.15 Hammer command does not accept pagination options.
- Reuses an automatically discovered component when its latest publication is
  newer than every selected composite that depends on it.
- Reuses any latest version published within the freshness window, which is 24
  hours by default. A composite is still republished when a selected component
  is newer, even when the composite itself is inside that window.
- `--force-publish` (or `--force`) overrides both reuse rules and publishes
  every Content View in the resolved plan.
- Disables `auto-publish` on selected composites before starting. This is an
  intentional, persistent change because an automatic publication could start
  before all component publications finish and violate the requested order.
- A component configured with "Always update to the latest" automatically uses
  the newly published version. A component pinned to a fixed version is updated
  to the version created during the run before the composite is published, and
  remains in fixed-version mode.
- Stops at the first error. Katello does not roll back operations that already
  completed successfully.

### Requirements

- `hammer` and `hammer-cli-katello` versions compatible with Foreman/Katello.
- Working Hammer authentication, such as an existing
  `~/.hammer/cli.modules.d/foreman.yml` configuration.
- Permissions to view, publish, promote, update composite Content Views, and
  update their components.
- A lifecycle path that permits promotion through the environments supplied on
  the command line. The script does not use `--force` to bypass lifecycle or
  Katello safety checks.

### Usage

Make the script executable:

```bash
chmod +x publish_content_views.py
```

Always inspect the plan first:

```bash
./publish_content_views.py \
  --organization "My Organization" \
  --environment NonProd \
  --environment Prod \
  --dry-run \
  AgentsRH9
```

Remove `--dry-run` to execute the plan. Separate arguments and comma-separated
values are both accepted:

```bash
./publish_content_views.py \
  --organization "My Organization" \
  --environment NonProd \
  --environment Prod \
  AgentsRH9,BaseRHEL9 EPEL_RHEL9
```

Requesting a composite automatically discovers its components:

```bash
./publish_content_views.py \
  --organization "My Organization" \
  --environment NonProd \
  --environment Prod \
  RHEL9
```

Read Content View names from a file. Blank lines and lines beginning with `#`
are ignored:

```bash
./publish_content_views.py \
  --organization "My Organization" \
  --environment NonProd \
  --environment Prod \
  --from-file content-views.txt
```

Repeat `--environment` in the exact promotion order required by your lifecycle
path. Any names can be used:

```bash
./publish_content_views.py \
  --organization "My Organization" \
  --environment Test \
  --environment Acceptance \
  --environment Production \
  RHEL9
```

Apply one description to every version created during the run:

```bash
./publish_content_views.py \
  --organization "My Organization" \
  --environment NonProd \
  --environment Prod \
  --description "Monthly patch cycle 2026-11" \
  RHEL9 Rocky9
```

Change the default 24-hour freshness window:

```bash
./publish_content_views.py \
  --organization "My Organization" \
  --environment NonProd \
  --environment Prod \
  --max-age-hours 48 \
  RHEL9
```

Use `--max-age-hours 0` to disable only the age-based rule. Force every
resolved Content View to receive a new publication with:

```bash
./publish_content_views.py \
  --organization "My Organization" \
  --environment NonProd \
  --environment Prod \
  --force-publish \
  RHEL9
```

Use `--verbose` to display Hammer commands and their output.
`--keep-auto-publish` is intended only for installations that deliberately
manage that concurrency elsewhere; it is not recommended for this workflow.
The optional `--page-size` value must be a positive integer and defaults to
`100`; the script never passes the unsupported `--per-page all` value.

### Operational safety

Always begin with `--dry-run`. The plan shows the final ordering and all
discovered dependencies. Publication and promotion are not transactional. If a
later step fails, fix the underlying problem before running the script again to
avoid creating unnecessary extra versions.

## Old Content View version cleanup

`cleanup_content_view_versions.py` removes old versions of explicitly selected
Content Views. Keep it alongside `publish_content_views.py`, whose Hammer
transport and input helpers it reuses. Cleanup is currently a standalone command;
publication does not invoke it.

### Retention and deletion order

- Keeps the **latest two versions per Content View OR any version published
  within the last 120 days**. Both protections apply together: a version is
  eligible only when it is outside the latest two AND older than 120 days.
  Versions exactly at the age cutoff are retained. Version ordering is numeric,
  including minor versions such as `10.2` and `10.10`.
- Always keeps versions currently promoted to **any** lifecycle environment
  other than Library, regardless of age or version count. Library is the
  publication environment, not a promotion target.
- Keeps versions referenced by any retained composite version, including
  composites outside the requested selection. Historical component relationships
  are discovered using Katello's
  [composite version filter](https://apidocs.theforeman.org/katello/4.15/apidoc/v2/content_view_versions/index.html),
  rather than inferred from the current composite configuration.
- Keeps versions currently configured as composite components, including pinned
  versions that have not yet appeared in a published composite.
- Deletes eligible composite versions before their dependent component versions.
  Each deletion runs synchronously; a failure stops the run before further
  deletions. Retained versions can therefore exceed the configured minimum.
- Rechecks lifecycle environments immediately before each deletion. If a version
  has since been promoted, skips it and protects its components for the rest of
  the run. Katello's deletion checks handle references added after discovery;
  the script does not force deletion or remove environments.
- Keeps versions whose publication date is unavailable. Missing or malformed
  environment information stops cleanup instead of assuming a version is safe.

### Usage

Preview specific Content Views first:

```bash
python3 cleanup_content_view_versions.py \
  --organization "My Organization" \
  --dry-run \
  RHEL9 BaseRHEL9 EPEL_RHEL9
```

Remove `--dry-run` to delete the eligible versions. Names can also be
comma-separated or supplied with `--from-file content-views.txt`, using the same
file format as the publisher. Only named views are cleaned; their dependencies
and dependents are inspected for protection but are not automatically selected
for deletion. Include both composites and single views to clean both in one run.

Preview all Content Views in an organization:

```bash
python3 cleanup_content_view_versions.py \
  --organization "My Organization" \
  --all \
  --dry-run
```

Change retention to keep at least four versions and anything published in the
last 180 days:

```bash
python3 cleanup_content_view_versions.py \
  --organization "My Organization" \
  --keep-last 4 \
  --keep-days 180 \
  --dry-run \
  RHEL9 BaseRHEL9
```

`--keep-last`, `--keep-days`, and `--page-size` require positive integers.
`--all` cannot be combined with names or `--from-file`. `--hammer`, `--verbose`,
and numeric pagination work as in the publisher. Every plan lists the versions
to delete in execution order and the reasons for retaining other selected
versions. The default organization Content View is excluded from discovery.
Nested Hammer info collections accept both JSON arrays and numbered JSON objects
such as `{"1": {...}, "2": {...}}`, including empty numbered collections (`{}`).

The Hammer account needs permission to read all Content Views, their versions,
and composite relationships in the organization, and to delete selected Content
View versions. Review a dry run on the target server before executing cleanup.
Completed deletions are permanent and are not rolled back after a later failure.

## Tests

Run the local tests without a Foreman connection:

```bash
python3 -m unittest discover -s foreman-toolkit/tests -v
```

Run this command from the repository root. Tests cover publication behavior,
cleanup retention, dependency protection and ordering, Hammer response parsing,
dry runs, and deletion failures. Live Foreman/Hammer validation is separate.
