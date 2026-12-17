import importlib.util
import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, call, patch


TOOLKIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLKIT))
SPEC = importlib.util.spec_from_file_location(
    "cleanup_content_view_versions", TOOLKIT / "cleanup_content_view_versions.py"
)
module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)

NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
SINGLE = module.ContentView(1, "Base", False)
COMPOSITE = module.ContentView(10, "Composite", True)
OTHER = module.ContentView(11, "Other composite", True)


def version(version_id, number, view=SINGLE, days=180, environments=()):
    return module.CleanupVersion(
        view, version_id, number,
        NOW - timedelta(days=days) if days is not None else None,
        frozenset(environments),
    )


def inventory(versions, components=None, configured=()):
    return module.Inventory(
        {item.id: item for item in versions}, components or {}, set(configured)
    )


class RetentionTests(unittest.TestCase):
    def plan(self, data, selected=None, **options):
        return module.build_cleanup_plan(
            data, selected if selected is not None else {1, 10, 11},
            options.get("keep_last", 2), options.get("keep_days", 120), NOW,
        )

    def test_retention_is_union_of_count_and_age(self):
        data = inventory([
            version(1, "1.0"), version(2, "2.0", days=100),
            version(3, "3.0"), version(4, "4.0"),
        ])
        plan = self.plan(data)
        self.assertEqual([item.id for item in plan.delete], [1])
        self.assertEqual(set(plan.keep), {2, 3, 4})

    def test_age_boundary_is_retained_and_just_older_is_eligible(self):
        boundary = version(1, "1.0", days=120)
        older = module.CleanupVersion(
            SINGLE, 2, "2.0", boundary.published_at - timedelta(seconds=1), frozenset()
        )
        plan = self.plan(inventory([boundary, older, version(3, "3.0"), version(4, "4.0")]))
        self.assertEqual([item.id for item in plan.delete], [2])

    def test_count_is_per_view_and_uses_numeric_major_and_minor_order(self):
        data = inventory([
            version(1, "9.0"), version(2, "10.2"), version(3, "10.10"),
            version(100, "1.0", COMPOSITE), version(101, "2.0", COMPOSITE),
        ])
        plan = self.plan(data)
        self.assertEqual([item.id for item in plan.delete], [1])
        self.assertEqual(set(plan.keep), {2, 3, 100, 101})

    def test_every_promoted_version_survives_regardless_of_age(self):
        data = inventory([
            version(1, "1.0", environments=("Library", "Dev")),
            version(2, "2.0", environments=("Production",)),
            version(3, "3.0", environments=("Library",)),
            version(4, "4.0"), version(5, "5.0"),
        ])
        plan = self.plan(data)
        self.assertEqual([item.id for item in plan.delete], [3])
        self.assertIn("promoted to Dev", plan.keep[1])
        self.assertIn("promoted to Production", plan.keep[2])

    def test_unknown_publication_date_is_kept(self):
        plan = self.plan(inventory([
            version(1, "1.0", days=None), version(2, "2.0"), version(3, "3.0"),
        ]))
        self.assertFalse(plan.delete)
        self.assertIn("publication date unavailable", plan.keep[1])

    def test_custom_retention(self):
        data = inventory([
            version(1, "1.0", days=100), version(2, "2.0", days=40),
            version(3, "3.0", days=10),
        ])
        self.assertEqual(
            [item.id for item in self.plan(data, keep_last=1, keep_days=30).delete], [1, 2]
        )

    def test_configured_component_is_kept_even_without_published_composites(self):
        data = inventory([
            version(1, "1.0"), version(2, "2.0"), version(3, "3.0"),
        ], configured={1})
        self.assertFalse(self.plan(data).delete)

    def test_retained_composite_protects_its_historical_component(self):
        data = inventory([
            version(1, "1.0"), version(2, "2.0"), version(3, "3.0"),
            version(101, "1.0", COMPOSITE, environments=("Prod",)),
            version(102, "2.0", COMPOSITE), version(103, "3.0", COMPOSITE),
        ], {101: frozenset({1}), 102: frozenset({2}), 103: frozenset({3})})
        plan = self.plan(data)
        self.assertFalse(plan.delete)
        self.assertIn("retained composite Composite version 1.0", plan.keep[1][0])

    def test_unselected_composite_protects_shared_component(self):
        data = inventory([
            version(1, "1.0"), version(2, "2.0"), version(3, "3.0"),
            version(111, "1.0", OTHER), version(112, "2.0", OTHER),
            version(113, "3.0", OTHER),
        ], {111: frozenset({1})})
        plan = self.plan(data, selected={1})
        self.assertFalse(plan.delete)
        self.assertEqual(set(plan.keep), {1, 2, 3})

    def test_retention_propagates_through_multiple_composite_levels(self):
        data = inventory([
            version(1, "1.0"), version(2, "2.0"), version(3, "3.0"),
            version(101, "1.0", COMPOSITE), version(102, "2.0", COMPOSITE),
            version(103, "3.0", COMPOSITE), version(111, "1.0", OTHER),
        ], {111: frozenset({101}), 101: frozenset({1})})
        self.assertFalse(self.plan(data).delete)

    def test_composites_are_deleted_before_any_single_view(self):
        data = inventory([
            version(1, "1.0"), version(2, "2.0"), version(3, "3.0"),
            version(101, "1.0", COMPOSITE), version(102, "2.0", COMPOSITE),
            version(103, "3.0", COMPOSITE),
        ], {101: frozenset({1}), 102: frozenset({2}), 103: frozenset({3})})
        self.assertEqual([item.id for item in self.plan(data).delete], [101, 1])

    def test_version_dependency_order_overrides_alphabetical_order(self):
        data = inventory([
            version(1, "1.0"), version(101, "1.0", COMPOSITE),
            version(111, "1.0", OTHER),
        ], {111: frozenset({101}), 101: frozenset({1})})
        plan = self.plan(data, keep_last=0)
        self.assertEqual([item.id for item in plan.delete], [111, 101, 1])

    def test_cycle_aborts_before_any_deletion(self):
        data = inventory([
            version(101, "1.0", COMPOSITE), version(111, "1.0", OTHER),
        ], {101: frozenset({111}), 111: frozenset({101})})
        with self.assertRaisesRegex(module.PublishError, "Dependency cycle"):
            self.plan(data, keep_last=0)


class HammerContractTests(unittest.TestCase):
    def setUp(self):
        self.hammer = module.CleanupHammer("hammer", "ACME", 2)

    def test_view_discovery_excludes_default_and_parses_composite_flag(self):
        self.hammer.json = Mock(return_value=[
            {"Content View ID": 10, "Name": "Composite", "Composite": "yes"},
        ])
        self.assertEqual(self.hammer.list_content_views(), [COMPOSITE])
        self.assertEqual(self.hammer.json.call_args.args, (
            "content-view", "list", "--organization", "ACME", "--nondefault", "true",
            "--page", "1", "--per-page", "2",
        ))

    def test_unknown_composite_flag_fails_closed(self):
        self.hammer.json = Mock(return_value=[
            {"Content View ID": 10, "Name": "Composite", "Composite": "unknown"},
        ])
        with self.assertRaisesRegex(module.PublishError, "Invalid Hammer boolean"):
            self.hammer.list_content_views()

    def test_dates_from_view_info_are_joined_to_paginated_versions(self):
        self.hammer.json = Mock(side_effect=[
            [{"Id": 1, "Version": "1.0", "Lifecycle Environments": []},
             {"Id": 2, "Version": "2.0", "Lifecycle Environments": ["Library", "Prod"]}],
            [{"Id": 3, "Version": "3.0", "Lifecycle Environments": []}],
        ])
        versions = self.hammer.cleanup_versions(SINGLE, {"Versions": [
            {"Id": 1, "Version": "1.0", "Published": "2026-01-01 12:00:00 UTC"},
            {"Id": 2, "Version": "2.0", "Published": "2026-02-01T12:00:00Z"},
        ]})
        self.assertEqual(versions[0].published_at, datetime(2026, 1, 1, 12, tzinfo=timezone.utc))
        self.assertEqual(versions[1].promoted_to, frozenset({"Prod"}))
        self.assertIsNone(versions[2].published_at)
        self.assertEqual(self.hammer.json.call_args.args[-4:], ("--page", "2", "--per-page", "2"))

    def test_numbered_versions_collection_provides_publication_dates(self):
        self.hammer.json = Mock(return_value=[
            {"Id": 1, "Version": "1.0", "Lifecycle Environments": []},
        ])
        versions = self.hammer.cleanup_versions(SINGLE, {"Versions": {
            "1": {"Id": 1, "Version": "1.0", "Published": "2026-01-01 12:00:00 UTC"},
        }})
        self.assertEqual(versions[0].published_at, datetime(2026, 1, 1, 12, tzinfo=timezone.utc))

    def test_empty_numbered_versions_collection_is_supported(self):
        self.hammer.json = Mock(return_value=[])
        self.assertEqual(self.hammer.cleanup_versions(SINGLE, {"Versions": {}}), [])

    def test_historical_components_use_composite_version_filter_and_pagination(self):
        self.hammer.json = Mock(side_effect=[[{"Id": 1}, {"Id": 2}], [{"Id": 3}]])
        self.assertEqual(self.hammer.published_components(101), frozenset({1, 2, 3}))
        self.assertEqual(self.hammer.json.call_args_list[0].args, (
            "content-view", "version", "list", "--composite-version-id", "101",
            "--organization", "ACME", "--page", "1", "--per-page", "2",
        ))

    def test_version_info_nested_environments_detects_promotion(self):
        self.hammer.json = Mock(return_value={
            "Id": 1, "Version": "1.0", "Content View ID": 1,
            "Lifecycle Environments": [{"Id": 1, "Name": "Library"}, {"Id": 2, "Name": "QA"}],
        })
        self.assertEqual(self.hammer.version_environments(version(1, "1.0")), {"Library", "QA"})

    def test_version_info_numbered_environments_detects_promotion(self):
        self.hammer.json = Mock(return_value={
            "Id": 1, "Version": "1.0", "Content View ID": 1,
            "Lifecycle Environments": {
                "1": {"Id": 1, "Name": "Library"}, "2": {"Id": 2, "Name": "QA"},
            },
        })
        self.assertEqual(self.hammer.version_environments(version(1, "1.0")), {"Library", "QA"})

    def test_empty_numbered_environments_collection_is_supported(self):
        self.assertEqual(module._environments({"Lifecycle Environments": {}}), frozenset())

    def test_unexpected_identity_aborts_recheck(self):
        self.hammer.json = Mock(return_value={
            "Id": 1, "Version": "1.0", "Content View ID": 999, "Lifecycle Environments": [],
        })
        with self.assertRaisesRegex(module.PublishError, "Unexpected version info"):
            self.hammer.version_environments(version(1, "1.0"))

    def test_missing_or_malformed_environments_fail_closed(self):
        for row in ({}, {"Lifecycle Environments": None}, {"Lifecycle Environments": "Prod"},
                    {"Lifecycle Environments": [{}]}, {"Lifecycle Environments": [""]},
                    {"Lifecycle Environments": {"1": {}}},
                    {"Lifecycle Environments": {"Name": "Prod"}},
                    {"Lifecycle Environments": {"1": "Prod"}}):
            with self.subTest(row=row), self.assertRaises(module.PublishError):
                module._environments(row)

    def test_malformed_nested_collections_include_context_in_error(self):
        self.hammer.json = Mock(return_value=[])
        for value in (None, {"Name": "wrong shape"}, {"1": "wrong shape"},
                      {"2": {"Id": 1}}, {"01": {"Id": 1}}):
            with self.subTest(value=value), self.assertRaisesRegex(
                module.PublishError, "Versions.*Base"
            ):
                self.hammer.cleanup_versions(SINGLE, {"Versions": value})

    def test_malformed_ids_and_version_numbers_are_rejected(self):
        for value in ("1 (latest)", True, -1, 0, None):
            with self.subTest(value=value), self.assertRaises(module.PublishError):
                module._id(value)
        for value in ("latest", "1.0oops", ""):
            with self.subTest(value=value), self.assertRaises(module.PublishError):
                module._version_key(value)

    def test_delete_waits_and_does_not_remove_environments_or_force(self):
        self.hammer._execute = Mock(return_value="deleted")
        self.hammer.delete_version(version(1, "1.0"))
        self.assertEqual(self.hammer._execute.call_args, call(
            ("content-view", "version", "delete", "--id", "1", "--organization", "ACME"),
            json_output=False,
        ))


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.single = version(1, "1.0")
        self.composite = version(101, "1.0", COMPOSITE)
        self.data = inventory([self.single, self.composite], {101: frozenset({1})})
        self.plan = module.CleanupPlan([self.composite, self.single], {})
        self.hammer = Mock()
        self.hammer.version_environments.return_value = frozenset()

    def execute(self):
        with redirect_stdout(io.StringIO()):
            module.execute_plan(self.hammer, self.data, self.plan)

    def test_every_deletion_is_rechecked_and_completed_before_the_next(self):
        self.execute()
        self.assertEqual(self.hammer.mock_calls, [
            call.version_environments(self.composite), call.delete_version(self.composite),
            call.version_environments(self.single), call.delete_version(self.single),
        ])

    def test_newly_promoted_composite_and_its_components_are_skipped(self):
        self.hammer.version_environments.return_value = frozenset({"Prod"})
        self.execute()
        self.hammer.delete_version.assert_not_called()
        self.hammer.version_environments.assert_called_once_with(self.composite)

    def test_newly_promoted_single_is_skipped(self):
        self.hammer.version_environments.side_effect = [frozenset(), frozenset({"Dev"})]
        self.execute()
        self.hammer.delete_version.assert_called_once_with(self.composite)

    def test_failed_composite_deletion_stops_before_components(self):
        self.hammer.delete_version.side_effect = module.PublishError("task failed")
        with self.assertRaisesRegex(module.PublishError, "task failed"):
            self.execute()
        self.hammer.version_environments.assert_called_once_with(self.composite)
        self.hammer.delete_version.assert_called_once_with(self.composite)

    def test_failed_recheck_does_not_delete(self):
        self.hammer.version_environments.side_effect = module.PublishError("unknown environments")
        with self.assertRaises(module.PublishError):
            self.execute()
        self.hammer.delete_version.assert_not_called()


class DiscoveryAndCliTests(unittest.TestCase):
    def setUp(self):
        self.hammer = Mock()
        self.hammer.list_content_views.return_value = [SINGLE, COMPOSITE, OTHER]
        self.hammer.content_view_info.side_effect = lambda view: {
            "Versions": [], "Components": [{"Id": 1}] if view.composite else [],
        }
        self.hammer.cleanup_versions.side_effect = lambda view, info: [
            version(view.id * 100 + 1, "1.0", view),
            version(view.id * 100 + 2, "2.0", view),
            version(view.id * 100 + 3, "3.0", view),
        ]
        self.hammer.published_components.return_value = frozenset()

    def test_discovery_reads_unselected_composites_and_configured_version_ids(self):
        data = module.discover_inventory(self.hammer, [SINGLE, COMPOSITE, OTHER], {1})
        self.assertEqual(len(data.versions), 9)
        self.assertEqual(len(data.components), 6)
        self.assertEqual(data.configured_versions, {1})
        self.assertEqual(self.hammer.published_components.call_count, 6)

    def test_numbered_components_collection_protects_configured_versions(self):
        self.hammer.content_view_info.side_effect = None
        self.hammer.content_view_info.return_value = {
            "Components": {"1": {"Id": 101}, "2": {"Id": 102}},
        }
        data = module.discover_inventory(self.hammer, [COMPOSITE], {10})
        self.assertEqual(data.configured_versions, {101, 102})

    def test_composite_without_published_component_is_supported(self):
        self.hammer.content_view_info.side_effect = None
        self.hammer.content_view_info.return_value = {
            "Components": [{"Id": None, "Not yet published": True}],
        }
        data = module.discover_inventory(self.hammer, [COMPOSITE], {10})
        self.assertFalse(data.configured_versions)

    def test_missing_configured_component_id_fails_closed(self):
        self.hammer.content_view_info.side_effect = None
        for component in ({}, {"Id": None, "Not yet published": False}):
            with self.subTest(component=component):
                self.hammer.content_view_info.return_value = {"Components": [component]}
                with self.assertRaises(module.PublishError):
                    module.discover_inventory(self.hammer, [COMPOSITE], {10})

    def run_cli(self, arguments):
        args = module.build_parser().parse_args(["-o", "ACME", *arguments])
        with patch.object(module, "CleanupHammer", return_value=self.hammer), patch.object(
            module.shutil, "which", return_value="/usr/bin/hammer"
        ), patch.object(module, "datetime") as clock, redirect_stdout(io.StringIO()):
            clock.now.return_value = NOW
            module.run(args)

    def test_dry_run_discovers_but_never_mutates(self):
        self.run_cli(["--dry-run", "Base"])
        self.hammer.delete_version.assert_not_called()
        self.hammer.version_environments.assert_not_called()

    def test_named_selection_does_not_delete_other_views(self):
        self.hammer.version_environments.return_value = frozenset()
        self.run_cli(["Base"])
        self.assertEqual([args[0].view.id for args, kwargs in self.hammer.delete_version.call_args_list], [1])

    def test_all_cleans_every_selected_view_composites_first(self):
        self.hammer.version_environments.return_value = frozenset()
        self.run_cli(["--all"])
        self.assertEqual([args[0].view.id for args, kwargs in self.hammer.delete_version.call_args_list], [10, 11, 1])

    def test_selection_is_required_and_all_cannot_be_combined_with_names(self):
        for arguments in ([], ["--all", "Base"], ["Missing"]):
            with self.subTest(arguments=arguments), self.assertRaises(module.PublishError):
                self.run_cli(arguments)
        self.hammer.delete_version.assert_not_called()

    def test_retention_options_validate_positive_integers(self):
        parser = module.build_parser()
        for option in ("--keep-last", "--keep-days", "--page-size"):
            for value in ("0", "-1", "nan", "2.5"):
                with self.subTest(option=option, value=value), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        parser.parse_args(["-o", "ACME", option, value, "Base"])


class CommandIntegrationTests(unittest.TestCase):
    def test_cli_with_real_hammer_transport_parsing_and_dependency_discovery(self):
        for dry_run, numbered in ((True, False), (False, False), (True, True), (False, True)):
            with self.subTest(dry_run=dry_run, numbered=numbered):
                deleted = []

                def collection(rows):
                    return {str(index): row for index, row in enumerate(rows, start=1)} if numbered else rows

                def fake_hammer(command, **kwargs):
                    json_output = command[1:3] == ["--output", "json"]
                    arguments = command[3:] if json_output else command[1:]
                    if arguments[:2] == ["content-view", "list"]:
                        payload = [{"Content View ID": view.id, "Name": view.name,
                                    "Composite": view.composite} for view in (SINGLE, COMPOSITE)]
                    elif arguments[:2] == ["content-view", "info"]:
                        view_id = int(arguments[arguments.index("--id") + 1])
                        payload = {"Id": view_id, "Versions": collection([
                            {"Id": view_id * 100 + offset, "Version": f"{offset}.0",
                             "Published": "2026-01-01 12:00:00 UTC"} for offset in (1, 2, 3)
                        ])}
                        if view_id == COMPOSITE.id:
                            payload["Components"] = collection([{"Id": 103}])
                    elif arguments[:3] == ["content-view", "version", "list"]:
                        if "--composite-version-id" in arguments:
                            parent = int(arguments[arguments.index("--composite-version-id") + 1])
                            payload = [{"Id": parent - 900}]
                        else:
                            view_id = int(arguments[arguments.index("--content-view-id") + 1])
                            payload = [{"Id": view_id * 100 + offset, "Version": f"{offset}.0",
                                        "Lifecycle Environments": ["Library"] if offset == 3 else []}
                                       for offset in (1, 2, 3)]
                    elif arguments[:3] == ["content-view", "version", "info"]:
                        version_id = int(arguments[arguments.index("--id") + 1])
                        payload = {"Id": version_id, "Version": "1.0",
                                   "Content View ID": version_id // 100,
                                   "Lifecycle Environments": collection([])}
                    elif arguments[:3] == ["content-view", "version", "delete"]:
                        deleted.append(int(arguments[arguments.index("--id") + 1]))
                        return Mock(returncode=0, stdout="Task completed", stderr="")
                    else:
                        self.fail(f"Unexpected Hammer command: {command}")
                    return Mock(returncode=0, stdout=json.dumps(payload), stderr="")

                arguments = ["-o", "ACME", "--all"] + (["--dry-run"] if dry_run else [])
                with patch.object(module, "datetime") as clock, patch.object(
                    module.shutil, "which", return_value="/usr/bin/hammer"
                ), patch("publish_content_views.subprocess.run", side_effect=fake_hammer), redirect_stdout(io.StringIO()):
                    clock.now.return_value = NOW
                    module.run(module.build_parser().parse_args(arguments))
                self.assertEqual(deleted, [] if dry_run else [1001, 101])


if __name__ == "__main__":
    unittest.main()
