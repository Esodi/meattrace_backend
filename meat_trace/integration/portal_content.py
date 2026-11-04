"""Content for the interactive integration portal (served at /api/v2/integration/docs/).

The guided walkthrough and the webhook samples are defined here, as data, so the
page renders exactly what the tests execute and compare against real events.

Template syntax inside strings (shared by the page's JavaScript and `resolve`):
  {{name}}            replaced by the variable's value
  "{{name}}" (quoted) replaced by the value as JSON, so numeric ids stay numbers
"""
import json
import re

BASE = '/api/v2/integration/'

# `save` maps a variable name to a dotted path in the JSON response ("results.0.local_id").
# `act_as` runs the call as that synced host user; without it the call uses the key itself.
WALKTHROUGH = [
    {
        'id': 'status', 'title': 'Check your connection', 'method': 'GET', 'path': BASE + 'status/',
        'desc': 'Verifies your integration key and shows what MeatTrace already knows about your host.',
    },
    {
        'id': 'organizations', 'title': 'Sync a processing unit and a shop', 'method': 'POST',
        'path': BASE + 'organizations/sync/',
        'desc': 'Your sites. Re-sending the same external_id updates instead of duplicating. '
                'Send coordinates; without them MeatTrace tries to geocode the location over the network.',
        'body': [
            {'kind': 'processing_unit', 'external_id': 'PU-{{run}}', 'name': 'Demo Processing {{run}}',
             'location': 'Dar es Salaam', 'latitude': '-6.8000', 'longitude': '39.2800'},
            {'kind': 'shop', 'external_id': 'SH-{{run}}', 'name': 'Demo Butchery {{run}}',
             'location': 'Kariakoo, Dar es Salaam', 'latitude': '-6.8180', 'longitude': '39.2740'},
        ],
        'save': {'unit_local': 'results.0.local_id', 'shop_local': 'results.1.local_id'},
    },
    {
        'id': 'users', 'title': 'Sync the people who work the chain', 'method': 'POST',
        'path': BASE + 'users/sync/',
        'desc': 'Slaughterhouse operator, processor and shop owner. They get accounts without passwords: '
                'your app authenticates them, then acts on their behalf (next steps).',
        'body': [
            {'external_id': 'U-AB-{{run}}', 'role': 'abbatoir', 'first_name': 'Juma', 'last_name': 'Mwangi'},
            {'external_id': 'U-PR-{{run}}', 'role': 'processor', 'first_name': 'Neema', 'last_name': 'Komba',
             'processing_unit_external_id': 'PU-{{run}}'},
            {'external_id': 'U-SH-{{run}}', 'role': 'shopowner', 'first_name': 'Asha', 'last_name': 'Said',
             'shop_external_id': 'SH-{{run}}'},
        ],
    },
    {
        'id': 'animal', 'title': 'Register an animal under your own id', 'method': 'POST',
        'path': BASE + 'animals/sync/',
        'desc': 'Your id becomes the animal id everywhere. host_data is printed on the traceability report and '
                'its events are merged into the timeline. The slaughterhouse can be sent later.',
        'body': {
            'external_id': 'COW-{{run}}', 'abbatoir_external_id': 'U-AB-{{run}}', 'species': 'cow',
            'gender': 'female', 'breed': 'Boran', 'birth_date': '2024-01-15', 'live_weight': '420.00',
            'host_data': {
                'farm': 'Mwanga Ranch', 'dam_id': 'COW-2019-0042',
                'events': [{'type': 'vaccination', 'date': '2025-03-01', 'description': 'FMD booster',
                            'location': 'Mwanga Ranch'}],
            },
        },
    },
    {
        'id': 'get_animal', 'title': 'Read the animal back by your id', 'method': 'GET',
        'path': BASE + 'animals/COW-{{run}}/', 'act_as': 'U-AB-{{run}}',
        'desc': 'The regular animal API, addressed by your id. Running as the slaughterhouse user means '
                'only that user\'s animals are visible, exactly as in the MeatTrace app.',
        'save': {'animal_pk': 'id'},
    },
    {
        'id': 'slaughter', 'title': 'Slaughter the animal', 'method': 'PATCH',
        'path': BASE + 'animals/COW-{{run}}/slaughter/', 'act_as': 'U-AB-{{run}}',
        'desc': 'Species, live weight and slaughterhouse are locked from now on; everything else can still be '
                'corrected through animals/sync/.',
    },
    {
        'id': 'transfer', 'title': 'Transfer the carcass to the processing unit', 'method': 'POST',
        'path': BASE + 'animals/transfer/', 'act_as': 'U-AB-{{run}}',
        'desc': 'These calls take MeatTrace\'s numeric ids; the earlier steps captured them for you.',
        'body': {'animal_ids': ['{{animal_pk}}'], 'processing_unit_id': '{{unit_local}}'},
    },
    {
        'id': 'receive', 'title': 'Receive it at the processing unit', 'method': 'POST',
        'path': BASE + 'animals/receive_animals/', 'act_as': 'U-PR-{{run}}',
        'desc': 'The processor accepts the delivery (rejecting is also possible, with a reason).',
        'body': {'animal_ids': ['{{animal_pk}}']},
    },
    {
        'id': 'product', 'title': 'Make a product from the carcass', 'method': 'POST',
        'path': '/api/v2/products/', 'act_as': 'U-PR-{{run}}',
        'desc': 'Everything downstream of the animal uses MeatTrace\'s ordinary API; it works for your users '
                'through act-as or minted tokens.',
        'body': {'animal': '{{animal_pk}}', 'processing_unit': '{{unit_local}}', 'name': 'Beef steak',
                 'batch_number': 'B-{{run}}', 'product_type': 'meat', 'weight': '50', 'weight_unit': 'kg',
                 'quantity': '50', 'price': '12000'},
        'save': {'product_id': 'id'},
    },
    {
        'id': 'ship', 'title': 'Ship the product to the shop', 'method': 'POST',
        'path': '/api/v2/products/transfer/', 'act_as': 'U-PR-{{run}}',
        'desc': 'Processing unit to shop.',
        'body': {'shop_id': '{{shop_local}}', 'transfers': [{'product_id': '{{product_id}}', 'weight': '50'}]},
    },
    {
        'id': 'shop_receive', 'title': 'Receive it at the shop', 'method': 'POST',
        'path': '/api/v2/products/receive_products/', 'act_as': 'U-SH-{{run}}',
        'desc': 'The shop owner confirms what arrived.',
        'body': {'receives': [{'product_id': '{{product_id}}', 'quantity_received': 50}]},
    },
    {
        'id': 'sale', 'title': 'Sell some of it to a customer', 'method': 'POST',
        'path': '/api/v2/sales/', 'act_as': 'U-SH-{{run}}',
        'desc': 'A consumer sale. The customer\'s name and phone appear on the report only for Admin callers.',
        'body': {'shop': '{{shop_local}}', 'total_amount': '60000', 'payment_method': 'cash',
                 'customer_name': 'Test Customer', 'customer_phone': '0712000000',
                 'items': [{'product': '{{product_id}}', 'quantity': '5', 'weight': '5', 'weight_unit': 'kg',
                            'unit_price': '12000', 'subtotal': '60000'}]},
    },
    {
        'id': 'report', 'title': 'Get the full traceability report', 'method': 'GET',
        'path': BASE + 'animals/COW-{{run}}/traceability/', 'view': 'report',
        'desc': 'Birth, your host_data, slaughter, transfer, product, shop and the sale in one document. '
                'Using the key alone means Admin visibility.',
    },
    {
        'id': 'print', 'title': 'Open the printable report', 'method': 'GET', 'type': 'blob',
        'path': BASE + 'animals/COW-{{run}}/traceability/print/', 'mime': 'text/html',
        'desc': 'A4 HTML, ready to print.',
    },
    {
        'id': 'pdf', 'title': 'Download the PDF report', 'method': 'GET', 'type': 'blob',
        'path': BASE + 'animals/COW-{{run}}/traceability/pdf/', 'mime': 'application/pdf',
        'desc': 'The same report as a PDF file.',
    },
]

_NUM = {'id': 12, 'external_id': 'U-AB', 'name': 'Juma Mwangi'}
_UNIT = {'id': 3, 'external_id': 'PU-1', 'name': 'Dar Processing'}
_SHOP = {'id': 5, 'external_id': 'SH-1', 'name': 'Kariakoo Butchery'}
_PRODUCT = {
    'id': 41, 'name': 'Beef steak', 'batch_number': 'B-1', 'product_type': 'meat', 'weight': '50.00',
    'weight_unit': 'kg', 'processing_unit': _UNIT,
    'trace_url': 'https://example.invalid/api/v2/product-info/view/41/',
}

# (event type, when it fires, data). Kept in step with signals.py by test_host_portal.
EVENTS = [
    ('animal.slaughtered', 'The animal is marked slaughtered.',
     {'species': 'cow', 'slaughtered_at': '2026-11-02T08:30:00+00:00', 'live_weight_kg': '420.00',
      'slaughterhouse': _NUM}),
    ('animal.transferred', 'The animal is sent to a processing unit.',
     {'species': 'cow', 'transferred_at': '2026-11-02T09:10:00+00:00', 'processing_unit': _UNIT}),
    ('animal.received', 'The processing unit receives the animal.',
     {'species': 'cow', 'received_at': '2026-11-02T10:00:00+00:00',
      'received_by': {'id': 14, 'external_id': 'U-PR', 'name': 'Neema Komba'}, 'processing_unit': _UNIT}),
    ('animal.rejected', 'The processing unit rejects the animal.',
     {'species': 'cow', 'rejected_at': '2026-11-02T10:05:00+00:00', 'category': 'quality',
      'reason': 'poor_condition', 'notes': 'Visible bruising', 'processing_unit': _UNIT}),
    ('part.transferred', 'A carcass part (split carcass) is sent to a processing unit.',
     {'part_id': 'PART_1A2B3C4D5E6F', 'part_type': 'head', 'weight': '10.00', 'weight_unit': 'kg',
      'processing_unit': _UNIT, 'transferred_at': '2026-11-02T09:10:00+00:00'}),
    ('part.received', 'The processing unit receives a carcass part.',
     {'part_id': 'PART_1A2B3C4D5E6F', 'part_type': 'head', 'weight': '10.00', 'weight_unit': 'kg',
      'processing_unit': _UNIT, 'received_at': '2026-11-02T10:00:00+00:00',
      'received_by': {'id': 14, 'external_id': 'U-PR', 'name': 'Neema Komba'}}),
    ('product.created', 'A product is made from the animal.',
     {'product': _PRODUCT, 'created_at': '2026-11-02T11:00:00+00:00'}),
    ('product.transferred', 'A product of the animal is sent to a shop.',
     {'product': _PRODUCT, 'shop': _SHOP, 'transferred_at': '2026-11-02T12:00:00+00:00'}),
    ('product.received', 'The shop receives a product of the animal.',
     {'product': _PRODUCT, 'shop': _SHOP, 'received_at': '2026-11-02T13:00:00+00:00',
      'weight_received': '50.00'}),
    ('product.sold', 'A sale line of a product of the animal is recorded (no customer data is sent).',
     {'sale_id': 41, 'receipt_uuid': '6d0f6f0e-8f64-4d57-9a0c-0b1b6c4f2a11',
      'receipt_url': 'https://example.invalid/api/v2/product-info/view/receipt/6d0f6f0e-8f64-4d57-9a0c-0b1b6c4f2a11/',
      'sold_at': '2026-11-02T14:15:00+00:00', 'shop': _SHOP, 'product': _PRODUCT, 'weight': '5.00',
      'weight_unit': 'kg', 'unit_price': '12000.00', 'subtotal': '60000.00', 'currency': 'TZS'}),
    ('webhook.ping', 'You press "Send test ping" (or call POST webhooks/ping/).', {'message': 'ping'}),
]


def events_catalog():
    out = []
    for etype, when, data in EVENTS:
        out.append({
            'type': etype, 'when': when,
            'payload': {
                'id': '6f1c2b1e-0d3a-4c58-9c1e-3a5b7d9e2f10', 'type': etype, 'source': 'hostapp',
                'occurred_at': '2026-11-02T14:15:00+00:00',
                'animal_id': None if etype == 'webhook.ping' else 'COW-2025-0001',
                'data': data,
                'links': {} if etype == 'webhook.ping'
                else {'traceability': 'https://example.invalid/api/v2/integration/animals/COW-2025-0001/traceability/'},
            },
        })
    return out


# -- shared template semantics (the page's JavaScript implements the same) ---------------

_QUOTED = re.compile(r'"\{\{\s*(\w+)\s*\}\}"')
_PLAIN = re.compile(r'\{\{\s*(\w+)\s*\}\}')


def resolve(text, variables):
    """Fill {{name}} placeholders; a quoted placeholder becomes the JSON value (so ids stay numbers)."""
    text = _QUOTED.sub(lambda m: json.dumps(variables[m.group(1)]), text)
    return _PLAIN.sub(lambda m: str(variables[m.group(1)]), text)


def extract(data, path):
    """Pick a value out of parsed JSON with a dotted path ("results.0.local_id")."""
    for part in path.split('.'):
        data = data[int(part)] if isinstance(data, list) else data[part]
    return data
