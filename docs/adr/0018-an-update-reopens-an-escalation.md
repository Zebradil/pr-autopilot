# An update reopens an escalation

An escalation is a judgement about one head commit, so it records that commit and ends when the head changes. The next
sweep then derives a verdict from the new facts. Before, an escalated pull request stayed escalated until a human
changed its labels, even after the bot had replaced the update that failed.

This does not loosen ADR 0006: the agent's report still binds the commit it was about. The head recorded after a repair
is read once the agent has exited, so its own pushes are not an update.

Only confirmed evidence reopens an escalation. The head GitHub reports for a pull request can lag behind a push, so it
has to match the branch itself, read from the repository the branch lives in, which for a fork is the fork. When the two
disagree or either is missing, the pull request stays escalated and the next sweep looks again.

Repair attempts are never reset. Resetting them on an update would let a bot that rebases often buy agent runs without
end. Past the cap an updated pull request can merge on green checks but is not repaired again, whether the repair would
come from a red check, a conflict or a policy entry that says `repair`.

Commit dates were rejected as the signal: a commit made before the escalation and pushed after it would be missed.
