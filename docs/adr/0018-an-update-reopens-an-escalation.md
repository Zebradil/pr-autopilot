# An update reopens an escalation

An escalation is a judgement about one head commit, so it records that commit and ends when the head changes. The next
sweep then derives a verdict from the new facts. Before, an escalated pull request stayed escalated until a human
changed its labels, even after the bot had replaced the update that failed.

This does not loosen ADR 0006: the agent's report still binds the commit it was about. The head recorded after a repair
is read once the agent has exited, so its own pushes are not an update, and when that head cannot be read the
pull request stays escalated.

Repair attempts are never reset. Resetting them on an update would let a bot that rebases often buy agent runs without
end. Past the cap an updated pull request can merge on green checks but is not repaired again.

Commit dates were rejected as the signal: a commit made before the escalation and pushed after it would be missed.
