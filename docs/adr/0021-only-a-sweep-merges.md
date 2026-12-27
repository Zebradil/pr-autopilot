# Only a sweep merges

The engine merges directly, pinned to the commit it judged, and never switches on GitHub's auto-merge. A pull request
that GitHub still blocks after one retry waits for the next sweep, which judges it again.

Auto-merge is not tied to a commit. `--match-head-commit` is checked when it is switched on and not stored with it, and a
push switches it off only when whoever pushed has no write access. Renovate and other Apps have write access, so
auto-merge left on by a sweep would merge their next push without a verdict, an update that policy escalates included.
The cost is latency: such a pull request merges with the next sweep, not the moment GitHub allows it.

Earlier versions did leave auto-merge on, so a sweep switches it off, whatever its verdict, a pause included. It does so
only when GitHub names the App the sweep runs as. A person's token cannot distinguish a sweep from a click.

The sweep checks the request again just before cancellation, including who enabled it and when. If the request
changed or cleanup failed, the sweep reports why and stops work on that pull request. GitHub cancels by pull request
ID alone, so a replacement between the last check and cancellation can still be cancelled.

Known limit: the engine's approval outlives a push unless the repository dismisses stale approvals. If another App's
auto-merge is on, the next push can merge on that approval.
