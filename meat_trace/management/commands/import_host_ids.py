"""Re-key existing MeatTrace records to the host app's ids.

Records created before the host app took over (users, processing units, shops,
animals) are linked to their host ids so later syncs update them instead of
creating duplicates. Nothing is deleted and all relations (products, sales,
transfers ...) are kept; animals simply get the host's id as their animal_id.

Typical run:
    python manage.py import_host_ids --source host --template mapping/      # lists what needs an id
    (fill the external_id column in the CSVs with the host's ids)
    python manage.py import_host_ids --source host --dir mapping/ --dry-run
    python manage.py import_host_ids --source host --dir mapping/

CSV format (header required): ``local,external_id``
    users.csv             local = username (or numeric user id)
    processing_units.csv  local = name (or numeric id)
    shops.csv             local = name (or numeric id)
    animals.csv           local = current animal_id
A blank external_id skips the row. For animals, external_id equal to local
keeps the id and just marks the animal as host-owned.

BACK UP THE DATABASE FIRST (SQLite: copy db.sqlite3 while the app is stopped).
"""
import csv
import os

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from meat_trace.models import Animal, ExternalReference, ProcessingUnit, Shop

FILES = {
    'users': 'users.csv',
    'processing_units': 'processing_units.csv',
    'shops': 'shops.csv',
    'animals': 'animals.csv',
}
KINDS = {
    'users': ExternalReference.KIND_USER,
    'processing_units': ExternalReference.KIND_PROCESSING_UNIT,
    'shops': ExternalReference.KIND_SHOP,
}


class _Rollback(Exception):
    pass


class Command(BaseCommand):
    help = "Link existing users/units/shops/animals to the host app's ids (see module docstring)."

    def add_arguments(self, parser):
        parser.add_argument('--source', required=True, help='Integration key name of the host app.')
        parser.add_argument('--dir', help='Directory holding users.csv, processing_units.csv, shops.csv, animals.csv '
                                          '(any subset).')
        parser.add_argument('--template', metavar='DIR',
                            help='Write CSV templates listing every record that has no host id yet, then exit.')
        parser.add_argument('--dry-run', action='store_true', help='Validate and report; change nothing.')

    # -- templates -------------------------------------------------------------

    def _write_template(self, directory):
        source = self.source
        os.makedirs(directory, exist_ok=True)
        linked = {kind: set(ExternalReference.objects.filter(source=source, kind=kind)
                            .values_list('local_id', flat=True)) for kind in KINDS.values()}
        rows = {
            'users': [u.username for u in User.objects.exclude(username__startswith='svc_').order_by('id')
                      if u.pk not in linked[ExternalReference.KIND_USER]],
            'processing_units': [p.name for p in ProcessingUnit.objects.order_by('id')
                                 if p.pk not in linked[ExternalReference.KIND_PROCESSING_UNIT]],
            'shops': [s.name for s in Shop.objects.order_by('id') if s.pk not in linked[ExternalReference.KIND_SHOP]],
            'animals': list(Animal.objects.filter(external_source='').order_by('id').values_list('animal_id', flat=True)),
        }
        for key, locals_ in rows.items():
            path = os.path.join(directory, FILES[key])
            with open(path, 'w', newline='', encoding='utf-8') as fh:
                writer = csv.writer(fh)
                writer.writerow(['local', 'external_id'])
                writer.writerows([[local, ''] for local in locals_])
            self.stdout.write(f'{path}: {len(locals_)} row(s)')

    # -- import ----------------------------------------------------------------

    def handle(self, *args, **opts):
        self.source = opts['source'].strip()
        if not self.source:
            raise CommandError('--source must not be empty.')
        if opts['template']:
            return self._write_template(opts['template'])
        if not opts['dir']:
            raise CommandError('Give --dir (mapping CSVs) or --template DIR.')

        problems, applied = [], {}
        try:
            with transaction.atomic():
                for key in FILES:
                    path = os.path.join(opts['dir'], FILES[key])
                    if not os.path.exists(path):
                        continue
                    applied[key] = self._import_file(key, path, problems)
                if opts['dry_run'] or problems:
                    raise _Rollback()
        except _Rollback:
            pass

        for key, counts in applied.items():
            self.stdout.write(f'{key}: {counts["linked"]} linked, {counts["already"]} already linked, '
                              f'{counts["skipped"]} skipped')
        if problems:
            for line in problems:
                self.stderr.write(f'  ! {line}')
            raise CommandError(f'{len(problems)} problem(s); nothing was changed. Fix the CSVs and run again.')
        self.stdout.write(self.style.WARNING('Dry run: nothing was changed.') if opts['dry_run']
                          else self.style.SUCCESS('Done.'))

    def _rows(self, path):
        with open(path, newline='', encoding='utf-8-sig') as fh:
            reader = csv.DictReader(fh)
            if not reader.fieldnames or not {'local', 'external_id'} <= set(reader.fieldnames):
                raise CommandError(f'{path}: header must contain "local" and "external_id".')
            for number, row in enumerate(reader, start=2):
                yield number, (row['local'] or '').strip(), (row['external_id'] or '').strip()

    def _import_file(self, key, path, problems):
        counts = {'linked': 0, 'already': 0, 'skipped': 0}
        seen = set()
        for number, local, external in self._rows(path):
            where = f'{os.path.basename(path)} line {number}'
            if not local or not external:
                counts['skipped'] += 1
                continue
            if external in seen:
                problems.append(f'{where}: external_id "{external}" appears twice.')
                continue
            seen.add(external)
            try:
                outcome = self._animal(local, external) if key == 'animals' else self._reference(key, local, external)
            except ValueError as exc:
                problems.append(f'{where}: {exc}')
                continue
            counts[outcome] += 1
        return counts

    def _find(self, key, local):
        if key == 'users':
            obj = User.objects.filter(username__iexact=local).first()
            model, label = User, 'user'
        else:
            model, label = (ProcessingUnit, 'processing unit') if key == 'processing_units' else (Shop, 'shop')
            obj = model.objects.filter(name__iexact=local).first()
        if obj is None and local.isdigit():
            obj = model.objects.filter(pk=int(local)).first()
        if obj is None:
            raise ValueError(f'no {label} "{local}".')
        return obj

    def _reference(self, key, local, external):
        kind = KINDS[key]
        obj = self._find(key, local)
        existing = ExternalReference.objects.filter(source=self.source, kind=kind, local_id=obj.pk).first()
        if existing is not None:
            if existing.external_id == external:
                return 'already'
            raise ValueError(f'"{local}" is already linked to host id "{existing.external_id}".')
        if ExternalReference.objects.filter(source=self.source, kind=kind, external_id=external).exists():
            raise ValueError(f'host id "{external}" is already linked to another record.')
        ExternalReference.objects.create(source=self.source, kind=kind, external_id=external, local_id=obj.pk)
        return 'linked'

    def _animal(self, local, external):
        animal = Animal.objects.filter(animal_id=local).first()
        if animal is None:
            # A re-run of the same CSV: the animal was already renamed to its host id.
            if Animal.objects.filter(animal_id=external, external_source=self.source).exists():
                return 'already'
            raise ValueError(f'no animal "{local}".')
        if animal.external_source:
            if animal.external_source == self.source and animal.animal_id == external:
                return 'already'
            raise ValueError(f'animal "{local}" already belongs to host "{animal.external_source}".')
        if len(external) > 50:
            raise ValueError(f'host id "{external}" is longer than 50 characters.')
        if external != local and Animal.objects.filter(animal_id=external).exists():
            raise ValueError(f'another animal already uses the id "{external}".')
        animal.animal_id = external
        animal.external_source = self.source
        animal.host_synced_at = timezone.now()
        animal.save()
        return 'linked'
