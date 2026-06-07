# git-activity-dashboard

Generate a self-contained, interactive dashboard of commit and lines-of-code activity for an entire GitHub organization, from one command. No LLM, no server, no build step: point it at an org and get a single HTML file you can open by double-click or share as an attachment.

```bash
python3 generate.py <org-or-url>
```

## What you get

A single `<org>-git-activity.html` (~1.3 MB, ECharts + data inlined, works offline) with:

- **Granularity**: Day / Week (ISO, Monday start) / Month
- **Metric**: Commits / Lines added / Lines deleted / Net / Churn
- **View**: Organization total / By developer / By repository
- **Y scale**: Linear / Log (log makes spiky LOC readable)
- Per-developer stacked area or lines, top 5/10/15/all + "Others", legend toggle that **persists across control changes**, include-bots toggle
- Time range slider + All / 3y / 1y presets + From/To year
- KPI cards and a sortable developer leaderboard
- Dark theme, responsive

## Install

Requirements:
- `python3` (standard library only, no pip install)
- `git`
- [`gh`](https://cli.github.com/) authenticated (`gh auth login`). For private org repos the token needs the `read:org` scope.

```bash
git clone https://github.com/<you>/git-activity-dashboard.git
cd git-activity-dashboard
python3 generate.py <org>
```

`generate.py` needs its two sibling files to stay next to it: `index.html` (the dashboard template) and `vendor/echarts.min.js`.

## Usage

```bash
python3 generate.py torvalds-org                       # -> dist/torvalds-org-git-activity.html
python3 generate.py https://github.com/some-org        # URL works too
python3 generate.py some-org --out ~/Desktop           # choose output dir
python3 generate.py some-org --no-archived --include-forks
python3 generate.py some-org --clones-dir /path/to/bare-clones   # reuse clones, skip cloning
python3 generate.py some-org --mapping curated.json    # curated identity override
```

| Flag | Default | Meaning |
|---|---|---|
| `--out DIR` | `./dist` | output directory |
| `--no-archived` | off | exclude archived repos |
| `--include-forks` | off | include forks |
| `--clones-dir DIR` | (none) | reuse existing bare clones, skip cloning |
| `--mapping FILE` | (none) | curated identity map (overrides the heuristic) |
| `--workdir DIR` | temp | where to clone (removed after unless `--keep-clones`) |
| `--keep-clones` | off | keep the cloned repos |
| `--jobs N` | 12 | parallel clone jobs |

## How it works

```
gh repo list  ->  git clone --bare (parallel)  ->  git log --numstat (HEAD, no merges)
   ->  heuristic identity merge  ->  aggregate (daily per dev / per repo)
   ->  inline ECharts + data into the template  ->  single HTML file
```

It reads the **default branch** (`HEAD`) of every non-fork repo, skipping merge commits. Author date is used for time bucketing. Lines come from `git log --numstat` (binary files excluded).

### Identity merge

The same person usually commits under several emails (personal + work + GitHub-noreply). The script clusters them with a union-find over three signals:

1. identical full display name (first + last),
2. shared GitHub-noreply username (`1234+user@users.noreply.github.com`),
3. a noreply username that equals another email's local-part.

It is deliberately conservative (it will not merge on a bare local-part), so it under-merges rather than wrongly merging two different people. Bots (dependabot, github-actions, renovate, etc.) are detected by pattern and shown separately, excluded by default.

The heuristic is good but not perfect: it cannot catch typo'd emails or unrelated nicknames. For an authoritative result, pass a curated map:

```json
{
  "by_email": {
    "jane@gmail.com":        { "canonical": "Jane Doe", "is_bot": false },
    "jane@company.io":       { "canonical": "Jane Doe", "is_bot": false },
    "12+jane@users.noreply.github.com": { "canonical": "Jane Doe", "is_bot": false }
  }
}
```

```bash
python3 generate.py some-org --mapping curated.json
```

## Notes

- **Privacy**: the generated HTML contains per-developer names, emails-derived identities and activity. Treat the output as you would treat internal data; do not publish a private org's dashboard.
- Commit counts reflect the default branch only. Work that lives on unmerged feature branches is not counted.
- "Lines of code" via numstat counts every changed line, including vendored/generated files and lockfiles, so it overstates hand-written code. Use it as a relative signal.

## License

MIT, see [LICENSE](LICENSE).
