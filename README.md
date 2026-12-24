# Sri Vaishnava Updates

Automated temple and sampradaya update announcements for the **Śrīraṅgapādukāśrīḥ** Discord community.

## What it monitors
- Official Vishnu-temple and Sri Vaishnava institution websites and feeds.
- Selected trusted community temple-news sources.
- Temple worship, darshan, seva, utsavams, acharya events and relevant notices.

The content filter excludes unrelated politics, general news and non-Vishnu temple coverage. Uncertain items are held back.

## How it runs
- GitHub Actions checks enabled sources every 15 minutes.
- New eligible items are translated into English when needed.
- Successfully announced items are recorded in `seen.json` to prevent duplicates.
- Items awaiting translation are stored in `pending_translations.json` and retried on later runs.

## Repository configuration
- `bot.py` — monitor, filtering, translation and Discord publishing.
- `sources.json` — enabled source list and content policy.
- `.github/workflows/monitor.yml` — scheduled GitHub Actions workflow.
- `seen.json` — duplicate-prevention history.
- `pending_translations.json` — translation retry queue.

## Required GitHub Actions secrets
- `DISCORD_BOT_TOKEN`
- `DISCORD_CHANNEL_ID`

Optional translation credentials:
- `AZURE_TRANSLATOR_KEY`
- `AZURE_TRANSLATOR_REGION`
- `GOOGLE_TRANSLATE_API_KEY`

Never commit API keys or bot tokens to this repository.
