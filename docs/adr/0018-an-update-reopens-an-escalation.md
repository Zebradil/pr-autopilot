# An update reopens an escalation

An escalation is a judgement about one head commit, so it records that commit and ends when the head changes. The next
sweep then derives a verdict from the new facts. Before, an escalated pull request stayed escalated until a human
changed its labels, even after the bot had replaced the update that failed.

This does not loosen ADR 0006: the agent's report still binds the commit it was about. An escalation records the
commit whose checks were evaluated, and a repair records separately where the agent left the branch. Neither is an
update. Keeping them apart means a commit nobody judged is never recorded as judged. If the agent's commit cannot be
read, any later head might be it, so only a human lifts that escalation. The doubt ends with it: a later escalation
starts clean. After a repair that reported a fix there is no escalation to lift, and the doubt ends once the pull
request and its branch agree again.

Only confirmed evidence reopens an escalation. The head GitHub reports for a pull request can lag behind a push, so it
has to match the branch itself, read from the repository the branch lives in, which for a fork is the fork. When the
two disagree or either is missing, the pull request stays escalated and the next sweep looks again.

Nothing else ends an escalation except a human removing the label. A draft, `autopilot/hold`, `enabled = false` or an
allowlist change only pauses the pull request: the label and the recorded commit stay as they are, and an update made
meanwhile is decided once the pause ends.

Repair attempts are never reset. Resetting them on an update would let a bot that rebases often buy agent runs without
end. Past the cap an updated pull request can merge on green checks but is not repaired again, whether the repair
would come from a red check, a conflict or a policy entry that says `repair`.

On an unchanged commit the cap means the autopilot no longer trusts its own repairs. A human who removes the escalation
and adds `autopilot/reviewed-ok` settles that, so a green pull request then merges past the cap. The label vouches for
the commit, not for another attempt: one that needs repair escalates again.

Commit dates were rejected as the signal: a commit made before the escalation and pushed after it would be missed.
