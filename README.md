# AimRank eval gate

Fail a pull request when the candidate version of your agent does worse than
the baseline on an [AimRank](https://app.aimrank.io) eval suite. A GitHub
Action, and the CLI it wraps (`aimrank_eval_gate.py`, Python standard library
only, so there is nothing to install).

The gate reads AimRank's paired comparison of two versions,
`GET /api/v1/eval/suites/{id}/compare`. Each task is its own control, and the
95% interval on the mean per-task difference is clustered on tasks. It fails when

- **the candidate is worse**: that interval lies below zero;
- **there is not enough evidence**: fewer than `min-paired-tasks` tasks (at
  least 2) were graded for both versions. A gate that cannot tell does not pass;
- **the candidate skipped a task**: the baseline was graded on it and the
  candidate has no graded run (a crash, or a person's grade still pending);
- with `fail-on-new-failures: true`, **a task broke**: it passed every
  baseline run and no candidate run, or it got significantly worse on its own
  (Holm-adjusted per-task test). With one run per side the per-task test can
  never reach significance, so "passed before, fails now" is what catches a
  single broken task in a typical CI run.

"No clear difference" passes: the question is "is it shown worse?".
Exit codes: 0 pass, 1 gate failed, 2 error. An error never passes.

## Use

1. Label every run your harness submits with the version that produced it:
   `variant` on `POST /api/v1/eval/tasks/{task_id}/runs` or on the
   `aimrank_submit_eval_run` MCP tool. Use `main` for the baseline and the
   commit sha for the pull request.
2. Run the suite for the candidate in the pull request job, then gate:

```yaml
- uses: AimRank1/aimrank-eval-gate@v1
  with:
    api-key: ${{ secrets.AIMRANK_API_KEY }}
    suite-id: ${{ vars.AIMRANK_SUITE_ID }}
    baseline: main
    candidate: ${{ github.sha }}
    fail-on-new-failures: "true"
```

The key needs only the `read` scope. Keys are issued at
[app.aimrank.io/dashboard/integrations](https://app.aimrank.io/dashboard/integrations);
the Free plan includes one.

The summary lands in the job summary. To post it on the pull request as well:

```yaml
- id: gate
  uses: AimRank1/aimrank-eval-gate@v1
  with:
    api-key: ${{ secrets.AIMRANK_API_KEY }}
    suite-id: ${{ vars.AIMRANK_SUITE_ID }}
    baseline: main
    candidate: ${{ github.sha }}
- if: always() && github.event_name == 'pull_request'
  run: gh pr comment "$PR" --body-file "$SUMMARY"
  env:
    GH_TOKEN: ${{ github.token }}
    PR: ${{ github.event.pull_request.number }}
    SUMMARY: ${{ steps.gate.outputs.summary-file }}
```

### Inputs

| Input | Default | |
|---|---|---|
| `api-key` | (required) | An AimRank API key that can read the suite. Pass it from a secret. |
| `suite-id` | (required) | The eval suite to compare on. |
| `baseline` | (required) | Variant label of the baseline runs. |
| `candidate` | (required) | Variant label of the candidate runs. |
| `base-url` | `https://app.aimrank.io` | AimRank origin. |
| `k` | `1` | Runs per task the metric needs (1 = pass@1). |
| `metric` | empty | `pass_at_1`, `pass_pow_k` or `pass_at_k`. Empty means pass_at_1 for k=1 and pass_pow_k above it. |
| `fail-on-new-failures` | `false` | Also fail when any task newly fails or got significantly worse on its own. |
| `min-paired-tasks` | `2` | Fewest tasks both versions must have been graded on (at least 2). |
| `python` | `python3` | Interpreter to run the gate with. |

### Outputs

`passed`, `verdict` (`candidate_better`, `candidate_worse`,
`no_significant_difference`, `insufficient_data` or `error`), `mean-diff`,
`ci-low`, `ci-high`, `summary-file`.

## Outside GitHub

```bash
AIMRANK_API_KEY=ak_... python3 aimrank_eval_gate.py --suite-id <id> --baseline main --candidate <sha>
```

`--payload-file` gates a saved compare response instead of calling the API.

## Tests

`.github/workflows/self-test.yml` checks the decision on four compare
responses recorded from the real endpoint (`tests/fixtures/`: better, worse,
no clear difference with one broken task, too few paired tasks). It also runs
this action against a stub API that serves them.

This repository is published from the AimRank platform, where the gate is
also tested against the live endpoint. Issues and pull requests are welcome here.

## License

MIT
