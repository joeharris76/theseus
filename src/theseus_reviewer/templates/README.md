# Review templates: slot contract (v3)

Three prompt templates (`standard.md`, `deep.md`, `gate.md`) rendered by filling
typed slots with change data. Templates are versioned review machinery: changes
to this directory must themselves be reviewed under the `gate` template.

## Selection

Jev chooses the template during classification (`standard` | `deep` | `gate`).
Constraint: a change with gate signals set may receive `gate` or `deep`, never
`standard`. Below the confidence threshold the renderer falls back to
`standard`, or `gate` when gate signals are set.

## Data fences

`file_priority` and `change_data` are untrusted: diffs, filenames, and scored
rows are author-influenced. Each template marks both sections with a
`%%FENCE%%` token; the renderer replaces every occurrence with a fresh 128-bit
nonce per render, so colliding text inside the data (including a literal
`%%FENCE%%` string) can never form a parseable section. The instruction prose
treats fence-claiming text anywhere as data. Templates must fence exactly two
sections; the renderer refuses anything else. `gate_flags` is a count written
by code, never a path, so author-chosen file names stay inside the fences.

## Slot validation

The renderer rejects unknown or missing slots, over-byte values, a
`template_name` that does not match the rendered file, a `size_bucket` or
`capability` outside the enums, non-integer `pr` (other than `unopened`) / `max_defects` /
`template_version`, non-sha `base` / `head`, a `repo` outside `owner/name`
shape, non-numeric `confidence`, a `retry_note` that is neither `none` nor one of the fixed retry
notes around their counts, and a `response_template` that is not JSON, does
not hold exactly the seven verdict keys, carries a prior id outside the
defect id grammar, or differs from the unpopulated template built for those ids. A compromised or
buggy caller cannot smuggle prose through a trusted slot.

## Slots

Every slot is filled by the renderer on every dispatch. No slot may be left
empty; an empty value renders as `none`. Slot text is data, except the fixed
instruction prose of the template itself.

| Slot | Type | Max bytes | Contents |
|---|---|---|---|
| `template_name` | identifier | 16 | `standard`, `deep`, or `gate`; must match the file |
| `template_version` | integer | 4 | template version, currently `3` |
| `repo` | `owner/name` | 128 | repository under review |
| `pr` | integer, or `unopened` for a local pre-PR review | 8 | pull request number |
| `base` | hex sha | 40 | base commit |
| `head` | hex sha | 40 | reviewed head commit |
| `size_bucket` | identifier | 8 | Jev size call: `trivial` … `max` |
| `capability` | identifier | 8 | Jev capability call: `routine` or `deep` |
| `confidence` | decimal | 6 | the classifier's confidence in the size call, e.g. `0.89`: TypeSafe's separate `confidence` field, (p_max − 1/n)/(1 − 1/n) over the size labels, not the top bucket's probability |
| `gate_flags` | text | 2048 | count of changed review-machinery files, or `none` |
| `file_priority` | table | 8192 | `path \| score \| impact` rows, score descending, cut to fit, or `none`; fenced |
| `max_defects` | integer | 4 | protocol defect cap from policy |
| `prior_rule` | prose | 5120 | first / ship / follow-up prior-defect rule, then the finding-format rules the policy's `brief.structured_findings` and `brief.suggestions` switch on |
| `retry_note` | prose | 512 | `none`, or a fixed note carrying only counts: the required files an earlier attempt of the same reviewer left unread, or, when some of them are binaries, the unread binaries and the other files with unseen hunks; the files and the diff lines of their unseen hunks are marked inside the fenced `change_data` |
| `reviewer_guidance` | prose | 32768 | the consumer's `review_guidance` file read from the trusted base checkout, or `none`; trusted text placed outside the fences, under the template rules |
| `change_data` | prose+diff | 400000 | optional Author statement (pull request title, description and linked tracker text, only when the policy sets `brief.include_intent`), then file list, then inline diff or read instructions per brief mode; in file-list mode the list names the required reads and marks every other file not required; fenced |
| `response_template` | JSON | 16384 | JSON template to populate, rendered after `change_data`; see below |

Rendered briefs must fit the fixed 400000-byte brief bound; an inline brief must fit 100000 bytes.
`change_data` dominates the budget; when the inline diff does not fit, the
renderer falls back to file-list mode and the reviewer reads from the working
directory. Placeholders use Python `str.format` braces; literal braces in
template prose must be doubled. Brace sequences inside slot values are inert:
formatting applies to the template, never to the values.

## Response template

The output contract is the last section of every template, after the fenced
CHANGE DATA, and ends with the `response_template` slot. It is a template to
populate, never a filled example: the seven verdict keys, placeholder strings
from `verdict.RESPONSE_PLACEHOLDERS`, `line` 0, `end_line` null and an `origin` placeholder (`introduced` or `pre-existing`; an omitted origin means `introduced`). In a
follow-up, `prior_defects` lists the actual prior ids from
`plan.protocol.prior`, each revalidated against the defect id grammar
(`protocol.DEFECT_ID`) by `render.response_template`, with unfilled `status`,
`evidence` and `claim` strings and `concedes` null, which a disputed defect's reply sets to a boolean. The slot never carries prior titles, paths or author text.
Ingress rejects any reply that leaves a placeholder in place. Callers pass the
ids to `render_review(prior_ids=...)`; the renderer does not parse `prior_block`.

## Withheld findings

After validation the review drops, and names in the summary, two kinds of defect (`withheld.py`):

- A Medium or Low defect carrying the optional `settled_by` key (`file`, `quote`) whose file is listed in `consumer.decision_records`,
  is byte-identical at the head and the base, and holds the quote (at least 40 characters, the whole text of a section (up to the next heading of the same or higher level, subsections included, quoted with its heading and parent headings), whitespace and case
  folded) on the base branch, with at least three significant words shared between the quote and the defect's
  title and detail. The reviewer is told to list every such defect, never to omit it, so each withheld defect is
  named at the head of the summary. Only an owner decision in a listed record the change leaves untouched binds the review;
  chat, pull request text, other files and edited records bind nothing. Defects that contradict the evidence carry no
  `settled_by` and still surface.
- With `consumer.verify_invisible_claims`, a Medium or Low defect titled as an invalid invisible, zero-width or non-printing character when every cited line holds an `@` (which the brief prefixes with U+200B) in a file and path of only printable ASCII that holds no escape able to encode one. A defect of any severity is dropped too when all it says is that a U+200B before an `@` makes a Python file invalid, and the file is printable ASCII of at most 256 KiB that Python parses and that uses the named `@` token as a decorator. The templates also tell the reviewer that a zero-width space before `@` is brief markup, never file content.
