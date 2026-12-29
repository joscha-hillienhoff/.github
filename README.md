# .github

Account-wide pull request template and shared PR contract check.

## Pull request template

`pull_request_template.md` is the account-wide default for repositories without their own
template. It provides five sections: Summary, Design decisions, Risk and rollback, Evidence,
and Review focus.

## Pull request contract

The shared check enforces the contract on every pull request:

- The title uses conventional-commit form, for example `fix(api): handle empty input`.
- All five template sections are present and filled in, with at most 400 words in the body.
- No local absolute paths, co-author trailers, tool or agent attribution, diff dumps, or
  fenced blocks longer than 15 lines.
- Keep a PR to about 400 changed lines. The check warns from 800 changed lines, and above
  1,000 changed lines Risk and rollback must include a `Size exception: <reason>` line.
  Lockfiles and binary files do not count toward the budget.

Trunk paths are optional per repository. Add `.github/trunk-paths.txt` with one glob per
line, and comment lines starting with `#`. When a diff touches a listed path, Risk and
rollback must mention `trunk`, and the job summary reports the classification and touched
files. Without that file every PR is treated as leaf and the trunk rule is skipped.

## Opting in

Add a workflow to the repository. The reusable workflow is read-only, uses no secrets, and
works from public and private repositories:

```yaml
name: PR contract

on:
  pull_request:
    types: [opened, edited, synchronize, reopened, ready_for_review]

permissions:
  contents: read

jobs:
  contract:
    uses: joscha-hillienhoff/.github/.github/workflows/pr-contract.yml@main
```

The check writes its result to the job summary. To run the unit tests of the check itself,
run `python3 -m pytest tests`.
