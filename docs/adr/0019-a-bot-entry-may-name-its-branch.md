# A bot allowlist entry may name its branch

One App can open several kinds of pull request: the App behind nix-ci's weekly `flake.lock` update also opens release
pull requests, which a human merges. Allowlisting its login alone would label, comment on and possibly merge those. An
entry `login@branch` admits only what that App opened from that branch. It never admits a person with the same login.
An entry with an empty login or branch is an error: `login@` read as `login` would admit everything the entry excludes.

`zebradil@automation/flake-update` is in the default list, so repositories using nix-ci need no policy edit; elsewhere
that App is not installed and cannot open a pull request. The entry only makes the pull request visible to the engine:
the update class still comes from the diff (ADR 0007) and the verdict from the repository's `lockfile` entry (ADR 0012).
Matching on the title was rejected, since the engine does not decide from prose.
