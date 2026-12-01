"""Request payloads for the host-app sync endpoints (validation + OpenAPI docs)."""
import json

from rest_framework import serializers

from ..models import Animal, ProcessingUnitUser, ShopUser

MAX_HOST_DATA_BYTES = 256 * 1024
UNIT_ROLES = [c[0] for c in ProcessingUnitUser.ROLE_CHOICES]
SHOP_ROLES = [c[0] for c in ShopUser.ROLE_CHOICES]


class OrganizationSyncSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=['processing_unit', 'shop'])
    external_id = serializers.CharField(max_length=100)
    name = serializers.CharField(max_length=200)
    description = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    location = serializers.CharField(max_length=200, required=False, allow_blank=True, allow_null=True)
    latitude = serializers.DecimalField(max_digits=9, decimal_places=6, required=False, allow_null=True)
    longitude = serializers.DecimalField(max_digits=9, decimal_places=6, required=False, allow_null=True)
    contact_email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)
    contact_phone = serializers.CharField(max_length=20, required=False, allow_blank=True, allow_null=True)
    license_number = serializers.CharField(
        max_length=100, required=False, allow_blank=True, allow_null=True,
        help_text='Processing units: licence number. Shops: business licence.')
    tax_id = serializers.CharField(max_length=50, required=False, allow_blank=True, allow_null=True,
                                   help_text='Shops only.')
    is_active = serializers.BooleanField(required=False)


class UserSyncSerializer(serializers.Serializer):
    external_id = serializers.CharField(max_length=100)
    username = serializers.CharField(max_length=150, required=False,
                                     help_text='Defaults to "<source>_<external_id>".')
    email = serializers.EmailField(required=False, allow_blank=True)
    first_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    address = serializers.CharField(required=False, allow_blank=True)
    role = serializers.CharField(help_text='Abbatoir | Processor | ShopOwner | Admin (aliases such as '
                                           'processing_unit, shop, farmer are accepted).')
    is_active = serializers.BooleanField(required=False)
    processing_unit_external_id = serializers.CharField(max_length=100, required=False, allow_blank=True,
                                                        help_text='Must already be synced.')
    shop_external_id = serializers.CharField(max_length=100, required=False, allow_blank=True,
                                             help_text='Must already be synced.')
    membership_role = serializers.ChoiceField(
        choices=list(dict.fromkeys(UNIT_ROLES + SHOP_ROLES)), required=False,
        help_text='Role inside the processing unit (' + ', '.join(UNIT_ROLES) + '; default worker) '
                  'or the shop (' + ', '.join(SHOP_ROLES) + '; default owner).')

    def validate(self, attrs):
        role = attrs.get('membership_role')
        if role and attrs.get('processing_unit_external_id') and role not in UNIT_ROLES:
            raise serializers.ValidationError({'membership_role': f'"{role}" is not a processing unit role.'})
        if role and attrs.get('shop_external_id') and role not in SHOP_ROLES:
            raise serializers.ValidationError({'membership_role': f'"{role}" is not a shop role.'})
        return attrs


class AnimalSyncSerializer(serializers.Serializer):
    external_id = serializers.CharField(
        max_length=50, help_text="The host's animal id. Becomes Animal.animal_id everywhere.")
    abbatoir_external_id = serializers.CharField(
        max_length=100, required=False,
        help_text='Host id of the slaughterhouse user that will slaughter the animal. Optional: animals '
                  'can be pushed from birth and assigned later (send it again before slaughter). If '
                  'the user has not been synced yet a placeholder is created and filled in by the '
                  'later users/sync.')
    species = serializers.ChoiceField(choices=[c[0] for c in Animal.SPECIES_CHOICES], required=False)
    gender = serializers.ChoiceField(choices=[c[0] for c in Animal.GENDER_CHOICES], required=False)
    breed = serializers.CharField(max_length=100, required=False, allow_blank=True, allow_null=True)
    animal_name = serializers.CharField(max_length=100, required=False, allow_blank=True, allow_null=True)
    birth_date = serializers.DateField(required=False, allow_null=True)
    age_months = serializers.DecimalField(max_digits=5, decimal_places=2, min_value=0, required=False,
                                          help_text='Only needed when birth_date is unknown.')
    live_weight = serializers.DecimalField(max_digits=5, decimal_places=2, min_value=0, required=False,
                                           allow_null=True)
    health_status = serializers.CharField(max_length=50, required=False, allow_blank=True)
    notes = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    host_data = serializers.DictField(
        required=False,
        help_text='Everything the host knows from before slaughter (farm, parentage, vaccinations, '
                  'movements...). Stored verbatim and printed on the traceability report. Optional '
                  '"events": [{"type","date","description","location"}] are merged into the report timeline.')

    def validate_host_data(self, value):
        if len(json.dumps(value, default=str)) > MAX_HOST_DATA_BYTES:
            raise serializers.ValidationError('host_data is too large (256 KB max).')
        return value


class TokenRequestSerializer(serializers.Serializer):
    external_user_id = serializers.CharField(max_length=100)
