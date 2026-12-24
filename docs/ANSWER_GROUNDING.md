# Answer Grounding and Citations

`email_answer_context` builds a bounded evidence bundle and a deterministic
answer contract. It does not treat a retrieval score as proof, and it does not
train on mailbox content or queries.

## Decision states

The response uses one of three states:

| State | Meaning | Citation limit |
| --- | --- | --- |
| `answer` | The strongest evidence is sufficiently clear. | One reference |
| `ambiguous` | Multiple candidates remain plausible. | Up to two references |
| `insufficient_evidence` | The available body, attachment text, or score is too weak for a supported claim. | At most one likely reference |

The states are tested in this order. A top score below 0.6 is
`insufficient_evidence`, however close the next score is. Otherwise the result
is `ambiguous` when the best item of a different message scores within 0.03 of
the top item; several passages of one message do not compete with each other.
Weak-message or weak-attachment evidence leads to `insufficient_evidence` only
when it is the top item, not when it merely appears further down.

The payload exposes the same decision through `answer_policy`,
`final_answer_contract`, and `final_answer`. Downstream clients should
preserve the decision instead of rewriting an ambiguous or weak result as a
confident answer.

## Verification modes

- `retrieval_ok` means the current retrieval bundle is adequate for the
  requested answer.
- `verify_forensic` means the client should request stronger source context
  before relying on exact wording.
- `already_forensic` means the request already used forensic evidence mode.

Exact-wording requests, medium-confidence results, ambiguous candidates, and
weak-message cases require forensic verification unless that mode is already
active.

## Snippets and offsets

A snippet is a verbatim slice of stored text, without the headers that are added
for embedding and without added dots. When `provenance.snippet_start` and
`snippet_end` are set, that slice of `provenance.source_field` is exactly the
snippet: `body_text`, `forensic_body_text`, the attachment's `extracted_text` or
`normalized_text`, or `message_segments.text` of the segment named by
`segment_ordinal`. Both offsets are empty when the passage could not be located
in stored text. `snippet_truncated` says that only part of the matched passage
is shown.

## Search lanes

Quoted-segment hits obey the same sender, subject, folder, date, attachment, and
message-type filters and the same mailbox visibility as all other hits. When
the segment search fails, the lane diagnostics set `segment_search_error`. A
`scan_id` session remembers only evidence that a response returned; an email with
evidence that the size limit cut off is offered again, and later calls search past
the emails already seen. `results_may_be_incomplete` says that the filters matched
more than one search can check.

## Response budget

Confidence, decision, and answer text are computed once from all retrieved
evidence. A size limit only shortens or removes data in the response: derived
and optional data first, then snippets, and evidence last. Citations are limited
to evidence that is still in the response, and `_packed` records what was cut.

## Citations

Rendered answers cite an evidence handle when one is available:

```text
[ref:<EVIDENCE_HANDLE>]
```

When no evidence handle exists, the fallback is the email UID:

```text
[uid:<EMAIL_UID>]
```

Only references listed by `final_answer_contract.required_citation_handles` or
`required_citation_uids` may be cited.

## Quoted-message attribution

Authored text and quoted history remain separate. Evidence that is or contains
quoted or forwarded history is marked `quoted`, carries a `quoted_speaker`, and
is described as quoted text in the rendered answer, not as the sender's own
wording. Quote ownership can be:

- `explicit_header`
- `corroborated_reply_context`
- `inferred_single_candidate`
- `reply_context_fallback`
- `participant_exclusion`
- `unresolved`

The last four states are inferential or unresolved. Reply context and participant
exclusion apply only to the directly quoted message, and an address that is merely
mentioned in the quoted text does not override the reply context; deeper quote levels and
unprefixed lines below a reply line stay `unresolved` unless they name a sender.
Inferred blocks set `downgraded_due_to_quote_ambiguity`; the decision state does
not read this flag, so clients have to. Quoted text is not automatically weak,
but ownership must be explicit or corroborated before a client presents it as
certain.

## Review boundary

Always verify important conclusions against the original message or
attachment. OCR, truncated bodies, attachment-only messages, reconstructed
threads, and inferred quote ownership can all reduce confidence.
