# MeatTrace integration docs (Mintlify)

Source for the public developer documentation, built with [Mintlify](https://mintlify.com). It documents the
host-app integration (`/api/v2/integration/`). The interactive test page lives in the backend itself at
`/api/v2/integration/docs/`; this site links to it.

```
docs.json                 site configuration and navigation
index.mdx, quickstart.mdx, authentication.mdx
guides/*.mdx              syncing, animals, report, webhooks, importing, errors
openapi.json              generated: the integration-only OpenAPI schema (API reference tab)
logo/, favicon.svg
```

## Publish

1. In the Mintlify dashboard, create a project and connect this GitHub repository.
2. Set the **docs directory** (monorepo path) to `docs-site`.
3. Optional: add a custom domain.

Preview locally with `npx mint dev` inside this folder.

## Keep it current

`openapi.json` is generated from the code. After changing the integration API, refresh it and commit:

```
python manage.py export_integration_schema            # lists SITE_URL as the server
```

Do not add private hostnames to the file: the repository is public. The guide pages are written by hand, so update them
when behaviour changes (`docs/INTEGRATION.md` is the in-repo source of truth, and the test portal's walkthrough and
webhook samples are checked by `meat_trace/tests/test_host_portal.py`).

## Why there is no "Try it" box

`docs.json` sets `api.playground.display` to `none`. Mintlify's browser playground sends requests through Mintlify's
own proxy by default, which would route the integration key (admin-level) through a third party. Live testing happens
in the backend's test portal instead, where the key stays in the developer's browser tab. To enable the playground
later, set `display` to `interactive`, set `proxy` to `false`, and allow the `X-Integration-Key` and `X-Act-As-User`
headers in the API's CORS settings.
