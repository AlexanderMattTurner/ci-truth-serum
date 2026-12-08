# Review instructions for this repository

These instructions add to the reviewer's own prompt. Where the two conflict, these win. They keep the scope of the read the same: they change what you report, not which files you read.

- Do not report formatting that a formatter in this repository owns: Prettier for Markdown, YAML and JavaScript, ruff for Python, and shfmt for shell. CI corrects it before the merge, so a finding about it is noise.
- This repository ships CI lints and GitHub workflows that run with write tokens. Give a high weight to a change at a trust boundary: a workflow that runs pull-request code, a token or a secret that reaches a step it should not reach, or untrusted text that reaches a model or a shell. Report such a change as a `security` issue.

Example: a `pull_request_target` job adds `actions/checkout` with `ref: ${{ github.event.pull_request.head.sha }}` and then runs `pnpm install` with a write token in scope. Report it as a `security` issue that names the step and the token.
