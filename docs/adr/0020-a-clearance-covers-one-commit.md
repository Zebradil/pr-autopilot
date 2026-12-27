# A clearance covers one commit

`autopilot/reviewed-ok` says that a human looked at the update, so it counts for the commit that was there to look at.
Once the head changes, by a bot push, a rebase or the repair agent, the pull request is decided as if the label were
absent until a human adds it again. A bot replaces the content of its pull request without notice, so a label that
outlived the push would merge an update nobody reviewed.

The engine sees the label only at the next sweep. Recording the head at that moment would count a push that came
between the review and the sweep, so the engine compares two times GitHub itself records: when the label was last added
(the pull request's timeline) and when the branch last moved (the repository activity API, which names the resulting
commit). Commit dates were rejected, since whoever makes the commit sets them. The timeline has no time for an ordinary
push, only for a force push. Both times are in history already, so a label added before this rule existed is judged the
same way, and nothing has to be stored.

The label counts only if it is newer than the last push and that push, the branch and the pull request all name the same
commit. If any of it is missing or contradicts, the label does not count. The merge is pinned to that commit, and does
not arm auto-merge, which would take a later push along.

A label known to be older than the head is removed, with a note in the state comment, so that clearing the new commit
is one action. When the order is unknown the label stays, since it may be good. A pause leaves it alone (ADR 0018).

Known cost: where branches must be up to date, updating a cleared pull request that fell behind makes a new commit, so
it needs a new clearance. Known limit: a push that lands just before the human adds the label counts as reviewed, even
if their page still showed the old commit.
