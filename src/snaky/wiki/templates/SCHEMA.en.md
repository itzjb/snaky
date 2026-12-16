# Wiki writing rules

This is a snaky wiki. Write every page in English. Do not write anything outside the formats below.

## Folders and types
- `overview.md`: type `overview`. A one-page summary of the project.
- `topics/<name>.md`: type `topic`. A feature, component, or system.
- `decisions/<name>.md`: type `decision`. One decision per page.
- `people/<name>.md`: type `person`. What each person owns and which decisions they took part in.
- `meetings/YYYY-MM-DD-<title>.md`: type `meeting`. One meeting per page.
- `glossary.md`: project terms.

## frontmatter
Every page starts with frontmatter.
- `title`: page title
- `type`: `topic | decision | person | meeting | overview`
- `status`: decisions only. `current | superseded`
- `updated`: last change, `YYYY-MM-DD`
- `decided`: decisions only. Date of the decision, `YYYY-MM-DD`
- `sources`: every source id this page relies on, as a list of `s<number>`

```markdown
---
title: Session-based sign-in
type: topic
updated: 2026-12-10
sources: [s1042, s2210]
---

# Session-based sign-in

Sign-in uses server sessions instead of JWT.[^s1042]
```

## Source footnotes
- Add a `[^s<id>]` reference to every sentence that states a fact or decision.
- Do not write footnote definition lines (`[^s1042]: ...`). snaky fills them in from the sources.
- Do not use ids that are not in the sources.
- Do not guess. If a guess is really needed, use a `> Guess: ...` quote block.

## Internal links
- `[[path]]` may only point to a page that exists. Example: `[[decisions/main-db]]`.

## Decision pages
- Write `## Current decision`, `## Why`, and `## History`, in that order.
- Write `## History` as a table.

```markdown
| Date | Decision | Source |
|---|---|---|
| 2026-12-10 | SQLite → PostgreSQL (concurrent writes) | [^s3301] |
```

- Only add rows to the history. Do not delete or change existing rows.
- When a decision is fully replaced, set `status: superseded` and put a `[[path]]` link to the new page at the top.
