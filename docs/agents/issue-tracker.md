# Issue tracker: GitHub

Issues and specs for this repo live in GitHub Issues at `kkkkifgtg/cli`. Use the authenticated `gh` CLI for all operations.

## Conventions

- **Create an issue**: `gh issue create --title "..." --body "..."`. Use a heredoc for multi-line bodies.
- **Read an issue**: `gh issue view <number> --comments`, filtering comments by `jq` and also fetching labels.
- **List issues**: `gh issue list --state open --json number,title,body,labels,comments --jq '[.[] | {number, title, body, labels: [.labels[].name], comments: [.comments[].body]}]'` with appropriate `--label` and `--state` filters.
- **Comment on an issue**: `gh issue comment <number> --body "..."`.
- **Apply / remove labels**: `gh issue edit <number> --add-label "..."` / `--remove-label "..."`.
- **Close**: `gh issue close <number> --comment "..."`.

Infer the repo from `git remote -v` inside the clone. Use `gh --repo kkkkifgtg/cli` when running outside the clone.

## Pull requests as a triage surface

**PRs as a request surface: no.**

## When a skill says to publish or fetch a ticket

Create a GitHub issue. For the relevant ticket, run `gh issue view <number> --comments`.

## Wayfinding operations

Use one map issue labelled `wayfinder:map` and child issues for tickets.

- Create child issues with their `wayfinder:<type>` label (`research`, `prototype`, `grilling`, or `task`). Link them with GitHub sub-issues where available; otherwise add them to a task list in the map body and put `Part of #<map>` at the top of each child.
- For blocking edges, use native GitHub issue dependencies where available: `gh api --method POST repos/<owner>/<repo>/issues/<child>/dependencies/blocked_by -F issue_id=<blocker-db-id>`, where the database id comes from `gh api repos/<owner>/<repo>/issues/<blocker>` and is not the issue number. Otherwise record `Blocked by: #<n>` at the top of the child body.
- Pick the first unassigned child without open blockers, in map order, and assign it to the session user. Answer and close resolved children, then append a gist and link to the map's decisions.

## Labels

Label strings are defined in [triage-labels.md](triage-labels.md). Use the exact label names required by the active skill; do not add unrelated mandatory labels.
