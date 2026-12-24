---
status: accepted
---

# A Conversation stores only Messages, and each Turn injects the current state

A Conversation stores only what the User and the Intake Agent said. Tool calls and their results are not stored. Each Turn, the service reads the Conversation's Tickets, their statuses, their Runs' missing inputs and, for UNMATCHED Tickets, why the Triage Providers didn't agree and on which candidates, from the database, and adds them to the prompt. Ticket state changes outside the Conversation, through Triage workers, the DLQ consumer and the cancel endpoint, so a replayed tool result would describe the Ticket as it was, not as it is. Injected state is always current and smaller than a growing transcript.

## Considered options

- **Store the full tool transcript and replay it**, as most agent examples do: the model sees its own earlier reasoning and exact tool outputs, but the outputs go stale, the prompt grows with every Turn, and the service must still reconcile what the transcript says against the database.
- **Store the transcript and also inject state:** current state, but stale tool results sit beside it in the prompt and contradict it.

## Consequences

- The model can't see why it made an earlier tool call, only its effect in the state and what it said in its reply. A reply should therefore mention anything the User needs to know about what was done.
- Within one Turn the state is built once and never refreshed, because the API rejects a request whose earlier content changed after a thinking block. Tool results carry the changes until the next Turn.
- A Turn that fails after a tool call leaves an effect with no Message about it; the next Turn's injected state shows it.
- Moving to stored transcripts later means a new table and a change to how every Turn builds its prompt, and existing Conversations would have no transcript to replay.
