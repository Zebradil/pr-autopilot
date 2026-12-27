"""Verdict tests: the lookup that decides whether a bot pull request merges."""

import contextlib
import dataclasses
import io
import json
import os
import re
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pr_autopilot import (  # noqa: E402
    IGNORE, PLAN_CHECK, Facts, GhError, Label, Operator, Policy, PolicyMissing, Result, Upgrade, decide,
    facts_from_json, list_bot_prs, main, parse_plan, parse_state_comment,
    parse_upgrades, report, resolve_policy, run_agent, sweep_repo, table, worst,
)

# Keeps the developer's own operator file out of every main() call below.
os.environ["PR_AUTOPILOT_CONFIG"] = os.path.join(tempfile.gettempdir(), "pr-autopilot-tests-absent.toml")

POLICY = Policy(table={"patch": "merge", "minor": "merge", "digest": "merge",
                       "lockfile": "merge", "major": "escalate"})


def pr(**kw) -> Facts:
    base = dict(
        repo="o/r", number=1, title="chore(deps): update x", author="renovate[bot]",
        url="", head_ref="renovate/x", head_repo="o/r", head_sha="new", branch_sha="new",
        state="OPEN", is_draft=False,
        mergeable="MERGEABLE", merge_state="CLEAN", labels=frozenset(),
        upgrades=(Upgrade("x", "patch", "1.0.0", "1.0.1"),),
        checks_failing=(), checks_pending=(), checks_total=3, state_comment={},
    )
    return Facts(**{**base, **kw})


class TestDecide(unittest.TestCase):
    def verdict(self, facts, policy=POLICY):
        return decide(facts, policy)[0]

    def test_green_patch_merges(self):
        self.assertEqual(self.verdict(pr()), "merge")

    def test_major_escalates_even_when_green(self):
        self.assertEqual(self.verdict(pr(upgrades=(Upgrade("x", "major", "1", "2"),))), "escalate")

    def test_group_takes_the_most_conservative_member(self):
        group = pr(upgrades=(Upgrade("a", "patch"), Upgrade("b", "major"), Upgrade("c", "minor")))
        self.assertEqual(self.verdict(group), "escalate")

    def test_unknown_class_is_not_mergeable(self):
        self.assertEqual(self.verdict(pr(upgrades=(Upgrade("x", "unknown"),))), "escalate")

    def test_no_upgrades_parsed_is_unknown(self):
        self.assertEqual(self.verdict(pr(upgrades=())), "escalate")

    def test_failing_checks_route_to_repair(self):
        self.assertEqual(self.verdict(pr(checks_failing=("build",))), "repair")

    def test_failing_checks_on_a_major_still_escalate(self):
        facts = pr(upgrades=(Upgrade("x", "major"),), checks_failing=("build",))
        self.assertEqual(self.verdict(facts), "escalate")

    def test_pending_checks_wait(self):
        self.assertEqual(self.verdict(pr(checks_pending=("build",))), "wait")

    def test_conflicting_routes_to_repair(self):
        self.assertEqual(self.verdict(pr(mergeable="CONFLICTING")), "repair")

    def test_unknown_mergeability_waits(self):
        self.assertEqual(self.verdict(pr(mergeable="UNKNOWN")), "wait")

    def test_hold_label_wins_over_everything(self):
        self.assertEqual(self.verdict(pr(labels=frozenset({Label.HOLD}))), "hold")

    def test_disabled_policy_holds(self):
        self.assertEqual(self.verdict(pr(), Policy(enabled=False)), "hold")

    def test_escalated_pr_is_left_alone(self):
        facts = pr(labels=frozenset({Label.ESCALATED}), checks_failing=("build",))
        self.assertEqual(decide(facts, POLICY), ("escalate", "already escalated, waiting for a human"))

    def test_escalated_pr_with_a_new_head_is_decided_again(self):
        def escalated(head="old", **kw):
            return pr(labels=frozenset({Label.ESCALATED, *kw.pop("labels", ())}),
                      state_comment={"escalated_head": head, **kw.pop("state", {})}, **kw)
        self.assertEqual(self.verdict(escalated(head="new")), "escalate")
        self.assertEqual(self.verdict(escalated()), "merge")
        self.assertEqual(self.verdict(escalated(checks_failing=("b",))), "repair")
        self.assertEqual(self.verdict(escalated(upgrades=(Upgrade("x", "major"),))), "escalate")
        self.assertEqual(self.verdict(escalated(labels=(Label.HOLD,))), "hold")
        # None: an agent ran and its last push could not be read.
        self.assertEqual(self.verdict(escalated(head=None)), "escalate")

    def test_escalation_without_a_recorded_head(self):
        def verdict(state):
            return self.verdict(pr(labels=frozenset({Label.ESCALATED}), state_comment=state))
        self.assertEqual(verdict({"note": "Needs a human: conflicting"}), "merge")
        self.assertEqual(verdict({"note": "Needs a human: major", "attempts": 1}), "escalate")
        self.assertEqual(verdict({}), "escalate")

    def test_update_does_not_buy_repairs_past_the_cap(self):
        state = {"attempts": 2, "escalated_head": "old"}
        for labels in (frozenset({Label.ESCALATED}), frozenset()):
            with self.subTest(labels=labels):
                capped = dict(labels=labels, state_comment=state)
                self.assertEqual(self.verdict(pr(**capped)), "merge")
                self.assertEqual(self.verdict(pr(**capped, checks_failing=("b",))), "escalate")
                self.assertEqual(self.verdict(pr(**capped, mergeable="CONFLICTING")), "escalate")
        self.assertEqual(self.verdict(pr(state_comment={"attempts": 2, "escalated_head": None})), "escalate")

    def test_human_clearance_merges_a_major(self):
        facts = pr(upgrades=(Upgrade("x", "major"),), labels=frozenset({Label.REVIEWED_OK}), cleared=True)
        self.assertEqual(self.verdict(facts), "merge")

    def test_human_clearance_does_not_merge_a_red_pr(self):
        facts = pr(labels=frozenset({Label.REVIEWED_OK}), cleared=True, checks_failing=("build",))
        self.assertEqual(self.verdict(facts), "repair")

    def test_attempt_cap_escalates(self):
        self.assertEqual(self.verdict(pr(state_comment={"attempts": 2}, checks_failing=("b",))), "escalate")

    def test_live_lease_makes_a_second_sweep_wait(self):
        soon = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        self.assertEqual(self.verdict(pr(state_comment={"lease_until": soon}, checks_failing=("b",))), "wait")

    def test_expired_lease_is_ignored(self):
        past = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        self.assertEqual(self.verdict(pr(state_comment={"lease_until": past}, checks_failing=("b",))), "repair")

    def test_plan_with_changes_escalates_a_green_pr(self):
        facts = pr(plan_check=True, plan="24 projects, 13 with changes, 11 with no changes, 0 failed")
        verdict, reason = decide(facts, POLICY)
        self.assertEqual(verdict, "escalate")
        self.assertIn("13 with changes", reason)

    def test_empty_plan_merges(self):
        facts = pr(plan_check=True, plan="2 projects, 0 with changes, 2 with no changes, 0 failed")
        self.assertEqual(self.verdict(facts), "merge")

    def test_plan_without_a_summary_escalates(self):
        self.assertEqual(self.verdict(pr(plan_check=True, plan="")), "escalate")

    def test_plan_check_without_a_plan_comment_escalates(self):
        verdict, reason = decide(pr(plan_check=True), POLICY)
        self.assertEqual(verdict, "escalate")
        self.assertIn("no Atlantis plan comment", reason)

    def test_plan_check_with_no_projects_does_not_gate(self):
        rollup = [{"context": PLAN_CHECK, "state": "SUCCESS",
                   "description": "0/0 projects planned successfully."}]
        facts = facts_from_json("o/r", {"number": 1, "statusCheckRollup": rollup})
        self.assertFalse(facts.plan_check)
        rollup[0]["description"] = "2/2 projects planned successfully."
        self.assertTrue(facts_from_json("o/r", {"number": 1, "statusCheckRollup": rollup}).plan_check)

    def test_plan_comment_is_ignored_without_the_plan_check(self):
        self.assertEqual(self.verdict(pr(plan="1 project, 1 with changes, 0 with no changes, 0 failed")), "merge")

    def test_human_clearance_overrides_a_non_empty_plan(self):
        facts = pr(labels=frozenset({Label.REVIEWED_OK}), cleared=True, plan_check=True,
                   plan="1 project, 1 with changes, 0 with no changes, 0 failed")
        self.assertEqual(self.verdict(facts), "merge")

    def test_human_pr_is_ignored(self):
        self.assertEqual(self.verdict(pr(author="Zebradil")), IGNORE)

    def test_pult_is_a_default_bot(self):
        facts = pr(author="app/zebradil-pult-dep", head_ref="pult/group/actions/non-major")
        self.assertEqual(self.verdict(facts), "merge")
        self.assertEqual(self.verdict(dataclasses.replace(facts, author="zebradil-pult-dep")), IGNORE)

    def test_a_person_with_the_name_of_an_app_is_ignored(self):
        self.assertEqual(self.verdict(pr(author="app/renovate")), "merge")
        self.assertEqual(self.verdict(pr(author="renovate")), IGNORE)

    def test_branch_entry_admits_only_the_app_and_only_that_branch(self):
        flake = dict(author="app/zebradil", head_ref="automation/flake-update",
                     upgrades=(Upgrade("flake.lock", "lockfile"),))
        self.assertEqual(self.verdict(pr(**flake)), "merge")
        self.assertEqual(self.verdict(pr(**{**flake, "author": "zebradil[bot]"})), "merge")
        self.assertEqual(self.verdict(pr(**{**flake, "author": "Zebradil"})), IGNORE)
        self.assertEqual(self.verdict(pr(**{**flake, "head_ref": "release-please--branches--main"})), IGNORE)
        self.assertEqual(self.verdict(pr(**flake, checks_failing=("b",))), "repair")
        self.assertEqual(self.verdict(pr(**flake, checks_total=0)), "escalate")

    def test_listing_applies_the_same_allowlist(self):
        prs = [{"number": n, "author": {"login": login}, "headRefName": ref} for n, login, ref in (
            (1, "app/renovate", "renovate/x"),
            (2, "app/zebradil", "automation/flake-update"),
            (3, "app/zebradil", "release-please--branches--main"),
            (4, "Zebradil", "automation/flake-update"))]
        with mock.patch("pr_autopilot.gh_json", return_value=prs):
            self.assertEqual(list_bot_prs("o/r", POLICY), [1, 2])

    def test_closed_pr_is_ignored(self):
        self.assertEqual(self.verdict(pr(state="CLOSED")), IGNORE)

    def test_draft_waits(self):
        self.assertEqual(self.verdict(pr(is_draft=True)), "wait")

    def test_missing_class_in_table_defaults_to_escalate(self):
        self.assertEqual(self.verdict(pr(), Policy(table={"minor": "merge"})), "escalate")


class TestNoChecks(unittest.TestCase):
    def test_a_pr_with_no_checks_is_not_green(self):
        self.assertEqual(decide(pr(checks_total=0), POLICY), ("escalate", "no checks ran"))

    def test_repository_can_opt_in_to_merging_without_checks(self):
        policy = Policy(table=POLICY.table, allow_without_checks=True)
        self.assertEqual(decide(pr(checks_total=0), policy)[0], "merge")


class TestOrdering(unittest.TestCase):
    def test_worst_picks_the_conservative_one(self):
        self.assertEqual(worst("merge", "escalate"), "escalate")
        self.assertEqual(worst("wait", "merge"), "wait")
        self.assertEqual(worst("escalate", "hold"), "hold")

    def test_agent_can_never_loosen(self):
        for agent_says in ("merge", "gate", "wait", "repair", "escalate", "hold"):
            self.assertEqual(worst("escalate", agent_says), max(("escalate", agent_says),
                             key=["merge", "gate", "wait", "repair", "escalate", "hold"].index))


class TestParseUpgrades(unittest.TestCase):
    """The diff is the fallback of last resort: only when the body names no upgrade."""

    def test_lock_file_only_diff_is_lockfile(self):
        got = parse_upgrades("Automated `nix flake update` run.", ("flake.lock",))
        self.assertEqual([(u.name, u.update_class) for u in got], [("flake.lock", "lockfile")])

    def test_lock_file_in_subdirectory_counts(self):
        self.assertEqual(parse_upgrades("", ("web/package-lock.json", "api/Cargo.lock"))[0].update_class, "lockfile")

    def test_any_other_file_keeps_unknown(self):
        self.assertEqual(parse_upgrades("", ("flake.lock", "flake.nix")), [])
        self.assertEqual(parse_upgrades("", ()), [])

    def test_body_wins_over_diff(self):
        body = "| Package | Update | Change |\n|---|---|---|\n| x | major | `1.0.0` -> `2.0.0` |\n"
        self.assertEqual(parse_upgrades(body, ("flake.lock",))[0].update_class, "major")


class TestPolicyFile(unittest.TestCase):
    def test_rejects_document_without_policy_table(self):
        with self.assertRaisesRegex(ValueError, "operator file"):
            Policy.from_toml(OPERATOR_TOML)

    def test_rejects_unknown_verdict(self):
        with self.assertRaises(ValueError):
            Policy.from_toml(b'[policy]\npatch = "yolo"\n')

    def test_rejects_unknown_class(self):
        with self.assertRaises(ValueError):
            Policy.from_toml(b'[policy]\npacth = "merge"\n')

    def test_reads_limits_and_strategy(self):
        p = Policy.from_toml(b'[policy]\npatch="merge"\n[limits]\nmax_merges=2\n[repair]\nstrategy="side-pr"\n')
        self.assertEqual((p.max_merges, p.repair_strategy, p.for_class("patch")), (2, "side-pr", "merge"))


class TestManagerOverrides(unittest.TestCase):
    POLICY = Policy.from_toml(b'[policy]\npatch = "merge"\nmajor = "escalate"\n'
                              b'[policy.github-actions]\nmajor = "merge"\n')

    def test_override_wins_for_its_manager_only(self):
        actions = pr(upgrades=(Upgrade("actions/checkout", "major", "v5", "v7", "github-actions"),))
        self.assertEqual(decide(actions, self.POLICY), ("merge", "policy: github-actions major"))
        npm = pr(upgrades=(Upgrade("react", "major", "18", "19", "npm"),))
        self.assertEqual(decide(npm, self.POLICY), ("escalate", "policy: major"))

    def test_class_absent_from_override_falls_back(self):
        self.assertEqual(self.POLICY.for_class("patch", "github-actions"), "merge")

    def test_rejects_bad_override(self):
        with self.assertRaises(ValueError):
            Policy.from_toml(b'[policy]\n[policy.npm]\nmajor = "yolo"\n')
        with self.assertRaises(ValueError):
            Policy.from_toml(b'[policy]\n[policy.npm]\nallow_without_checks = true\n')

    def test_manager_from_marker_and_dependabot_branch(self):
        marker = ('<!-- pr-autopilot:upgrades [{"depName":"a","updateType":"major","currentValue":"v1",'
                  '"newValue":"v2","manager":"github-actions"}] -->')
        self.assertEqual(parse_upgrades(marker)[0].manager, "github-actions")
        facts = facts_from_json("o/r", {"number": 1, "headRefName": "dependabot/github_actions/a-2",
                                        "body": "Bumps [a](u) from 1.0.0 to 2.0.0."})
        self.assertEqual(facts.upgrades[0].manager, "github_actions")


OPERATOR_TOML = b"""
bots = ["acme-renovate"]
atlantis = ["acme-atlantis"]
[presets.infra.policy]
patch = "merge"
major = "escalate"
[presets.strict.policy]
patch = "escalate"
[repos."o/preset"]
preset = "infra"
[repos."o/tuned"]
policy = "tuned.toml"
[repos."o/inrepo"]
"""


class TestOperatorFile(unittest.TestCase):
    """Presets and per-repo entries let a repository be swept before it carries a policy file."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "config.toml")
        with open(self.path, "wb") as fh:
            fh.write(OPERATOR_TOML)
        with open(os.path.join(self.dir.name, "tuned.toml"), "wb") as fh:
            fh.write(b'bots = ["own-bot"]\natlantis = ["own-atlantis"]\n[policy]\nminor = "merge"\n')
        self.op = Operator.load(self.path)

    def tearDown(self):
        self.dir.cleanup()

    def test_preset_inherits_operator_bots(self):
        p = self.op.preset("infra")
        self.assertEqual((p.bots, p.for_class("patch"), p.for_class("minor")),
                         (("acme-renovate",), "merge", "escalate"))

    def test_unknown_preset_names_the_known_ones(self):
        with self.assertRaisesRegex(ValueError, "infra.*strict"):
            self.op.preset("nope")

    def test_repo_entries_resolve_without_github(self):
        with mock.patch("pr_autopilot.gh_json", side_effect=AssertionError("no IO expected")):
            self.assertEqual(resolve_policy("o/preset", self.op, None, None).for_class("patch"), "merge")
            tuned = resolve_policy("o/tuned", self.op, None, None)
        self.assertEqual((tuned.bots, tuned.atlantis, tuned.for_class("minor")),
                         (("own-bot",), ("own-atlantis",), "merge"))
        self.assertEqual(resolve_policy("o/preset", self.op, None, None).atlantis, ("acme-atlantis",))

    def test_cli_preset_beats_repo_entry_and_bare_entry_reads_repo(self):
        self.assertEqual(resolve_policy("o/preset", self.op, None, "strict").for_class("patch"), "escalate")
        with mock.patch("pr_autopilot.fetch_policy", return_value=POLICY) as fetch:
            resolve_policy("o/inrepo", self.op, None, None)
        fetch.assert_called_once_with("o/inrepo", self.op)

    def test_default_preset_covers_only_a_missing_in_repo_file(self):
        missing = mock.patch("pr_autopilot.fetch_policy", side_effect=PolicyMissing("404"))
        with missing, self.assertRaises(PolicyMissing):
            resolve_policy("o/other", self.op, None, None)
        op = dataclasses.replace(self.op, default="infra")
        with missing, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(resolve_policy("o/other", op, None, None).for_class("patch"), "merge")
        self.assertIn("default preset 'infra'", err.getvalue())
        with mock.patch("pr_autopilot.fetch_policy", return_value=POLICY):
            self.assertIs(resolve_policy("o/other", op, None, None), POLICY)

    def test_unknown_default_preset_is_rejected(self):
        with open(self.path, "wb") as fh:
            fh.write(b'default = "nope"\n' + OPERATOR_TOML)
        with self.assertRaisesRegex(ValueError, "default.*nope"):
            Operator.load(self.path)

    def test_onboarding_prompt_names_the_operators_octo_sts_and_app(self):
        def prompt():
            with mock.patch.dict(os.environ, {"PR_AUTOPILOT_CONFIG": self.path}), \
                 contextlib.redirect_stdout(io.StringIO()) as out, \
                 contextlib.redirect_stderr(io.StringIO()):
                main(["onboard"])
            return out.getvalue()

        self.assertNotIn("The operator runs octo-sts", prompt())
        self.assertNotIn("The operator's GitHub App", prompt())
        with open(self.path, "wb") as fh:
            fh.write(b'octo_sts = "sts.example.com"\napp = "acme-pr-autopilot"\n' + OPERATOR_TOML)
        self.assertIn("octo-sts at `sts.example.com`", prompt())
        self.assertIn("https://github.com/apps/acme-pr-autopilot/installations/new", prompt())

    def test_legacy_repo_list(self):
        with open(self.path, "wb") as fh:
            fh.write(b'repos = ["a/b", "c/d"]\n')
        self.assertEqual(list(Operator.load(self.path).repos), ["a/b", "c/d"])

    def test_malformed_repo_entries_are_rejected(self):
        for body in (b'repos = {"a/b" = "infra"}\n',
                     b'[repos."a/b"]\npresets = "infra"\n',
                     b'[repos."a/b"]\npreset = "infra"\npolicy = "x.toml"\n'):
            with self.subTest(body=body):
                with open(self.path, "wb") as fh:
                    fh.write(body)
                with self.assertRaisesRegex(ValueError, "a/b"):
                    Operator.load(self.path)

    def test_fleet_sweeps_every_repo_in_the_env_operator_file(self):
        with mock.patch.dict(os.environ, {"PR_AUTOPILOT_CONFIG": self.path}), \
             mock.patch("pr_autopilot.shutil.which", return_value="/usr/bin/gh"), \
             mock.patch("pr_autopilot.fetch_policy", return_value=POLICY), \
             mock.patch("pr_autopilot.list_bot_prs", return_value=[]), \
             mock.patch("pr_autopilot.sweep_repo", return_value=[]) as sweep, \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["sweep", "--fleet", "--dry-run"]), 0)
        self.assertEqual([c.args[0] for c in sweep.call_args_list], ["o/preset", "o/tuned", "o/inrepo"])

    def test_unknown_cli_preset_fails_before_sweeping(self):
        with mock.patch.dict(os.environ, {"PR_AUTOPILOT_CONFIG": self.path}), \
             mock.patch("pr_autopilot.shutil.which", return_value="/usr/bin/gh"), \
             mock.patch("pr_autopilot.sweep_repo") as sweep, \
             contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["sweep", "--repo", "o/r", "--preset", "nope"]), 1)
        sweep.assert_not_called()
        self.assertIn("infra", err.getvalue())


class TestExitCode(unittest.TestCase):
    """The exit code says whether the sweep ran, not what it decided."""

    def sweep(self, *outcomes: str) -> int:
        results = [Result("o/r", i, "t", "merge", "why", o) for i, o in enumerate(outcomes)]
        with mock.patch("pr_autopilot.shutil.which", return_value="/usr/bin/gh"), \
             mock.patch("pr_autopilot.fetch_policy", return_value=POLICY), \
             mock.patch("pr_autopilot.list_bot_prs", return_value=list(range(len(outcomes)))), \
             mock.patch("pr_autopilot.sweep_repo", return_value=results), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return main(["sweep", "--repo", "o/r"])

    def test_a_lone_unmerged_pr_is_not_a_failed_sweep(self):
        # The regression: keying the exit code off one result's outcome turned a repository
        # with a single pull request waiting on checks into a red scheduled run every night.
        for outcome in ("no action", "would merge", "escalated", "deferred"):
            with self.subTest(outcome=outcome):
                self.assertEqual(self.sweep(outcome), 0)

    def test_merges_and_escalations_alike_exit_zero(self):
        self.assertEqual(self.sweep("merged"), 0)
        self.assertEqual(self.sweep("merged", "escalated"), 0)


class TestBrokenSweep(unittest.TestCase):
    """A sweep that could not run must never read as a sweep that found nothing to do."""

    def run_main(self, **patches) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch("pr_autopilot.shutil.which", return_value="/usr/bin/gh"), \
             contextlib.ExitStack() as stack, \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            for target, kw in patches.items():
                stack.enter_context(mock.patch(f"pr_autopilot.{target}", **kw))
            return main(["sweep", "--repo", "o/r"]), out.getvalue()

    def test_an_unauthenticated_gh_fails_the_sweep(self):
        # The regression: an empty GH_TOKEN made the policy fetch fail, which was filed under
        # "no usable policy; skipping", and the run went green having triaged nothing.
        code, out = self.run_main(
            gh_json=dict(side_effect=GhError("gh: To use GitHub CLI in a GitHub Actions workflow, "
                                             "set the GH_TOKEN environment variable.")))
        self.assertEqual(code, 1)
        self.assertNotIn("no bot pull requests", out)

    def test_a_repository_without_a_policy_is_still_skipped(self):
        code, out = self.run_main(gh_json=dict(side_effect=GhError("gh: Not Found (HTTP 404)")))
        self.assertEqual(code, 0)
        self.assertIn("no bot pull requests", out)

    def test_a_failure_while_listing_pull_requests_fails_the_sweep(self):
        code, _ = self.run_main(fetch_policy=dict(return_value=POLICY),
                                list_bot_prs=dict(side_effect=GhError("HTTP 502")))
        self.assertEqual(code, 1)


class OnboardTest(unittest.TestCase):
    def exec_argv(self, agent: str) -> list[str]:
        with mock.patch("pr_autopilot.os.execvp") as execvp:
            main(["onboard", "--agent", agent])
        return execvp.call_args.args[1]

    def test_prompt_is_appended(self):
        argv = self.exec_argv("claude --model sonnet")
        self.assertEqual(argv[:3], ["claude", "--model", "sonnet"])
        self.assertIn("Onboard the repository in the current directory", argv[3])
        self.assertNotIn("name: pr-autopilot", argv[3])

    def test_no_agent_prints_prompt(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("pr_autopilot.os.execvp") as execvp, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(main(["onboard"]), 0)
        execvp.assert_not_called()
        self.assertIn("## Onboarding a repository", out.getvalue())
        self.assertIn("--agent", err.getvalue())

    def test_prompt_placeholder(self):
        argv = self.exec_argv("opencode --prompt {prompt} --model x")
        self.assertEqual([argv[0], argv[1], argv[3], argv[4]], ["opencode", "--prompt", "--model", "x"])
        self.assertIn("## Onboarding a repository", argv[2])


class TestOutput(unittest.TestCase):
    """Colour is decoration: it must never reach a pipe, NO_COLOR, or the step summary."""

    RESULTS = [Result("o/r", 1, "short", "merge", "green", "merged"),
               Result("o/r", 22, "a longer title", "escalate", "major", "escalated")]

    def render(self, **env) -> tuple[str, str]:
        out = io.StringIO()
        with tempfile.NamedTemporaryFile("r") as summary, \
                mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary.name, **env}, clear=True), \
                contextlib.redirect_stdout(out):
            report(self.RESULTS, as_json=False)
            return out.getvalue(), summary.read()

    def test_plain_when_not_a_terminal(self):
        out, summary = self.render()
        self.assertNotIn("\033", out + summary)

    def test_actions_get_colour_but_not_in_the_summary_and_columns_hold(self):
        out, summary = self.render(GITHUB_ACTIONS="true")
        self.assertIn("\033[32mmerge", out)
        self.assertNotIn("\033", summary)
        self.assertEqual(re.sub(r"\033\[[\d;]*m", "", out), self.render()[0])

    def test_no_color_wins_over_actions(self):
        out, _ = self.render(GITHUB_ACTIONS="true", NO_COLOR="1")
        self.assertNotIn("\033", out)

    def test_cells_wrap_to_the_terminal_and_keep_one_check_per_line(self):
        checks = ("validate (harvester-arm-eu-dus1, harvester/terraform/harvester-arm-eu-dus1, 1.16.3)",
                  "gate", "atlantis/plan")
        reason = decide(pr(checks_failing=checks), POLICY)[1]
        results = [Result("o/tcs-platform", 834, "Update non-major Terraform dependencies", "escalate",
                          reason, "repair needed but no agent configured")]
        lines = table(results, 120, colour=False).splitlines()
        self.assertLessEqual(max(map(len, lines)), 120)
        self.assertIn("Update non-major Terraform dependencies  failing:", lines[2])
        self.assertTrue(lines[3].endswith("- validate (harvester-arm-eu-dus1,"))
        self.assertTrue(any(line.endswith("  - gate") for line in lines))
        self.assertTrue(lines[-1].endswith("  -> repair needed but no agent configured"))


class TestSweepState(unittest.TestCase):
    """The sticky state comment: one comment per PR, and nothing a later write in the sweep loses."""

    def sweep(self, agent: str, dry_run=False, **facts) -> list[tuple[str, ...]]:
        calls = []

        def gh(*args, check=True):
            calls.append(args)
            if args[0] == "api" and "/git/ref/heads/" in args[1]:
                return AGENT
            if args[:2] == ("pr", "view"):
                return '{"state": "OPEN", "mergeStateStatus": "BLOCKED"}'
            return "https://github.com/o/r/pull/1#issuecomment-42" if args[:2] == ("pr", "comment") else ""

        args = mock.Mock(dry_run=dry_run, agent=agent)
        with mock.patch("pr_autopilot.fetch_pr", return_value=pr(**{"checks_failing": ("build",), **facts})), \
                mock.patch("pr_autopilot.gh", side_effect=gh), \
                mock.patch("pr_autopilot.time.sleep"), \
                contextlib.redirect_stderr(io.StringIO()):
            self.result = sweep_repo("o/r", [1], POLICY, args)[0]
        return calls

    @staticmethod
    def bodies(calls) -> list[str]:
        return [a[-1] for a in calls if a[:2] == ("pr", "comment") or a[:3] == ("api", "-X", "PATCH")]

    def test_repair_without_an_agent_escalates_with_a_note(self):
        calls = self.sweep(agent="")
        self.assertEqual((self.result.verdict, self.result.outcome),
                         ("escalate", "repair needed but no agent configured"))
        self.assertIn("Needs a human: repair needed but no agent configured", self.bodies(calls)[-1])
        self.assertIn(("--add-label", Label.ESCALATED), [a[-2:] for a in calls])

    def test_failed_repair_keeps_its_attempt_and_edits_the_one_comment(self):
        calls = self.sweep(agent="true")
        self.assertEqual(self.result.verdict, "escalate")
        self.assertEqual([a[:2] for a in calls if a[:2] == ("pr", "comment")], [("pr", "comment")])
        self.assertIn("repos/o/r/issues/comments/42", [a[3] for a in calls if a[:3] == ("api", "-X", "PATCH")])
        self.assertIn('"attempts": 1', self.bodies(calls)[-1])
        self.assertIn("Needs a human: agent produced no parseable result", self.bodies(calls)[-1])

    ESCALATED = dict(labels=frozenset({Label.ESCALATED}))

    def test_escalation_records_the_head_it_judged(self):
        self.assertIn('"escalated_head": "new"', self.bodies(self.sweep(agent=""))[-1])

    def test_the_agents_own_push_is_not_an_update(self):
        calls = self.sweep(agent="true")
        self.assertIn(f'"agent_head": "{AGENT}"', self.bodies(calls)[-1])

    def test_unchanged_escalation_writes_nothing(self):
        self.assertEqual(self.sweep(agent="", **self.ESCALATED, state_comment={"escalated_head": "new"}), [])

    def test_same_verdict_on_a_new_head_edits_the_comment_and_keeps_the_label(self):
        calls = self.sweep(agent="", **self.ESCALATED, state_comment={"escalated_head": "old", "_comment_id": "42"})
        self.assertEqual([a[:4] for a in calls], [("api", "-X", "PATCH", "repos/o/r/issues/comments/42")])
        self.assertIn('"escalated_head": "new"', self.bodies(calls)[-1])

    def test_waiting_on_a_new_head_drops_the_label_and_the_stale_note(self):
        state = {"escalated_head": "old", "attempts": 2, "_comment_id": "42"}
        calls = self.sweep(agent="", **self.ESCALATED, checks_failing=(), checks_pending=("b",), state_comment=state)
        self.assertEqual(self.result.verdict, "wait")
        self.assertNotIn("Needs a human", self.bodies(calls)[-1])
        self.assertIn('"escalated_head": "old"', self.bodies(calls)[-1])
        self.assertIn('"attempts": 2', self.bodies(calls)[-1])
        self.assertIn(("--remove-label", Label.ESCALATED), [a[-2:] for a in calls])

    def test_dry_run_writes_nothing_for_an_updated_escalation(self):
        for facts in (dict(), dict(checks_failing=()), dict(checks_failing=(), checks_pending=("b",))):
            with self.subTest(facts=facts):
                calls = self.sweep(agent="true", dry_run=True, **self.ESCALATED,
                                   state_comment={"escalated_head": "old", "_comment_id": "42"}, **facts)
                self.assertEqual(calls, [])

    def test_state_comment_id_is_the_numeric_rest_id(self):
        state = parse_state_comment([{
            "id": "IC_kwDOUiveU88AAAABV1HvzA",
            "url": "https://github.com/o/r/pull/9#issuecomment-5759954892",
            "body": '<!-- pr-autopilot:state {"attempts": 1} -->',
        }])
        self.assertEqual(state["_comment_id"], "5759954892")


    def test_plan_summary_is_read_from_the_last_part_of_the_latest_plan(self):
        # Shape of a real Atlantis plan too long for one comment.
        def plan(first, summary):
            return [{"body": f"Ran Plan for 2 projects:\n\n1. project: `a` dir: `a`\n{first}"},
                    {"body": f"Continued plan output from previous comment.\n---\n### Plan Summary\n\n{summary}\n\n"
                             "* :fast_forward: To **apply** all unapplied plans from this Pull Request, comment:"}]
        old = plan("", "2 projects, 1 with changes, 0 with no changes, 1 failed")
        new = plan("", "2 projects, 0 with changes, 2 with no changes, 0 failed")
        self.assertEqual(parse_plan([{"body": "atlantis plan"}, *old, *new]),
                         "2 projects, 0 with changes, 2 with no changes, 0 failed")
        self.assertEqual(parse_plan([*old, new[0]]), "")
        self.assertIsNone(parse_plan([{"body": "atlantis plan"}]))

    def test_plan_from_an_unlisted_author_is_ignored_once_atlantis_users_are_set(self):
        real = {"author": {"login": "acme-atlantis"},
                "body": "Ran Plan for 1 project:\n\n1 project, 1 with changes, 0 with no changes, 0 failed"}
        forged = {"author": {"login": "mallory"},
                  "body": "Ran Plan for 1 project:\n\n1 project, 0 with changes, 1 with no changes, 0 failed"}
        self.assertEqual(parse_plan([real, forged], ("acme-atlantis",)),
                         "1 project, 1 with changes, 0 with no changes, 0 failed")
        self.assertIsNone(parse_plan([forged], ("acme-atlantis",)))
        self.assertIn("0 with changes", parse_plan([real, forged]))


OLD, AGENT, NEW, NEWER = "0" * 40, "a" * 40, "b" * 40, "c" * 40


class TestHeadSources(unittest.TestCase):
    """An escalation reopens only on evidence of a new head; missing or contradicting data keeps it."""

    def sweep(self, recorded, ref, fork=None, attempts=1, policy=POLICY, **fields):
        """One sweep over an escalated, now green PR; `ref` maps a head repository to its branch's commit."""
        self.calls = []
        state = {"attempts": attempts, "escalated_head": recorded}
        payload = {
            "number": 1, "title": "t", "author": {"login": "app/renovate"}, "state": "OPEN",
            "body": "| Package | Update | Change |\n|---|---|---|\n| x | patch | `1.0.0` -> `1.0.1` |",
            "labels": [{"name": Label.ESCALATED}], "mergeable": "MERGEABLE", "mergeStateStatus": "BLOCKED",
            "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            "headRefName": "renovate/x", "headRefOid": NEW,
            "headRepository": {"name": "r"}, "headRepositoryOwner": {"login": fork or "o"},
            "comments": [{"url": "https://github.com/o/r/pull/1#issuecomment-42",
                          "body": f"<!-- pr-autopilot:state {json.dumps(state)} -->"}],
            **fields,
        }

        def gh(*args, check=True):
            self.calls.append(args)
            if args[0] == "api" and "/git/ref/heads/" in args[1]:
                repo = args[1].removeprefix("repos/").split("/git/")[0]
                if repo not in ref:
                    raise GhError("gh: Not Found (HTTP 404)")
                return ref[repo]
            return json.dumps(payload) if args[:2] == ("pr", "view") else ""

        with mock.patch("pr_autopilot.gh", side_effect=gh), mock.patch("pr_autopilot.time.sleep"), \
                contextlib.redirect_stderr(io.StringIO()):
            result = sweep_repo("o/r", [1], policy, mock.Mock(dry_run=False, agent="true"))[0]
        return result.verdict

    def test_agreeing_new_head_reopens(self):
        self.assertEqual(self.sweep(OLD, {"o/r": NEW}), "merge")

    def test_a_lagging_pull_request_head_is_not_an_update(self):
        self.assertEqual(self.sweep(AGENT, {"o/r": AGENT}, headRefOid=OLD), "escalate")

    def test_an_unreadable_branch_keeps_the_escalation(self):
        self.assertEqual(self.sweep(OLD, {}), "escalate")
        self.assertEqual(self.sweep(OLD, {"o/r": "HTTP 200, but no commit"}), "escalate")

    def test_a_fork_is_read_from_its_own_repository(self):
        # The base repository has a branch of the same name.
        self.assertEqual(self.sweep(OLD, {"o/r": AGENT, "fork/r": NEW}, fork="fork"), "merge")
        self.assertEqual(self.sweep(AGENT, {"o/r": NEW, "fork/r": AGENT}, fork="fork", headRefOid=OLD), "escalate")

    def test_an_unknown_head_repository_keeps_the_escalation(self):
        self.assertEqual(self.sweep(OLD, {"o/r": NEW}, headRepository=None, headRepositoryOwner=None), "escalate")

    def test_a_missing_head_keeps_the_escalation(self):
        for head in ("", None):
            with self.subTest(head=head):
                self.assertEqual(self.sweep(OLD, {"o/r": NEW}, headRefOid=head), "escalate")

    def test_the_cap_holds_for_a_repair_the_policy_asks_for(self):
        repair = Policy(table={"patch": "repair"})
        for extra in ({}, {"mergeable": "UNKNOWN"}, {"statusCheckRollup": [{"name": "ci", "status": "QUEUED"}]}):
            with self.subTest(extra=extra), mock.patch("pr_autopilot.time.sleep"):
                self.assertEqual(self.sweep(OLD, {"o/r": NEW}, attempts=2, policy=repair, **extra), "escalate")
                self.assertNotIn("Repairing", "".join(a[-1] for a in self.calls))
                self.assertIn('"attempts": 2', "".join(a[-1] for a in self.calls))


class FakePullRequest:
    """One pull request on GitHub, kept between sweeps: what a sweep writes is what the next one reads."""

    def __init__(self, **fields):
        self.head = self.branch = OLD
        self.author, self.state, self.draft = "app/renovate", "OPEN", False
        self.labels, self.comment, self.checks = set(), None, "FAILURE"
        self.update, self.mergeable, self.plan = "patch", "MERGEABLE", False
        self.clock = self.pushed_at = 0
        self.labelled_at, self.calls, self.api_down = None, [], False
        self.pushes = None  # what the activity API answers, when not the truth
        self.before_merge = lambda: None
        self.blocked, self.queue, self.auto_merge = False, False, None  # who enabled auto-merge
        self.enabled_at = "2026-12-19T02:23:31Z"
        self.identity, self.outcome = "autopilot[bot]", None
        self.__dict__.update(fields)

    def stamp(self, seconds) -> str:
        return (datetime(2026, 1, 1) + timedelta(seconds=seconds)).isoformat() + "Z"

    def review(self):
        """A human adds the clearance."""
        self.clock += 1
        self.labels.add(Label.REVIEWED_OK)
        self.labelled_at = self.clock

    def push(self, sha, visible=True, checks="SUCCESS"):
        """`visible=False` is the lag: the branch has the commit, the pull request does not show it yet."""
        self.clock += 1
        self.branch, self.pushed_at = sha, self.clock
        if visible:
            self.head, self.checks = sha, checks
        self.settle()

    def settle(self):
        """GitHub's own part: auto-merge survives a push and fires as soon as nothing blocks."""
        if self.auto_merge and not self.blocked and self.checks == "SUCCESS":
            self.state = "MERGED"

    def unblock(self):
        self.blocked = False
        self.settle()

    def gh(self, *args, check=True):
        self.calls.append(args)
        if args[:2] == ("api", "graphql") and "viewer" in args[-1]:
            if self.identity is None:
                raise GhError("HTTP 502")
            return json.dumps({"data": {"viewer": {"login": self.identity}}})
        if args[0] == "api" and ("/activity?" in args[1] or args[1] == "graphql"):
            if self.api_down:
                raise GhError("HTTP 502")
            if args[1] != "graphql":
                pushes = [{"after": self.branch, "timestamp": self.stamp(self.pushed_at)}]
                return json.dumps(pushes if self.pushes is None else self.pushes)
            nodes = [{"createdAt": self.stamp(self.clock), "label": {"name": "other"}}]
            if self.labelled_at is not None:
                nodes.insert(0, {"createdAt": self.stamp(self.labelled_at), "label": {"name": Label.REVIEWED_OK}})
            return json.dumps({"data": {"repository": {"pullRequest": {"timelineItems": {"nodes": nodes}}}}})
        if args[:2] == ("pr", "view"):
            rollup = [{"name": "ci", "status": "COMPLETED", "conclusion": self.checks}] if self.checks else []
            if self.checks == "PENDING":
                rollup = [{"name": "ci", "status": "QUEUED"}]
            if self.plan:
                rollup.append({"__typename": "StatusContext", "context": PLAN_CHECK, "state": "SUCCESS"})
            return json.dumps({
                "number": 1, "title": "t", "author": {"login": self.author}, "state": self.state,
                "body": f"| Package | Update | Change |\n|---|---|---|\n| x | {self.update} | `1.0.0` -> `1.0.1` |",
                "isDraft": self.draft, "labels": [{"name": l} for l in self.labels],
                "mergeable": self.mergeable, "statusCheckRollup": rollup,
                "mergeStateStatus": "BLOCKED" if self.blocked else "CLEAN",
                "autoMergeRequest": self.auto_merge and {
                    "enabledBy": {"login": self.auto_merge}, "enabledAt": self.enabled_at,
                },
                "headRefName": "renovate/x", "headRefOid": self.head,
                "headRepository": {"name": "r"}, "headRepositoryOwner": {"login": "o"},
                "comments": [{"url": "https://github.com/o/r/pull/1#issuecomment-42", "body": self.comment}]
                if self.comment else [],
            })
        if args[:2] == ("pr", "merge") and "--disable-auto" in args:
            self.auto_merge = None
        elif args[:2] == ("pr", "merge"):
            self.before_merge()
            if self.queue:
                return "X Cannot use `-d` or `--delete-branch` when merge queue enabled"
            pinned = args[args.index("--match-head-commit") + 1] if "--match-head-commit" in args else self.branch
            if pinned != self.branch:
                return "Head branch was modified. Review and try the merge again."
            if self.blocked and "--auto" in args:
                self.auto_merge = "app/autopilot"
            elif not self.blocked:
                self.state = "MERGED"
        elif args[:2] == ("pr", "edit"):
            for flag, label in zip(args, args[1:]):
                if flag == "--add-label":
                    self.labels.add(label)
                elif flag == "--remove-label":
                    self.labels.discard(label)
        elif args[:2] == ("pr", "comment"):
            self.comment = args[-1]
            return "https://github.com/o/r/pull/1#issuecomment-42"
        elif args[:3] == ("api", "-X", "PATCH"):
            self.comment = args[-1].removeprefix("body=")
        elif args[0] == "api" and "/git/ref/heads/" in args[1]:
            return self.branch
        return ""

    def sweep(self, policy=POLICY, agent=None, dry_run=False) -> str:
        """The verdict of one sweep. `agent` is called as the repair agent and returns its outcome."""
        def run_agent(*_):
            return json.dumps({"outcome": agent(), "summary": "s"})

        self.calls = []
        args = mock.Mock(dry_run=dry_run, agent="agent" if agent else "")
        with mock.patch("pr_autopilot.gh", side_effect=self.gh), \
                mock.patch("pr_autopilot.run_agent", side_effect=run_agent), \
                mock.patch("pr_autopilot.time.sleep"), \
                contextlib.redirect_stderr(io.StringIO()):
            result = sweep_repo("o/r", [1], policy, args)[0]
        self.outcome = result.outcome
        return result.verdict


class TestSweepSequences(unittest.TestCase):
    """ADR 0018 over several sweeps: an escalation ends with a confirmed update or a human, nothing else."""

    # Each suspends a pull request; `policy` is what the sweep runs with meanwhile.
    PAUSES = {
        "draft": (lambda p, on: setattr(p, "draft", on), POLICY),
        "hold": (lambda p, on: (p.labels.add if on else p.labels.discard)(Label.HOLD), POLICY),
        "disabled": (lambda p, on: None, Policy(enabled=False)),
        "not allowlisted": (lambda p, on: None, Policy(bots=("dependabot",))),
    }

    def pause(self, name):
        """An escalated pull request, paused, that would merge if the escalation were gone."""
        toggle, policy = self.PAUSES[name]
        p = FakePullRequest()
        self.assertEqual(p.sweep(), "escalate")
        p.checks = "SUCCESS"  # rerun on the same commit
        toggle(p, True)
        return p, policy, p.comment, lambda: toggle(p, False)

    def test_a_pause_does_not_clear_an_escalation(self):
        for name in self.PAUSES:
            with self.subTest(pause=name):
                p, policy, recorded, resume = self.pause(name)
                self.assertNotEqual(p.sweep(policy), "escalate")
                self.assertIn(Label.ESCALATED, p.labels)
                self.assertEqual(p.comment, recorded)
                resume()
                self.assertEqual(p.sweep(), "escalate")

    def test_an_update_during_a_pause_is_decided_after_it(self):
        for name in self.PAUSES:
            with self.subTest(pause=name):
                p, policy, recorded, resume = self.pause(name)
                p.push(NEW)
                p.sweep(policy)
                self.assertIn(Label.ESCALATED, p.labels)
                self.assertEqual(p.comment, recorded)
                resume()
                self.assertEqual(p.sweep(), "merge")

    def test_an_update_undone_during_a_pause_is_none(self):
        for name in self.PAUSES:
            with self.subTest(pause=name):
                p, policy, _, resume = self.pause(name)
                p.push(NEW)
                p.sweep(policy)
                p.push(OLD)
                resume()
                self.assertEqual(p.sweep(), "escalate")

    def test_a_human_removing_the_label_lifts_the_escalation(self):
        for name in self.PAUSES:
            with self.subTest(pause=name):
                p, policy, _, resume = self.pause(name)
                p.sweep(policy)
                p.labels.discard(Label.ESCALATED)
                p.sweep(policy)
                resume()
                self.assertEqual(p.sweep(), "merge")

    def test_a_commit_nobody_judged_is_an_update_despite_an_earlier_repair(self):
        p = FakePullRequest()

        def agent():
            p.push(AGENT)
            return "fixed"
        self.assertEqual(p.sweep(agent=agent), "wait")
        p.checks = ""  # escalates: no checks ran
        p.push(NEW, visible=False)
        self.assertEqual(p.sweep(), "escalate")
        p.push(NEW)
        self.assertEqual(p.sweep(), "merge")

    def test_a_fixing_push_that_shows_late_is_not_an_update(self):
        p = FakePullRequest()

        def agent():
            p.push(AGENT, visible=False)
            return "fixed"
        once = dataclasses.replace(POLICY, attempt_cap=1)
        self.assertEqual(p.sweep(once, agent), "wait")
        self.assertEqual(p.sweep(once, agent), "escalate")
        p.push(AGENT)
        self.assertEqual(p.sweep(once, agent), "escalate")
        p.push(NEW)
        self.assertEqual(p.sweep(once, agent), "merge")

    def test_a_failed_repairs_push_is_not_an_update(self):
        for visible in (True, False):
            with self.subTest(visible=visible):
                p = FakePullRequest()

                def agent():
                    p.push(AGENT, visible)
                    return "gave-up"
                self.assertEqual(p.sweep(agent=agent), "escalate")
                self.assertEqual(p.sweep(), "escalate")
                p.push(AGENT)
                self.assertEqual(p.sweep(), "escalate")
                p.push(NEW)
                self.assertEqual(p.sweep(), "merge")

    def test_an_unknown_agent_push_waits_for_a_human(self):
        p = FakePullRequest()

        def agent():
            p.branch = "HTTP 502"
            return "gave-up"
        self.assertEqual(p.sweep(agent=agent), "escalate")
        p.push(AGENT)
        self.assertEqual(p.sweep(), "escalate")
        p.labels.discard(Label.ESCALATED)
        self.assertEqual(p.sweep(), "merge")


class TestStaleAgentCommit(unittest.TestCase):
    """What a repair recorded binds its own escalation, not the ones that follow."""

    ONCE = dataclasses.replace(POLICY, attempt_cap=1)

    def repaired(self, outcome, readable=False, visible=True):
        """A pull request right after a repair; `readable=False` fails the lookup of the agent's commit."""
        p = FakePullRequest()

        def agent():
            p.push(AGENT, visible, checks="FAILURE")
            if not readable:
                p.branch = "HTTP 502"
            return outcome
        self.assertEqual(p.sweep(self.ONCE, agent), "wait" if outcome == "fixed" else "escalate")
        p.branch = AGENT
        return p

    def test_a_human_lifting_the_escalation_settles_an_unread_commit(self):
        p = self.repaired("gave-up")
        self.assertEqual(p.sweep(), "escalate")
        p.labels.discard(Label.ESCALATED)
        p.push(NEW, checks="FAILURE")
        self.assertEqual(p.sweep(), "escalate")
        p.push(NEWER)
        self.assertEqual(p.sweep(), "merge")

    def test_it_settles_when_the_later_escalation_is_on_a_lagging_head(self):
        p = self.repaired("gave-up")
        p.labels.discard(Label.ESCALATED)
        p.push(NEW, visible=False)
        self.assertEqual(p.sweep(), "escalate")
        p.push(NEW)
        self.assertEqual(p.sweep(), "merge")

    def test_it_settles_before_the_cap_is_checked(self):
        p = self.repaired("gave-up")
        p.labels.discard(Label.ESCALATED)
        p.push(NEW)
        self.assertEqual(p.sweep(self.ONCE), "merge")

    def test_an_unread_commit_binds_while_its_escalation_stands(self):
        p = self.repaired("gave-up")
        for sha in (AGENT, NEW):
            p.push(sha)
            self.assertEqual(p.sweep(), "escalate")

    def test_an_unread_fix_is_settled_by_the_next_confirmed_head(self):
        p = self.repaired("fixed")
        self.assertEqual(p.sweep(self.ONCE), "escalate")
        p.push(NEW)
        self.assertEqual(p.sweep(self.ONCE), "merge")

    def test_an_unread_fix_that_shows_late_is_not_an_update(self):
        p = self.repaired("fixed", visible=False)
        self.assertEqual(p.sweep(self.ONCE), "escalate")
        p.push(AGENT)
        self.assertEqual(p.sweep(self.ONCE), "escalate")

    def test_a_known_commit_binds_nothing_but_itself(self):
        p = self.repaired("gave-up", readable=True)
        p.labels.discard(Label.ESCALATED)
        p.push(NEW, checks="FAILURE")
        self.assertEqual(p.sweep(), "escalate")
        p.push(AGENT)
        self.assertEqual(p.sweep(), "escalate")
        p.push(NEWER)
        self.assertEqual(p.sweep(), "merge")


class TestHumanClearance(unittest.TestCase):
    """What a human gets for doing what the escalation comment says."""

    ONCE = dataclasses.replace(POLICY, attempt_cap=1)

    @staticmethod
    def clear(p):
        p.labels.discard(Label.ESCALATED)
        p.review()

    def capped(self, **fields):
        """Escalated at the cap on a green commit: the last repair reported a fix, but it cannot vouch for it."""
        p = FakePullRequest()

        def agent():
            p.push(AGENT)
            return "fixed"
        self.assertEqual(p.sweep(self.ONCE, agent), "wait")
        self.assertEqual(p.sweep(self.ONCE), "escalate")
        self.assertIn("cap reached", p.comment)
        p.__dict__.update(fields)
        return p

    def resweep(self, p, policy=None):
        """One more sweep with an agent at hand, which must not run."""
        return p.sweep(policy or self.ONCE, lambda: self.fail("repaired past the cap"))

    def test_clearance_merges_a_green_pull_request_at_the_cap(self):
        p = self.capped()
        self.clear(p)
        self.assertEqual(self.resweep(p), "merge")
        self.assertEqual(p.state, "MERGED")

    def test_it_takes_both_labels(self):
        p = self.capped()
        p.review()
        self.assertEqual(self.resweep(p), "escalate")
        p.labels = set()
        self.assertEqual(self.resweep(p), "escalate")

    def test_clearance_at_the_cap_buys_no_repair(self):
        for fields in (dict(checks="FAILURE"), dict(mergeable="CONFLICTING")):
            with self.subTest(**fields):
                p = self.capped(**fields)
                self.clear(p)
                self.assertEqual(self.resweep(p), "escalate")
                self.assertIn(Label.ESCALATED, p.labels)

    def test_clearance_at_the_cap_waits_for_checks(self):
        for fields, settled in ((dict(checks="PENDING"), dict(checks="SUCCESS")),
                                (dict(mergeable="UNKNOWN"), dict(mergeable="MERGEABLE"))):
            with self.subTest(**fields), mock.patch("pr_autopilot.time.sleep"):
                p = self.capped(**fields)
                self.clear(p)
                self.assertEqual(self.resweep(p), "wait")
                p.__dict__.update(settled)
                self.assertEqual(self.resweep(p), "merge")

    def test_other_guards_still_apply_at_the_cap(self):
        for fields, policy, verdict in (
                (dict(draft=True), None, "wait"),
                (dict(checks=""), None, "escalate"),
                (dict(author="Zebradil"), None, IGNORE),
                (dict(), dataclasses.replace(self.ONCE, enabled=False), "hold")):
            with self.subTest(fields=fields, verdict=verdict):
                p = self.capped(**fields)
                self.clear(p)
                self.assertEqual(self.resweep(p, policy), verdict)
        p = self.capped()
        self.clear(p)
        p.labels.add(Label.HOLD)
        self.assertEqual(self.resweep(p), "hold")

    def test_the_escalation_comment_tells_the_truth(self):
        def gave_up():
            return "gave-up"
        for cause, agent in (
                (dict(update="major", checks="SUCCESS"), None),
                (dict(update="major", checks="PENDING"), None),
                (dict(checks="FAILURE"), None),
                (dict(checks="FAILURE"), gave_up),
                (dict(mergeable="CONFLICTING", checks="SUCCESS"), None),
                (dict(checks=""), None),
                (dict(plan=True, checks="SUCCESS"), None)):
            with self.subTest(cause=cause, agent=bool(agent)):
                p = FakePullRequest(**cause)
                self.assertEqual(p.sweep(agent=agent), "escalate")
                self.assertIn("Once its checks are green and it has no conflicts, remove "
                              f"`{Label.ESCALATED}` and add `{Label.REVIEWED_OK}`", p.comment)
                p.checks, p.mergeable = "SUCCESS", "MERGEABLE"
                self.clear(p)
                self.assertEqual(p.sweep(), "merge")


class TestReviewedCommit(unittest.TestCase):
    """ADR 0020: `reviewed-ok` clears the commit it was added on. Every update here is a major one."""

    def reviewed(self, **fields):
        p = FakePullRequest(**{"update": "major", "checks": "SUCCESS", **fields})
        p.review()
        return p

    def assert_lapsed(self, p):
        self.assertEqual(p.state, "OPEN")
        self.assertNotIn(Label.REVIEWED_OK, p.labels)
        self.assertIn("no longer counts", p.comment)

    def test_an_unchanged_commit_merges(self):
        p = self.reviewed(checks="PENDING")
        self.assertEqual(p.sweep(), "wait")
        p.checks = "SUCCESS"
        self.assertEqual(p.sweep(), "merge")
        self.assertEqual(p.state, "MERGED")

    def test_a_push_before_the_first_sweep_ends_it(self):
        p = self.reviewed()
        p.push(NEW)
        self.assertEqual(p.sweep(), "escalate")
        self.assert_lapsed(p)
        self.assertIn(Label.ESCALATED, p.labels)

    def test_a_push_after_a_sweep_that_counted_it_ends_it(self):
        p = self.reviewed(checks="PENDING")
        p.sweep()
        p.push(NEW, checks="PENDING")
        self.assertEqual(p.sweep(), "escalate")
        self.assert_lapsed(p)

    def test_returning_to_the_reviewed_commit_does_not_revive_it(self):
        p = self.reviewed()
        p.push(NEW)
        p.push(OLD)
        self.assertEqual(p.sweep(), "escalate")
        self.assert_lapsed(p)

    def test_a_push_in_the_same_second_ends_it(self):
        p = self.reviewed()
        p.push(NEW)
        p.labelled_at = p.pushed_at
        self.assertEqual(p.sweep(), "escalate")
        self.assert_lapsed(p)

    def test_the_repair_agents_push_ends_it(self):
        p = self.reviewed(checks="FAILURE")

        def agent():
            p.push(AGENT)
            return "fixed"
        self.assertEqual(p.sweep(agent=agent), "wait")
        self.assertEqual(p.sweep(), "escalate")
        self.assert_lapsed(p)

    def test_adding_it_again_clears_the_new_commit(self):
        p = self.reviewed()
        p.push(NEW)
        p.sweep()
        p.labels.discard(Label.ESCALATED)
        p.review()
        self.assertEqual(p.sweep(), "merge")
        self.assertEqual(p.state, "MERGED")

    def test_it_lapses_at_the_cap_too(self):
        p = self.reviewed(checks="FAILURE", update="patch")

        def agent():
            p.push(AGENT)
            return "fixed"
        once = dataclasses.replace(POLICY, attempt_cap=1)
        self.assertEqual(p.sweep(once, agent), "wait")
        self.assertEqual(p.sweep(once), "escalate")
        self.assert_lapsed(p)

    def test_it_lapses_on_an_updated_escalation(self):
        p = FakePullRequest(update="major", checks="SUCCESS")
        self.assertEqual(p.sweep(), "escalate")
        p.review()  # and forgets to remove the other label
        self.assertEqual(p.sweep(), "escalate")
        self.assertIn(Label.REVIEWED_OK, p.labels)
        p.push(NEW)
        self.assertEqual(p.sweep(), "escalate")
        self.assert_lapsed(p)

    def test_an_unknown_order_does_not_count(self):
        for name, fields in {
            "api down": dict(api_down=True),
            "push not listed yet": dict(pushes=[{"after": NEW, "timestamp": "2026-01-01T00:00:00Z"}]),
            "no pushes listed": dict(pushes=[]),
            "no label event": dict(labelled_at=None),
            "branch unreadable": dict(branch="HTTP 502"),
        }.items():
            with self.subTest(name):
                p = self.reviewed()
                p.__dict__.update(fields)
                self.assertEqual(p.sweep(), "escalate")
                self.assertEqual(p.state, "OPEN")
                # It may still be good, so it stays for a sweep that can tell.
                self.assertIn(Label.REVIEWED_OK, p.labels)
                self.assertIn("could not tell", p.comment)
                p.__dict__.update(api_down=False, pushes=None, labelled_at=1, branch=OLD)
                p.labels.discard(Label.ESCALATED)
                self.assertEqual(p.sweep(), "merge")

    def test_a_lagging_head_is_not_the_reviewed_commit(self):
        p = self.reviewed()
        p.push(NEW, visible=False)
        self.assertEqual(p.sweep(), "escalate")
        self.assertEqual(p.state, "OPEN")
        p.push(NEW)
        self.assertEqual(p.sweep(), "escalate")
        self.assert_lapsed(p)

    def test_a_push_during_the_merge_is_not_merged(self):
        p = self.reviewed()
        p.before_merge = lambda: p.push(NEW)
        p.sweep()
        self.assertEqual(p.state, "OPEN")

    def test_a_pause_leaves_the_label_alone(self):
        for name, (toggle, policy) in TestSweepSequences.PAUSES.items():
            with self.subTest(pause=name):
                p = self.reviewed()
                p.push(NEW)
                toggle(p, True)
                p.sweep(policy)
                self.assertIn(Label.REVIEWED_OK, p.labels)
                self.assertIsNone(p.comment)
                toggle(p, False)
                self.assertEqual(p.sweep(), "escalate")
                self.assert_lapsed(p)

    def test_policy_merges_without_it(self):
        p = self.reviewed(update="patch")
        p.push(NEW)
        self.assertEqual(p.sweep(), "merge")
        self.assertEqual(p.state, "MERGED")

    def test_a_dry_run_writes_nothing(self):
        p = self.reviewed()
        p.push(NEW)
        self.assertEqual(p.sweep(dry_run=True), "escalate")
        self.assertIn(Label.REVIEWED_OK, p.labels)
        self.assertIsNone(p.comment)

    def test_only_a_labelled_pull_request_costs_extra_calls(self):
        p = FakePullRequest(checks="SUCCESS")
        p.sweep()
        self.assertFalse([a for a in p.calls if a[0] == "api"])


class TestAutoMerge(unittest.TestCase):
    """ADR 0021: only a sweep merges, and only the commit it judged."""

    PAUSES = TestSweepSequences.PAUSES

    def test_a_push_after_a_blocked_merge_waits_for_a_sweep(self):
        for review in (False, True):
            with self.subTest(cleared=review):
                p = FakePullRequest(checks="SUCCESS", blocked=True)
                if review:
                    p.review()
                self.assertEqual(p.sweep(), "merge")
                self.assertIn("blocked", p.outcome)
                self.assertIsNone(p.auto_merge)
                p.update = "major"
                p.push(NEW)
                p.unblock()
                self.assertEqual(p.state, "OPEN")
                self.assertEqual(p.sweep(), "escalate")
                self.assertEqual(p.state, "OPEN")

    def test_the_next_sweep_merges_once_unblocked(self):
        p = FakePullRequest(checks="SUCCESS", blocked=True)
        p.sweep()
        p.sweep()
        self.assertEqual(p.state, "OPEN")
        self.assertIn("blocked", p.outcome)
        p.unblock()
        self.assertEqual(p.sweep(), "merge")
        self.assertEqual(p.state, "MERGED")

    def test_an_approval_that_shows_late_still_merges_in_one_sweep(self):
        p = FakePullRequest(checks="SUCCESS", blocked=True)
        attempts = []

        def before_merge():
            attempts.append(1)
            p.blocked = len(attempts) < 2
        p.before_merge = before_merge
        p.sweep()
        self.assertEqual((p.state, p.outcome), ("MERGED", "merged"))

    def test_someone_elses_auto_merge_stays(self):
        for who in ("Zebradil", "autopilot", "app/renovate"):
            for fields in (dict(update="major"), dict(), dict(draft=True)):
                with self.subTest(who=who, **fields):
                    p = FakePullRequest(checks="SUCCESS", blocked=True, auto_merge=who, **fields)
                    p.sweep()
                    self.assertEqual(p.auto_merge, who)

    def test_our_own_leftover_is_switched_off_whatever_the_verdict(self):
        for fields in (dict(update="major"), dict(), dict(checks="PENDING"), dict(checks="FAILURE")):
            with self.subTest(**fields):
                p = FakePullRequest(**{"checks": "SUCCESS", "blocked": True, "auto_merge": "app/autopilot", **fields})
                p.sweep()
                self.assertIsNone(p.auto_merge)
        for name in ("draft", "hold", "disabled"):
            with self.subTest(pause=name):
                toggle, policy = self.PAUSES[name]
                p = FakePullRequest(checks="SUCCESS", blocked=True, auto_merge="app/autopilot")
                toggle(p, True)
                p.sweep(policy)
                self.assertIsNone(p.auto_merge)

    def test_an_ignored_pull_request_is_not_touched(self):
        p = FakePullRequest(checks="SUCCESS", blocked=True, auto_merge="app/autopilot", author="Zebradil")
        self.assertEqual(p.sweep(), IGNORE)
        self.assertEqual(p.auto_merge, "app/autopilot")

    def test_auto_merge_stays_when_we_cannot_tell_who_we_are(self):
        p = FakePullRequest(checks="SUCCESS", blocked=True, auto_merge="app/autopilot", identity=None)
        p.sweep()
        self.assertEqual(p.auto_merge, "app/autopilot")
        self.assertIn("HTTP 502", p.outcome)
        self.assertFalse(any(call[:2] == ("pr", "review") for call in p.calls))

    def test_failed_cancellation_stops_approval_and_repair(self):
        for checks in ("SUCCESS", "FAILURE"):
            with self.subTest(checks=checks):
                p = FakePullRequest(checks=checks, blocked=True, auto_merge="app/autopilot")
                gh = p.gh

                def fail(*args, **kwargs):
                    if "--disable-auto" in args:
                        raise GhError("HTTP 502")
                    return gh(*args, **kwargs)

                p.gh = fail
                p.sweep(agent=lambda: self.fail("repair dispatched"))
                self.assertIn("HTTP 502", p.outcome)
                self.assertFalse(any(call[:2] == ("pr", "review") for call in p.calls))
                self.assertEqual(p.auto_merge, "app/autopilot")

    def test_replaced_request_survives_recheck(self):
        for owner, enabled_at in (("Zebradil", "2026-12-19T02:23:31Z"),
                                  ("app/autopilot", "2026-12-19T02:23:32Z")):
            with self.subTest(owner=owner):
                p = FakePullRequest(checks="SUCCESS", blocked=True, auto_merge="app/autopilot")
                gh = p.gh

                def replace(*args, **kwargs):
                    if args[:2] == ("api", "graphql"):
                        p.auto_merge, p.enabled_at = owner, enabled_at
                    return gh(*args, **kwargs)

                p.gh = replace
                p.sweep()
                self.assertEqual(p.auto_merge, owner)
                self.assertIn("changed", p.outcome)
                self.assertFalse(any(call[:2] == ("pr", "review") for call in p.calls))

    def test_a_person_named_like_the_app_leaves_its_auto_merge(self):
        p = FakePullRequest(checks="SUCCESS", blocked=True, auto_merge="app/autopilot", identity="Autopilot")
        p.sweep()
        self.assertEqual(p.auto_merge, "app/autopilot")

    def test_a_dry_run_leaves_our_leftover(self):
        p = FakePullRequest(checks="SUCCESS", blocked=True, auto_merge="app/autopilot")
        p.sweep(dry_run=True)
        self.assertEqual(p.auto_merge, "app/autopilot")

    def test_a_merge_queue_is_named_as_the_reason(self):
        p = FakePullRequest(checks="SUCCESS", blocked=True, queue=True)
        p.sweep()
        self.assertIn("merge queue", p.outcome)
        self.assertIsNone(p.auto_merge)


class TestBotEntries(unittest.TestCase):
    BAD = ("zebradil@", "@automation/flake-update", "@", "", "app/", "[bot]@main")

    def test_a_malformed_entry_is_rejected_on_load(self):
        for entry in self.BAD:
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaisesRegex(ValueError, "bots"):
                    Policy.from_dict({"bots": [entry], "policy": {}})
                path = Path(tmp, "config.toml")
                path.write_text(f"bots = [{json.dumps(entry)}]\n")
                with self.assertRaisesRegex(ValueError, "bots"):
                    Operator.load(str(path))

    def test_a_malformed_entry_admits_nobody(self):
        for author, ref in (("Zebradil", "release"), ("app/zebradil", ""), ("", ""), ("", "main")):
            with self.subTest(author=author, ref=ref):
                facts = pr(author=author, head_ref=ref)
                self.assertEqual(decide(facts, Policy(bots=self.BAD, table=POLICY.table))[0], IGNORE)


class TestBehindBase(unittest.TestCase):
    """A merge verdict left behind by an earlier merge in the same sweep updates its branch."""

    def merge(self, update_error: str = "") -> tuple[str, list[tuple[str, ...]]]:
        calls = []

        def gh(*args, check=True):
            calls.append(args)
            if args[:2] == ("pr", "update-branch") and update_error:
                raise GhError(update_error)
            if args[:2] == ("pr", "view"):
                return '{"state": "OPEN", "mergeStateStatus": "BEHIND"}'
            return ""

        args = mock.Mock(dry_run=False, agent="")
        with mock.patch("pr_autopilot.fetch_pr", return_value=pr()), \
                mock.patch("pr_autopilot.gh", side_effect=gh), \
                mock.patch("pr_autopilot.time.sleep"), \
                contextlib.redirect_stderr(io.StringIO()):
            return sweep_repo("o/r", [1], POLICY, args)[0].outcome, calls

    def test_behind_branch_is_updated(self):
        outcome, calls = self.merge()
        self.assertIn(("pr", "update-branch", "1", "--repo", "o/r"), calls)
        self.assertEqual(outcome, "behind base; branch updated, next sweep merges it if checks pass")

    def test_conflicting_update_is_reported(self):
        outcome, _ = self.merge(update_error="merge conflict between base and head")
        self.assertEqual(outcome, "not merged: BEHIND; update-branch failed: merge conflict between base and head")


class TestRunAgent(unittest.TestCase):
    def run_agent(self, command: str, timeout: float) -> tuple[str | None, str, float]:
        err = io.StringIO()
        started = datetime.now()
        with mock.patch("pr_autopilot.AGENT_HEARTBEAT", 0.2), contextlib.redirect_stderr(err):
            out = run_agent(command, "prompt", 7, timeout)
        return out, err.getvalue(), (datetime.now() - started).total_seconds()

    def test_prompt_goes_in_and_heartbeats_show_while_it_works(self):
        out, err, _ = self.run_agent("sleep 0.7; cat", timeout=5)
        self.assertEqual(out, "prompt")
        self.assertIn("#7: agent still running", err)

    def test_outliving_the_lease_kills_the_agent_not_just_its_shell(self):
        # A shell with a child: killing only the shell would leave `sleep` holding stdout for 30s.
        out, _, took = self.run_agent("sleep 30; echo late", timeout=0.5)
        self.assertIsNone(out)
        self.assertLess(took, 5)


if __name__ == "__main__":
    unittest.main()
