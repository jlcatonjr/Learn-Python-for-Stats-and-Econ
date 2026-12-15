<!-- AGENTTEAMS:BEGIN content v=1 -->
# GitHub Workflows and Merge Strategy Reference

This reference defines safe GitHub interaction and merge procedures for LearnPythonStatsEcon.

## Official Sources

- About Git: https://docs.github.com/en/get-started/using-git/about-git
- About pull requests: https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/proposing-changes-with-pull-requests/about-pull-requests
- About pull request merges: https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/incorporating-changes-from-a-pull-request/about-pull-request-merges
- Merge methods on GitHub: https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/about-merge-methods-on-github
- Resolving merge conflicts on GitHub: https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/addressing-merge-conflicts/resolving-a-merge-conflict-on-github
- About protected branches: https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches
- About rulesets: https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/about-rulesets
- About required status checks: https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-required-status-checks

## Merge Strategy Matrix

| Strategy | Use When | Risk Profile | Required Checks |
|---|---|---|---|
| Merge commit | Preserve full branch history | Medium (history noise) | CI green, reviewer approval, branch protections satisfied |
| Squash merge | Keep linear and compact history | Low/Medium (context compression) | CI green, PR description captures scope |
| Rebase merge | Keep linear history and individual commits | Medium/High (history rewrite complexity) | CI green, no policy conflict with branch/rulesets |
| Fast-forward (local) | Branch is directly ahead with no divergence | Low | Verify no hidden divergence (`git fetch`, compare refs) |

## Careful Merge Protocol

1. Confirm branch and ruleset constraints before selecting merge method.
2. Verify required status checks are passing.
3. Confirm review requirements and approval state are satisfied.
4. Check for merge conflicts and resolve using GitHub or local workflow as appropriate.
5. Complete merge according to project policy (merge/squash/rebase).
6. Run post-merge verification — including **CI/CD deployment verification** (see the next section) when the push/merge triggers Actions — and document noteworthy decisions for auditability.
7. Dispose of the merged branch per `references/branch-lifecycle.reference.md` (post-merge step: `agentteams --branch-post-merge <branch>`), and record `Branch disposition`.

## Pull-Request Merges

A direct `gh pr merge` goes through the constitutional gate's prompt. For `agentteams --merge-pr <N>` (a pull-request
merge into the integration branch under the operator-signed authorization), see the constitution's
*Integration-branch merge authorization* section.

## Post-Merge / Post-Push CI/CD Deployment Verification

**Distinct from pre-merge required status checks** (which *gate* the merge, above): this verifies the GitHub Actions runs that the push/merge itself **triggers** on the target branch — CI **and** deployment workflows (Pages, release, container/package publish, environment deploys). Those runs only come into existence *after* the ref updates, so a green pre-merge PR does not imply a green deployment.

**Applies only when** the operation pushed or merged to a branch, **and** the repository has workflows (`.github/workflows/*.yml`), **and** run status is reachable (the GitHub REST API, or `gh` if installed and authenticated — directly, or through a **Sandbox Operator Handoff** when the agent sandbox cannot reach it; see `references/sandbox-handoff.reference.md`). Otherwise skip and record `N/A` — "unreachable from the sandbox" is not a skip.

**Tooling preference — `gh` when it is authenticated, else `git` and the REST API.** Use the `git` CLI for all ref/SHA/push work. Read run status with `gh` when `gh auth status` succeeds (the constitution's GitHub management section authorizes it); `gh` is often **absent or unauthenticated** in headless CI, cron and sandboxed environments, so verification must never *depend* on it: there, use the GitHub REST API (`curl https://api.github.com/...`). The `gh` forms below are given beside the REST ones. Likewise prefer `git push` over any `gh`-mediated push; when an HTTPS remote has no stored credentials, an SSH remote (`git@github.com:<owner>/<repo>.git`) often still authenticates.

**Procedure:**

1. **Identify the target and the pushed commit with `git`:** `git rev-parse HEAD` (the SHA whose runs you must verify) and `git remote get-url origin` (→ `<owner>/<repo>`).
2. **Find the triggered run(s)** for that commit on the target branch — expect roughly one run per workflow (e.g. a CI run *and* a deploy run):
   - REST: `curl -s "https://api.github.com/repos/<owner>/<repo>/actions/runs?per_page=20"`, then select the entries whose `head_sha` matches the pushed commit and record each run's `id`, `name`, `status`, `conclusion`.
   - (`gh` fallback: `gh run list --branch <branch> --limit 10`.)
3. **Wait for completion** and read the verdict — do not declare the operation done while a run is `queued`/`in_progress`:
   - REST: poll `curl -s "https://api.github.com/repos/<owner>/<repo>/actions/runs/<run-id>"` until `.status == "completed"`, then require `.conclusion == "success"`.
   - (`gh` fallback: `gh run view <run-id> --json status,conclusion,jobs`; `gh run watch <run-id>` blocks until completion when interactive.)
4. **On `failure`/`cancelled`/`timed_out`:**
   - Identify the failing step(s): REST `curl -s "https://api.github.com/repos/<owner>/<repo>/actions/runs/<run-id>/jobs"` → the `jobs[].steps[]` whose `conclusion` is `failure` (full logs need an authenticated token: `curl -H "Authorization: Bearer $GITHUB_TOKEN" .../actions/runs/<run-id>/logs` returns a zip). (`gh` fallback: `gh run view <run-id> --log-failed`.) Diagnose the root cause.
   - Fix the cause (code, config, or workflow), commit, and re-push with `git push`; the new push triggers a fresh run — re-verify from step 1. Iterate until green.
   - Re-run **only** for a confirmed transient/infrastructure flake, never to mask a real failure: re-push, or `gh run rerun <run-id>` (`--failed`) / REST `curl -X POST -H "Authorization: Bearer $GITHUB_TOKEN" .../actions/runs/<run-id>/rerun` when available.
   - Escalate to the orchestrator / `@security` if the fix is risky, ambiguous, or out of scope. **Deployment** workflow success (Pages/release/publish) is the binding outcome — a failed deploy means the change is not live and the operation is **not complete**.
5. **Cross-repo guard:** if a fix requires pushing to a repository other than this project's own (LearnPythonStatsEcon), that re-push is a cross-repository write — route it through `@repo-liaison` + `@security` (the orchestrator's cross-repository-writes rule) before pushing.

## CI Cost Checklist

GitHub Actions cost grows with the **number of trigger events**, not with how much code each event carries.
Every `pull_request` event (open, each push, reopen) and every push to a CI-triggering branch runs the whole
workflow. Before adding or changing a workflow, and when Actions spend is a concern, check:

1. **Triggers.** Filter `pull_request` to the branches that need cloud CI (`branches: [<default branch>]`).
   Keep `push` triggers off `'**'`: a trigger matching every branch bills each feature-branch push.
2. **Superseded runs.** Give PR CI `concurrency: { group: ci-${{ github.ref }}, cancel-in-progress:
   ${{ github.event_name == 'pull_request' }} }`, so a new push cancels the old run. Do **not** add it to
   watcher or audit workflows whose verdict must survive (a cancelled run leaves no verdict).
3. **Expensive runners.** On private repositories, macOS and Windows minutes cost a multiple of Linux minutes
   (check the current rates in GitHub's *Billing for GitHub Actions*). Run those jobs only where they decide a
   merge (the PR into the default branch, tags), and run the rest locally.
4. **Irrelevant changes.** Use `paths` / `paths-ignore` so documentation-only changes skip the test matrix, and
   code-only changes skip the docs build. Skip draft PRs (`if: github.event.pull_request.draft == false`), and add
   `ready_for_review` to the `pull_request` trigger's `types` (beside `opened`, `synchronize`, `reopened`), so
   marking the PR ready runs the jobs the draft skipped.
5. **Bookkeeping pushes.** `[skip ci]` in a commit message skips `push` and `pull_request` runs. Keep it off
   any merge that deploys.

   **Required checks and the skips in 4 and 5.** Before adding a skip, check which jobs the default branch requires
   (`gh api repos/<owner>/<repo>/rules/branches/<default branch>` for rulesets, and
   `gh api repos/<owner>/<repo>/branches/<default branch>/protection/required_status_checks` for classic branch
   protection, which needs admin read). A workflow skipped
   by `paths` / `paths-ignore` or `[skip ci]` does not report its checks, so a required one stays *Expected* and the
   PR cannot merge. A job skipped by an `if:` condition (the draft skip) reports *Success*, so a required check
   can pass without having run. Keep required jobs out of path-filtered workflows, or give them an always-running
   job that decides inside its steps whether to do the work, and confirm the checks ran on the head SHA before
   merging.
6. **Schedules.** A scheduled job runs whether or not anything changed. Review its frequency, and whether it
   can exit early when the default branch has not moved.
7. **Batching.** Fewer, larger merges to the default branch cost less than many small ones. The
   **integration-branch model** (brief `git_workflow.branch_model: "integration"`) merges feature branches
   locally into an integration branch and advances the default branch only through a release PR.

Public repositories run standard GitHub-hosted runners free, so on those the levers above mostly buy speed.
Read the actual spend (Settings → Billing → Usage, by repository and runner OS) before and after a change.

## Conflict Handling Decision Tree

1. If conflict is simple and fully represented in changed files, resolve in GitHub UI.
2. If conflict spans generated files, templates, or multi-step refactors, resolve locally with full test and lint checks.
3. If conflict resolution changes architecture or policies, route through orchestrator + adversarial + conflict-auditor before final merge.

## Audit Logging Requirements

For each merge or rebase event, record:

- Source branch and target branch
- Merge method selected and rationale
- Conflict status (none / resolved in UI / resolved locally)
- Required status check snapshot (pass/fail) — the pre-merge gating checks
- Triggered CI/CD run id + conclusion (the post-merge deployment run, `success`/`failure`, or `N/A — no workflows`)
- Resulting commit hash(es)

These records support ex-post audit and incident reconstruction.
<!-- AGENTTEAMS:END content -->
