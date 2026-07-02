from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.payments.models import Promotion
from apps.venues.models import Venue


class Command(BaseCommand):
    help = 'Seed test promotions for booking promotion apply flow.'

    def handle(self, *args, **options):
        today = timezone.localdate()
        venues = list(Venue.objects.order_by('id')[:2])

        if not venues:
            self.stdout.write(
                self.style.WARNING(
                    'Chua co venue nao trong database. Khong tao promotion test.'
                )
            )
            return

        first_venue = venues[0]
        second_venue = venues[1] if len(venues) > 1 else None

        active_start = today - timedelta(days=1)
        active_end = today + timedelta(days=30)

        promotion_data = [
            (
                'TEST10',
                {
                    'venue': None,
                    'discount_type': Promotion.DiscountType.PERCENTAGE,
                    'discount_value': Decimal('10'),
                    'max_discount_amount': Decimal('50000'),
                    'min_order_value': Decimal('0'),
                    'start_date': active_start,
                    'end_date': active_end,
                    'quantity': 100,
                    'used_quantity': 0,
                    'is_active': True,
                },
            ),
            (
                'SAVE50K',
                {
                    'venue': first_venue,
                    'discount_type': Promotion.DiscountType.FIXED,
                    'discount_value': Decimal('50000'),
                    'max_discount_amount': None,
                    'min_order_value': Decimal('200000'),
                    'start_date': active_start,
                    'end_date': active_end,
                    'quantity': 50,
                    'used_quantity': 0,
                    'is_active': True,
                },
            ),
            (
                'BIG20',
                {
                    'venue': first_venue,
                    'discount_type': Promotion.DiscountType.PERCENTAGE,
                    'discount_value': Decimal('20'),
                    'max_discount_amount': Decimal('100000'),
                    'min_order_value': Decimal('500000'),
                    'start_date': active_start,
                    'end_date': active_end,
                    'quantity': 20,
                    'used_quantity': 0,
                    'is_active': True,
                },
            ),
            (
                'EXPIRED10',
                {
                    'venue': None,
                    'discount_type': Promotion.DiscountType.PERCENTAGE,
                    'discount_value': Decimal('10'),
                    'max_discount_amount': None,
                    'min_order_value': Decimal('0'),
                    'start_date': today - timedelta(days=30),
                    'end_date': today - timedelta(days=1),
                    'quantity': 100,
                    'used_quantity': 0,
                    'is_active': True,
                },
            ),
            (
                'FUTURE15',
                {
                    'venue': None,
                    'discount_type': Promotion.DiscountType.PERCENTAGE,
                    'discount_value': Decimal('15'),
                    'max_discount_amount': None,
                    'min_order_value': Decimal('0'),
                    'start_date': today + timedelta(days=1),
                    'end_date': today + timedelta(days=31),
                    'quantity': 100,
                    'used_quantity': 0,
                    'is_active': True,
                },
            ),
            (
                'SOLDOUT',
                {
                    'venue': None,
                    'discount_type': Promotion.DiscountType.FIXED,
                    'discount_value': Decimal('30000'),
                    'max_discount_amount': None,
                    'min_order_value': Decimal('0'),
                    'start_date': active_start,
                    'end_date': active_end,
                    'quantity': 1,
                    'used_quantity': 1,
                    'is_active': True,
                },
            ),
        ]

        if second_venue is not None:
            promotion_data.append(
                (
                    'OTHERFIELD',
                    {
                        'venue': second_venue,
                        'discount_type': Promotion.DiscountType.PERCENTAGE,
                        'discount_value': Decimal('10'),
                        'max_discount_amount': None,
                        'min_order_value': Decimal('0'),
                        'start_date': active_start,
                        'end_date': active_end,
                        'quantity': 100,
                        'used_quantity': 0,
                        'is_active': True,
                    },
                )
            )

        saved_promotions = []
        with transaction.atomic():
            for code, defaults in promotion_data:
                promotion, created = Promotion.objects.update_or_create(
                    code=code,
                    defaults=defaults,
                )
                saved_promotions.append((promotion, created))

        self.stdout.write(self.style.SUCCESS('Da tao/cap nhat promotion test:'))
        for promotion, created in saved_promotions:
            action = 'created' if created else 'updated'
            venue_scope = (
                f'venue_id={promotion.venue_id}'
                if promotion.venue_id
                else 'global'
            )
            self.stdout.write(
                f'- {promotion.code} ({action}) - {venue_scope} - '
                f'{promotion.start_date} -> {promotion.end_date}'
            )

        if second_venue is None:
            self.stdout.write(
                self.style.WARNING(
                    'Bo qua OTHERFIELD vi database chua co venue thu hai.'
                )
            )
