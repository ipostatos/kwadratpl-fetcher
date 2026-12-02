# kwadratpl-fetcher

Listings fetcher for **[Kwadrat PL](https://t.me/KwadratPLBot)**, a Telegram
Mini App for finding rental housing in Poland (flats, rooms & flat-shares).

A GitHub Actions cron (three times an hour) runs `fetch_olx.py` for the part of
the sources assigned to this runner (`FETCH_SOURCES`). It reads the current feed
from the Kwadrat PL backend, keeps the rows of the other sources, adds its own
fresh public rental listings, removes cross-site duplicates and POSTs the result
back (`/api/listings`, authenticated with a secret header). The remaining
sources are collected by the backend server itself.

The fetcher takes only the first page of newest listings per city and type and
never retries a refusal: on HTTP 403/429 the source stays silent until the next
run.

The repo contains no secrets: the ingest token lives in Actions secrets, the bot
token never leaves the backend server.

## Versions and license

The fetcher is kept byte-identical with `tools/fetch-olx.py` in the main
repository ([ipostatos/KwadratPL](https://github.com/ipostatos/KwadratPL)); both
repositories carry the same release tags (first: `v1.0.0-beta`). The change log
lives there: [CHANGELOG.md](https://github.com/ipostatos/KwadratPL/blob/main/CHANGELOG.md).

[MIT](LICENSE)
