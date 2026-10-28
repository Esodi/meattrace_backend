# Deploying MeatTrace

Four environments share one VPS. Each has its own folder under `/usr/apps/nyama_tamu/`, systemd
service, database and nginx server block. The server's address and SSH port are deliberately not
recorded in this public repository; keep them in your password manager.

| Environment | API | Admin dashboard | Backend folder | Service |
|---|---|---|---|---|
| production | `https://dev.shambabora.co.tz` | (not on this server) | `meattrace_backend` | `gunicorn_meattrace` |
| staging | `https://staging.<server-ip>.nip.io` | `https://admin-staging.<server-ip>.nip.io` | `meattrace_backend_staging` | `gunicorn_meattrace_staging` |
| dev | `https://dev.<server-ip>.nip.io` | `https://admin-dev.<server-ip>.nip.io` | `meattrace_backend_dev` | `gunicorn_meattrace_dev` |
| demo | `https://demo.<server-ip>.nip.io` | `https://admin-demo.<server-ip>.nip.io` | `meattrace_backend_demo` | `gunicorn_meattrace_demo` |

(`<server-ip>` is the VPS address. The nip.io hostnames are temporary until DNS for
`*.shambabora.co.tz` is added in Cloudflare.)

## Backend: `meattrace-deploy`

Installed on the server at `/usr/local/bin/meattrace-deploy` (source: `deploy/meattrace-deploy`).

```
meattrace-deploy <production|staging|dev|demo> [ref] [--dry-run] [--force] [--bundle FILE] [--yes-production]
```

* `ref` is a branch, tag or commit; the default is `main`.
* It refuses to run on a dirty working tree or with under 500 MB of free disk.
* It backs the SQLite database up first (last 5 kept in `<env folder>/backups/`).
* It runs `manage.py check` **before** restarting, so a broken commit never takes an environment down.
* After migrating and restarting it health-checks `/api/v2/health/`; if that fails it rolls the code back
  to the previous commit automatically. Migrations are not reverted; use the backup if you need to.
* Every run is logged to `/var/log/meattrace-deploy.log`; the deployed commit is in `<env folder>/DEPLOYED`.

Typical flow: `meattrace-deploy staging` -> test -> `meattrace-deploy production --yes-production`.
Try `--dry-run` first to see which commits and migrations would be applied.

Production currently has **uncommitted edits in its working tree** (it was deployed by hand), so
`meattrace-deploy production` will refuse until that tree is reconciled with git.

## Admin dashboard: `meattrace-deploy-admin`

From `meattrace_frontend/`: `./deploy-admin.sh <staging|dev|demo>` builds with the right API URL
(`.env.<env>`), uploads and publishes it. The server side reads the environment's API host from its
backend `.env` and refuses a build that points anywhere else. On the server, the previous version
stays in `dist.prev`; to roll back:
`cd /usr/apps/nyama_tamu/meattrace_frontend_<env> && mv dist dist.bad && mv dist.prev dist`.

## Mock data: `seed_mock_data` (staging, dev and demo only)

Fills an environment with a large, realistic, internally consistent data set: farmers, processing units and
shops, animals with weight history and carcass measurements, slaughter parts, transfers, receipts, rejections and
appeals, products, shop stock, sales, invoices and payments, waste, notifications, the activity feed and the
sign-in / audit logs, spread over 18 months with a growth trend. Recent animals are still early in the chain,
older ones have been sold, so every screen has something to show in every state. Volumes are skewed (a few big
operators, many small ones) so list screens get both long and short lists.

```
cd /usr/apps/nyama_tamu/meattrace_backend_<env>
set -a; . ./.env; set +a
nice -n 19 ionice -c3 ./venv/bin/python manage.py seed_mock_data           # default size
./venv/bin/python manage.py seed_mock_data --scale 0.3 --reset             # smaller, replacing the previous run
./venv/bin/python manage.py seed_mock_data --reset-only                    # remove it again
```

* `--scale 1.0` is about 3,000 animals, 11,700 products, 11,400 sales and 116k rows (a 26 MB database plus
  about 1 MB of media). `--months`, `--seed`, `--dry-run` and `--help` list the rest.
* **Production cannot run it.** It refuses unless `ALLOW_MOCK_DATA=1` is in the environment (only the staging,
  dev and demo `.env` files set it) and `SITE_URL` is not the production address.
* It is additive: nothing that already exists is changed. Everything it creates can be found again
  (`mock_` usernames, `MOCK-` licence numbers, documentation-range IP addresses in the logs), so `--reset`
  removes exactly that and nothing else. A failed reset changes nothing.
* The busiest five accounts of each role (`mock_abbatoir_001` to `005`, `mock_processor_001` to `005`,
  `mock_shop_001` to `005`) and the emptiest one can sign in, with `--password` (default `11111111`). Every other
  mock account has no password. The first of each role is the heaviest, the last the lightest.
* Phone numbers use the unassigned prefix `+255700`, e-mail addresses use the reserved `.invalid` domain.
* QR images are written only for the newest rows (`--qr-products`, `--qr-sales`), and the animal photos are a few
  shared placeholders, so the media folder stays small. The app draws QR codes itself.
* It checks free disk space first (`--min-free-mb`, default 500) and commits in small chunks, so a running
  environment keeps answering while it works.

## Mobile app

There is a single app (one application id, one signing key) that can talk to every environment.
On the login screen, **long-press "Sign In"** to open a list of environments (production, staging,
dev, demo). Picking one signs you out, remembers the choice, and points the app at that server.
While the app is not on production a corner ribbon is shown on every screen.

```
flutter build apk --release --split-per-abi          # production by default
flutter build appbundle --release                    # Play Store
```

Build-time options (`--dart-define=...`):

* `DEFAULT_ENV=staging` - the environment used on first launch (default: `production`).
* `ENV_SWITCHER=false` - hide the switcher and lock the build to `DEFAULT_ENV`
  (use this for a build you do not want testers to be able to redirect).

The environments and their hosts are defined in `lib/utils/app_environment.dart` in the app repo.
