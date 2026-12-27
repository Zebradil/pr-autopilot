# Operator manual

Sections marked *(planned)* have no code behind them yet. Everything else is implemented in `pr_autopilot.py` and
covered by `tests/`.

## Verdicts

The engine emits exactly one verdict per pull request, ordered here from permissive to conservative. Agents may move
a verdict down this list, never up; only a human, by changing labels, moves it up. A new commit on an escalated pull
request gets a new verdict (see **Escalation**).

| Verdict | Meaning | Action taken |
|---|---|---|
| `merge` | Policy allows this update and the checks agree | Approve, merge, delete branch |
| `gate` | A gate must be satisfied first | Trigger the gate, re-evaluate next sweep |
| `wait` | Checks pending, draft, or mergeability unknown | Retry next sweep |
| `repair` | Checks failed and policy allows an attempted fix | Dispatch the agent |
| `escalate` | A human is needed | Comment with findings, label, stop until the head changes |
| `hold` | Repository or pull request paused | Wait for the pause to end |

`ignore` covers pull requests that are not from an allowlisted bot, or not from the branch its entry names. There is deliberately no verdict that closes a
pull request: a closed Renovate pull request comes back, and dropping an update is a human decision.

## Policy file

Lives in the governed repository at `.github/pr-autopilot.toml`.

```toml
enabled = true

# Documentation only — the engine does not read this table. It records what onboarding
# concluded about the repository and why the policy below looks the way it does.
[risk]
release_mode      = "release-please"   # none | manual | auto-from-main | release-please
deploys_from_main = false
test_confidence   = "high"             # none | low | high
criticality       = "normal"           # low | normal | high

# The only thing the engine consults. Values are verdicts.
[policy]
patch       = "merge"
minor       = "merge"
major       = "escalate"
digest      = "merge"
lockfile    = "merge"
review_when = []                       # ["major"] | ["low-confidence"]  (planned)
allow_without_checks = false           # merge even when no checks ran at all

# Overrides for upgrades from one manager; a class absent here falls back to [policy].
[policy.github-actions]
major       = "merge"

[limits]
max_merges  = 10                       # per sweep, per repository
max_repairs = 3                        # agent dispatches per sweep
attempt_cap = 2                        # repair attempts per PR, never reset; past it, a red PR escalates

[repair]
strategy = "bot-branch"                # bot-branch | side-pr
```

A pull request carrying several upgrades takes the most conservative verdict among them.

A table under `[policy]` is keyed by manager: Renovate's manager name from the metadata marker (`github-actions`,
`npm`, `cargo`, …), or Dependabot's ecosystem name from its branch (`dependabot/github_actions/...` gives
`github_actions`). An upgrade whose manager is unknown — an older marker, a body table, a lock-file-only diff —
uses `[policy]` alone.

Setting `enabled = false` pauses the repository. Labelling a single pull request `autopilot/hold` pauses that pull
request. Even during a pause, a live sweep switches off auto-merge left on by its own GitHub App
([ADR 0021](./adr/0021-only-a-sweep-merges.md)). If cleanup fails, the sweep reports the error and defers the pull
request to the next sweep.

## Labels

Labels are the human control surface and the only way to hand control back to the autopilot.

| Label | Set by | Meaning |
|---|---|---|
| `autopilot/hold` | human | Pause this pull request except for auto-merge cleanup |
| `autopilot/escalated` | engine | Needs a human; the autopilot has stopped until a new commit |
| `autopilot/repairing` | engine | An agent holds a lease on this pull request |
| `autopilot/gated` | engine | Waiting on a gate |
| `autopilot/reviewed-ok` | human | The current commit is cleared; the next sweep may merge it |

## Escalation

Only auto-merge cleanup runs while the head stays at the escalated commit. Once the head changes,
whoever pushed, the next sweep decides it again like any other, and it can merge, be repaired or escalate:

- Any verdict on the new head except `hold` and `escalate` removes `autopilot/escalated`. A new escalation
  keeps the label and edits the state comment, so nobody is notified twice for the same finding.
- `attempt_cap` counts repair attempts over the life of the pull request. An update does not reset it: past the cap, an
  updated pull request can still merge on green checks, but every `repair` verdict escalates, one from the policy table
  included. The same holds for a pull request a human cleared with `autopilot/reviewed-ok`.
- What the repair agent pushed is not an update. If the sweep could not read which commit that was, only a human lifts
  that escalation; later ones are not affected.
- The new head counts once the pull request and its branch report the same commit. Until then, and when the branch cannot
  be read (a deleted or private fork), the pull request stays escalated.
- A draft, `autopilot/hold` and `enabled = false` pause the pull request and leave the escalation as it is. When the
  pause ends, an updated pull request is decided again and an unchanged one stays escalated.
- An escalation by 1.5.0 or older has no recorded head. The next sweep decides it again once, except after a repair
  attempt: then it waits for a human, and so does a label without a state comment.

To hand a pull request back without a new commit, remove the label. At the cap, or when policy escalates the update, add
`autopilot/reviewed-ok` as well, once the checks are green and there are no conflicts
([ADR 0018](./adr/0018-an-update-reopens-an-escalation.md)).

## Clearance

`autopilot/reviewed-ok` clears the commit it was added on. It replaces the policy verdict with `merge` and lets the pull
request past the repair cap and a non-empty plan, but not past failing checks, conflicts or missing checks.

A push after the label ends the clearance, whoever pushed. The next sweep decides the pull request as if the label were
absent, removes it and says so in the state comment. Add the label again to clear the new commit. That includes the
commit the autopilot makes when it updates a branch that fell behind its base.

When the sweep cannot tell whether the label or the push came first, the label stays but does not count
([ADR 0020](./adr/0020-a-clearance-covers-one-commit.md)).

## State

Per-pull-request state lives in a sticky comment carrying a hidden JSON marker — attempt count, escalation reason, the
commits that were escalated and left by the repair agent, and the timestamped lease that stops a second sweep from
dispatching a second agent. There is no local state file: a sweep from a laptop and a sweep from CI must behave
identically.

## Triggers

All three run the same command.

- **Manual**: `pr-autopilot sweep [PR...]`, with `--dry-run` to see verdicts without acting.
- **Scheduled**: a workflow on `schedule`, or a cron entry, sweeping a repository or a fleet.
- **Reactive**: a workflow on `pull_request` events passing the single pull request number.

The fleet — which repositories a scheduled sweep covers — is an explicit list in the operator file.

## Operator file

Lives outside any governed repository: `--config FILE`, else `$PR_AUTOPILOT_CONFIG`, else
`$XDG_CONFIG_HOME/pr-autopilot/config.toml` (default `~/.config/pr-autopilot/config.toml`). It is read on every sweep when present, since its `bots` is the default
allowlist, so a malformed file fails every sweep. Template: [`templates/config.toml`](../templates/config.toml).

```toml
bots = ["acme-renovate"]        # default allowlist for every policy that does not set `bots`
atlantis = ["acme-atlantis"]    # default Atlantis logins for every policy that does not set `atlantis`
default = "infra"               # preset for a repository nothing else governs; omit to skip those
octo_sts = "sts.acme.dev"       # onboarding wires workflows to this octo-sts (see **Identity**)
app = "acme-pr-autopilot"       # onboarding links this App's installation page (see **Identity**)

[presets.infra.policy]          # a preset is a whole policy body
patch = "merge"
major = "escalate"

[repos."acme/platform"]         # the fleet; each entry says what governs the repository
preset = "infra"
[repos."acme/tuned"]
policy = "policies/tuned.toml"  # relative to the operator file
[repos."acme/web"]              # nothing: the repository's own .github/pr-autopilot.toml
```

Presets exist for the stretch between "curious" and "onboarded": one operator can dry-run dozens of repositories
with a handful of risk profiles and no commit in any of them. Onboarding then writes the chosen body into the
repository and the entry loses its `preset`.

Resolution for one repository, first match wins: `--policy FILE`, `--preset NAME`, the entry's `policy`, the
entry's `preset`, the in-repo file, the operator file's `default`. A repository with none of these is skipped with a
message. `default` applies to real runs too, so setting it is the operator's opt-in for every repository swept.

A policy may set its own `bots = [...]`; otherwise the operator file's list applies, and without an operator file
the default is `renovate`, `dependabot`, `zebradil-pult-dep` (the dependency bot of
[pult](https://github.com/Zebradil/pult)) and `zebradil@automation/flake-update`. Names compare on the bare login (see
**Facts**). `atlantis = [...]` works the same way, with no logins as the default (see **Gates**).

An entry `login@branch` admits only pull requests that App opened from that branch, for an App that opens more than
dependency updates. The default one is the weekly `flake.lock` update of
[nix-ci](https://github.com/Zebradil/nix-ci); its App opens release pull requests too, and those stay untouched. The
repository's `lockfile` verdict decides the update. To run nix-ci with an App of your own, list it the same way
([ADR 0019](./adr/0019-a-bot-entry-may-name-its-branch.md)). An entry without a login, or with nothing after the `@`,
fails the sweep.

## Facts

Update class comes from the bot, not from prose, in this order:

1. The JSON metadata marker onboarding asks Renovate to emit (`<!-- pr-autopilot:upgrades [...] -->`). It also
   carries the manager that manager overrides are keyed by.
2. The update-class column of the bot's own table, whichever of the four known layouts it uses.
3. Version arithmetic over the two versions the bot printed. A `0.x` minor bump counts as major; a downgrade, an
   unreadable version or a missing side counts as `unknown`.
4. The diff, only when the body names no upgrade at all: a pull request whose changed files are all lock files
   (`flake.lock`, `package-lock.json`, `Cargo.lock`, `poetry.lock`, `uv.lock`, `go.sum`, …) is `lockfile`. This is
   how a home-grown `nix flake update` or `npm update` job gets a class without a Renovate body.

`unknown` has no entry in the default policy table, so it escalates. Nothing reads release notes in steady state.

A pull request with **no checks at all** escalates rather than merging: an empty check list is not a green one. Set
`allow_without_checks = true` for repositories that have no CI and want updates merged anyway.

Bot identity is compared on the bare name, because `gh` spells the same bot `app/renovate` or `renovate[bot]`
depending on which command produced the payload. The author has to be a GitHub App: a plain `renovate` is a person's
login, and a pull request from one is never touched, also when `bots` lists that login.

## Gates

A gate is anything beyond green checks that must hold before merging — canonically an infrastructure plan that must
show no changes. A non-empty plan is an escalation, not a failure.

A pull request carrying an `atlantis/plan` check is gated on Atlantis, unless the check reports `0/0 projects` (the diff
touches no Atlantis project, so no plan comment is posted); without that check, plan comments are not
read. The engine takes the latest plan comment (a plan split over several comments counts as one) and merges only
when its summary line reads `0 with changes` and `0 failed`. No plan comment, or one without a summary, escalates. `autopilot/reviewed-ok` overrides a non-empty plan.

`atlantis = [...]` lists the logins Atlantis comments as; plan comments by anyone else are ignored. Unset, any
commenter's plan counts, so anyone able to comment could post a clean summary. Set it on any repository where
people outside the team can comment.

## The agent *(planned)*

The engine runs whatever command the operator configured (`claude -p`, `opencode run`, `cursor-agent`, …) with a
rendered prompt. The agent reads, edits and pushes code; it prints one JSON line and exits:

```json
{"outcome": "fixed|needs-human|gave-up", "summary": "...", "verdict_floor": "escalate"}
```

Unparseable output is treated as `needs-human`. Labels, comments, approvals and merges are the engine's job.

The prompt goes to the agent on stdin, and the engine reads the agent's stdout. The agent's stderr is not captured,
so anything it logs there appears live. The engine prints a "still running" line every 30 seconds. An agent that runs
past `lease_minutes` is killed with its whole process group and recorded as `needs-human`: once the lease expires,
another sweep may dispatch a second agent on the same pull request.

## Identity

The engine reads `GH_TOKEN` like `gh` does. For an organisation, install a GitHub App and use its installation
token. A fine-grained personal access token is the accepted shortcut for personal repositories. The built-in Actions
token cannot approve pull requests unless the organisation has enabled that, so repositories whose protection
requires an approval need an identity of their own.

The `Zebradil/pr-autopilot` action takes the token in one of three ways. Each needs the same App (or token)
permissions, listed below; they differ in where the credential lives and what each repository has to carry.

| Path                          | Credential lives in                      | Per-repository setup                 | Fits                                    |
| ----------------------------- | ---------------------------------------- | ------------------------------------ | --------------------------------------- |
| App key in secrets            | Every repository, or organisation secrets | A variable and a secret              | Organisations; a few personal repos     |
| [octo-sts](#octo-sts)         | One octo-sts service you run             | None                                 | Many repositories on a personal account |
| [Token](#the-token-shortcut)  | Every repository                         | A secret                             | Early testing                           |

The workflow templates wire the first and the last: set the `PR_AUTOPILOT_CLIENT_ID` repository **variable** and the
`PR_AUTOPILOT_APP_PRIVATE_KEY` secret and the action mints an installation token per run, or leave the variable
unset and it falls back to the `PR_AUTOPILOT_TOKEN` secret. octo-sts replaces both inputs with a step that fetches
the token; onboarding writes that step when the operator file asks for it.

### Permissions

Repository permissions, both for a GitHub App and for a fine-grained personal access token:

| Permission      | Access         | Why                                                                          |
| --------------- | -------------- | ---------------------------------------------------------------------------- |
| Metadata        | Read           | Mandatory; GitHub selects it automatically.                                    |
| Contents        | Read and write | Reads `.github/pr-autopilot.toml` and push times; merges, and deletes the merged branch. |
| Pull requests   | Read and write | Reads bot pull requests, approves, merges, labels, writes the state comment.   |
| Actions         | Read           | `gh` reads each check run's workflow name (`checkSuite.workflowRun`).          |
| Checks          | Read           | The check-run half of the check rollup a verdict is computed from.             |
| Commit statuses | Read           | The legacy-status half of the same rollup.                                     |
| Issues          | Read and write | `pr_autopilot.py labels` creates labels, which are an Issues endpoint.         |
| Workflows       | Write          | Only where bot pull requests touch `.github/workflows/`.                       |

No account permissions, no organisation permissions, no webhook.

Workflows write is the one to think about: a GitHub Actions version bump edits a workflow file, and an App without
that permission cannot merge it (believed correct, verify before relying on it). Repositories whose bots only touch
application dependencies do not need it.

### Creating the App

An App belongs to a personal account or an organisation and is then *installed* on the repositories it may act on.
Create it once and install it on every repository the autopilot governs.

1. **Settings → Developer settings → GitHub Apps → New GitHub App.** For an organisation, the same page under the
   organisation's settings, so the App is owned by the organisation rather than by you.
2. **Name** it something recognisable in the audit log and on the approvals it leaves — `pr-autopilot` if free,
   otherwise `pr-autopilot-<account>`; the name is global. **Homepage URL** is required but unused: this repository's
   URL does.
3. **Webhook: uncheck Active.** The engine polls; nothing calls back.
4. **Repository permissions:** the table above.
5. **Where can this GitHub App be installed:** *Only on this account*.
6. **Create GitHub App**, then note the **Client ID** from the App's General page — `Iv23li…`. GitHub is moving
   identification from the numeric App ID to the Client ID, and `actions/create-github-app-token` marks its
   `app-id` input deprecated in favour of `client-id`; the templates use the Client ID.
7. **Generate a private key** on the same page. The download is a one-time `.pem`; GitHub keeps only the public half.
8. **Install App** in the left-hand menu → your account → *Only select repositories* → the repositories
   the autopilot governs. Installing it is what grants the permissions; the App does nothing until then.

Then, in each governed repository (Settings → Secrets and variables → Actions):

- variable `PR_AUTOPILOT_CLIENT_ID` — the Client ID from step 6.
- secret `PR_AUTOPILOT_APP_PRIVATE_KEY` — the whole `.pem` file, `-----BEGIN` and `-----END` lines included.

Both can live on the organisation instead of on each repository if more than one is governed.

The App also has to be allowed through whatever guards the default branch — see **Branch rules** below.

### octo-sts

Organisations have organisation secrets; a personal account does not. On a personal account the App-key path puts
a copy of the private key in every governed repository: onboarding needs a secrets step, rotation touches every
repository, and write access to any one of them is enough to take the key and mint tokens for all of them.

[octo-sts](https://github.com/octo-sts/app) is a small service that holds the key instead. A workflow sends it the
GitHub Actions OIDC token of its run; octo-sts checks it against a trust policy in the owner's `.github` repository
and returns a short-lived installation token of your App. No repository carries a secret, and with the App
installed on all repositories a new repository needs no setup at all
([ADR 0017](./adr/0017-tokens-come-from-octo-sts.md)).

The public instance at `octo-sts.dev` does not help here: it mints tokens of its own App, `octo-sts`, which asks for
broad write access and would be the actor on every approval. Using your App means running your own instance.

#### 1. The App

Create it as in **Creating the App** above, with two differences:

- **Install** it on *All repositories* instead of selected ones. That is what makes a new repository need nothing;
  the trust policy, not the installation, decides which repositories get tokens.
- The **private key** goes to octo-sts, not into any repository. Note the numeric **App ID** as well as the Client
  ID: octo-sts is configured by App ID.

The App needs at least Contents read, which it has, because octo-sts reads trust policies through the App's own
installation, so the App must also be installed on the `.github` repository ("All repositories" covers it).

#### 2. The service

octo-sts is stateless: one container, no database. GitHub-hosted runners call it from the internet, so it needs a
public HTTPS address; the domain below is `sts.acme.dev`.

Which image:

- [`Zebradil/octo-sts`](https://github.com/Zebradil/octo-sts) (`ghcr.io/zebradil/octo-sts`), a fork carrying two
  changes proposed upstream: `caller_repository_only`, which scopes each token to the calling repository, and
  `OCTOSTS_ALLOWED_ISSUERS`, which stops octo-sts from fetching OIDC discovery from whatever issuer an incoming token
  claims. Use it until upstream has both.
- Upstream [`octo-sts/app`](https://github.com/octo-sts/app) works without them; see **Without the fork** below for
  what that costs.

Environment:

| Variable                  | Value                                                                  |
| ------------------------- | ---------------------------------------------------------------------- |
| `STS_DOMAIN`              | `sts.acme.dev`; octo-sts also expects it as the OIDC token's audience   |
| `PORT`                    | `8080`                                                                 |
| `APP_CONFIG_FILE`         | Path of the App file below                                             |
| `OCTOSTS_ALLOWED_ISSUERS` | `https://token.actions.githubusercontent.com` (fork only)               |
| `METRICS`                 | `false`, unless an OpenTelemetry collector is wired                    |

The App file maps the owner to the App and its key; `${VAR}` expands from the environment, so the key can come from
a secret store:

```yaml
orgs:
  - name: acme                  # the account or organisation that owns the repositories
    apps:
      - app_id: 1234567
        app_name: acme-pr-autopilot   # what trust policies name in `app:`
        private_key: ${PR_AUTOPILOT_PEM}
```

Leave out a `"*"` entry: requests for any other owner should fail rather than be served by your App. Ready when
`curl https://sts.acme.dev/` returns a JSON banner. If the service is public, restrict its outbound traffic to the
internet as well, since it makes outbound calls on behalf of anyone who can reach it.

#### 3. The trust policy

One file for every repository, `.github/chainguard/pr-autopilot.sts.yaml` in the owner's `.github` repository.
The file name is the `identity` the workflows ask for.

```yaml
issuer: https://token.actions.githubusercontent.com
subject_pattern: "repo:acme(@<owner id>)?/[^/@]+(@[0-9]+)?:.*"
claim_pattern:
  repository_owner_id: "<owner id>"
  workflow_ref: "acme/[^/]+/\\.github/workflows/pr-autopilot-(sweep|reactive)\\.yml@refs/heads/main"
app: acme-pr-autopilot
caller_repository_only: true
permissions:
  contents: write
  pull_requests: write
  actions: read
  checks: read
  statuses: read
  issues: write
  workflows: write
```

- `subject_pattern`: matches both forms GitHub issues. A repository opted into immutable subjects gets numeric IDs,
  `repo:acme@1234/web@5678:ref:refs/heads/main`; every other repository gets `repo:acme/web:ref:refs/heads/main`.
  `gh api repos/<owner>/<repo>/actions/oidc/customization/sub` shows which (`use_immutable_subject`). A personal
  account has no account-wide switch, so a pattern that accepts only one form fails for some repositories. The
  name-only form does not admit another account: `repository_owner_id` pins the owner regardless. The owner ID is
  `gh api users/<owner> -q .id`.
- `workflow_ref`: only the two autopilot workflows on `main` may ask. Without it, any workflow in any repository
  could get a token with these permissions for its own repository. Widen the branch part for repositories whose
  default branch is not `main`.
- `app`: the `app_name` from the App file. Required once octo-sts holds more than one App, otherwise it balances
  between them and the workflow may act as the wrong one.
- `caller_repository_only`: the token covers only the repository whose workflow asked. Requires the owner as the
  request scope, never `owner/repo`.
- `permissions`: the table in **Permissions**.

octo-sts caches policies for five minutes, so an edit takes up to that long to apply.

#### 4. The workflows

Each workflow gets `id-token: write` and a step that fetches the token before the action; the action's identity
inputs shrink to `token`:

```yaml
permissions:
  contents: write
  pull-requests: write
  id-token: write

jobs:
  sweep:
    runs-on: ubuntu-slim
    steps:
      - uses: octo-sts/action@f603d3be9d8dd9871a265776e625a27b00effe05 # v1.1.1
        id: sts
        with:
          domain: sts.acme.dev
          scope: ${{ github.repository_owner }}
          identity: pr-autopilot
      - uses: Zebradil/pr-autopilot@vX.Y.Z
        with:
          token: ${{ steps.sts.outputs.token }}
```

The domain is written into the workflow on purpose: a repository variable would bring back the per-repository setup
octo-sts exists to remove.

Onboarding writes these steps instead of the templates' secret inputs when the operator file names the service:

```toml
octo_sts = "sts.acme.dev"
```

Only `pr-autopilot onboard` reads the key, to tell the onboarding agent which identity to wire and where; sweeps
ignore it, and the engine never talks to octo-sts. Without the key, onboarding writes the App-key inputs, and a
repository already onboarded that way is switched by editing its workflows as above and deleting its secrets.

#### 5. Check it

Merge the workflow change, then run the sweep by hand with `dry_run` (Actions → pr-autopilot sweep → Run workflow).
Common failures, by the message octo-sts returns (the `octo-sts/action` step should show it; not yet observed):

- `trust policy: subject "…" did not match pattern "…"`, or the same for a claim: the policy did not match. Compare
  `subject_pattern` and `workflow_ref` with the claims in the message — a subject without `@<id>` parts means the
  repository has not opted into immutable subjects; a run from a branch other than `main` fails
  `workflow_ref` by design.
- `unable to find trust policy for "pr-autopilot"`: the file is missing from the `.github` repository, or the App is
  not installed there.
- `trust policy app "…" is not a configured app`: `app:` does not match an `app_name` in the App file.
- `must be requested with scope "…"`: the workflow asked with `owner/repo`; `scope` must be the owner.
- A failure within five minutes of a policy edit: the old policy may still be cached.

To confirm the scoping, use the token to create a label in a different repository; it must fail. Reading does not
prove anything, because any token can read a public repository.

#### Without the fork

Upstream octo-sts has no `caller_repository_only`. A policy in the owner's `.github` repository then grants its
`repositories:` list, or every repository the App is installed on when the list is absent, to any workflow the
policy matches — one repository's workflow could approve and merge in another. Two ways to live with that:

- Keep one owner-level policy and accept the breadth; `workflow_ref` still limits it to the autopilot workflows on
  `main`, so the exposure is a change to those workflow files in any governed repository.
- Put a policy in each repository instead (`.github/chainguard/pr-autopilot.sts.yaml` in that repository, requested
  with `scope: ${{ github.repository }}`), which scopes the token to that repository but brings back one file per
  repository.

Upstream also fetches OIDC discovery from whatever issuer an incoming token names before checking any policy. A
publicly reachable instance must block its outbound traffic to private address ranges.

### The token shortcut

A fine-grained personal access token with the same repository permissions, stored as the `PR_AUTOPILOT_TOKEN`
secret, works for personal repositories and early testing. It expires, it acts as you in the audit log, and it
carries your access rather than the repository's — which is the whole argument for the App
([ADR 0014](./adr/0014-identity-for-unattended-runs.md)).

## Branch rules

Branch protection and rulesets decide whether a `merge` verdict actually merges. The autopilot never changes them:
they are the repository's own safety net, and an agent relaxing a rule to get a pull request through is the failure
mode the whole design exists to prevent. Onboarding reads them and reports what does not fit; changing them is the
operator's click.

Read the effective rules for a branch with:

```bash
gh api repos/{owner}/{repo}/rules/branches/{branch}   # effective rules; [] when the branch is unguarded
gh api repos/{owner}/{repo}/rulesets                  # repository rulesets, if any
```

Prefer those over `repos/{owner}/{repo}/branches/{branch}/protection`, which answers 404 *Branch not protected* for
an unguarded branch and needs admin rights.

What has to hold for the autopilot to merge:

| Rule                                | Effect                                                     |
| ----------------------------------- | ---------------------------------------------------------- |
| Require a pull request, N approvals | Fine — the App's review counts, and the bot is the author.  |
| Require status checks to pass       | Fine, and wanted ([ADR 0008](./adr/0008-checks-are-the-contract.md)). |
| Require branches to be up to date   | Fine — a pull request left behind by an earlier merge gets the base merged in (`gh pr update-branch`) and merges on a later sweep once its checks pass (one cleared with `autopilot/reviewed-ok` needs the label again); a conflict leaves it for the bot to rebase. With Renovate, list the autopilot in `gitIgnoredAuthors` (below). |
| Dismiss stale approvals on push     | Fine — the next sweep re-approves. Wanted where Renovate's own automerge is on (below). |
| Require merge queue                 | Blocks every merge: `gh` refuses to queue a pull request with `--delete-branch`, and the sweep reports that. |
| Require linear history              | Fine — the engine merges with `--squash`.                   |
| Restrict who can push or merge      | The App must be an allowed or bypass actor.                 |
| Require review from Code Owners     | Blocks every merge.                                         |
| Require signed commits              | Blocks `repair`.                                            |

The last two are worth spelling out. **Code owner review** cannot be satisfied by the autopilot at all: CODEOWNERS
takes users and teams, not Apps (believed correct, verify before relying on it), so a merge verdict approves and
then sits at `blocked (approved; needs a human review or a required check), next sweep tries again`. Either exempt bot pull requests from the rule or
accept that this repository is a reporting tool. **Signed commits** leave merging intact — GitHub signs the squash
commit — but a repair agent pushes ordinary commits to the bot's branch, which the rule rejects (believed correct,
verify before relying on it).

**Merging happens only in a sweep** ([ADR 0021](./adr/0021-only-a-sweep-merges.md)). When GitHub blocks a merge, the
sweep retries once after 3 seconds. If GitHub still blocks the merge, the sweep reports `blocked` and the next one tries
again. The engine never enables auto-merge. It targets only its own App's requests for cleanup. If a person or another
App enables auto-merge, the engine's approval can be what lets GitHub merge. That approval survives a
push, so where Renovate's automerge is on, also dismiss stale approvals on push. Otherwise a later push can merge
without a verdict.

**Up-to-date branches** cost a sweep per merge: each merge puts the other pull requests behind again. They also need one
change on the Renovate side. When the sweep merges the base into a pull request
that fell behind, the merge commit's author is the autopilot. Renovate treats a branch with another author's commit
as modified and stops rebasing or updating it. To prevent that, add the autopilot's commit email to Renovate's
[`gitIgnoredAuthors`](https://docs.renovatebot.com/configuration-options/#gitignoredauthors):

```json
"gitIgnoredAuthors": ["<user-id>+<slug>[bot]@users.noreply.github.com"]
```

`<user-id>` is the App's bot account ID, not its App ID: `gh api 'users/<slug>[bot]' --jq .id`. With the token
shortcut, use the token owner's commit email instead. Onboarding writes this entry when `renovate.json` is in reach.

## Commands

```bash
pr_autopilot.py sweep                          # every bot PR in the current repository
pr_autopilot.py sweep 123 456 --repo o/r       # just these
pr_autopilot.py sweep --fleet                  # every repository in the operator file
pr_autopilot.py sweep --fleet --config other.toml  # ... or in this operator file
pr_autopilot.py sweep --repo o/r --preset infra  # try a preset on any repository
pr_autopilot.py sweep --dry-run --json         # verdicts only, machine readable
pr_autopilot.py sweep --policy ./policy.toml   # try a policy before committing it
pr_autopilot.py labels --repo o/r              # create the five autopilot labels
```

`sweep --agent` (or `PR_AUTOPILOT_AGENT`) is the command that repairs a red pull request; it receives the rendered
prompt on stdin. Without it, a pull request needing repair escalates instead.

## Reporting

A sweep prints a table by default and a machine-readable document with `--json`. When `GITHUB_STEP_SUMMARY` is set,
the table is also written to the Actions job summary.

The report goes to stdout. Progress goes to stderr: one line per repository and one per pull request as it is
decided, plus a line before each slow step, such as an agent repair. `--quiet` turns progress off. Verdicts are
coloured on a terminal and in Actions logs. `NO_COLOR` turns colour off and `FORCE_COLOR` turns it on elsewhere. The
job summary and `--json` output are never coloured.

## Onboarding

Onboarding studies one repository and delivers a pull request containing the policy file, the bot metadata
template, and — as separate commits that can be dropped — the checks it thinks are missing. It detects what is
detectable (release mechanism, whether main deploys, gates, bot configuration), reasons about test confidence from
what the tests actually assert, and asks the operator for criticality and for the go-ahead to create the labels,
which live on GitHub rather than in the pull request. Its evidence goes in the pull request description, so the
policy is reviewable without re-deriving it.

`pr-autopilot onboard --agent CMD` runs it: the agent command starts interactively in the current directory, with
the onboarding instructions from `skills/pr-autopilot/SKILL.md` appended as its first prompt, or substituted for a
`{prompt}` argument. Without `--agent` it prints the instructions instead, for pasting into any agent. It proposes and waits for approval before opening the pull request.
Unattended onboarding, which would open the pull request directly — a pull request, never a merge — is planned.
