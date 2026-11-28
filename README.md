# Kenaz Ad Studio: Meta API → GitHub Action → JSON → dashboard

```
Meta Marketing API  →  GitHub Action (every morning)  →  data/ads_daily.json + data/ads.json  →  dashboard
```

No Snowflake, no Metabase. The only secret is one Meta access token, stored in GitHub Secrets (never in the code).

## Files

| File | Where it goes in your repo |
|---|---|
| `scripts/export_meta_api.py` | `scripts/export_meta_api.py` |
| `scripts/requirements.txt` | `scripts/requirements.txt` |
| `.github/workflows/daily-meta-api-export.yml` | `.github/workflows/daily-meta-api-export.yml` |
| `dashboard_loadAds_replacement.js` | paste into `index.html` (step 5) |
| `data/` | created automatically by the Action |

## 1. Revoke the old token (do this first)

The token inside your current `index.html` is public in GitHub history. In Meta Business Settings, revoke it
(System users → your user → Revoke tokens, or regenerate it in the app). Never put a token in the page again.

## 2. Create a new token

Best option, a **System User** token (does not expire like a personal token):

1. Meta **Business Settings → Users → System users → Add** (role: Employee/Admin is fine).
2. **Add assets** → Ad accounts → select both accounts (`1820431671907314`, `24539675529051798`) with **View performance** access.
3. **Generate new token** → pick your app → tick **`ads_read`** only → expiry **Never** (or 60 days) → copy it.

If you are not a Business admin: a normal long-lived user token with `ads_read` also works, but it expires in about
60 days, and the Action will fail with "token expired" until you replace the secret.

## 3. Add the secret in GitHub

Repo → **Settings → Secrets and variables → Actions → New repository secret**
Name: `META_ACCESS_TOKEN`   Value: the token.

## 4. Add the files and run once

Add the three files to the repo (on github.com: **Add file → Create new file**, type the full path such as
`.github/workflows/daily-meta-api-export.yml`, paste, commit).
Then **Actions → Daily Meta ads export (Meta API) → Run workflow**.

- The **first run** pulls 180 days and can take 10–30 minutes.
- Later runs only re-pull the last 30 days (Meta keeps restating recent conversions) and keep older days from the
  previous run, so they take a few minutes.
- Check that `data/ads_daily.json` and `data/ads.json` appear in the repo.
- Schedule: `30 2 * * *` = 02:30 UTC = 08:00 IST. Change it in the workflow if you want another time.
- Tick **full_refresh** when running by hand only if you ever need to rebuild all history.

## 5. Update `index.html`

1. Replace the whole `async function loadAds() { ... }` with `dashboard_loadAds_replacement.js`.
2. `const DEFAULT_TOKEN = '...';` → `const DEFAULT_TOKEN = '';`
3. `const AUTO_LOAD = false;` → `true`
4. In `runInitOverrides`: `if (AUTO_LOAD && DEFAULT_TOKEN && DEFAULT_ACCOUNTS)` → `if (AUTO_LOAD && DEFAULT_ACCOUNTS)`
5. `DOM.get('refreshBtn').onclick = () => { if (State.ads.length) loadAds(); };` → `... = () => loadAds(true);`
6. Optional: delete the "Access Token" box and "Refresh Permalink Cache" button from Settings.

## Things to know

- **Public repo = public numbers.** Everything in `data/` (spend, revenue, ROAS per ad) can be downloaded by anyone who
  has the URL. For confidential data use a private repo plus a host with a login (e.g. Cloudflare Pages + Access).
- **Graph API version:** the script uses v25.0 (your old page used v21.0, which Meta removes on 21 Jan 2027).
  Override with the `META_API_VERSION` env var in the workflow if needed.
- **Numbers vs Ads Manager:** default attribution (7-day click, 1-day view) is used, same as your old page. Recent days
  can still change for a few weeks, which is why the last 30 days are re-pulled each run.
- **Reach/frequency are approximate** for multi-day ranges (reach is stored per day and cannot be added up).
- **Image links are signed and expire.** They are refreshed daily and kept only for ads that spent in the last 45 days.
- **Rate limits:** the script waits and retries automatically if Meta says "slow down".
- **Token failure:** if the run fails with "Meta rejected the access token", create a new token and update the secret.
- **Repo growth:** each daily commit adds to git history. If the repo gets large after many months, squash history or
  move `data/` to its own branch.
- GitHub may pause scheduled workflows after 60 days with no repo activity. Re-enable them under Actions if that happens.
- The AI buttons still send API keys from the browser. That is a separate issue from this change.
