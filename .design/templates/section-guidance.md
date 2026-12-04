# OSAC Design Document — Section Guidance

Instructions for the AI on how to fill the design template (`design.md`).
Read during the `/draft` phase. Not part of the final output.

## Template

- The design template is `enhancement-proposals/guidelines/design_template.md`,
  declared in the OSAC `AGENTS.md`. Use it.
- If that file is missing, stop and tell the user. Do not fall back to another
  template: an older layout silently produces the long designs this guidance
  exists to prevent.

## Length

- Hard cap: 200 lines. Target: 150. Count every line, tables included. Only
  Mermaid diagrams, code blocks and the YAML frontmatter do not count.
- Hard cap: 2,000 words in total, tables included.
- Moving text into tables, lists or code to get under the cap does not count as
  cutting. A table row is a line.
- Over the cap means the design carries detail that belongs in the code, or it
  is two designs. Cut detail or propose a split. Never squeeze the same content
  into fewer, longer sentences.
- Cut in this order: content the PRD already states, implementation mechanics
  (function names, step-by-step code flow), repetition, explanations of obvious
  choices, low-risk alternatives.
- Never cut a rule that keeps results correct: atomic writes, duplicate
  prevention, crash and restore behavior.

## Plain language

These rules follow ASD-STE100 Simplified Technical English
(https://www.asd-ste100.org/), restated in our own words.

- At most 25 words per sentence. One claim per sentence. At most six sentences
  per paragraph.
- A sentence that lists four or more items is a list, not a sentence. Write the
  items as bullets. This is the other half of the 25-word rule: most long
  sentences are lists in disguise.
- Active voice. Say who does what: "the fulfillment controller writes X to the
  ComputeInstance", not "X is projected into the hub".
- Use one word for one meaning, and the same word every time. Use the names the
  code uses. Spell out each acronym once.
- Prefer common words. When a concrete word exists, do not use abstract filler:
  contract, boundary, surface, shape, carry, hold, envelope, project/projection
  (as a verb), intent, posture, semantics.
- No semicolons. No "if/when/unless/only when" chains. When behavior depends on
  conditions, write a table of condition -> behavior.
- Define a term by what it is, never by what it is not. Put each definition on
  its own line, not in parentheses inside a rule.
- Write at level 1 or 2 of this ladder:
  - Level 1: "Uploads over the limit fail."
  - Level 2: "The upload service rejects files over the limit."
  - Level 4: "The ingestion layer enforces quota-based admission control on
    inbound payloads."

## Short on purpose

- The design is short by design: 150 lines target, 200 hard cap, 2,000
  words. A simple feature aims for 120 to 150 lines.
- Detail belongs in the implementation PRs and the decomposed stories. The
  design carries what a reviewer must approve and an implementer must know.
- A failure, an upgrade step or a size limit that changes what users see is a
  numbered point in its step section. It never gets its own section.

## General Rules

- **No customer or engagement names.** The `enhancement-proposals` repository
  is public. Describe the context as a technical capability, not as who asked.
- Write in third person, present tense.
- **No inline source markers.** Never write `[PRD: ...]`, `[Locked: D{N}]` or
  `[Research: §...]` in the text. The frontmatter `prd` field covers the PRD.
- **Say each fact once.** Do not restate a fact in another section. Link to
  the section that states it.
- **Incorporate, don't narrate.** Write a changed decision in its final form.
  Do not describe what the PRD first said or why a position was dropped.
- Do not invent requirements. If the PRD does not specify something, mark it
  as an assumption or an open question. Missing information is "To be
  determined — {what's needed}".
- **Formatting restraint.** Bold is for genuine emphasis. When every noun
  phrase is bold, nothing stands out.
- **Diagrams:** Mermaid only. A box per cluster or server, holding only the
  parts this design is about. Label every node and mark new parts. Arrows
  show the main flow only. No styling directives, ASCII art or PlantUML.
- **Keep all required headers.** There is no header linter. Reviewers and the
  automated review expect these topics. A section that does not apply gets one
  line, "N/A: {reason}", and nothing more.

## Per-Section Guidance

### YAML Frontmatter

- **authors** is the human who owns or requests this feature, never the AI
  assistant. Derive it from `git config user.email`, or ask the user.
- The other fields follow the template placeholders: slug title, ISO dates,
  Jira URL, and the PRD path (`prd.md`).

### Title and first paragraph

- Three to five sentences: what changes and the technical approach. A reader
  who stops here knows the scope. No user-outcome language; that is the PRD's.
- Get the developer's yes on this paragraph before writing the rest.

### High-Level Design

- Diagrams and text explaining the needed changes to existing components and
  any new components. There is no box limit; draw what the design needs.
- Main flows only. Error paths and edge cases belong in Failure Handling and
  Gotchas, not here.
- Definitions is a subsection here: only words a new team member would have
  to look up, at most six, one line each.

### Guard Rails

- A subsection of High-Level Design. Required; never cut it for length.
- It holds the important invariants and boundaries. Atomic writes, duplicate
  prevention, ordering, tenant isolation, and crash, restart and restore
  behavior are examples, not a checklist.
- One numbered sentence per rule. Write "N/A: {reason}" only when the design
  truly has no such invariant.
- A design without it is incomplete for a stateful or billing-like system.

### API and Access Changes

- The first section after High-Level Design. One table row per interface the
  design adds or changes: proto service or method, CRD, topic or route, with
  the change and the permissions. Do not pad the list. Test plans map cases
  to these entries.
- Config values state their default and who sets them.
- If the design changes no interface: "N/A: {reason}".

### Observability

- Metrics added, changed or removed. Events and logs only beyond the obvious.
- "N/A: {reason}" when existing monitoring covers it.

### Security

- Input validation, authorization changes, data exposure, tenant isolation.
- If the feature inherits the existing security model, say so in one line and
  why that is enough. Do not invent concerns that do not apply.

### Scale

- Expected load, the first bottleneck, how it scales.
- "N/A: {reason}" when the impact is bounded.

### Upgrade and Compatibility

- Migration steps, version skew, backward compatibility.
- "N/A: {reason}" for a new API with no prior version.

### Deployment

- How it is installed and configured, and what is optional.

### Implementation

- New and changed components, and changes to DB schemas, protos, CRDs and
  other internal interfaces.
- Failure Handling and Recovery is a subsection: one table of failure, what
  happens, recovery, what the user sees. Only failures that change behavior,
  lose data or need an operator. A missing table on a design that touches
  stored state or money is a gap.
- Gotchas is a subsection: edge cases and non-obvious behavior an implementer
  or reviewer must not miss, one bullet each.

### Validation Strategy

- The scenarios that prove the Guard Rails hold, by test tier. The detailed
  test plan is a separate file, `testplan.md`.

### Alternatives

- At most three lines, one per alternative: the alternative and why not, in
  one sentence. Include "Do nothing" when a reviewer would ask about it.

### Tech debt management

- A table of deferred items: complexity or scope moved to a follow-up, with
  the Jira key and a short reason. "None" when nothing is deferred.

### Open questions

- Each question is resolved into the design, or moved to Tech debt
  management, before the document merges. This section is empty at merge
  time. A PR with an unresolved open question does not merge.

## Before finishing

- Count the lines. Exclude only Mermaid diagrams, code blocks and the
  frontmatter. Tables count. If the count is over 200, cut and count again.
- Count the words, tables included. If the count is over 2,000, cut.
- Find any sentence over 25 words and split it.
- Search for semicolons, "unless", "only when", and "not the"/"rather than"
  definitions. Rewrite each one.
- Check that every correctness rule from your notes appears in Guard Rails.
  Search for "atomic", "duplicate", "idempotent" and "isolation".
- Read only the headings and the first sentence of each paragraph or bullet.
  They must tell the whole design.
- **Account for every in-scope PRD item.** Walk the PRD's in-scope list and
  confirm each item appears in a section or in "Tech debt management" with a
  reason. A silently dropped requirement is the most common gap in a short
  design.
- **Verify every existing fact against the source tree.** Status codes, schema
  and table names, field names, service and component names, CLI forms,
  migration numbers. If the tree does not show it, write it as "Open: ..."
  rather than stating it. This applies to what exists today. A name the design
  proposes to add is a proposal, and says so.

## Applying review feedback

- A reviewer's question marks the point that caused it. Rewrite that point
  so the question cannot come up. Never add an "unless ..." or "only when"
  clause to an existing sentence.
- A question about a detail that does not change the design gets its answer
  in the PR thread, not in the design.
- Each revision round: rerun "Before finishing".
