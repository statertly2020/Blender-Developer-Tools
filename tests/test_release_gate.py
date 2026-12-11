"""Exit-code tests for .github/scripts/release-gate.sh against a stubbed gh.

The gate must fail closed: any gh error, empty output, or unparseable output
blocks the release. Run: python tests/test_release_gate.py -v (needs bash).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GATE = REPO / ".github" / "scripts" / "release-gate.sh"
# Resolve now: on Windows CreateProcess would find System32\bash.exe (WSL) first.
BASH = shutil.which("bash")

# Fake gh: behaviour comes from env vars so each test sets one scenario.
#   FAKE_RUN     "<status> <conclusion>" for `gh run list --workflow validate.yml`
#   FAKE_SMOKE   the same for `--workflow blender-smoke.yml`
#   FAKE_CONTENT the same for `--workflow content-smoke.yml`
#   FAKE_PR      PR number for `gh api .../pulls` (empty = direct push)
#   FAKE_FILES   changed files for `gh api .../commits/SHA` or `.../compare/...`
#   FAKE_CHECKS  stdout for `gh pr checks`; FAKE_CHECKS_RC its exit code
#   FAKE_COMMITS the release range, newest first, for the compare call that
#                asks for commits; FAKE_COMMITS_RC its exit code
#   FAKE_EARLIER_SMOKE / FAKE_EARLIER_CONTENT  "<status> <conclusion>" of the
#                run on the commit "old1"; other commits but $SHA have no run
#   FAKE_*_FAIL_FIRST=N   exit 1 on the first N attempts of that read (#617)
#   FAKE_*_FAIL_ALWAYS=1  and exit 1 on every attempt
#     FAKE_RUN_/FAKE_SMOKE_/FAKE_CONTENT_     per workflow, newest run on $SHA
#     FAKE_EARLIER_                          the probe of an earlier commit
#     FAKE_PULLS_    `gh api .../pulls`      FAKE_CHECKS_   `gh pr checks`
#     FAKE_COMMITS_  the release range       FAKE_FILES_RC  the changed-file list
#   FAKE_GH_STATE the directory holding per-call attempt counters
FAKE_GH = r"""#!/usr/bin/env bash
# attempt KEY: bump this scenario's call counter, print the new value.
attempt() {
  f="${FAKE_GH_STATE:?}/$1.n"
  n=0
  [ -f "$f" ] && n=$(cat "$f")
  n=$((n + 1))
  echo "$n" > "$f"
  echo "$n"
}

# should_fail FIRST ALWAYS KEY: true when this attempt must exit non-zero.
should_fail() {
  if [ -n "${2:-}" ]; then
    return 0
  fi
  [ "$(attempt "$3")" -le "${1:-0}" ]
}

case "$1 $2" in
  "run list")
    wf=validate
    case " $* " in
      *" blender-smoke.yml "*) wf=smoke ;;
      *" content-smoke.yml "*) wf=content ;;
    esac
    # the gate asks for status alone when it probes an earlier commit
    earlier="none none"
    case " $* " in
      *" --commit ${SHA} "*) earlier="" ;;
    esac
    if [ -n "$earlier" ]; then
      if should_fail "${FAKE_EARLIER_FAIL_FIRST:-0}" "${FAKE_EARLIER_FAIL_ALWAYS:-}" "earlier-$wf"; then
        echo "HTTP 502 Bad Gateway" >&2
        exit 1
      fi
      case " $* " in
        *" --commit old1 "*)
          case "$wf" in
            smoke) earlier="${FAKE_EARLIER_SMOKE:-none none}" ;;
            content) earlier="${FAKE_EARLIER_CONTENT:-none none}" ;;
          esac ;;
      esac
      case " $* " in
        *" status,conclusion "*) echo "$earlier" ;;
        *) echo "${earlier%% *}" ;;
      esac
      exit 0
    fi
    case "$wf" in
      smoke) first="${FAKE_SMOKE_FAIL_FIRST:-0}"; always="${FAKE_SMOKE_FAIL_ALWAYS:-}" ;;
      content) first="${FAKE_CONTENT_FAIL_FIRST:-0}"; always="${FAKE_CONTENT_FAIL_ALWAYS:-}" ;;
      *) first="${FAKE_RUN_FAIL_FIRST:-0}"; always="${FAKE_RUN_FAIL_ALWAYS:-}" ;;
    esac
    if should_fail "$first" "$always" "head-$wf"; then
      echo "HTTP 502 Bad Gateway" >&2
      exit 1
    fi
    case "$wf" in
      smoke) echo "${FAKE_SMOKE:-completed success}" ;;
      content) echo "${FAKE_CONTENT:-completed success}" ;;
      *) echo "${FAKE_RUN:-completed success}" ;;
    esac ;;
  "api "*/pulls)
    if should_fail "${FAKE_PULLS_FAIL_FIRST:-0}" "${FAKE_PULLS_FAIL_ALWAYS:-}" pulls; then
      echo "HTTP 502 Bad Gateway" >&2
      exit 1
    fi
    echo "${FAKE_PR:-}" ;;
  "api "*)
    case "$*" in
      *".commits[].sha"*)
        if should_fail "${FAKE_COMMITS_FAIL_FIRST:-0}" "${FAKE_COMMITS_FAIL_ALWAYS:-}" commits; then
          echo "HTTP 502 Bad Gateway" >&2
          exit 1
        fi
        printf '%b\n' "${FAKE_COMMITS:-}"; exit "${FAKE_COMMITS_RC:-0}" ;;
    esac
    printf '%b\n' "${FAKE_FILES:-examples/a/a.py}"; exit "${FAKE_FILES_RC:-0}" ;;
  "pr checks")
    if should_fail "${FAKE_CHECKS_FAIL_FIRST:-0}" "${FAKE_CHECKS_FAIL_ALWAYS:-}" checks; then
      echo "HTTP 502 Bad Gateway" >&2
      exit 1
    fi
    printf '%s' "${FAKE_CHECKS:-}"; exit "${FAKE_CHECKS_RC:-0}" ;;
  *) echo "unexpected gh $*" >&2; exit 99 ;;
esac
"""


@unittest.skipIf(BASH is None, "bash not available")
class ReleaseGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        gh = Path(self.tmp.name) / "gh"
        gh.write_text(FAKE_GH, encoding="utf-8", newline="\n")
        gh.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def gate(self, **env):
        # Inherited FAKE_/GATE_ vars would leak one test's scenario into the
        # next; the retry pause is 0 so retry tests finish in milliseconds.
        full = {k: v for k, v in os.environ.items()
                if not k.startswith(("FAKE_", "GATE_"))}
        full.update(
            PATH=self.tmp.name + os.pathsep + full.get("PATH", ""),
            GITHUB_REPOSITORY="o/r",
            SHA="abc123",
            GATE_TIMEOUT="0",
            GATE_POLL="0",
            GATE_RETRY_SLEEP="0",
            FAKE_GH_STATE=self.tmp.name,
        )
        full.update(env)
        proc = subprocess.run(
            [BASH, GATE.as_posix()], env=full, capture_output=True, text=True
        )
        return proc.returncode, proc.stdout + proc.stderr

    def test_direct_push_with_green_validate_and_smoke_passes(self):
        code, out = self.gate(FAKE_PR="")
        self.assertEqual(code, 0, out)
        self.assertIn("Blender Smoke: success", out)

    def test_direct_push_with_red_smoke_blocks(self):
        code, out = self.gate(FAKE_PR="", FAKE_SMOKE="completed failure")
        self.assertEqual(code, 1)
        self.assertIn("Blender Smoke concluded 'failure'", out)

    def test_direct_push_with_no_smoke_run_times_out(self):
        code, out = self.gate(FAKE_PR="", FAKE_SMOKE="none none", SMOKE_TIMEOUT="0")
        self.assertEqual(code, 1)
        self.assertIn("Blender Smoke did not finish", out)

    def test_skill_only_direct_push_waits_for_content_smoke(self):
        # #447: SKILL.md is smoke-ignored ("**.md") but its tagged blocks run
        # in content-smoke.yml, which the gate must wait for.
        files = r"skills/vse-python/SKILL.md"
        code, out = self.gate(FAKE_PR="", FAKE_SMOKE="none none", FAKE_FILES=files)
        self.assertEqual(code, 0, out)
        self.assertIn("Content Smoke: success", out)
        code, out = self.gate(FAKE_PR="", FAKE_SMOKE="none none", FAKE_FILES=files,
                              FAKE_CONTENT="completed failure")
        self.assertEqual(code, 1)
        self.assertIn("Content Smoke concluded 'failure'", out)

    def test_example_only_direct_push_skips_content_smoke(self):
        code, out = self.gate(FAKE_PR="", FAKE_CONTENT="none none", CONTENT_TIMEOUT="0")
        self.assertEqual(code, 0, out)
        self.assertNotIn("Content Smoke", out)

    def test_docs_only_direct_push_skips_smoke(self):
        code, out = self.gate(
            FAKE_PR="", FAKE_SMOKE="none none", FAKE_FILES=r"README.md\ndocs/gallery/x.html"
        )
        self.assertEqual(code, 0, out)
        self.assertIn("only smoke-ignored paths", out)

    def test_docs_only_push_over_red_earlier_smoke_blocks(self):
        # #546: the release ships everything since the last tag. A docs-only
        # push has no smoke run, so the newest run in the range decides.
        docs = dict(FAKE_PR="", FAKE_SMOKE="none none", FAKE_CONTENT="none none",
                    FAKE_FILES=r"README.md", RANGE_BASE="v1.0.0",
                    FAKE_COMMITS=r"abc123\nold2\nold1\nold0")
        code, out = self.gate(**docs, FAKE_EARLIER_SMOKE="completed failure")
        self.assertEqual(code, 1, out)
        self.assertIn("Blender Smoke (earlier push, unreleased) concluded 'failure' for old1", out)
        code, out = self.gate(**docs, FAKE_EARLIER_SMOKE="completed success")
        self.assertEqual(code, 0, out)
        self.assertIn("Blender Smoke (earlier push, unreleased): success", out)
        # still running when the gate looks: wait, then give up
        code, out = self.gate(**docs, FAKE_EARLIER_SMOKE="in_progress none", SMOKE_TIMEOUT="0")
        self.assertEqual(code, 1, out)
        self.assertIn("did not finish for old1", out)

    def test_docs_only_push_over_red_earlier_content_smoke_blocks(self):
        docs = dict(FAKE_PR="", FAKE_SMOKE="none none", FAKE_CONTENT="none none",
                    FAKE_FILES=r"README.md", RANGE_BASE="v1.0.0",
                    FAKE_COMMITS=r"abc123\nold2\nold1\nold0")
        code, out = self.gate(**docs, FAKE_EARLIER_CONTENT="completed failure")
        self.assertEqual(code, 1, out)
        self.assertIn("Content Smoke (earlier push, unreleased) concluded 'failure' for old1", out)
        code, out = self.gate(**docs, FAKE_EARLIER_CONTENT="completed success")
        self.assertEqual(code, 0, out)

    def test_docs_only_push_with_no_earlier_runs_passes(self):
        code, out = self.gate(FAKE_PR="", FAKE_SMOKE="none none", FAKE_CONTENT="none none",
                              FAKE_FILES=r"README.md", RANGE_BASE="v1.0.0",
                              FAKE_COMMITS=r"abc123\nold2\nold0")
        self.assertEqual(code, 0, out)
        self.assertIn("Blender Smoke: no earlier run in v1.0.0..abc123", out)

    def test_unreadable_release_range_blocks(self):
        code, out = self.gate(FAKE_PR="", FAKE_SMOKE="none none", FAKE_FILES=r"README.md",
                              RANGE_BASE="v1.0.0", FAKE_COMMITS_RC="1")
        self.assertEqual(code, 1, out)
        self.assertIn("could not list the commits", out)

    def test_code_push_judges_its_own_smoke_not_an_earlier_red_one(self):
        # The head run tested the same tree; a fixed-forward push releases.
        code, out = self.gate(FAKE_PR="", RANGE_BASE="v1.0.0", FAKE_COMMITS=r"abc123\nold1",
                              FAKE_EARLIER_SMOKE="completed failure",
                              FAKE_FILES=r"examples/a/a.py\nskills/x/SKILL.md")
        self.assertEqual(code, 0, out)
        self.assertNotIn("earlier push", out)

    def test_manifest_and_mcp_only_direct_push_skips_smoke(self):
        # #495: a manifest or live-session change runs no Blender code.
        code, out = self.gate(
            FAKE_PR="", FAKE_SMOKE="none none", SMOKE_TIMEOUT="0",
            FAKE_FILES=r".claude-plugin/plugin.json\nlive-session/mcp.json\n.github/ISSUE_TEMPLATE/bug.yml",
        )
        self.assertEqual(code, 0, out)
        self.assertIn("only smoke-ignored paths", out)

    def test_gate_mirrors_smoke_paths_ignore(self):
        # release-gate.sh decides "no smoke run to wait for" from its own copy
        # of blender-smoke.yml's paths-ignore; the two must not drift.
        import re
        import yaml
        wf = yaml.safe_load((REPO / ".github" / "workflows" / "blender-smoke.yml")
                            .read_text(encoding="utf-8"))
        on = wf.get("on", wf.get(True))
        for event in ("push", "pull_request"):
            globs = on[event]["paths-ignore"]
            want = {g.replace("**.", "*.").replace("/**", "/*") for g in globs}
            case = re.search(r"^\s*([^\n]*\*\.md\|[^\n]*)\) ;;", GATE.read_text(encoding="utf-8"), re.M)
            self.assertIsNotNone(case, "release-gate.sh smoke-ignored case line not found")
            self.assertEqual(set(case.group(1).split("|")), want, event)

    def test_gate_mirrors_content_smoke_paths(self):
        # content_smoke_applies is release-gate.sh's copy of content-smoke.yml's
        # positive `paths` filter; a path added to one must reach the other (#537).
        import re
        import yaml
        wf = yaml.safe_load((REPO / ".github" / "workflows" / "content-smoke.yml")
                            .read_text(encoding="utf-8"))
        on = wf.get("on", wf.get(True))
        body = GATE.read_text(encoding="utf-8").split("content_smoke_applies() {", 1)[1]
        case = re.search(r"^\s*([^\n]*\|[^\n]*)\) return 0 ;;", body, re.M)
        self.assertIsNotNone(case, "content_smoke_applies case line not found")
        have = set(case.group(1).split("|"))
        for event in ("push", "pull_request"):
            want = {g.replace("/**", "/*") for g in on[event]["paths"]}
            self.assertEqual(have, want, event)

    def test_content_smoke_paths_cover_every_module_run_content_imports(self):
        # #617: the job judges what tests/smoke/run_content.py's own modules
        # decide. protocol.py classifies a falsifier, so a change to it must
        # reach the job -- and the gate must wait for that job.
        import ast
        import re
        import yaml
        mods = set()
        src = (REPO / "tests" / "smoke" / "run_content.py").read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                if (REPO / "tests" / "smoke" / f"{node.module}.py").is_file():
                    mods.add(f"tests/smoke/{node.module}.py")
        self.assertTrue(mods, "run_content.py imports no local tests/smoke module")
        self.assertIn("tests/smoke/snippet_checks.py", mods)
        self.assertIn("tests/smoke/protocol.py", mods)

        wf = yaml.safe_load((REPO / ".github" / "workflows" / "content-smoke.yml")
                            .read_text(encoding="utf-8"))
        on = wf.get("on", wf.get(True))
        for event in ("push", "pull_request"):
            want = {g.replace("/**", "/*") for g in on[event]["paths"]}
            self.assertEqual(mods - want, set(), f"{event} paths miss {sorted(mods - want)}")

        body = GATE.read_text(encoding="utf-8").split("content_smoke_applies() {", 1)[1]
        case = re.search(r"^\s*([^\n]*\|[^\n]*)\) return 0 ;;", body, re.M)
        self.assertIsNotNone(case, "content_smoke_applies case line not found")
        have = set(case.group(1).split("|"))
        self.assertEqual(mods - have, set(),
                         f"content_smoke_applies misses {sorted(mods - have)}")

    def test_content_smoke_applies_matches_protocol_change(self):
        # The path #617 is about: a protocol.py-only push must wait for
        # content smoke, not slip through as "nothing to test".
        code, out = self.gate(FAKE_PR="", FAKE_FILES=r"tests/smoke/protocol.py")
        self.assertEqual(code, 0, out)
        self.assertIn("Content Smoke: success", out)

    def test_transient_gh_run_list_failure_is_retried(self):
        # #617: a 5xx on the read must not be read as "no run yet".
        code, out = self.gate(FAKE_PR="", FAKE_RUN_FAIL_FIRST="2")
        self.assertEqual(code, 0, out)
        self.assertIn("Validate: success", out)
        self.assertIn("attempt 1/3", out)

    def test_persistent_gh_run_list_failure_blocks(self):
        code, out = self.gate(FAKE_PR="", FAKE_RUN_FAIL_ALWAYS="1")
        self.assertEqual(code, 1, out)
        self.assertIn("::error::could not read runs for validate.yml", out)

    def test_persistent_gh_run_list_failure_for_content_smoke_blocks(self):
        code, out = self.gate(FAKE_PR="", FAKE_SMOKE="completed success",
                              FAKE_FILES=r"skills/x/SKILL.md",
                              FAKE_CONTENT_FAIL_ALWAYS="1")
        self.assertEqual(code, 1, out)
        self.assertIn("::error::could not read runs for content-smoke.yml", out)

    def test_transient_failure_probing_an_earlier_run_is_retried(self):
        docs = dict(FAKE_PR="", FAKE_SMOKE="none none", FAKE_CONTENT="none none",
                    FAKE_FILES=r"README.md", RANGE_BASE="v1.0.0",
                    FAKE_COMMITS=r"abc123\nold2\nold1")
        code, out = self.gate(**docs, FAKE_EARLIER_FAIL_FIRST="1",
                              FAKE_EARLIER_SMOKE="completed success")
        self.assertEqual(code, 0, out)
        self.assertIn("Blender Smoke (earlier push, unreleased): success", out)

    def test_persistent_failure_probing_an_earlier_run_blocks(self):
        code, out = self.gate(FAKE_PR="", FAKE_SMOKE="none none", FAKE_CONTENT="none none",
                              FAKE_FILES=r"README.md", RANGE_BASE="v1.0.0",
                              FAKE_COMMITS=r"abc123\nold2\nold1",
                              FAKE_EARLIER_FAIL_ALWAYS="1")
        self.assertEqual(code, 1, out)
        self.assertIn("::error::could not read runs for blender-smoke.yml", out)

    def test_transient_pulls_failure_is_retried(self):
        code, out = self.gate(FAKE_PULLS_FAIL_FIRST="1", FAKE_PR="7", FAKE_CHECKS="3:")
        self.assertEqual(code, 0, out)
        self.assertIn("3 checks passed", out)

    def test_persistent_pulls_failure_blocks(self):
        code, out = self.gate(FAKE_PULLS_FAIL_ALWAYS="1", FAKE_PR="7", FAKE_CHECKS="3:")
        self.assertEqual(code, 1, out)
        self.assertIn("::error::could not read the pull requests for abc123", out)

    def test_transient_pr_checks_failure_is_retried(self):
        # gh exits non-zero when checks are pending, so only an unreadable
        # output may be retried: the first attempt returns garbage here.
        code, out = self.gate(FAKE_PR="7", FAKE_CHECKS="3:", FAKE_CHECKS_FAIL_FIRST="1")
        self.assertEqual(code, 0, out)
        self.assertIn("3 checks passed", out)

    def test_failing_checks_are_not_retried_away(self):
        code, out = self.gate(FAKE_PR="7", FAKE_CHECKS="3:smoke=fail", FAKE_CHECKS_RC="1")
        self.assertEqual(code, 1, out)
        self.assertIn("smoke=fail", out)
        self.assertNotIn("unreadable", out)

    def test_transient_release_range_failure_is_retried(self):
        code, out = self.gate(FAKE_PR="", FAKE_SMOKE="none none", FAKE_CONTENT="none none",
                              FAKE_FILES=r"README.md", RANGE_BASE="v1.0.0",
                              FAKE_COMMITS=r"abc123\nold1",
                              FAKE_COMMITS_FAIL_FIRST="1")
        self.assertEqual(code, 0, out)
        self.assertIn("no earlier run in v1.0.0..abc123", out)

    def test_unreadable_changed_file_list_waits_for_smoke(self):
        # Fail toward waiting: an unreadable compare must not skip the job.
        code, out = self.gate(FAKE_PR="", FAKE_FILES_RC="1")
        self.assertEqual(code, 0, out)
        self.assertIn("Blender Smoke: success", out)

    def test_truncated_file_list_waits_for_smoke(self):
        # 300 docs paths is the API's cap: a code change may sort after them.
        many = r"\n".join(f"docs/gallery/p{i:03d}.html" for i in range(300))
        code, out = self.gate(FAKE_PR="", FAKE_SMOKE="none none", SMOKE_TIMEOUT="0",
                              FAKE_FILES=many)
        self.assertEqual(code, 1)
        self.assertIn("Blender Smoke did not finish", out)

    def test_299_docs_files_still_skip_smoke(self):
        many = r"\n".join(f"docs/gallery/p{i:03d}.html" for i in range(299))
        code, out = self.gate(FAKE_PR="", FAKE_SMOKE="none none", FAKE_FILES=many)
        self.assertEqual(code, 0, out)
        self.assertIn("only smoke-ignored paths", out)

    def test_red_validate_blocks(self):
        code, out = self.gate(FAKE_RUN="completed failure")
        self.assertEqual(code, 1)
        self.assertIn("Validate concluded 'failure'", out)

    def test_all_checks_green_passes(self):
        code, out = self.gate(FAKE_PR="7", FAKE_CHECKS="3:")
        self.assertEqual(code, 0, out)
        self.assertIn("3 checks passed", out)

    def test_pr_merge_over_red_earlier_smoke_blocks(self):
        # #592: a PR merge releases the whole range too. Its own checks say
        # nothing about an earlier direct push whose smoke run went red.
        pr = dict(FAKE_PR="7", FAKE_CHECKS="3:", RANGE_BASE="v1.0.0",
                  FAKE_COMMITS=r"abc123\nold2\nold1\nold0")
        code, out = self.gate(**pr, FAKE_EARLIER_SMOKE="completed failure")
        self.assertEqual(code, 1, out)
        self.assertIn("Blender Smoke (earlier push, unreleased) concluded 'failure' for old1", out)
        code, out = self.gate(**pr, FAKE_EARLIER_CONTENT="completed failure")
        self.assertEqual(code, 1, out)
        self.assertIn("Content Smoke (earlier push, unreleased) concluded 'failure' for old1", out)
        code, out = self.gate(**pr, FAKE_EARLIER_SMOKE="completed success",
                              FAKE_EARLIER_CONTENT="completed success")
        self.assertEqual(code, 0, out)
        self.assertIn("3 checks passed", out)

    def test_failing_check_blocks(self):
        code, out = self.gate(FAKE_PR="7", FAKE_CHECKS="3:smoke=fail", FAKE_CHECKS_RC="1")
        self.assertEqual(code, 1)
        self.assertIn("smoke=fail", out)

    def test_gh_error_with_no_output_blocks(self):
        code, out = self.gate(FAKE_PR="7", FAKE_CHECKS="", FAKE_CHECKS_RC="1")
        self.assertEqual(code, 1)
        self.assertIn("could not read checks", out)

    def test_garbage_output_blocks(self):
        code, _ = self.gate(FAKE_PR="7", FAKE_CHECKS="HTTP 502 Bad Gateway")
        self.assertEqual(code, 1)

    def test_zero_checks_blocks(self):
        self.assertEqual(self.gate(FAKE_PR="7", FAKE_CHECKS="0:")[0], 1)


if __name__ == "__main__":
    unittest.main()
