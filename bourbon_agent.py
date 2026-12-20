# Save as .github/workflows/weekly-bourbon.yml in your repo.
# Runs every Friday at 13:00 UTC = 8 AM Eastern in winter, 9 AM in summer (GitHub cron is UTC-only).
name: Weekly bourbon releases

on:
  schedule:
    - cron: "0 13 * * 5"
  workflow_dispatch: {}   # lets you click "Run workflow" to test

concurrency:
  group: weekly-bourbon   # never let two runs overlap
  cancel-in-progress: false

permissions:
  contents: write         # needed to commit seen_releases.json back

jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5

      - uses: actions/setup-python@v6
        with:
          python-version: "3.12"

      - run: pip install anthropic requests

      - name: Run agent
        env:
          ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
          TAVILY_API_KEY:    ${{ secrets.TAVILY_API_KEY }}
          SMTP_HOST:         ${{ secrets.SMTP_HOST }}
          SMTP_PORT:         ${{ secrets.SMTP_PORT }}
          SMTP_USER:         ${{ secrets.SMTP_USER }}
          SMTP_PASSWORD:     ${{ secrets.SMTP_PASSWORD }}
          EMAIL_TO:          ${{ secrets.EMAIL_TO }}
          PREFERENCES:       ${{ vars.PREFERENCES }}
        run: python bourbon_agent.py

      - name: Save memory of sent releases
        run: |
          git config user.name "bourbon-bot"
          git config user.email "bourbon-bot@users.noreply.github.com"
          git add seen_releases.json || true
          git diff --cached --quiet || git commit -m "Update seen releases"
          git pull --rebase origin main
          git push
