# MeatTrace – Host App Integration Guide

MeatTrace is being absorbed by a host app. The host owns **users** (admins included), **organisations** and **animals from birth**; MeatTrace owns everything from **slaughter** onward and prints the whole chain on the traceability report.

```
HOST APP                                         MEATTRACE
birth, farm, vaccinations ──► animals/sync ───►  registered under the host's animal id
users, roles, admins      ──► users/sync   ───►  local accounts (no password)
processing units, shops   ──► organizations/sync
                                                 slaughter → carcass parts → transfer
                                                 → receive → products → shop → sale
host UI / admin           ◄── traceability (JSON · print · PDF)
```

**Interactive portal:** open `/api/v2/integration/docs/` on any environment for a guided walkthrough you can run, an API explorer with *Try it out*, a webhook signature lab and this guide. Machine-readable contract: [`openapi.yml`](openapi.yml) (the whole API; also live at `/api/schema/`, `/api/docs/`, `/api/redoc/`) and the integration-only schema at `/api/v2/integration/docs/openapi.json`. Regenerate the file with `python manage.py spectacular --file docs/openapi.yml`.

## 1. Configuration

| Setting (env var) | Meaning |
|---|---|
| `INTEGRATION_API_KEYS` | Comma-separated `name=secret` pairs. The **name** is stored as `source` on everything the host syncs. Empty = integration API off. Generate secrets with `python -c "import secrets; print(secrets.token_urlsafe(48))"`. |
| `HOST_MANAGED_IDENTITY` | `True` closes MeatTrace's own sign-up and password login (`/register/`, `/token/`, `/auth/login/`, `/login/` → 403 `host_managed_identity`). Leave `False` until the host is the only way in. |

| `INTEGRATION_WEBHOOK_URLS` | `name=https://host/hooks/meattrace,...` – where MeatTrace sends events for that host (§7). Empty = no webhooks. |
| `INTEGRATION_WEBHOOK_SECRETS` | Optional `name=secret,...` signing secrets; defaults to the host's `INTEGRATION_API_KEYS` secret. |
| `INTEGRATION_WEBHOOK_INLINE` | `True` (default): send right after the change; `False`: only the `deliver_webhooks` command sends. |
| `INTEGRATION_WEBHOOK_TIMEOUT` / `INTEGRATION_WEBHOOK_MAX_ATTEMPTS` | Seconds per request (10) and attempts before an event is marked `failed` (8). |

After deploying: `python manage.py migrate` (adds `0071_host_integration` and `0072_webhook_events`).

## 2. Authentication

Host backend → MeatTrace, server to server:

```
X-Integration-Key: <secret>              required
X-Act-As-User: <host user id>            optional – run as that synced user
```

* Key only → runs as the service account `svc_<name>` with the **Admin** role (full API, including sync).
* Key + `X-Act-As-User` → every existing endpoint applies that user's normal role rules.
* The sync / token / status / references endpoints require the key itself (an act-as user cannot call them through a JWT).
* **Keep the key on the host's server. Never ship it in a mobile or web client.**

For the host's own mobile/web clients, mint a short-lived JWT per user and let them call MeatTrace directly (`Authorization: Bearer …`):

```
POST /api/v2/integration/auth/token/     {"external_user_id": "U-123"}
→ {"access": "...", "refresh": "...", "user": {...}}
```

Refresh with the existing `POST /api/v2/token/refresh/`.

## 3. Sync endpoints (idempotent upserts)

All accept one object, a list, or `{"items": [...]}` (max 500). Each item is applied independently; the response lists them in input order:

```json
{"summary": {"created": 1, "updated": 0, "unchanged": 0, "error": 1},
 "results": [{"external_id": "U-1", "status": "created", "local_id": 7},
             {"external_id": "U-2", "status": "error", "errors": ["Unknown shop \"SH-9\". Sync it first."]}]}
```

Order: **organizations → users** (a user's `processing_unit_external_id` / `shop_external_id` must already exist). **Animals can be sent at any time**, before or after the users they mention (see below).

### `POST /api/v2/integration/organizations/sync/`
`kind` (`processing_unit` | `shop`), `external_id`, `name`, optional `location`, `latitude`, `longitude`, `contact_email`, `contact_phone`, `license_number`, `tax_id` (shop), `is_active`.
Send coordinates; without them MeatTrace tries to geocode `location` over the network.

### `POST /api/v2/integration/users/sync/`
`external_id`, `role` (`Abbatoir` | `Processor` | `ShopOwner` | `Admin`; aliases like `processing_unit`, `shop`, `farmer` accepted), optional `username` (default `<source>_<external_id>`), `email`, `first_name`, `last_name`, `phone`, `address`, `is_active`, `processing_unit_external_id`, `shop_external_id`, `membership_role`.
Users get an unusable password. `Admin` sets `is_staff`. Omitting `is_active` on an update leaves it unchanged; send `false` to deactivate.

### `POST /api/v2/integration/animals/sync/`
```json
{
  "external_id": "COW-2025-0001",
  "abbatoir_external_id": "U-AB",
  "species": "cow", "gender": "female", "breed": "Boran",
  "birth_date": "2024-01-15", "live_weight": "420.00",
  "host_data": {
    "farm": "Mwanga Ranch", "dam_id": "COW-2019-0042",
    "events": [{"type": "vaccination", "date": "2025-03-01", "description": "FMD booster"}]
  }
}
```
* `external_id` **becomes `animal_id`** everywhere (max 50 chars). `species` is required the first time.
* `abbatoir_external_id` (the slaughterhouse user) is **optional**. Push animals from birth without it; send it again (any time before slaughter) when the animal is assigned to a slaughterhouse. Until then the animal is held by the key's service account (`svc_<name>`): the result says `"unassigned": true`, no slaughterhouse user can see it, and the report shows no slaughterhouse.
* If `abbatoir_external_id` names a user that has not been synced yet, MeatTrace creates a **placeholder** (username `<source>_<id>`, role Abbatoir, no password) and reports `"placeholder_users": [...]`. The later `users/sync` for that id fills the same account in, so users and animals can arrive in either order.
* `host_data` is stored verbatim and printed on the report. Entries in `host_data.events` (`type`, `date`, `description`, `location`) are merged into the report timeline.
* Re-sending is safe. After slaughter or transfer, `species`, `live_weight` and the slaughterhouse user are locked (reported as `ignored_fields`); `host_data`, `breed`, `birth_date`, `notes`… can still be corrected.
* An id that already exists as a *locally registered* animal is rejected rather than taken over.

### Lookups
* `GET /api/v2/integration/status/` – verifies the key, shows what has been synced and the webhook queue (`pending` / `failed`).
* `GET /api/v2/integration/references/?kind=shop&external_id=SH-1` – host id ↔ MeatTrace id (`kind`: `user`, `processing_unit`, `shop`). Animals need no mapping: their host id *is* their id.

## 4. Working with animals by host id

`/api/v2/integration/animals/` is the regular animal API addressed by **host animal id** instead of the internal number:

| Call | Purpose |
|---|---|
| `GET animals/` · `GET animals/{animal_id}/` | list / detail (role-scoped when acting as a user) |
| `PATCH animals/{animal_id}/slaughter/` | slaughter |
| `POST animals/transfer/` · `POST animals/receive_animals/` | transfer / receive (these two still take MeatTrace's numeric ids in their bodies; resolve via `animals/{animal_id}/` → `id`) |
| `GET animals/by-status/`, `…/transferred_animals/` | the usual lists |

No create or delete here – the host registers animals through `animals/sync/`. Everything downstream (carcass measurements, slaughter parts, products, transfers to shops, sales, invoices, receipts, waste, notifications, dashboards, admin APIs) stays on its existing `/api/v2/…` routes and now works for host users via act-as or minted tokens. Every response carries `animal_id`, which is the host's id.

## 5. Traceability report

| Endpoint | Output |
|---|---|
| `GET /api/v2/integration/animals/{animal_id}/traceability/` | JSON |
| `GET …/traceability/print/` | printable HTML (A4) |
| `GET …/traceability/pdf/` | PDF download |

JSON sections: `animal`, `pre_slaughter` (host data + weight history), `slaughter` (weights, dressing %, carcass measurement, parts, waste), `transfer` (processing unit, reception, rejection/appeal), `products` (batch, ingredients, shop, QR link, sales with public receipt URL), `timeline` (every event birth → sale, chronological) and `summary` (counts, kg sold, revenue in TZS). `report.schema_version` is `1`.

Visibility follows the caller: acting as an abbatoir/processor shows only their animals; a shop owner only sees animals whose products reached their shop. **Customer names and phone numbers appear only for Admin callers** (the service key, or an acted-as admin).

## 6. Things to know

* Money is TZS everywhere.
* Only the three entities above are mapped; MeatTrace's `ProcessingUnit`, `Shop` and `User` rows remain as local records so existing relations keep working.
* The service account `svc_<name>` is a real (Admin) user and will appear in user lists.
* The global throttles (1000 requests/hour and 100/minute per user) apply to the service account too. Batch syncs (up to 500 items per request) stay well inside that, but a chatty host should batch rather than call per record.

## 7. Outbound webhooks (MeatTrace → host)

Set `INTEGRATION_WEBHOOK_URLS` for your key name and MeatTrace POSTs JSON to that URL whenever something happens to one of **your** animals (animals registered by another host, or locally, never produce events for you).

| Event | When | `data` |
|---|---|---|
| `animal.slaughtered` | animal marked slaughtered | species, `slaughtered_at`, `live_weight_kg`, `slaughterhouse` |
| `animal.transferred` | animal sent to a processing unit | `processing_unit`, `transferred_at` |
| `animal.received` | processing unit received it | `received_at`, `received_by`, `processing_unit` |
| `animal.rejected` | received animal rejected | `category`, `reason`, `notes`, `rejected_at` |
| `part.transferred` / `part.received` | a carcass part moved / was received | `part_id`, `part_type`, `weight`, `processing_unit`, … |
| `product.created` | a product was made from the animal | `product` (name, batch, weight, `trace_url`, …) |
| `product.transferred` / `product.received` | product sent to / received by a shop | `product`, `shop`, timestamps |
| `product.sold` | a sale line for a product of the animal | `sale_id`, `receipt_url`, `shop`, `product`, `weight`, `subtotal`, `currency` (TZS) |
| `webhook.ping` | you called `POST webhooks/ping/` | – |

Organisations and users in `processing_unit` / `shop` / `slaughterhouse` / `received_by` carry `{id, external_id, name}`, where `external_id` is **your** id. Customer names and phones are never sent; read the report (Admin key) when you need them.

```json
{"id": "6f1c…", "type": "product.sold", "source": "hostapp", "occurred_at": "2026-11-02T10:15:00+00:00",
 "animal_id": "COW-2025-0001",
 "data": {"sale_id": 41, "shop": {"id": 3, "external_id": "SH-1", "name": "Kariakoo Butchery"}, "subtotal": "60000.00", "currency": "TZS", "...": "..."},
 "links": {"traceability": "https://…/api/v2/integration/animals/COW-2025-0001/traceability/"}}
```

**Verify the signature.** Headers: `X-MeatTrace-Event`, `X-MeatTrace-Event-Id`, `X-MeatTrace-Timestamp` (unix seconds), `X-MeatTrace-Delivery-Attempt`, `X-MeatTrace-Signature: v1=<hex>` where hex = `HMAC_SHA256(secret, "<timestamp>.<raw request body>")`. Compare in constant time and reject timestamps older than a few minutes.

```python
expected = hmac.new(secret.encode(), f"{ts}.".encode() + raw_body, hashlib.sha256).hexdigest()
ok = hmac.compare_digest(f"v1={expected}", request.headers["X-MeatTrace-Signature"])
```

**Delivery guarantees.** Answer with any `2xx` quickly (do the work asynchronously). Anything else, a timeout or a redirect counts as a failure and is retried after 1 min, 5 min, 15 min, 1 h, 3 h, 6 h, 12 h, 24 h (8 attempts by default), after which the event is `failed`. Delivery is **at-least-once and unordered**: de-duplicate on `id` and order by `occurred_at`. Events are written in the same database transaction as the change, so a rolled-back change never produces one, and a webhook problem never blocks the business operation.

Operations:
* `GET /api/v2/integration/webhooks/?status=failed&animal_id=…` – delivery log. `POST …/webhooks/ping/` – signed test event. `POST …/webhooks/{event_id}/redeliver/` – resend any event (e.g. after fixing your receiver).
* **Run the retry worker**: `python manage.py deliver_webhooks` every minute (cron / systemd timer), or `--loop --interval 30` as a service. `--retry-failed` re-queues events that gave up. Production has no Celery/Redis, so this command is the retry mechanism.
* Events are only queued while `INTEGRATION_WEBHOOK_URLS` is set for your key. Nothing is back-filled for changes made before that.

## 8. Importing existing MeatTrace data (one-off migration)

Records created before the host took over (users, processing units, shops, animals) are linked to host ids with `import_host_ids`. Nothing is deleted; every relation (products, sales, transfers…) is kept, animals just get the host's id as their `animal_id`, and later syncs update these records instead of colliding with them.

```
# 0. BACK UP THE DATABASE (SQLite: copy db.sqlite3 while the app is stopped), then migrate.
python manage.py import_host_ids --source hostapp --template mapping/   # one CSV per kind: local,external_id
# 1. fill the external_id column with the host's ids (blank = skip the row)
python manage.py import_host_ids --source hostapp --dir mapping/ --dry-run
python manage.py import_host_ids --source hostapp --dir mapping/
```

* `users.csv` (local = username or user id), `processing_units.csv` / `shops.csv` (local = name or id), `animals.csv` (local = current `animal_id`). Any subset of files works. `--source` is the integration key name.
* All-or-nothing: any problem (unknown record, duplicate or already-used host id, id over 50 chars) aborts the run with a list and changes nothing. Re-running the same files is safe.
* An animal whose host id equals its current id (`OLD-1,OLD-1`) is simply marked host-owned.
* Link the users and organisations too, not only animals: an imported animal keeps its existing slaughterhouse user, and only a linked user can be acted-as or given a token.
* After the import, run the normal syncs so the host's data (names, `host_data`, roles) overwrites what the legacy rows hold. Animals already slaughtered keep their locked fields (§3).
* Imported animals have no `host_data` until the host pushes it with `animals/sync/`.
