#!/usr/bin/env python3
"""Remove old Katello Content View versions, composites before components.

Uses the publisher's Hammer transport and existing authentication. Keep this
file alongside publish_content_views.py; no external Python packages are needed.
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from publish_content_views import (
    ContentView,
    Hammer,
    PublishError,
    _field,
    _optional_field,
    _parse_datetime,
    _positive_int,
    _rows,
    parse_requested,
)


@dataclass(frozen=True)
class CleanupVersion:
    view: ContentView
    id: int
    number: str
    published_at: datetime | None
    environments: frozenset[str]

    @property
    def promoted_to(self) -> frozenset[str]:
        # Library is the publication environment, not a promotion target.
        return frozenset(name for name in self.environments if name.casefold() != "library")


@dataclass
class Inventory:
    versions: dict[int, CleanupVersion]
    components: dict[int, frozenset[int]]
    configured_versions: set[int]


@dataclass
class CleanupPlan:
    delete: list[CleanupVersion]
    keep: dict[int, list[str]]


def _id(value: Any) -> int:
    # Destructive operations must not extract a plausible ID from malformed data.
    if isinstance(value, bool) or not re.fullmatch(r"[1-9]\d*", str(value)):
        raise PublishError(f"Invalid Hammer ID: {value!r}")
    return int(value)


def _version_key(number: str) -> tuple[int, ...]:
    if not re.fullmatch(r"\d+(?:\.\d+)*", number):
        raise PublishError(f"Invalid Content View version number: {number!r}")
    return tuple(map(int, number.split(".")))


def _boolean(value: Any) -> bool:
    text = str(value).strip().casefold()
    if text in {"true", "yes", "1"}:
        return True
    if text in {"false", "no", "0"}:
        return False
    raise PublishError(f"Invalid Hammer boolean: {value!r}")


def _collection_rows(payload: Any, context: str) -> list[dict[str, Any]]:
    # Hammer's JSON adapter numbers nested Fields::Collection entries by
    # default: {"1": {...}, "2": {...}}. An empty collection becomes {}.
    # Only accept complete, sequential numbering; arbitrary objects must not
    # silently turn into empty dependency or promotion inventories.
    if isinstance(payload, dict) and set(payload) == {
        str(index) for index in range(1, len(payload) + 1)
    }:
        payload = [payload[str(index)] for index in range(1, len(payload) + 1)]
    try:
        return _rows(payload)
    except PublishError as error:
        shape = type(payload).__name__
        if isinstance(payload, dict):
            shape += " with keys: " + ", ".join(map(str, payload))
        raise PublishError(
            f"Unexpected JSON collection for {context}: expected an array of objects "
            f"or a numbered object; received {shape}"
        ) from error


def _environments(row: dict[str, Any]) -> frozenset[str]:
    value = _field(row, "Lifecycle Environments", "Environments")
    if isinstance(value, dict):
        value = _collection_rows(value, "Lifecycle Environments")
    # Never interpret a missing/null/unknown environment field as unpromoted.
    if not isinstance(value, list):
        raise PublishError("Expected a JSON list of Lifecycle Environments from Hammer")
    names: set[str] = set()
    for item in value:
        name = _field(item, "Name") if isinstance(item, dict) else item
        if not isinstance(name, str) or not name.strip():
            raise PublishError(f"Invalid Lifecycle Environment: {item!r}")
        names.add(name.strip())
    return frozenset(names)


class CleanupHammer(Hammer):
    def list_content_views(self) -> list[ContentView]:
        rows = self.paginated_json(
            "content-view", "list", "--organization", self.organization,
            "--nondefault", "true",
        )
        # The default organization view is not a user-published Content View
        # and its info endpoint cannot be used for version cleanup.
        return [ContentView(
            _id(_field(row, "Content View ID", "Id")),
            str(_field(row, "Name")), _boolean(_field(row, "Composite")),
        ) for row in rows]

    def content_view_info(self, view: ContentView) -> dict[str, Any]:
        payload = self.json(
            "content-view", "info", "--id", str(view.id),
            "--organization", self.organization,
        )
        if not isinstance(payload, dict) or _id(_field(payload, "Id")) != view.id:
            raise PublishError(f"Unexpected Content View info for {view.name}")
        return payload

    def cleanup_versions(
        self, view: ContentView, info: dict[str, Any]
    ) -> list[CleanupVersion]:
        # Version list/info do not expose publication dates in this Hammer
        # release. Content View info includes them in its Versions collection.
        dates = {
            _id(_field(row, "Id")): _parse_datetime(_optional_field(row, "Published"))
            for row in _collection_rows(
                _field(info, "Versions"), f"Versions of Content View {view.name!r}"
            )
        }
        rows = self.paginated_json(
            "content-view", "version", "list", "--content-view-id", str(view.id),
            "--organization", self.organization,
        )
        versions: list[CleanupVersion] = []
        for row in rows:
            version_id = _id(_field(row, "Id"))
            number = str(_field(row, "Version"))
            _version_key(number)
            versions.append(CleanupVersion(
                view, version_id, number, dates.get(version_id), _environments(row)
            ))
        return versions

    def published_components(self, version_id: int) -> frozenset[int]:
        # Use the historical version's components, not today's CV configuration.
        rows = self.paginated_json(
            "content-view", "version", "list", "--composite-version-id", str(version_id),
            "--organization", self.organization,
        )
        return frozenset(_id(_field(row, "Id")) for row in rows)

    def version_environments(self, version: CleanupVersion) -> frozenset[str]:
        payload = self.json(
            "content-view", "version", "info", "--id", str(version.id),
            "--organization", self.organization,
        )
        if (
            not isinstance(payload, dict)
            or _id(_field(payload, "Id")) != version.id
            or _id(_field(payload, "Content View ID")) != version.view.id
            or str(_field(payload, "Version")) != version.number
        ):
            raise PublishError(f"Unexpected version info for ID {version.id}")
        return _environments(payload)

    def delete_version(self, version: CleanupVersion) -> None:
        self.mutate(
            "content-view", "version", "delete", "--id", str(version.id),
            "--organization", self.organization,
        )


def discover_inventory(
    hammer: CleanupHammer, views: Sequence[ContentView], selected: set[int]
) -> Inventory:
    inventory = Inventory({}, {}, set())
    # Unselected composites matter too: their historical versions and configured
    # component versions must remain usable after the selected views are cleaned.
    for view in sorted(views, key=lambda item: item.name):
        if view.id not in selected and not view.composite:
            continue
        info = hammer.content_view_info(view)
        versions = hammer.cleanup_versions(view, info)
        for version in versions:
            if version.id in inventory.versions:
                raise PublishError(f"Duplicate version ID in inventory: {version.id}")
            inventory.versions[version.id] = version
            if view.composite:
                inventory.components[version.id] = hammer.published_components(version.id)
        if view.composite:
            # Hammer hides the Components collection when it is empty. Its Id
            # is the component VERSION ID, unlike component list's relation ID.
            rows = _optional_field(info, "Components")
            for row in _collection_rows(
                rows if rows is not None else [], f"Components of Content View {view.name!r}"
            ):
                version_id = _field(row, "Id")
                if version_id is not None:
                    inventory.configured_versions.add(_id(version_id))
                elif not _boolean(_field(row, "Not yet published")):
                    raise PublishError(f"Missing configured component version ID for {view.name}")
    return inventory


def build_cleanup_plan(
    inventory: Inventory, selected: set[int], keep_last: int,
    keep_days: int, now: datetime,
) -> CleanupPlan:
    cutoff = now - timedelta(days=keep_days)
    by_view: dict[int, list[CleanupVersion]] = {}
    for version in inventory.versions.values():
        if version.view.id in selected:
            by_view.setdefault(version.view.id, []).append(version)

    keep: dict[int, list[str]] = {}
    candidates: set[int] = set()
    for versions in by_view.values():
        versions.sort(key=lambda item: (_version_key(item.number), item.id), reverse=True)
        for index, version in enumerate(versions):
            reasons: list[str] = []
            if index < keep_last:
                reasons.append(f"one of the latest {keep_last} versions")
            if version.published_at is None:
                reasons.append("publication date unavailable")
            elif version.published_at >= cutoff:
                reasons.append(f"published within {keep_days} days")
            if version.promoted_to:
                reasons.append("promoted to " + ", ".join(sorted(version.promoted_to)))
            if version.id in inventory.configured_versions:
                reasons.append("configured as a component of a composite Content View")
            if reasons:
                keep[version.id] = reasons
            else:
                candidates.add(version.id)

    # Retention is transitive: even an old, unpromoted component must survive
    # while ANY retained composite version refers to it (including unselected CVs).
    queue = [version_id for version_id in inventory.components if version_id not in candidates]
    visited: set[int] = set()
    while queue:
        parent = queue.pop()
        if parent in visited:
            continue
        visited.add(parent)
        for component_id in inventory.components.get(parent, frozenset()):
            if component_id in candidates:
                candidates.remove(component_id)
                composite = inventory.versions[parent]
                keep[component_id] = [
                    f"used by retained composite {composite.view.name} version {composite.number}"
                ]
            if component_id in inventory.components:
                queue.append(component_id)

    # Reverse topological ordering at VERSION level. All ready composites take
    # priority over single views; a parent must finish deletion before its child.
    parents: dict[int, set[int]] = {version_id: set() for version_id in candidates}
    for parent in candidates:
        for component_id in inventory.components.get(parent, frozenset()):
            if component_id in candidates:
                parents[component_id].add(parent)
    ordered: list[CleanupVersion] = []
    remaining = set(candidates)
    while remaining:
        ready = [version_id for version_id in remaining if not (parents[version_id] & remaining)]
        if not ready:
            raise PublishError("Dependency cycle between Content View versions; cleanup aborted")
        next_id = min(ready, key=lambda version_id: (
            not inventory.versions[version_id].view.composite,
            inventory.versions[version_id].view.name,
            _version_key(inventory.versions[version_id].number), version_id,
        ))
        ordered.append(inventory.versions[next_id])
        remaining.remove(next_id)
    return CleanupPlan(ordered, keep)


def print_plan(plan: CleanupPlan, inventory: Inventory) -> None:
    print("\nCleanup plan (strictly sequential; composites before components):")
    for index, version in enumerate(plan.delete, start=1):
        kind = "composite" if version.view.composite else "non-composite"
        print(f"  {index}. DELETE {version.view.name} version {version.number} "
              f"(ID {version.id}, {kind}, published {version.published_at.isoformat()})")
    if not plan.delete:
        print("  No versions are eligible for deletion.")
    print("\nRetained versions:")
    for version_id, reasons in sorted(plan.keep.items(), key=lambda item: (
        inventory.versions[item[0]].view.name,
        _version_key(inventory.versions[item[0]].number),
    )):
        version = inventory.versions[version_id]
        print(f"  KEEP {version.view.name} version {version.number} "
              f"(ID {version.id}): {'; '.join(reasons)}")
    print(f"\nSelected versions: {len(plan.delete)} to delete, {len(plan.keep)} to keep.")


def execute_plan(hammer: CleanupHammer, inventory: Inventory, plan: CleanupPlan) -> None:
    newly_protected: set[int] = set()
    deleted = 0
    skipped = 0
    for version in plan.delete:
        if version.id in newly_protected:
            print(f"SKIP {version.view.name} version {version.number}: "
                  "needed by a composite retained during this run", flush=True)
            skipped += 1
            continue
        environments = hammer.version_environments(version)
        promoted_to = {name for name in environments if name.casefold() != "library"}
        if promoted_to:
            print(f"SKIP {version.view.name} version {version.number}: now promoted to "
                  + ", ".join(sorted(promoted_to)), flush=True)
            queue = [version.id]
            while queue:
                version_id = queue.pop()
                if version_id in newly_protected:
                    continue
                newly_protected.add(version_id)
                queue.extend(inventory.components.get(version_id, frozenset()))
            skipped += 1
            continue
        print(f"DELETE {version.view.name} version {version.number} (ID {version.id})...",
              flush=True)
        # No --async, --force, environment removal, or host/key reassignment.
        # Katello's deletion checks also guard references added since discovery.
        hammer.delete_version(version)
        deleted += 1
    print(f"\nCompleted: {deleted} version(s) deleted; {skipped} skipped after rechecking.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Remove old Content View versions, keeping recent and promoted versions."
    )
    parser.add_argument("content_views", nargs="*", metavar="CV",
                        help="exact Content View names; comma-separated names are accepted")
    parser.add_argument("--organization", "-o", required=True, help="exact organization name")
    parser.add_argument("--from-file", metavar="FILE", help="read one Content View name per line")
    parser.add_argument("--all", action="store_true", help="clean all views in the organization")
    parser.add_argument("--keep-last", type=_positive_int, default=2,
                        help="minimum number of latest versions to retain per view (default: 2)")
    parser.add_argument("--keep-days", type=_positive_int, default=120,
                        help="also retain versions published within this many days (default: 120)")
    parser.add_argument("--dry-run", action="store_true", help="show the plan without deleting")
    parser.add_argument("--hammer", default="hammer", help="Hammer executable (default: hammer)")
    parser.add_argument("--page-size", type=_positive_int, default=100,
                        help="numeric Hammer page size (default: 100)")
    parser.add_argument("--verbose", "-v", action="store_true")
    return parser


def run(args: argparse.Namespace) -> None:
    requested = parse_requested(args.content_views, args.from_file)
    if args.all and (requested or args.from_file):
        raise PublishError("Use either --all or explicit Content View names/--from-file")
    if not args.all and not requested:
        raise PublishError("Specify Content View names, --from-file, or --all")
    if shutil.which(args.hammer) is None:
        raise PublishError(f"Hammer executable not found: {args.hammer}")
    hammer = CleanupHammer(args.hammer, args.organization, args.page_size, args.verbose)
    print(f"Discovering Content Views in organization {args.organization!r}...", flush=True)
    views = hammer.list_content_views()
    if not views:
        raise PublishError("The organization has no Content Views visible to this user")
    by_name = {view.name: view for view in views}
    missing = [name for name in requested if name not in by_name]
    if missing:
        raise PublishError("Content View(s) not found: " + ", ".join(missing))
    selected = {view.id for view in views} if args.all else {by_name[name].id for name in requested}
    inventory = discover_inventory(hammer, views, selected)
    plan = build_cleanup_plan(
        inventory, selected, args.keep_last, args.keep_days, datetime.now(timezone.utc)
    )
    print_plan(plan, inventory)
    if args.dry_run:
        print("\nDry run completed; no changes were made.")
        return
    execute_plan(hammer, inventory, plan)


def main() -> int:
    try:
        run(build_parser().parse_args())
    except (PublishError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted by user.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
