import uuid
from datetime import date, time, timedelta
from decimal import Decimal
from pathlib import Path
try:
    import fakeredis
except ModuleNotFoundError:
    import fnmatch

    class _FakeStrictRedis:
        def __init__(self, *args, **kwargs):
            self._values = {}
            self._sets = {}

        def set(self, key, value, nx=False, ex=None):
            if nx and (key in self._values or key in self._sets):
                return False
            self._values[key] = value
            return True

        def keys(self, pattern):
            keys = list(self._values.keys()) + list(self._sets.keys())
            return [key for key in keys if fnmatch.fnmatch(key, pattern)]

        def sadd(self, key, *values):
            current = self._sets.setdefault(key, set())
            before = len(current)
            current.update(values)
            return len(current) - before

        def expire(self, key, seconds):
            return key in self._values or key in self._sets

        def smembers(self, key):
            return set(self._sets.get(key, set()))

        def delete(self, *keys):
            deleted = 0
            for key in keys:
                if key in self._values:
                    del self._values[key]
                    deleted += 1
                if key in self._sets:
                    del self._sets[key]
                    deleted += 1
            return deleted

        def exists(self, key):
            return key in self._values or key in self._sets

        def flushdb(self):
            self._values.clear()
            self._sets.clear()

    class fakeredis:
        FakeStrictRedis = _FakeStrictRedis
from unittest.mock import patch

from django import forms as django_forms
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.db import DatabaseError
from django.http import HttpResponse
from django.shortcuts import resolve_url
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import include, path, reverse
from django.utils import timezone

from apps.accounts.models import OwnerProfile, Role, StaffProfile, UserRole
from apps.payments.models import Payment, Promotion, PromotionVenue
from apps.services.models import BookingService, ServiceItem
from apps.venues.models import Field, FieldPriceRule, FieldType, Sport, Venue, VenueOperatingHour
from .forms import BookingCreateForm, generate_time_block_choices
from .models import Booking, BookingPackage, BookingPromotion, BookingSlot, SlotLock
from .promotions import (
    apply_promotion_to_booking,
    get_booking_subtotal,
    remove_promotion_from_booking,
    validate_promotion_for_booking,
)
from .views import _management_base_queryset
from .services import (
    BOOKING_NO_SLOT_SELECTED_ERROR,
    BOOKING_PRICE_RULE_MISSING_ERROR,
    BOOKING_PAST_SLOT_ERROR,
    BOOKING_UNAVAILABLE_ERROR,
    BOOKING_PAYMENT_TIMEOUT_MINUTES,
    cancel_expired_booking_if_needed,
    cancel_expired_pending_bookings,
    create_booking,
    create_booking_for_slots,
    get_booking_slot_options,
    get_payment_deadline,
    get_time_blocks_for_field_date,
    get_unavailable_time_blocks,
    is_time_range_available,
    generate_time_blocks,
    check_booking_slot_conflict,
    acquire_slot_lock,
    release_slot_lock,
    confirm_booking_from_lock,
    get_redis_client,
)
from .validators import (
    END_TIME_STEP_ERROR,
    END_TIME_AFTER_START_ERROR,
    MAX_BOOKING_DURATION_ERROR,
    START_TIME_STEP_ERROR,
    validate_booking_time_range,
)


def _test_login_view(request):
    return HttpResponse('login')


_ACCOUNT_URLPATTERNS = ([
    path('dang-nhap/', _test_login_view, name='login'),
], 'accounts')

urlpatterns = [
    path('', include(_ACCOUNT_URLPATTERNS, namespace='accounts')),
    path('dang-nhap/', _test_login_view, name='login'),
    path('dat-san/', include('apps.bookings.urls')),
    path('payments/', include('apps.payments.urls')),
    path('services/', include('apps.services.urls')),
]

_SCOPED_TEMPLATE_MAP = {
    'bookings/booking_list.html': (
        '{% load booking_nav %}'
        '{% for message in messages %}{{ message }}{% endfor %}'
        '{% if user|can_manage_owner_bookings %}'
        '<a href="{% url "bookings:owner_booking_list" %}">Owner bookings</a>'
        '{% endif %}'
        '{% if user|can_manage_owner_services %}'
        '<a href="{% url "services:owner_serviceitem_list" %}">Owner services</a>'
        '{% endif %}'
        '{% for booking in bookings %}'
        '{{ booking.pk }} {{ booking.venue.name }} {{ booking.field.name }}'
        '{% endfor %}'
    ),
    'bookings/booking_history.html': (
        '{% for booking in bookings %}'
        '{{ booking.pk }} {{ booking.venue.name }} {{ booking.field.name }}'
        '{% if show_customer_booking_actions %}'
        '<a href="{% url "bookings:booking_detail" booking.pk %}">Chi tiết</a>'
        '{% if booking.can_pay and booking.booking_package.user_id == request.user.id %}'
        '<a href="{% url "payments:booking_checkout" booking.pk %}">Thanh toán</a>'
        '{% endif %}'
        '{% endif %}'
        '{% endfor %}'
    ),
    'bookings/booking_detail.html': (
        '{% for message in messages %}{{ message }}{% endfor %}'
        '{{ booking.pk }} {{ booking.field.name }} {{ booking.status }} '
        '{% for service in booking.services_ordered.all %}'
        '<a href="{% url "services:bookingservice_edit" service.pk %}">Chỉnh sửa</a>'
        '<form action="{% url "services:bookingservice_remove" service.pk %}">'
        '<button>Hủy dịch vụ</button></form>'
        '{{ service.total_price|floatformat:0 }}đ'
        '{% empty %}Chưa có dịch vụ.{% endfor %}'
        'Tiền sân'
        '{% for slot in booking.slots.all %}{{ slot.price|floatformat:0 }}đ{% endfor %}'
        '{{ booking.grand_total|floatformat:0 }}đ'
        '{% if can_pay_booking and booking.booking_package.user_id == request.user.id %}'
        '<a href="{% url "payments:booking_checkout" booking.pk %}">Thanh toán</a>'
        '{% endif %}'
    ),
    'bookings/booking_form.html': (
        '{{ form.as_p }}'
        '<section data-service-section '
        'data-services-url-template="/dat-san/fields/__FIELD_ID__/services/">'
        '<tbody data-service-tbody>'
        '{% for service in form.service_items %}{{ service.name }}{% endfor %}'
        '</tbody></section>'
        '<script src="js/booking-time-blocks.js"></script>'
        '{% for slot in slot_options %}'
        '<button data-time="{{ slot.start_label }}" name="slot" value="{{ slot.value }}" '
        'class="time-block{% if not slot.is_bookable %} is-unavailable{% endif %}"'
        '{% if not slot.is_bookable %} disabled aria-disabled="true"{% endif %}>'
        'Chọn</button>'
        '{% endfor %}'
    ),
    'bookings/staff_booking_list.html': (
        '<div id="owner-booking-table">'
        '{% include "bookings/partials/_booking_management_table.html" %}'
        '</div>'
    ),
    'bookings/owner_booking_list.html': (
        '<select id="owner-venue-filter" data-owner-venue-select '
        'data-fields-url="{% url "bookings:owner_booking_fields" %}">'
        '{% for venue in venues %}<option>{{ venue.name }}</option>{% endfor %}'
        '</select>'
        '<select id="owner-field-filter" data-owner-field-select'
        '{% if not fields %} disabled{% endif %}>'
        '{% if not fields %}Vui lòng chọn cơ sở trước{% endif %}'
        '{% for field in fields %}<option>{{ field.name }}</option>{% endfor %}'
        '</select>'
        '<form data-ajax-form data-refresh-target="#owner-booking-table">'
        '<div id="owner-booking-table">'
        '{% include "bookings/partials/_booking_management_table.html" %}'
        '</div></form>'
        '{% if not owner_profile %}Chưa có hồ sơ chủ sân{% endif %}'
    ),
    'bookings/partials/_booking_detail_content.html': (
        '{{ booking.status }}'
        '{% if can_cancel_booking %}<button>Hủy booking</button>{% endif %}'
        '{% if can_pay_booking and booking.booking_package.user_id == request.user.id %}<a>Thanh toán</a>{% endif %}'
    ),
    'bookings/partials/_booking_management_table.html': (
        '{% for booking in bookings %}'
        '{{ booking.pk }} {{ booking.venue.name }} {{ booking.field.name }}'
        '{% for service in booking.services_ordered.all %}'
        '{{ service.total_price|floatformat:0 }}đ'
        '{% endfor %}'
        '{{ booking.grand_total|floatformat:0 }}đ'
        '{% endfor %}'
    ),
    'services/serviceitem_list.html': (
        '{% for service in service_items %}{{ service.name }}{% endfor %}'
    ),
    'services/owner_serviceitem_list.html': (
        '<div id="owner-service-item-list">'
        '{% include "services/partials/_owner_serviceitem_list.html" %}'
        '</div>'
    ),
    'services/owner_serviceitem_form.html': '{{ form.as_p }}',
    'services/owner_serviceitem_confirm_delete.html': '{{ service_item.name }}',
    'services/bookingservice_form.html': '{{ form.as_p }}',
    'services/partials/_owner_serviceitem_list.html': (
        '{% for item in service_items %}'
        '{{ item.name }} {% if item.is_active %}ACTIVE{% else %}INACTIVE{% endif %}'
        '<form data-ajax-form action="{% url "services:owner_serviceitem_toggle" item.pk %}"></form>'
        '{% endfor %}'
    ),
    'bookings/booking_checkout.html': (
        '{{ booking.pk }} {{ booking.venue.name }} {{ booking.field.name }} '
        '{{ booking.grand_total|floatformat:0 }}đ '
        '{% for slot in booking.slots.all %}'
        '{{ slot.start_time|time:"H:i" }}-{{ slot.end_time|time:"H:i" }} '
        '{% endfor %}'
        '{% if booking.status == "PAID" %}Đã thanh toán{% endif %}'
        '{% if payment_expired %}Booking đã bị huỷ do quá hạn thanh toán'
        '{% elif booking.status == "CANCELLED" %}Đã huỷ{% endif %}'
        '{% if can_pay_booking %}'
        '<form method="post" action="{% url "payments:booking_checkout" booking.pk %}" data-payment-action>'
        '<input type="hidden" name="action" value="wallet_pay">'
        '<button>Thanh toán bằng ví</button></form>'
        '<strong data-booking-countdown '
        'data-countdown-deadline="{{ effective_payment_deadline|date:"c" }}">Còn --:--</strong>'
        '{% endif %}'
        '{% if can_cancel_booking %}'
        '<form method="post" action="{% url "bookings:booking_cancel" booking.pk %}">'
        '<button>Huỷ booking</button></form>'
        '{% endif %}'
    ),
    'payments/booking_checkout.html': (
        '{{ booking.pk }} {{ booking.venue.name }} {{ booking.field.name }} '
        '{{ booking.grand_total|floatformat:0 }}đ {{ wallet_balance|floatformat:0 }}đ '
        '{% for slot in booking.slots.all %}'
        '{{ slot.start_time|time:"H:i" }}-{{ slot.end_time|time:"H:i" }} '
        '{% endfor %}'
        '{% for message in messages %}{{ message }}{% endfor %}'
        '{% if booking.status == "PAID" %}Đã thanh toán{% endif %}'
        '{% if payment_expired %}Booking đã bị huỷ do quá hạn thanh toán'
        '{% elif booking.status == "CANCELLED" %}Đã huỷ{% endif %}'
        '{% if can_pay_booking %}'
        '<form method="post" action="{% url "payments:booking_checkout" booking.pk %}" data-payment-action>'
        '<input type="hidden" name="action" value="wallet_pay">'
        '<button{% if not has_sufficient_balance %} disabled aria-disabled="true"{% endif %}>'
        'Thanh toán bằng ví</button></form>'
        '<strong data-booking-countdown '
        'data-countdown-deadline="{{ effective_payment_deadline|date:"c" }}">Còn --:--</strong>'
        '{% if not has_sufficient_balance %}Số dư ví không đủ{% endif %}'
        '{% endif %}'
    ),
}

_SCOPED_TEST_TEMPLATES = [{
    'BACKEND': 'django.template.backends.django.DjangoTemplates',
    'DIRS': [],
    'APP_DIRS': False,
    'OPTIONS': {
        'context_processors': [
            'django.template.context_processors.debug',
            'django.template.context_processors.request',
            'django.contrib.auth.context_processors.auth',
            'django.contrib.messages.context_processors.messages',
        ],
        'loaders': [
            ('django.template.loaders.locmem.Loader', _SCOPED_TEMPLATE_MAP),
        ],
    },
}]


@override_settings(ROOT_URLCONF=__name__, TEMPLATES=_SCOPED_TEST_TEMPLATES)
class ScopedBookingTestCase(TestCase):
    pass


def _login_redirect_url(url):
    return f'{resolve_url(settings.LOGIN_URL)}?next={url}'


def future_date(days=30):
    return timezone.localdate() + timedelta(days=days)


def optional_model_count(app_label, model_name):
    try:
        model = apps.get_model(app_label, model_name)
    except LookupError:
        return 0
    try:
        return model.objects.count()
    except DatabaseError:
        return 0


class BookingTimeRangeValidationTests(SimpleTestCase):
    def test_valid_time_ranges(self):
        valid_ranges = [
            (time(5, 30), time(6, 0)),
            (time(6, 0), time(7, 30)),
            (time(5, 30), time(9, 30)),
            (time(8, 0), time(9, 0)),
            (time(8, 30), time(10, 0)),
            (time(8, 0), time(12, 0)),
        ]

        for start_time, end_time in valid_ranges:
            with self.subTest(start_time=start_time, end_time=end_time):
                validate_booking_time_range(start_time, end_time)

    def test_invalid_time_ranges(self):
        invalid_ranges = [
            (time(6, 15), time(7, 0), 'start_time', START_TIME_STEP_ERROR),
            (time(6, 0), time(6, 15), 'end_time', END_TIME_STEP_ERROR),
            (time(6, 0), time(6, 0), 'end_time', END_TIME_AFTER_START_ERROR),
            (time(7, 0), time(6, 30), 'end_time', END_TIME_AFTER_START_ERROR),
            (time(5, 30), time(10, 0), 'end_time', MAX_BOOKING_DURATION_ERROR),
            (time(8, 15), time(9, 0), 'start_time', START_TIME_STEP_ERROR),
            (time(9, 0), time(9, 0), 'end_time', END_TIME_AFTER_START_ERROR),
            (time(10, 0), time(9, 0), 'end_time', END_TIME_AFTER_START_ERROR),
            (time(8, 0), time(12, 30), 'end_time', MAX_BOOKING_DURATION_ERROR),
        ]

        for start_time, end_time, field, message in invalid_ranges:
            with self.subTest(start_time=start_time, end_time=end_time):
                with self.assertRaises(ValidationError) as exc:
                    validate_booking_time_range(start_time, end_time)
                self.assertIn(field, exc.exception.message_dict)
                self.assertIn(message, exc.exception.message_dict[field])

    def test_generate_time_block_choices_uses_24_hour_blocks(self):
        choices = generate_time_block_choices()
        choice_values = [value for value, label in choices]
        choice_labels = [label for value, label in choices]

        self.assertIn('05:30', choice_values)
        self.assertIn('06:00', choice_values)
        self.assertIn('06:30', choice_values)
        self.assertIn('07:00', choice_values)
        self.assertNotIn('AM', ' '.join(choice_labels))
        self.assertNotIn('PM', ' '.join(choice_labels))

        choice_minutes = [
            int(value.split(':')[0]) * 60 + int(value.split(':')[1])
            for value in choice_values
        ]
        intervals = [
            current - previous
            for previous, current in zip(choice_minutes, choice_minutes[1:])
        ]
        self.assertTrue(all(interval == 30 for interval in intervals))

    def test_booking_create_form_uses_hidden_widgets_for_time_fields(self):
        start_widget = BookingCreateForm.base_fields['start_time'].widget
        end_widget = BookingCreateForm.base_fields['end_time'].widget

        self.assertIsInstance(start_widget, django_forms.HiddenInput)
        self.assertIsInstance(end_widget, django_forms.HiddenInput)


class BookingAuthTests(ScopedBookingTestCase):
    def setUp(self):
        self.redis_client = fakeredis.FakeStrictRedis(decode_responses=True)
        self.redis_patcher = patch('apps.bookings.services.get_redis_client', return_value=self.redis_client)
        self.redis_patcher.start()
        self.addCleanup(self.redis_patcher.stop)
        self.addCleanup(self.redis_client.flushdb)
        self.redis_client.flushdb()

        User = get_user_model()
        self.customer = User.objects.create_user(
            username='customer-auth',
            email='customer-auth@example.com',
            password='password',
        )
        self.other_customer = User.objects.create_user(
            username='other-customer-auth',
            email='other-customer-auth@example.com',
            password='password',
        )
        self.owner_user = User.objects.create_user(
            username='owner-auth',
            email='owner-auth@example.com',
            password='password',
        )
        self.owner_profile = OwnerProfile.objects.create(
            user=self.owner_user,
            business_name='Auth Owner Business',
        )
        self.sport = Sport.objects.create(name='Tennis', slug='tennis')
        self.field_type = FieldType.objects.create(
            sport=self.sport,
            name='Outdoor',
            slug='tennis-outdoor',
            player_count=2,
        )
        self.venue = Venue.objects.create(
            owner=self.owner_profile,
            name='Auth Venue',
            address='456 Test Street',
        )
        self.field = Field.objects.create(
            venue=self.venue,
            field_type=self.field_type,
            name='Court 1',
        )
        self.other_venue = Venue.objects.create(
            owner=self.owner_profile,
            name='Private Other Venue',
            address='789 Other Street',
        )
        self.other_field = Field.objects.create(
            venue=self.other_venue,
            field_type=self.field_type,
            name='Private Other Court',
        )
        self.booking = create_booking(
            user=self.customer,
            field=self.field,
            booking_date=future_date(31),
            start_time=time(8, 0),
            end_time=time(9, 0),
            price=Decimal('100000.00'),
        )
        other_package = BookingPackage.objects.create(
            user=self.other_customer,
            package_type=BookingPackage.SINGLE,
            start_date=future_date(32),
        )
        self.other_booking = Booking.objects.create(
            booking_package=other_package,
            venue=self.other_venue,
            field=self.other_field,
            booking_date=future_date(32),
            status=Booking.PENDING,
            booking_channel=Booking.WEB,
            total_amount=Decimal('200000.00'),
        )
        BookingSlot.objects.create(
            booking=self.other_booking,
            start_time=time(10, 0),
            end_time=time(11, 0),
            price=Decimal('200000.00'),
        )

    def _make_customer_booking(
        self,
        status,
        booking_date=None,
        start_time=time(12, 0),
        end_time=time(13, 0),
        amount=Decimal('150000.00'),
    ):
        booking_date = booking_date or future_date(34)
        package = BookingPackage.objects.create(
            user=self.customer,
            package_type=BookingPackage.SINGLE,
            start_date=booking_date,
        )
        booking = Booking.objects.create(
            booking_package=package,
            venue=self.venue,
            field=self.field,
            booking_date=booking_date,
            status=status,
            booking_channel=Booking.WEB,
            total_amount=amount,
        )
        BookingSlot.objects.create(
            booking=booking,
            start_time=start_time,
            end_time=end_time,
            price=amount,
        )
        return booking

    def assert_login_required(self, url):
        response = self.client.get(url)
        self.assertRedirects(response, _login_redirect_url(url))

    def test_anonymous_user_is_redirected_from_booking_pages(self):
        urls = [
            reverse('bookings:booking_list'),
            reverse('bookings:booking_history'),
            reverse('bookings:booking_create'),
            reverse('bookings:booking_availability'),
            reverse('bookings:booking_detail', kwargs={'pk': uuid.uuid4()}),
        ]

        for url in urls:
            with self.subTest(url=url):
                self.assert_login_required(url)

    def test_authenticated_user_can_access_booking_pages(self):
        self.client.force_login(self.customer)
        urls = [
            reverse('bookings:booking_list'),
            reverse('bookings:booking_history'),
            reverse('bookings:booking_create'),
            reverse('bookings:booking_detail', kwargs={'pk': self.booking.pk}),
        ]

        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)

    def test_customer_cannot_access_other_customers_booking_detail(self):
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_detail', kwargs={'pk': self.other_booking.pk}))

        self.assertEqual(response.status_code, 404)
        self.assertNotContains(response, 'Private Other Venue', status_code=404)
        self.assertNotContains(response, str(self.other_booking.pk), status_code=404)

    def test_customer_history_shows_detail_link_for_own_booking(self):
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_history'))

        detail_url = reverse('bookings:booking_detail', kwargs={'pk': self.booking.pk})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{detail_url}"')
        self.assertContains(response, 'Chi tiết')
        self.assertNotContains(response, str(self.other_booking.pk))

    def test_customer_history_shows_payment_link_for_pending_booking(self):
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_history'))

        payment_url = reverse('payments:booking_checkout', kwargs={'booking_pk': self.booking.pk})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{payment_url}"')
        self.assertContains(response, 'Thanh toán')

    def test_customer_history_hides_payment_link_for_paid_and_cancelled_bookings(self):
        paid_booking = self._make_customer_booking(
            Booking.PAID,
            booking_date=future_date(35),
            start_time=time(13, 0),
            end_time=time(14, 0),
            amount=Decimal('160000.00'),
        )
        cancelled_booking = self._make_customer_booking(
            Booking.CANCELLED,
            booking_date=future_date(36),
            start_time=time(14, 0),
            end_time=time(15, 0),
            amount=Decimal('170000.00'),
        )
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_history'))

        paid_payment_url = reverse('payments:booking_checkout', kwargs={'booking_pk': paid_booking.pk})
        cancelled_payment_url = reverse('payments:booking_checkout', kwargs={'booking_pk': cancelled_booking.pk})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, str(paid_booking.pk))
        self.assertContains(response, str(cancelled_booking.pk))
        self.assertNotContains(response, f'href="{paid_payment_url}"')
        self.assertNotContains(response, f'href="{cancelled_payment_url}"')

    def test_customer_history_hides_payment_link_after_payment_deadline(self):
        expired_booking = self._make_customer_booking(
            Booking.PENDING,
            booking_date=future_date(37),
            start_time=time(15, 0),
            end_time=time(16, 0),
            amount=Decimal('180000.00'),
        )
        expired_booking.payment_deadline = timezone.now() - timedelta(minutes=1)
        expired_booking.save(update_fields=['payment_deadline', 'updated_at'])
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_history'))

        expired_payment_url = reverse('payments:booking_checkout', kwargs={'booking_pk': expired_booking.pk})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, str(expired_booking.pk))
        self.assertNotContains(response, f'href="{expired_payment_url}"')

    def test_customer_booking_list_only_shows_own_bookings(self):
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_list'))

        self.assertEqual(response.status_code, 200)
        bookings = list(response.context['bookings'])
        self.assertIn(self.booking, bookings)
        self.assertNotIn(self.other_booking, bookings)
        self.assertContains(response, 'Auth Venue')
        self.assertNotContains(response, 'Private Other Venue')
        self.assertNotContains(response, 'Private Other Court')

    def test_other_customer_booking_list_only_shows_own_bookings(self):
        self.client.force_login(self.other_customer)

        response = self.client.get(reverse('bookings:booking_list'))

        self.assertEqual(response.status_code, 200)
        bookings = list(response.context['bookings'])
        self.assertIn(self.other_booking, bookings)
        self.assertNotIn(self.booking, bookings)
        self.assertContains(response, 'Private Other Venue')
        self.assertNotContains(response, 'Auth Venue')

    def test_customer_cannot_cancel_other_customers_booking(self):
        self.client.force_login(self.customer)

        response = self.client.post(reverse('bookings:booking_cancel', kwargs={'pk': self.other_booking.pk}))

        self.assertEqual(response.status_code, 403)
        self.other_booking.refresh_from_db()
        self.assertEqual(self.other_booking.status, Booking.PENDING)

    def test_logged_out_user_is_redirected_to_login(self):
        self.client.force_login(self.customer)
        self.client.logout()
        response = self.client.get(reverse('bookings:booking_list'))
        self.assertRedirects(response, _login_redirect_url(reverse('bookings:booking_list')))

    def test_anonymous_post_booking_redirects_to_login_with_next(self):
        url = reverse('bookings:booking_create')

        response = self.client.post(url, {
            'field': self.field.pk,
            'booking_date': future_date(33).isoformat(),
            'slot': '09:00|09:30',
            'note': '',
        })

        self.assertRedirects(response, _login_redirect_url(url))


class CancelBookingStatusTests(ScopedBookingTestCase):
    def setUp(self):
        User = get_user_model()
        self.customer = User.objects.create_user(
            username='cancel-customer',
            email='cancel-customer@example.com',
            password='password',
        )
        self.owner_user = User.objects.create_user(
            username='cancel-owner',
            email='cancel-owner@example.com',
            password='password',
        )
        self.owner_profile = OwnerProfile.objects.create(
            user=self.owner_user,
            business_name='Cancel Owner Business',
        )
        self.sport = Sport.objects.create(name='Cancel Tennis', slug='cancel-tennis')
        self.field_type = FieldType.objects.create(
            sport=self.sport,
            name='Cancel Outdoor',
            slug='cancel-tennis-outdoor',
            player_count=2,
        )
        self.venue = Venue.objects.create(
            owner=self.owner_profile,
            name='Cancel Venue',
            address='1 Cancel Street',
        )
        self.field = Field.objects.create(
            venue=self.venue,
            field_type=self.field_type,
            name='Cancel Court 1',
        )
        self.booking_date = date(2026, 6, 12)

    def _make_booking(self, status):
        package = BookingPackage.objects.create(
            user=self.customer,
            package_type=BookingPackage.SINGLE,
            start_date=self.booking_date,
        )
        booking = Booking.objects.create(
            booking_package=package,
            venue=self.venue,
            field=self.field,
            booking_date=self.booking_date,
            status=status,
            booking_channel=Booking.WEB,
            total_amount=Decimal('100000.00'),
        )
        BookingSlot.objects.create(
            booking=booking,
            start_time=time(9, 0),
            end_time=time(10, 0),
            price=Decimal('100000.00'),
        )
        return booking

    def _cancel_url(self, booking):
        return reverse('bookings:booking_cancel', kwargs={'pk': booking.pk})

    def _detail_url(self, booking):
        return reverse('bookings:booking_detail', kwargs={'pk': booking.pk})

    def test_pending_booking_can_cancel(self):
        booking = self._make_booking(Booking.PENDING)
        self.client.force_login(self.customer)

        response = self.client.post(self._cancel_url(booking))

        self.assertRedirects(response, self._detail_url(booking))
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.CANCELLED)

    def test_pending_booking_ajax_cancel_returns_updated_detail_partial(self):
        booking = self._make_booking(Booking.PENDING)
        self.client.force_login(self.customer)

        response = self.client.post(
            self._cancel_url(booking),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['ok'])
        self.assertIn('html', payload)
        self.assertIn(Booking.CANCELLED, payload['html'])
        self.assertNotIn('Hủy booking</button>', payload['html'])
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.CANCELLED)

    def test_paid_booking_ajax_cancel_returns_error_without_redirect(self):
        booking = self._make_booking(Booking.PAID)
        self.client.force_login(self.customer)

        response = self.client.post(
            self._cancel_url(booking),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()['ok'])
        self.assertIn('Booking đã thanh toán', response.json()['message'])
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.PAID)

    def test_waiting_booking_can_cancel(self):
        booking = self._make_booking(Booking.WAITING)
        self.client.force_login(self.customer)

        response = self.client.post(self._cancel_url(booking))

        self.assertRedirects(response, self._detail_url(booking))
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.CANCELLED)

    def test_cancelled_booking_cannot_cancel_again(self):
        booking = self._make_booking(Booking.CANCELLED)
        self.client.force_login(self.customer)

        response = self.client.post(self._cancel_url(booking), follow=True)

        self.assertEqual(response.redirect_chain[-1][0], self._detail_url(booking))
        self.assertContains(response, 'Booking đã hủy, không thể hủy lại.')
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.CANCELLED)

    def test_paid_booking_cannot_cancel(self):
        booking = self._make_booking(Booking.PAID)
        self.client.force_login(self.customer)

        response = self.client.post(self._cancel_url(booking), follow=True)

        self.assertEqual(response.redirect_chain[-1][0], self._detail_url(booking))
        self.assertContains(response, 'Booking đã thanh toán, không thể hủy.')
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.PAID)


class BookingServiceTests(ScopedBookingTestCase):
    def setUp(self):
        User = get_user_model()
        self.customer = User.objects.create_user(
            username='customer',
            email='customer@example.com',
            password='password',
        )
        self.owner_user = User.objects.create_user(
            username='owner',
            email='owner@example.com',
            password='password',
        )
        self.owner_profile = OwnerProfile.objects.create(
            user=self.owner_user,
            business_name='Owner Business',
        )
        self.sport = Sport.objects.create(name='Football', slug='football')
        self.field_type = FieldType.objects.create(
            sport=self.sport,
            name='5 a side',
            slug='football-5',
            player_count=10,
        )
        self.venue = Venue.objects.create(
            owner=self.owner_profile,
            name='Main Venue',
            address='123 Test Street',
        )
        self.field = Field.objects.create(
            venue=self.venue,
            field_type=self.field_type,
            name='Field 1',
        )
        self.price_rule = FieldPriceRule.objects.create(
            field=self.field,
            start_time=time(5, 30),
            end_time=time(23, 30),
            price_per_hour=Decimal('100000.00'),
        )
        self.booking_date = future_date(30)

        self.redis_client = fakeredis.FakeStrictRedis(decode_responses=True)
        self.redis_patcher = patch('apps.bookings.services.get_redis_client', return_value=self.redis_client)
        self.redis_patcher.start()
        self.redis_client.flushdb()

    def tearDown(self):
        self.redis_client.flushdb()
        self.redis_patcher.stop()

    def test_create_booking_success(self):
        booking = create_booking(
            user=self.customer,
            field=self.field,
            booking_date=self.booking_date,
            start_time=time(9, 0),
            end_time=time(10, 0),
            price=Decimal('100000.00'),
        )

        self.assertEqual(booking.status, Booking.PENDING)
        self.assertEqual(booking.venue, self.venue)
        self.assertEqual(BookingSlot.objects.filter(booking=booking).count(), 1)

    def test_time_blocks_for_field_date_uses_one_hour_operating_blocks(self):
        VenueOperatingHour.objects.create(
            venue=self.venue,
            weekday=self.booking_date.weekday(),
            open_time=time(6, 0),
            close_time=time(9, 0),
        )

        time_blocks = get_time_blocks_for_field_date(self.field, self.booking_date)
        slot_options = get_booking_slot_options(self.field, self.booking_date, time_blocks)

        self.assertEqual(time_blocks, ['06:00', '07:00', '08:00', '09:00'])
        self.assertEqual(
            [(slot['start_label'], slot['end_label']) for slot in slot_options],
            [('06:00', '07:00'), ('07:00', '08:00'), ('08:00', '09:00')],
        )

    def test_create_booking_for_slots_creates_multiple_slots(self):
        booking = create_booking_for_slots(
            user=self.customer,
            field=self.field,
            booking_date=self.booking_date,
            slot_ranges=[
                (time(9, 0), time(10, 0)),
                (time(10, 0), time(11, 0)),
            ],
            note='Multi slot',
        )

        slots = list(booking.slots.order_by('start_time'))
        self.assertEqual(booking.status, Booking.PENDING)
        self.assertEqual(len(slots), 2)
        self.assertEqual(slots[0].start_time, time(9, 0))
        self.assertEqual(slots[1].start_time, time(10, 0))
        self.assertEqual(booking.total_amount, Decimal('200000.00'))
        self.assertIsNotNone(booking.payment_deadline)

    def test_create_booking_for_slots_rolls_back_when_one_slot_conflicts(self):
        create_booking(
            user=self.customer,
            field=self.field,
            booking_date=self.booking_date,
            start_time=time(10, 0),
            end_time=time(11, 0),
            price=Decimal('100000.00'),
        )

        with self.assertRaises(ValidationError):
            create_booking_for_slots(
                user=self.customer,
                field=self.field,
                booking_date=self.booking_date,
                slot_ranges=[
                    (time(9, 0), time(10, 0)),
                    (time(10, 0), time(11, 0)),
                ],
            )

        self.assertEqual(Booking.objects.filter(field=self.field, booking_date=self.booking_date).count(), 1)
        self.assertEqual(BookingSlot.objects.filter(booking__field=self.field).count(), 1)

    def test_prevent_overlapping_booking(self):
        create_booking(
            user=self.customer,
            field=self.field,
            booking_date=self.booking_date,
            start_time=time(9, 0),
            end_time=time(10, 0),
            price=Decimal('100000.00'),
        )

        with self.assertRaises(ValidationError):
            create_booking(
                user=self.customer,
                field=self.field,
                booking_date=self.booking_date,
                start_time=time(9, 30),
                end_time=time(10, 30),
                price=Decimal('100000.00'),
            )

    def test_invalid_time_range(self):
        with self.assertRaises(ValidationError):
            create_booking(
                user=self.customer,
                field=self.field,
                booking_date=self.booking_date,
                start_time=time(10, 0),
                end_time=time(10, 0),
                price=Decimal('100000.00'),
            )

    def test_existing_booking_marks_block_unavailable(self):
        create_booking(
            user=self.customer,
            field=self.field,
            booking_date=self.booking_date,
            start_time=time(7, 0),
            end_time=time(7, 30),
            price=Decimal('100000.00'),
        )

        unavailable_blocks = get_unavailable_time_blocks(
            self.field,
            self.booking_date,
            ['06:30', '07:30', '08:30'],
        )

        self.assertIn('06:30', unavailable_blocks)
        self.assertNotIn('07:30', unavailable_blocks)
        self.assertNotIn('08:30', unavailable_blocks)

    def test_one_hour_block_unavailable_when_half_hour_lock_overlaps(self):
        SlotLock.objects.create(
            field=self.field,
            booking_date=self.booking_date,
            start_time=time(8, 30),
            end_time=time(9, 0),
            user=self.customer,
            created_by=self.customer,
            lock_session_id='test-lock',
            expires_at=timezone.now() + timedelta(minutes=10),
        )

        unavailable_blocks = get_unavailable_time_blocks(
            self.field,
            self.booking_date,
            ['08:00', '09:00'],
        )

        self.assertIn('08:00', unavailable_blocks)
        self.assertNotIn('09:00', unavailable_blocks)

    def test_cancelled_booking_does_not_block_availability(self):
        booking = create_booking(
            user=self.customer,
            field=self.field,
            booking_date=self.booking_date,
            start_time=time(7, 0),
            end_time=time(7, 30),
            price=Decimal('100000.00'),
        )
        booking.status = Booking.CANCELLED
        booking.save(update_fields=['status', 'updated_at'])

        unavailable_blocks = get_unavailable_time_blocks(
            self.field,
            self.booking_date,
            ['07:00'],
        )

        self.assertNotIn('07:00', unavailable_blocks)

    def test_booking_form_rejects_unavailable_range(self):
        create_booking(
            user=self.customer,
            field=self.field,
            booking_date=self.booking_date,
            start_time=time(7, 0),
            end_time=time(7, 30),
            price=Decimal('100000.00'),
        )

        form = BookingCreateForm(data={
            'field': self.field.pk,
            'booking_date': self.booking_date.isoformat(),
            'start_time': '06:00',
            'end_time': '08:00',
            'note': '',
        })

        self.assertFalse(form.is_valid())
        self.assertIn(BOOKING_UNAVAILABLE_ERROR, form.non_field_errors())

    def test_booking_form_rejects_past_slot(self):
        past_date = timezone.localdate() - timedelta(days=1)

        form = BookingCreateForm(data={
            'field': self.field.pk,
            'booking_date': past_date.isoformat(),
            'start_time': '10:00',
            'end_time': '10:30',
            'note': '',
        })

        self.assertFalse(form.is_valid())
        self.assertIn(BOOKING_PAST_SLOT_ERROR, form.non_field_errors())

    def test_booking_create_template_marks_unavailable_blocks(self):
        create_booking(
            user=self.customer,
            field=self.field,
            booking_date=self.booking_date,
            start_time=time(7, 0),
            end_time=time(7, 30),
            price=Decimal('100000.00'),
        )
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_create'), {
            'field': self.field.pk,
            'booking_date': self.booking_date.isoformat(),
        })

        self.assertContains(response, 'data-time="06:30"')
        self.assertContains(response, 'class="time-block is-unavailable"')
        self.assertContains(response, 'disabled aria-disabled="true"')

    def test_availability_endpoint_returns_unavailable_blocks(self):
        create_booking(
            user=self.customer,
            field=self.field,
            booking_date=self.booking_date,
            start_time=time(7, 0),
            end_time=time(7, 30),
            price=Decimal('100000.00'),
        )
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_availability'), {
            'field_id': self.field.pk,
            'booking_date': self.booking_date.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIn('06:30', payload['unavailable_blocks'])
        self.assertNotIn('07:30', payload['unavailable_blocks'])
        self.assertIn('05:30', payload['time_blocks'])

    def test_create_booking_without_services_still_works(self):
        self.client.force_login(self.customer)

        response = self.client.post(reverse('bookings:booking_create'), {
            'field': self.field.pk,
            'booking_date': self.booking_date.isoformat(),
            'start_time': '10:00',
            'end_time': '11:00',
            'note': '',
        })

        booking = Booking.objects.get(field=self.field, booking_date=self.booking_date)
        self.assertRedirects(response, reverse('bookings:booking_detail', kwargs={'pk': booking.pk}))
        self.assertEqual(booking.total_amount, Decimal('100000.00'))
        self.assertFalse(BookingService.objects.filter(booking=booking).exists())

    def test_slot_button_post_creates_booking_for_current_user(self):
        self.client.force_login(self.customer)

        response = self.client.post(reverse('bookings:booking_create'), {
            'field': self.field.pk,
            'booking_date': self.booking_date.isoformat(),
            'start_time': '',
            'end_time': '',
            'slot': '10:00|11:00',
            'note': '',
        })

        booking = Booking.objects.get(field=self.field, booking_date=self.booking_date)
        slot = booking.slots.get()
        self.assertRedirects(response, reverse('bookings:booking_detail', kwargs={'pk': booking.pk}))
        self.assertEqual(booking.booking_package.user, self.customer)
        self.assertEqual(slot.start_time, time(10, 0))
        self.assertEqual(slot.end_time, time(11, 0))
        self.assertEqual(slot.price, Decimal('100000.00'))
        self.assertEqual(booking.total_amount, Decimal('100000.00'))

    def test_post_booking_with_matching_venue_and_field_creates_booking(self):
        self.client.force_login(self.customer)

        response = self.client.post(reverse('bookings:booking_create'), {
            'venue': self.venue.pk,
            'field': self.field.pk,
            'booking_date': self.booking_date.isoformat(),
            'slot': '10:00|11:00',
            'note': '',
        })

        booking = Booking.objects.get(field=self.field, booking_date=self.booking_date)
        self.assertRedirects(response, reverse('bookings:booking_detail', kwargs={'pk': booking.pk}))
        self.assertEqual(booking.venue, self.venue)
        self.assertEqual(booking.slots.count(), 1)

    def test_post_booking_rejects_field_outside_selected_venue(self):
        other_venue = Venue.objects.create(
            owner=self.owner_profile,
            name='Foreign Venue',
            address='9 Foreign Street',
            status='ACTIVE',
        )
        other_field = Field.objects.create(
            venue=other_venue,
            field_type=self.field_type,
            name='Foreign Field',
            status='ACTIVE',
        )
        FieldPriceRule.objects.create(
            field=other_field,
            start_time=time(5, 30),
            end_time=time(23, 30),
            price_per_hour=Decimal('100000.00'),
        )
        self.client.force_login(self.customer)

        response = self.client.post(reverse('bookings:booking_create'), {
            'venue': self.venue.pk,
            'field': other_field.pk,
            'booking_date': self.booking_date.isoformat(),
            'slot': '10:00|11:00',
            'note': '',
        })

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Booking.objects.filter(field=other_field, booking_date=self.booking_date).exists())
        self.assertFalse(Booking.objects.filter(field=self.field, booking_date=self.booking_date).exists())
        self.assertTrue(response.context['form'].errors.get('field'))
        self.assertIn(
            BookingCreateForm.FIELD_VENUE_MISMATCH_MESSAGE,
            response.context['form'].errors['field'],
        )

    def test_ajax_submit_without_selected_slots_returns_error(self):
        self.client.force_login(self.customer)

        response = self.client.post(
            reverse('bookings:booking_create'),
            {
                'field': self.field.pk,
                'booking_date': self.booking_date.isoformat(),
                'start_time': '',
                'end_time': '',
                'note': '',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_ACCEPT='application/json',
        )

        self.assertEqual(response.status_code, 400)
        payload = response.json()
        self.assertEqual(payload['error'], 'FORM_INVALID')
        self.assertIn(BOOKING_NO_SLOT_SELECTED_ERROR, str(payload['errors']))
        self.assertFalse(Booking.objects.filter(field=self.field, booking_date=self.booking_date).exists())

    def test_ajax_submit_multiple_selected_slots_returns_countdown_payload(self):
        self.client.force_login(self.customer)

        response = self.client.post(
            reverse('bookings:booking_create'),
            {
                'field': self.field.pk,
                'booking_date': self.booking_date.isoformat(),
                'slots': ['09:00|10:00', '10:00|11:00'],
                'note': 'AJAX multi',
            },
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_ACCEPT='application/json',
        )

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        booking = Booking.objects.get(pk=payload['booking_id'])
        self.assertEqual(booking.slots.count(), 2)
        self.assertEqual(booking.total_amount, Decimal('200000.00'))
        self.assertIn('payment_deadline', payload)
        self.assertIn('status_url', payload)
        self.assertEqual(len(payload['slots']), 2)
        # After creating a booking the booking screen sends the user straight to
        # the booking detail page (no checkout/payment hand-off on this screen).
        self.assertEqual(
            payload['redirect_url'],
            reverse('bookings:booking_detail', kwargs={'pk': booking.pk}),
        )

    def test_create_booking_creates_selected_services(self):
        service_item = ServiceItem.objects.create(
            venue=self.venue,
            name='Nước suối',
            category=ServiceItem.DRINK,
            price=Decimal('10000.00'),
            stock=10,
        )
        self.client.force_login(self.customer)

        response = self.client.post(reverse('bookings:booking_create'), {
            'field': self.field.pk,
            'booking_date': self.booking_date.isoformat(),
            'start_time': '10:00',
            'end_time': '11:00',
            'note': '',
            f'service_quantity_{service_item.pk}': '2',
        })

        booking = Booking.objects.get(field=self.field, booking_date=self.booking_date)
        service_item.refresh_from_db()
        self.assertRedirects(response, reverse('bookings:booking_detail', kwargs={'pk': booking.pk}))
        booking_service = BookingService.objects.get(booking=booking, service_item=service_item)
        self.assertEqual(booking_service.quantity, 2)
        self.assertEqual(booking_service.unit_price, Decimal('10000.00'))
        self.assertEqual(booking.total_amount, Decimal('120000.00'))
        self.assertEqual(service_item.stock, 8)

    def test_booking_detail_shows_empty_service_state_without_services(self):
        booking = create_booking(
            user=self.customer,
            field=self.field,
            booking_date=self.booking_date,
            start_time=time(10, 0),
            end_time=time(11, 0),
            price=Decimal('100000.00'),
        )
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_detail', kwargs={'pk': booking.pk}))

        self.assertContains(response, 'Chưa có dịch vụ.')
        self.assertContains(response, 'Tiền sân')
        self.assertContains(response, '100000đ')

    # --- New Tests for Redis Slot Locking ---

    def test_generate_time_blocks(self):
        blocks = generate_time_blocks(time(6, 0), time(8, 0))
        self.assertEqual(blocks, ["06:00", "06:30", "07:00", "07:30"])

    def test_check_booking_slot_conflict(self):
        create_booking(
            user=self.customer,
            field=self.field,
            booking_date=self.booking_date,
            start_time=time(6, 0),
            end_time=time(8, 0),
            price=Decimal('100000.00'),
        )
        
        # 06:00-08:00 conflicts with 07:30-09:00
        self.assertTrue(check_booking_slot_conflict(self.field, self.booking_date, time(7, 30), time(9, 0)))
        # 06:00-08:00 does NOT conflict with 08:00-09:00
        self.assertFalse(check_booking_slot_conflict(self.field, self.booking_date, time(8, 0), time(9, 0)))
        # 06:00-08:00 conflicts with 05:30-06:30
        self.assertTrue(check_booking_slot_conflict(self.field, self.booking_date, time(5, 30), time(6, 30)))
        # 06:00-08:00 conflicts with 06:00-08:00
        self.assertTrue(check_booking_slot_conflict(self.field, self.booking_date, time(6, 0), time(8, 0)))

    def test_acquire_slot_lock_success(self):
        session_id, expires_at = acquire_slot_lock(self.customer, self.field, self.booking_date, time(6, 0), time(8, 0))
        self.assertIsNotNone(session_id)
        
        # Verify redis keys exist
        keys = self.redis_client.keys(f"booking_lock:field:{self.field.pk}:date:{self.booking_date.isoformat()}:block:*")
        self.assertEqual(len(keys), 4)

    def test_acquire_slot_lock_conflict(self):
        acquire_slot_lock(self.customer, self.field, self.booking_date, time(6, 0), time(8, 0))
        
        # Second user tries to lock overlapping time
        with self.assertRaises(ValidationError):
            acquire_slot_lock(self.customer, self.field, self.booking_date, time(7, 30), time(9, 0))

    def test_acquire_slot_lock_non_overlapping_success(self):
        acquire_slot_lock(self.customer, self.field, self.booking_date, time(6, 0), time(8, 0))
        
        # Second user tries to lock non-overlapping time
        session_id, _ = acquire_slot_lock(self.customer, self.field, self.booking_date, time(8, 0), time(9, 0))
        self.assertIsNotNone(session_id)

    def test_release_slot_lock(self):
        session_id, _ = acquire_slot_lock(self.customer, self.field, self.booking_date, time(6, 0), time(8, 0))
        release_slot_lock(session_id)
        
        # Verify redis keys are gone
        keys = self.redis_client.keys(f"booking_lock:field:{self.field.pk}:date:{self.booking_date.isoformat()}:block:*")
        self.assertEqual(len(keys), 0)

    def test_confirm_booking_from_lock_success(self):
        session_id, _ = acquire_slot_lock(self.customer, self.field, self.booking_date, time(6, 0), time(8, 0))
        
        booking = confirm_booking_from_lock(
            self.customer, session_id, self.field, self.booking_date, time(6, 0), time(8, 0), Decimal('100000.00')
        )
        self.assertEqual(booking.status, Booking.PENDING)
        
        # Lock should be released
        keys = self.redis_client.keys(f"booking_lock:field:{self.field.pk}:date:{self.booking_date.isoformat()}:block:*")
        self.assertEqual(len(keys), 0)

    def test_confirm_booking_from_lock_missing_lock(self):
        with self.assertRaisesMessage(ValidationError, "Khung giờ giữ chỗ đã hết hạn"):
            confirm_booking_from_lock(
                self.customer, "invalid-session", self.field, self.booking_date, time(6, 0), time(8, 0), Decimal('100000.00')
            )

    def test_confirm_booking_from_lock_db_conflict(self):
        session_id, _ = acquire_slot_lock(self.customer, self.field, self.booking_date, time(6, 0), time(8, 0))
        
        # Simulate a booking was created directly (e.g. walk-in bypassing Redis lock)
        from apps.bookings.models import BookingPackage, Booking, BookingSlot
        package = BookingPackage.objects.create(user=self.customer, package_type=BookingPackage.SINGLE, start_date=self.booking_date)
        booking = Booking.objects.create(booking_package=package, venue=self.venue, field=self.field, booking_date=self.booking_date, status=Booking.PENDING, booking_channel=Booking.WEB, total_amount=Decimal('100000.00'))
        BookingSlot.objects.create(booking=booking, start_time=time(7, 30), end_time=time(9, 0), price=Decimal('100000.00'))
        
        with self.assertRaises(ValidationError):
            confirm_booking_from_lock(
                self.customer, session_id, self.field, self.booking_date, time(6, 0), time(8, 0), Decimal('100000.00')
            )

class BookingRealTemplateRenderingTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.customer = User.objects.create_user(
            username='real-template-customer',
            email='real-template-customer@example.com',
            password='password',
        )
        self.owner_user = User.objects.create_user(
            username='real-template-owner',
            email='real-template-owner@example.com',
            password='password',
        )
        self.owner_profile = OwnerProfile.objects.create(
            user=self.owner_user,
            business_name='Real Template Owner',
            is_verified=True,
        )
        self.sport = Sport.objects.create(name='Real Futsal', slug='real-futsal')
        self.field_type = FieldType.objects.create(
            sport=self.sport,
            name='Indoor',
            slug='real-futsal-indoor',
            player_count=10,
        )
        self.venue = Venue.objects.create(
            owner=self.owner_profile,
            name='Real Template Venue',
            address='1 Real Street',
            status='ACTIVE',
        )
        self.other_venue = Venue.objects.create(
            owner=self.owner_profile,
            name='Other Real Template Venue',
            address='2 Real Street',
            status='ACTIVE',
        )
        self.field = Field.objects.create(
            venue=self.venue,
            field_type=self.field_type,
            name='Real Template Field',
            status='ACTIVE',
        )
        self.other_field = Field.objects.create(
            venue=self.other_venue,
            field_type=self.field_type,
            name='Other Real Template Field',
            status='ACTIVE',
        )
        FieldPriceRule.objects.create(
            field=self.field,
            start_time=time(8, 0),
            end_time=time(12, 0),
            price_per_hour=Decimal('100000.00'),
        )
        FieldPriceRule.objects.create(
            field=self.other_field,
            start_time=time(8, 0),
            end_time=time(12, 0),
            price_per_hour=Decimal('100000.00'),
        )
        self.booking_date = future_date(70)
        VenueOperatingHour.objects.create(
            venue=self.venue,
            weekday=self.booking_date.weekday(),
            open_time=time(8, 0),
            close_time=time(12, 0),
        )
        self.service_item = ServiceItem.objects.create(
            venue=self.venue,
            name='Template Water',
            category=ServiceItem.DRINK,
            price=Decimal('15000.00'),
            stock=20,
        )

    def test_real_booking_form_renders_book_button_for_available_slot(self):
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_create'), {
            'venue': self.venue.pk,
            'field': self.field.pk,
            'booking_date': self.booking_date.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Đặt sân')
        self.assertContains(response, 'Chọn')
        self.assertContains(response, 'data-time="09:00"')
        self.assertContains(response, 'name="slot" value="09:00|10:00"')
        self.assertContains(response, 'csrfmiddlewaretoken')

    def test_real_booking_form_renders_estimate_box_and_price_data(self):
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_create'), {
            'venue': self.venue.pk,
            'field': self.field.pk,
            'booking_date': self.booking_date.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Ghi chú')
        self.assertContains(response, 'Tạm tính')
        self.assertContains(response, 'Tiền sân')
        self.assertContains(response, 'Tiền dịch vụ')
        self.assertContains(response, 'Tổng cộng')
        self.assertContains(response, 'data-field-subtotal')
        self.assertContains(response, 'data-service-subtotal')
        self.assertContains(response, 'data-grand-total')
        self.assertContains(response, 'data-slot-price="100000.00"')
        self.assertContains(response, 'data-service-price="15000.00"')

    def test_real_booking_form_has_no_payment_or_detail_buttons(self):
        """The booking screen must not show a 'Thanh toán' / 'Chi tiết booking'
        success panel — after booking we redirect straight to the detail page."""
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_create'), {
            'venue': self.venue.pk,
            'field': self.field.pk,
            'booking_date': self.booking_date.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Chi tiết booking')
        self.assertNotContains(response, 'data-booking-checkout-link')
        self.assertNotContains(response, 'data-booking-detail-link')

    def test_booking_create_with_venue_preselects_venue_and_filters_fields(self):
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_create'), {
            'venue': self.venue.pk,
            'booking_date': self.booking_date.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['selected_venue'], self.venue)
        self.assertIsNone(response.context['selected_field'])
        self.assertIn(self.field, list(response.context['fields_for_selected_venue']))
        self.assertNotIn(self.other_field, list(response.context['fields_for_selected_venue']))
        self.assertContains(response, 'Real Template Field')
        self.assertContains(response, f'<option value="{self.field.pk}" data-venue-id="{self.venue.pk}"')
        self.assertNotContains(response, 'Other Real Template Field')
        self.assertContains(response, 'Chọn sân con để xem khung giờ khả dụng.')
        self.assertNotContains(response, 'data-time="09:00"')

    def test_booking_create_with_matching_venue_and_field_preselects_both_and_renders_slots(self):
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_create'), {
            'venue': self.venue.pk,
            'field': self.field.pk,
            'booking_date': self.booking_date.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['selected_venue'], self.venue)
        self.assertEqual(response.context['selected_field'], self.field)
        self.assertContains(response, 'data-time="09:00"')
        self.assertContains(response, 'name="slot" value="09:00|10:00"')

    def test_booking_create_with_mismatched_venue_and_field_does_not_render_foreign_field_slots(self):
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_create'), {
            'venue': self.venue.pk,
            'field': self.other_field.pk,
            'booking_date': self.booking_date.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['selected_venue'], self.venue)
        self.assertIsNone(response.context['selected_field'])
        self.assertNotIn(self.other_field, list(response.context['fields_for_selected_venue']))
        self.assertNotContains(response, 'Other Real Template Field')
        self.assertNotContains(response, 'data-time="09:00"')
        self.assertContains(response, BookingCreateForm.FIELD_VENUE_MISMATCH_MESSAGE)

    def test_booking_create_for_field_route_preselects_venue_and_field(self):
        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field.pk}),
            {'booking_date': self.booking_date.isoformat()},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['selected_venue'], self.venue)
        self.assertEqual(response.context['selected_field'], self.field)
        self.assertContains(response, 'data-time="09:00"')

    def test_booking_create_with_venue_only_shows_pick_field_empty_state(self):
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_create'), {
            'venue': self.other_venue.pk,
            'booking_date': self.booking_date.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['selected_venue'], self.other_venue)
        self.assertIsNone(response.context['selected_field'])
        self.assertContains(response, 'Chọn sân con để xem khung giờ khả dụng.')
        self.assertNotContains(response, 'data-time="09:00"')

    def test_booking_create_with_inactive_venue_clears_selection_and_fields(self):
        self.other_venue.status = Venue.INACTIVE
        self.other_venue.save(update_fields=['status'])
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_create'), {
            'venue': self.other_venue.pk,
            'field': self.other_field.pk,
            'booking_date': self.booking_date.isoformat(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['selected_venue'])
        self.assertIsNone(response.context['selected_field'])
        self.assertFalse(response.context['fields_for_selected_venue'].exists())
        self.assertContains(response, 'Chọn cơ sở để xem danh sách sân')
        self.assertNotContains(response, 'data-time="09:00"')

    def test_venue_fields_endpoint_returns_active_fields_for_selected_venue(self):
        inactive_field = Field.objects.create(
            venue=self.venue,
            field_type=self.field_type,
            name='Inactive Real Template Field',
            status='INACTIVE',
        )
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:venue_fields', kwargs={'venue_id': self.venue.pk}))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['ok'])
        field_ids = {field['id'] for field in payload['fields']}
        self.assertIn(self.field.pk, field_ids)
        self.assertNotIn(self.other_field.pk, field_ids)
        self.assertNotIn(inactive_field.pk, field_ids)
        self.assertEqual(payload['fields'][0]['name'], self.field.name)

    def test_venue_fields_endpoint_rejects_inactive_venue(self):
        self.other_venue.status = Venue.INACTIVE
        self.other_venue.save(update_fields=['status'])
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:venue_fields', kwargs={'venue_id': self.other_venue.pk}))

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {'ok': False, 'fields': []})


class BookingFilterJavaScriptTests(SimpleTestCase):
    def _script(self):
        return (Path(settings.BASE_DIR) / 'static' / 'js' / 'booking-time-blocks.js').read_text(encoding='utf-8')

    def test_venue_change_clears_stale_field_and_slot_query_params(self):
        script = self._script()

        self.assertIn("const STALE_FILTER_PARAMS = ['field', 'field_id', 'slot', 'selected_slots', 'start_time', 'end_time'];", script)
        self.assertIn('const params = new URLSearchParams();', script)
        self.assertIn('STALE_FILTER_PARAMS.forEach((param) => params.delete(param));', script)
        self.assertIn("url.searchParams.set('venue', venueValue)", script)
        self.assertIn("url.searchParams.set('booking_date', dateValue)", script)
        self.assertIn('loadFieldsForVenue(venueSelect.value)', script)

    def test_field_change_requires_selected_field_to_match_current_venue(self):
        script = self._script()

        self.assertIn('selectedOption.dataset.venueId', script)
        self.assertIn("String(selectedOption.dataset.venueId || '') === String(venueValue)", script)
        self.assertIn("url.searchParams.set('field', fieldValue)", script)

    def test_script_can_load_field_options_from_selected_venue_endpoint(self):
        script = self._script()

        self.assertIn('venueFieldsUrlTemplate', script)
        self.assertIn('fetch(url', script)
        self.assertIn('populateFieldOptions(fields, selectedFieldValue)', script)
        self.assertIn('fieldSelect.options.length <= 1', script)


class ManagementDashboardTests(ScopedBookingTestCase):
    """Role-based staff/owner booking dashboards (non-/admin)."""

    def setUp(self):
        User = get_user_model()
        self.staff_role, _ = Role.objects.get_or_create(name=Role.STAFF)
        self.owner_role, _ = Role.objects.get_or_create(name=Role.OWNER)
        self.admin_role, _ = Role.objects.get_or_create(name=Role.ADMIN)

        # Plain customer (no special roles).
        self.customer = User.objects.create_user(
            username='plain-customer', email='plain@example.com', password='password',
        )
        # Staff user.
        self.staff = User.objects.create_user(
            username='staff', email='staff@example.com', password='password',
        )
        UserRole.objects.create(user=self.staff, role=self.staff_role)

        self.admin = User.objects.create_user(
            username='booking-admin', email='booking-admin@example.com', password='password',
        )
        UserRole.objects.create(user=self.admin, role=self.admin_role)

        # Owner A + owner B.
        self.owner_a_user = User.objects.create_user(
            username='owner-a', email='owner-a@example.com', password='password',
        )
        UserRole.objects.create(user=self.owner_a_user, role=self.owner_role)
        self.owner_a = OwnerProfile.objects.create(
            user=self.owner_a_user, business_name='Owner A',
        )
        self.owner_b_user = User.objects.create_user(
            username='owner-b', email='owner-b@example.com', password='password',
        )
        UserRole.objects.create(user=self.owner_b_user, role=self.owner_role)
        self.owner_b = OwnerProfile.objects.create(
            user=self.owner_b_user, business_name='Owner B',
        )
        self.admin_owner_user = User.objects.create_user(
            username='admin-owner', email='admin-owner@example.com', password='password',
        )
        UserRole.objects.create(user=self.admin_owner_user, role=self.admin_role)
        self.admin_owner = OwnerProfile.objects.create(
            user=self.admin_owner_user, business_name='Admin Owner',
        )

        self.sport = Sport.objects.create(name='Football', slug='football')
        self.field_type = FieldType.objects.create(
            sport=self.sport, name='5 a side', slug='football-5', player_count=10,
        )
        self.venue_a = Venue.objects.create(
            owner=self.owner_a, name='Venue A', address='1 A Street',
        )
        self.field_a = Field.objects.create(
            venue=self.venue_a, field_type=self.field_type, name='Field A1',
        )
        self.venue_b = Venue.objects.create(
            owner=self.owner_b, name='Venue B', address='2 B Street',
        )
        self.field_b = Field.objects.create(
            venue=self.venue_b, field_type=self.field_type, name='Field B1',
        )
        self.booking_date = future_date(40)

        # Bookings on venue A with a service attached + various statuses.
        self.booking_a_paid = self._make_booking(
            self.venue_a, self.field_a, self.customer, Booking.PAID, Decimal('200000.00'),
        )
        self.booking_a_waiting = self._make_booking(
            self.venue_a, self.field_a, self.customer, Booking.WAITING, Decimal('150000.00'),
        )
        self.booking_b_pending = self._make_booking(
            self.venue_b, self.field_b, self.customer, Booking.PENDING, Decimal('300000.00'),
        )

        self.service_item = ServiceItem.objects.create(
            venue=self.venue_a, name='Nước suối', category=ServiceItem.DRINK,
            price=Decimal('10000.00'), stock=50,
        )
        BookingService.objects.create(
            booking=self.booking_a_paid, service_item=self.service_item,
            quantity=3, unit_price=Decimal('10000.00'),
        )
        self.booking_a_paid.total_amount = Decimal('230000.00')
        self.booking_a_paid.save(update_fields=['total_amount', 'updated_at'])

    def _make_booking(self, venue, field, user, status, amount):
        package = BookingPackage.objects.create(
            user=user, package_type=BookingPackage.SINGLE, start_date=self.booking_date,
        )
        booking = Booking.objects.create(
            booking_package=package, venue=venue, field=field,
            booking_date=self.booking_date, status=status,
            booking_channel=Booking.WEB, total_amount=amount,
        )
        BookingSlot.objects.create(
            booking=booking, start_time=time(9, 0), end_time=time(10, 0), price=amount,
        )
        return booking

    # --- Permission tests -------------------------------------------------

    def test_normal_user_cannot_access_staff_dashboard(self):
        self.client.force_login(self.customer)
        response = self.client.get(reverse('bookings:staff_booking_list'))
        self.assertEqual(response.status_code, 403)

    def test_normal_user_cannot_access_owner_dashboard(self):
        self.client.force_login(self.customer)
        response = self.client.get(reverse('bookings:owner_booking_list'))
        self.assertEqual(response.status_code, 403)

    def test_staff_cannot_access_owner_dashboard(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('bookings:owner_booking_list'))
        self.assertEqual(response.status_code, 403)

    def test_admin_cannot_access_owner_dashboard(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('bookings:owner_booking_list'))
        self.assertEqual(response.status_code, 403)
        self.assertNotContains(response, 'Venue A', status_code=403)

    def test_admin_owner_cannot_access_owner_dashboard(self):
        self.client.force_login(self.admin_owner_user)
        response = self.client.get(reverse('bookings:owner_booking_list'))
        self.assertEqual(response.status_code, 403)

    def test_anonymous_redirected_to_login(self):
        for name in ('bookings:staff_booking_list', 'bookings:owner_booking_list'):
            with self.subTest(name=name):
                url = reverse(name)
                response = self.client.get(url)
                self.assertRedirects(response, _login_redirect_url(url))

    # --- Staff dashboard --------------------------------------------------

    def test_staff_can_see_all_bookings(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('bookings:staff_booking_list'))
        self.assertEqual(response.status_code, 200)
        bookings = list(response.context['bookings'])
        self.assertIn(self.booking_a_paid, bookings)
        self.assertIn(self.booking_a_waiting, bookings)
        self.assertIn(self.booking_b_pending, bookings)

    def test_staff_filter_by_venue(self):
        self.client.force_login(self.staff)
        response = self.client.get(
            reverse('bookings:staff_booking_list'), {'venue': self.venue_b.pk},
        )
        bookings = list(response.context['bookings'])
        self.assertEqual(bookings, [self.booking_b_pending])

    # --- Owner dashboard --------------------------------------------------

    def test_owner_only_sees_own_venue_bookings(self):
        self.client.force_login(self.owner_a_user)
        response = self.client.get(reverse('bookings:owner_booking_list'))
        self.assertEqual(response.status_code, 200)
        bookings = list(response.context['bookings'])
        venues = list(response.context['venues'])
        self.assertIn(self.booking_a_paid, bookings)
        self.assertNotIn(self.booking_b_pending, bookings)
        self.assertIn(self.venue_a, venues)
        self.assertNotIn(self.venue_b, venues)

    def test_owner_dashboard_initial_load_does_not_render_field_options(self):
        self.client.force_login(self.owner_a_user)

        response = self.client.get(reverse('bookings:owner_booking_list'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context['fields']), [])
        self.assertContains(response, 'id="owner-venue-filter"')
        self.assertContains(response, 'id="owner-field-filter"')
        self.assertContains(response, 'data-owner-venue-select')
        self.assertContains(response, 'data-owner-field-select')
        self.assertContains(response, f'data-fields-url="{reverse("bookings:owner_booking_fields")}"')
        self.assertContains(response, 'data-ajax-form')
        self.assertContains(response, 'data-refresh-target="#owner-booking-table"')
        self.assertContains(response, 'id="owner-booking-table"')
        self.assertContains(response, 'Vui lòng chọn cơ sở trước')
        self.assertContains(response, 'data-owner-field-select disabled')
        self.assertNotContains(response, f'>{self.field_a.name}</option>')
        self.assertNotContains(response, f'>{self.field_b.name}</option>')

    def test_owner_booking_ajax_filter_returns_table_partial(self):
        self.client.force_login(self.owner_a_user)

        response = self.client.get(
            reverse('bookings:owner_booking_list'),
            {'venue': self.venue_a.pk},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['ok'])
        self.assertIn('html', payload)
        self.assertIn(str(self.booking_a_paid.pk), payload['html'])
        self.assertIn(self.venue_a.name, payload['html'])
        self.assertNotIn('<html', payload['html'].lower())
        self.assertNotIn(self.venue_b.name, payload['html'])

    def test_owner_fields_endpoint_returns_only_fields_for_owned_venue(self):
        field_a2 = Field.objects.create(
            venue=self.venue_a,
            field_type=self.field_type,
            name='Field A2',
        )
        inactive_field = Field.objects.create(
            venue=self.venue_a,
            field_type=self.field_type,
            name='Inactive Field A',
            status='INACTIVE',
        )
        self.client.force_login(self.owner_a_user)

        response = self.client.get(
            reverse('bookings:owner_booking_fields'),
            {'venue_id': self.venue_a.pk},
        )

        self.assertEqual(response.status_code, 200)
        field_ids = {item['id'] for item in response.json()['fields']}
        self.assertIn('fields', response.json())
        self.assertGreaterEqual(len(response.json()['fields']), 1)
        self.assertEqual(field_ids, {self.field_a.pk, field_a2.pk})
        self.assertNotIn(self.field_b.pk, field_ids)
        self.assertNotIn(inactive_field.pk, field_ids)

    def test_owner_fields_endpoint_does_not_depend_on_existing_booking(self):
        empty_booking_venue = Venue.objects.create(
            owner=self.owner_a,
            name='Owner A No Booking Venue',
            address='3 Empty Street',
        )
        empty_booking_field = Field.objects.create(
            venue=empty_booking_venue,
            field_type=self.field_type,
            name='No Booking Field',
        )
        self.client.force_login(self.owner_a_user)

        response = self.client.get(
            reverse('bookings:owner_booking_fields'),
            {'venue_id': empty_booking_venue.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {'fields': [{'id': empty_booking_field.pk, 'name': empty_booking_field.name}]},
        )

    def test_owner_fields_endpoint_returns_model_active_status_case_insensitively(self):
        lower_case_active_field = Field.objects.create(
            venue=self.venue_a,
            field_type=self.field_type,
            name='Lowercase Active Field',
            status='active',
        )
        self.client.force_login(self.owner_a_user)

        response = self.client.get(
            reverse('bookings:owner_booking_fields'),
            {'venue_id': self.venue_a.pk},
        )

        self.assertEqual(response.status_code, 200)
        field_ids = {item['id'] for item in response.json()['fields']}
        self.assertIn(lower_case_active_field.pk, field_ids)

    def test_owner_fields_endpoint_blocks_foreign_venue(self):
        self.client.force_login(self.owner_a_user)

        response = self.client.get(
            reverse('bookings:owner_booking_fields'),
            {'venue_id': self.venue_b.pk},
        )

        self.assertEqual(response.status_code, 403)

    def test_non_owner_cannot_access_owner_fields_endpoint(self):
        for user in (self.customer, self.staff, self.admin, self.admin_owner_user):
            with self.subTest(user=user.email):
                self.client.force_login(user)
                response = self.client.get(
                    reverse('bookings:owner_booking_fields'),
                    {'venue_id': self.venue_a.pk},
                )
                self.assertEqual(response.status_code, 403)

    def test_owner_booking_filter_excludes_soft_deleted_venues(self):
        # Owner A also owns a soft-deleted venue (with an old booking) that must
        # not appear in the "Cơ sở"/"Sân" filter dropdowns, while history survives.
        deleted_venue = Venue.objects.create(
            owner=self.owner_a,
            name='Owner A Deleted Venue',
            address='9 Deleted Street',
            status='INACTIVE',
            is_deleted=True,
            deleted_at=timezone.now(),
        )
        deleted_field = Field.objects.create(
            venue=deleted_venue, field_type=self.field_type, name='Deleted Field',
        )
        old_booking = self._make_booking(
            deleted_venue, deleted_field, self.customer, Booking.PAID, Decimal('100000.00'),
        )
        self.client.force_login(self.owner_a_user)

        response = self.client.get(reverse('bookings:owner_booking_list'))

        self.assertEqual(response.status_code, 200)
        venues = list(response.context['venues'])
        fields = list(response.context['fields'])
        self.assertIn(self.venue_a, venues)
        self.assertNotIn(deleted_venue, venues)
        self.assertEqual(fields, [])
        # The venue filter <option> for the deleted venue must be absent
        # (the </option> label only appears inside the dropdown, not table cells).
        self.assertNotContains(
            response,
            f'>{deleted_venue.name}</option>',
        )
        # History preserved: the old booking on the soft-deleted venue still exists
        # and the page renders without crashing.
        self.assertTrue(Booking.objects.filter(pk=old_booking.pk).exists())
        self.assertIn(old_booking, list(response.context['bookings']))

    def test_owner_sees_owner_booking_menu_link(self):
        self.client.force_login(self.owner_a_user)
        response = self.client.get(reverse('bookings:booking_list'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{reverse("bookings:owner_booking_list")}"')

    def test_admin_does_not_see_owner_booking_menu_link(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('bookings:booking_list'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, f'href="{reverse("bookings:owner_booking_list")}"')

    def test_admin_owner_does_not_see_owner_booking_menu_link(self):
        self.client.force_login(self.admin_owner_user)
        response = self.client.get(reverse('bookings:booking_list'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, f'href="{reverse("bookings:owner_booking_list")}"')

    def test_owner_cannot_see_other_owner_bookings_even_with_filter(self):
        self.client.force_login(self.owner_a_user)
        # Try to leak owner B's venue via the venue filter.
        response = self.client.get(
            reverse('bookings:owner_booking_list'), {'venue': self.venue_b.pk},
        )
        self.assertEqual(response.status_code, 403)

    def test_owner_filters_booking_by_owned_venue(self):
        self.client.force_login(self.owner_a_user)

        response = self.client.get(
            reverse('bookings:owner_booking_list'),
            {'venue': self.venue_a.pk},
        )

        self.assertEqual(response.status_code, 200)
        bookings = list(response.context['bookings'])
        self.assertIn(self.booking_a_paid, bookings)
        self.assertNotIn(self.booking_b_pending, bookings)
        self.assertEqual(list(response.context['fields']), [self.field_a])

    def test_owner_filters_booking_by_field_in_selected_venue(self):
        field_a2 = Field.objects.create(
            venue=self.venue_a,
            field_type=self.field_type,
            name='Field A2',
        )
        booking_a2_paid = self._make_booking(
            self.venue_a,
            field_a2,
            self.customer,
            Booking.PAID,
            Decimal('180000.00'),
        )
        self.client.force_login(self.owner_a_user)

        response = self.client.get(
            reverse('bookings:owner_booking_list'),
            {'venue': self.venue_a.pk, 'field': self.field_a.pk},
        )

        self.assertEqual(response.status_code, 200)
        bookings = list(response.context['bookings'])
        self.assertIn(self.booking_a_paid, bookings)
        self.assertNotIn(booking_a2_paid, bookings)
        self.assertNotIn(self.booking_b_pending, bookings)

    def test_owner_field_filter_must_match_selected_owned_venue(self):
        self.client.force_login(self.owner_a_user)

        response = self.client.get(
            reverse('bookings:owner_booking_list'),
            {'venue': self.venue_a.pk, 'field': self.field_b.pk},
        )

        self.assertEqual(response.status_code, 403)

    def test_owner_field_filter_requires_selected_venue(self):
        self.client.force_login(self.owner_a_user)

        response = self.client.get(
            reverse('bookings:owner_booking_list'),
            {'field': self.field_a.pk},
        )

        self.assertEqual(response.status_code, 403)

    def test_management_base_queryset_prefetches_table_relations(self):
        queryset = _management_base_queryset()

        self.assertIn('venue', queryset.query.select_related)
        self.assertIn('field', queryset.query.select_related)
        self.assertIn('booking_package', queryset.query.select_related)
        self.assertIn('user', queryset.query.select_related['booking_package'])
        self.assertIn('slots', queryset._prefetch_related_lookups)
        self.assertTrue(
            any(
                getattr(prefetch, 'prefetch_through', None) == 'services_ordered'
                for prefetch in queryset._prefetch_related_lookups
            )
        )

    def test_owner_dashboard_excludes_waiting_status(self):
        self.client.force_login(self.owner_a_user)
        response = self.client.get(reverse('bookings:owner_booking_list'))
        bookings = list(response.context['bookings'])
        self.assertIn(self.booking_a_paid, bookings)
        self.assertNotIn(self.booking_a_waiting, bookings)

    def test_owner_booking_list_v2_route_shows_own_bookings(self):
        self.client.force_login(self.owner_a_user)

        response = self.client.get(reverse('bookings:owner_booking_list_v2'))

        self.assertEqual(response.status_code, 200)
        bookings = list(response.context['bookings'])
        self.assertIn(self.booking_a_paid, bookings)
        self.assertNotIn(self.booking_b_pending, bookings)

    def test_owner_can_view_own_venue_booking_detail(self):
        self.client.force_login(self.owner_a_user)

        response = self.client.get(reverse('bookings:owner_booking_detail', kwargs={'pk': self.booking_a_paid.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.field_a.name)
        self.assertNotContains(response, 'Thanh toán</a>')

    def test_owner_cannot_view_other_owner_booking_detail(self):
        self.client.force_login(self.owner_a_user)

        response = self.client.get(reverse('bookings:owner_booking_detail', kwargs={'pk': self.booking_b_pending.pk}))

        self.assertEqual(response.status_code, 404)

    def test_non_owner_cannot_access_owner_booking_detail(self):
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:owner_booking_detail', kwargs={'pk': self.booking_a_paid.pk}))

        self.assertEqual(response.status_code, 403)

    def test_owner_without_profile_sees_empty_state(self):
        User = get_user_model()
        roleless_owner = User.objects.create_user(
            username='owner-noprofile', email='owner-np@example.com', password='password',
        )
        UserRole.objects.create(user=roleless_owner, role=self.owner_role)
        self.client.force_login(roleless_owner)
        response = self.client.get(reverse('bookings:owner_booking_list'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context['bookings']), [])
        self.assertContains(response, 'Chưa có hồ sơ chủ sân')

    # --- Service totals ---------------------------------------------------

    def test_service_totals_render_in_staff_dashboard(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse('bookings:staff_booking_list'))
        # Service line: 3 x 10000 = 30000; grand total: 200000 + 30000 = 230000.
        self.assertContains(response, '30000đ')
        self.assertContains(response, '230000đ')

    def test_grand_total_property(self):
        self.assertEqual(self.booking_a_paid.grand_total, Decimal('230000.00'))
        self.assertEqual(self.booking_b_pending.grand_total, Decimal('300000.00'))

class OwnerCreatedFieldBookingFlowTests(ScopedBookingTestCase):
    def setUp(self):
        User = get_user_model()
        self.customer = User.objects.create_user(
            username='owner-created-booker',
            email='owner-created-booker@example.com',
            password='password',
        )
        self.owner_user = User.objects.create_user(
            username='owner-created-owner',
            email='owner-created-owner@example.com',
            password='password',
        )
        self.owner_profile = OwnerProfile.objects.create(
            user=self.owner_user,
            business_name='Owner Created Booking Venue',
            is_verified=True,
        )
        self.sport = Sport.objects.create(name='Padel', slug='padel-owner-created')
        self.field_type = FieldType.objects.create(
            sport=self.sport,
            name='Indoor',
            slug='padel-owner-created-indoor',
            player_count=4,
        )
        self.venue = Venue.objects.create(
            owner=self.owner_profile,
            name='Owner Created Active Venue',
            address='88 Booking Street',
            status='ACTIVE',
        )
        self.field = Field.objects.create(
            venue=self.venue,
            field_type=self.field_type,
            name='Owner Created Active Field',
            status='ACTIVE',
        )
        self.price_rule = FieldPriceRule.objects.create(
            field=self.field,
            start_time=time(8, 0),
            end_time=time(12, 0),
            price_per_hour=Decimal('120000.00'),
            priority=1,
        )
        self.booking_date = future_date(50)

        self.redis_client = fakeredis.FakeStrictRedis(decode_responses=True)
        self.redis_patcher = patch('apps.bookings.services.get_redis_client', return_value=self.redis_client)
        self.redis_patcher.start()
        self.redis_client.flushdb()

    def tearDown(self):
        self.redis_client.flushdb()
        self.redis_patcher.stop()

    def _booking_payload(self, **overrides):
        payload = {
            'field': self.field.pk,
            'booking_date': self.booking_date.isoformat(),
            'start_time': '09:00',
            'end_time': '10:00',
            'note': '',
        }
        payload.update(overrides)
        return payload

    def test_customer_can_book_owner_created_active_field(self):
        self.client.force_login(self.customer)

        response = self.client.post(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field.pk}),
            self._booking_payload(),
        )

        booking = Booking.objects.get(field=self.field, booking_date=self.booking_date)
        self.assertRedirects(response, reverse('bookings:booking_detail', kwargs={'pk': booking.pk}))
        self.assertEqual(booking.status, Booking.PENDING)
        self.assertEqual(booking.venue, self.venue)
        self.assertEqual(booking.total_amount, Decimal('120000.00'))

    def test_booking_detail_shows_payment_handoff_button_without_creating_payment_records(self):
        self.client.force_login(self.customer)

        self.client.post(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field.pk}),
            self._booking_payload(),
        )
        booking = Booking.objects.get(field=self.field, booking_date=self.booking_date)
        detail_response = self.client.get(reverse('bookings:booking_detail', kwargs={'pk': booking.pk}))

        checkout_url = reverse('payments:booking_checkout', kwargs={'booking_pk': booking.pk})
        self.assertContains(detail_response, f'href="{checkout_url}"')
        self.assertContains(detail_response, 'Thanh toán')
        self.assertEqual(optional_model_count('payments', 'Payment'), 0)
        self.assertEqual(optional_model_count('payments', 'Invoice'), 0)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.PENDING)

    def test_booking_total_uses_duration_times_price_rule(self):
        self.client.force_login(self.customer)

        self.client.post(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field.pk}),
            self._booking_payload(end_time='10:30'),
        )

        booking = Booking.objects.get(field=self.field, booking_date=self.booking_date)
        slot = booking.slots.get()
        self.assertEqual(booking.total_amount, Decimal('180000.00'))
        self.assertEqual(slot.price, Decimal('180000.00'))

    def test_customer_selects_service_when_booking(self):
        service_item = ServiceItem.objects.create(
            venue=self.venue,
            name='Water',
            category=ServiceItem.DRINK,
            price=Decimal('15000.00'),
            stock=5,
        )
        self.client.force_login(self.customer)

        self.client.post(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field.pk}),
            self._booking_payload(**{f'service_quantity_{service_item.pk}': '2'}),
        )

        booking = Booking.objects.get(field=self.field, booking_date=self.booking_date)
        booking_service = BookingService.objects.get(booking=booking, service_item=service_item)
        service_item.refresh_from_db()
        self.assertEqual(booking_service.quantity, 2)
        self.assertEqual(booking_service.unit_price, Decimal('15000.00'))
        self.assertEqual(booking.total_amount, Decimal('150000.00'))
        self.assertEqual(service_item.stock, 3)

    def test_cannot_book_when_service_quantity_exceeds_stock(self):
        service_item = ServiceItem.objects.create(
            venue=self.venue,
            name='Towel',
            category=ServiceItem.EQUIPMENT,
            price=Decimal('20000.00'),
            stock=1,
        )
        self.client.force_login(self.customer)

        response = self.client.post(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field.pk}),
            self._booking_payload(**{f'service_quantity_{service_item.pk}': '2'}),
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Booking.objects.exists())
        self.assertFalse(BookingService.objects.exists())
        service_item.refresh_from_db()
        self.assertEqual(service_item.stock, 1)

    def test_cannot_book_without_matching_price_rule(self):
        self.price_rule.delete()
        service_item = ServiceItem.objects.create(
            venue=self.venue,
            name='Water',
            category=ServiceItem.DRINK,
            price=Decimal('15000.00'),
            stock=5,
        )
        self.client.force_login(self.customer)

        response = self.client.post(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field.pk}),
            self._booking_payload(**{f'service_quantity_{service_item.pk}': '2'}),
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Booking.objects.exists())
        self.assertFalse(BookingService.objects.exists())
        service_item.refresh_from_db()
        self.assertEqual(service_item.stock, 5)
        self.assertIn(BOOKING_PRICE_RULE_MISSING_ERROR, response.context['form'].non_field_errors())

    def test_cannot_book_overlapping_existing_booking(self):
        service_item = ServiceItem.objects.create(
            venue=self.venue,
            name='Water',
            category=ServiceItem.DRINK,
            price=Decimal('15000.00'),
            stock=5,
        )
        create_booking(
            user=self.customer,
            field=self.field,
            booking_date=self.booking_date,
            start_time=time(9, 0),
            end_time=time(10, 0),
            price=Decimal('120000.00'),
        )
        self.client.force_login(self.customer)

        response = self.client.post(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field.pk}),
            self._booking_payload(
                start_time='09:30',
                end_time='10:30',
                **{f'service_quantity_{service_item.pk}': '2'},
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Booking.objects.filter(field=self.field, booking_date=self.booking_date).count(), 1)
        self.assertFalse(BookingService.objects.exists())
        service_item.refresh_from_db()
        self.assertEqual(service_item.stock, 5)
        self.assertIn(BOOKING_UNAVAILABLE_ERROR, response.context['form'].non_field_errors())

    def test_cannot_book_inactive_field(self):
        self.field.status = 'INACTIVE'
        self.field.save(update_fields=['status'])
        self.client.force_login(self.customer)

        response = self.client.post(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field.pk}),
            self._booking_payload(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Booking.objects.exists())
        self.assertTrue(response.context['form'].has_error('field', code='invalid_choice'))

    def test_cannot_book_inactive_venue(self):
        self.venue.status = 'INACTIVE'
        self.venue.save(update_fields=['status'])
        self.client.force_login(self.customer)

        response = self.client.post(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field.pk}),
            self._booking_payload(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Booking.objects.exists())
        self.assertTrue(response.context['form'].has_error('field', code='invalid_choice'))

    def test_cannot_book_soft_deleted_venue(self):
        self.venue.is_deleted = True
        self.venue.deleted_at = timezone.now()
        self.venue.save(update_fields=['is_deleted', 'deleted_at'])
        self.client.force_login(self.customer)

        response = self.client.post(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field.pk}),
            self._booking_payload(),
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Booking.objects.exists())
        self.assertTrue(response.context['form'].has_error('field', code='invalid_choice'))

    def test_anonymous_user_redirected_from_direct_field_booking(self):
        url = reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field.pk})

        response = self.client.get(url)

        self.assertRedirects(response, _login_redirect_url(url))


class BookingServiceQueryTests(ScopedBookingTestCase):
    """Service list on the booking form must be scoped to the selected field's venue."""

    def setUp(self):
        User = get_user_model()
        self.customer = User.objects.create_user(
            username='svc-query-customer',
            email='svc-query-customer@example.com',
            password='password',
        )
        self.owner_user = User.objects.create_user(
            username='svc-query-owner',
            email='svc-query-owner@example.com',
            password='password',
        )
        self.owner_profile = OwnerProfile.objects.create(
            user=self.owner_user,
            business_name='Service Query Owner',
            is_verified=True,
        )
        self.sport = Sport.objects.create(name='Futsal', slug='futsal-svc-query')
        self.field_type = FieldType.objects.create(
            sport=self.sport,
            name='Indoor',
            slug='futsal-svc-query-indoor',
            player_count=10,
        )
        self.venue_a = Venue.objects.create(
            owner=self.owner_profile,
            name='Venue A Query',
            address='1 A Street',
            status='ACTIVE',
        )
        self.venue_b = Venue.objects.create(
            owner=self.owner_profile,
            name='Venue B Query',
            address='2 B Street',
            status='ACTIVE',
        )
        self.field_a = Field.objects.create(
            venue=self.venue_a,
            field_type=self.field_type,
            name='Field A Query',
            status='ACTIVE',
        )
        self.field_b = Field.objects.create(
            venue=self.venue_b,
            field_type=self.field_type,
            name='Field B Query',
            status='ACTIVE',
        )
        for field in (self.field_a, self.field_b):
            FieldPriceRule.objects.create(
                field=field,
                start_time=time(8, 0),
                end_time=time(12, 0),
                price_per_hour=Decimal('100000.00'),
                priority=1,
            )
        self.service_a = ServiceItem.objects.create(
            venue=self.venue_a,
            name='Service A Active',
            category=ServiceItem.DRINK,
            price=Decimal('10000.00'),
            stock=10,
        )
        self.service_b = ServiceItem.objects.create(
            venue=self.venue_b,
            name='Service B Active',
            category=ServiceItem.DRINK,
            price=Decimal('10000.00'),
            stock=10,
        )
        self.service_a_inactive = ServiceItem.objects.create(
            venue=self.venue_a,
            name='Service A Inactive',
            category=ServiceItem.DRINK,
            price=Decimal('10000.00'),
            stock=10,
            is_active=False,
        )
        self.booking_date = future_date(60)

        self.redis_client = fakeredis.FakeStrictRedis(decode_responses=True)
        self.redis_patcher = patch('apps.bookings.services.get_redis_client', return_value=self.redis_client)
        self.redis_patcher.start()
        self.redis_client.flushdb()

    def tearDown(self):
        self.redis_client.flushdb()
        self.redis_patcher.stop()

    def _booking_payload(self, **overrides):
        payload = {
            'field': self.field_a.pk,
            'booking_date': self.booking_date.isoformat(),
            'start_time': '09:00',
            'end_time': '10:00',
            'note': '',
        }
        payload.update(overrides)
        return payload

    def test_form_for_field_a_lists_only_active_same_venue_services(self):
        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field_a.pk}),
        )

        self.assertEqual(response.status_code, 200)
        service_items = list(response.context['form'].service_items)
        self.assertIn(self.service_a, service_items)
        self.assertNotIn(self.service_b, service_items)
        self.assertNotIn(self.service_a_inactive, service_items)
        self.assertContains(response, 'Service A Active')
        self.assertNotContains(response, 'Service B Active')
        self.assertNotContains(response, 'Service A Inactive')

    def test_booking_form_includes_field_change_service_ajax_wiring(self):
        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field_a.pk}),
        )

        self.assertEqual(response.status_code, 200)
        # Field change refreshes the service list via the AJAX endpoint using an
        # absolute URL template, so it never collides with the availability call.
        self.assertContains(response, 'data-service-section')
        self.assertContains(
            response,
            'data-services-url-template="/dat-san/fields/__FIELD_ID__/services/"',
        )
        self.assertContains(response, 'data-service-tbody')
        self.assertContains(response, 'js/booking-time-blocks.js')
        # No relative service URL that could resolve to the availability endpoint.
        self.assertNotContains(response, 'data-services-url="services/"')
        self.assertNotContains(response, 'data-services-url="/bookings/availability/"')

    def test_service_url_template_uses_app_route(self):
        url_template = reverse('bookings:field_services', kwargs={'field_id': 0}).replace('/0/', '/__FIELD_ID__/')

        self.assertEqual(url_template, '/dat-san/fields/__FIELD_ID__/services/')
        self.assertNotEqual(url_template, 'services/')

    def test_field_services_endpoint_returns_services_key_not_availability(self):
        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('bookings:field_services', kwargs={'field_id': self.field_a.pk}),
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn('services', data)
        self.assertNotIn('time_blocks', data)
        self.assertNotIn('unavailable_blocks', data)

    def test_field_services_endpoint_returns_only_same_venue_active_services(self):
        self.client.force_login(self.customer)

        response_a = self.client.get(
            reverse('bookings:field_services', kwargs={'field_id': self.field_a.pk}),
        )
        response_b = self.client.get(
            reverse('bookings:field_services', kwargs={'field_id': self.field_b.pk}),
        )

        self.assertEqual(response_a.status_code, 200)
        self.assertEqual(response_b.status_code, 200)
        ids_a = {svc['id'] for svc in response_a.json()['services']}
        ids_b = {svc['id'] for svc in response_b.json()['services']}
        self.assertIn(self.service_a.pk, ids_a)
        self.assertNotIn(self.service_b.pk, ids_a)
        self.assertIn(self.service_b.pk, ids_b)
        self.assertNotIn(self.service_a.pk, ids_b)

    def test_field_services_endpoint_excludes_inactive_services(self):
        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('bookings:field_services', kwargs={'field_id': self.field_a.pk}),
        )

        ids = {svc['id'] for svc in response.json()['services']}
        self.assertIn(self.service_a.pk, ids)
        self.assertNotIn(self.service_a_inactive.pk, ids)

    def test_field_services_endpoint_payload_shape(self):
        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('bookings:field_services', kwargs={'field_id': self.field_a.pk}),
        )

        service = next(
            svc for svc in response.json()['services'] if svc['id'] == self.service_a.pk
        )
        self.assertEqual(service['name'], 'Service A Active')
        self.assertEqual(service['stock'], 10)
        self.assertEqual(service['price'], '10000.00')
        self.assertIn('category', service)
        self.assertIn('image_url', service)

    def test_field_services_endpoint_returns_empty_for_soft_deleted_venue(self):
        self.venue_a.is_deleted = True
        self.venue_a.deleted_at = timezone.now()
        self.venue_a.status = 'INACTIVE'
        self.venue_a.save(update_fields=['is_deleted', 'deleted_at', 'status'])
        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('bookings:field_services', kwargs={'field_id': self.field_a.pk}),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['services'], [])

    def test_field_services_endpoint_requires_login(self):
        response = self.client.get(
            reverse('bookings:field_services', kwargs={'field_id': self.field_a.pk}),
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn(resolve_url(settings.LOGIN_URL), response['Location'])

    def test_post_booking_with_service_from_other_venue_is_rejected(self):
        self.client.force_login(self.customer)

        response = self.client.post(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field_a.pk}),
            self._booking_payload(**{f'service_quantity_{self.service_b.pk}': '2'}),
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Booking.objects.exists())
        self.assertFalse(BookingService.objects.exists())
        self.service_b.refresh_from_db()
        self.assertEqual(self.service_b.stock, 10)

    def test_post_booking_with_inactive_service_is_rejected(self):
        self.client.force_login(self.customer)

        response = self.client.post(
            reverse('bookings:booking_create_for_field', kwargs={'field_id': self.field_a.pk}),
            self._booking_payload(**{f'service_quantity_{self.service_a_inactive.pk}': '2'}),
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Booking.objects.exists())
        self.assertFalse(BookingService.objects.exists())
        self.service_a_inactive.refresh_from_db()
        self.assertEqual(self.service_a_inactive.stock, 10)


class BookingCheckoutViewTests(ScopedBookingTestCase):
    def setUp(self):
        super().setUp()
        self.customer = get_user_model().objects.create_user(
            username='customer-checkout',
            email='customer-checkout@example.com',
            password='password',
        )
        self.other_customer = get_user_model().objects.create_user(
            username='other-customer-checkout',
            email='other-customer-checkout@example.com',
            password='password',
        )
        self.owner_user = get_user_model().objects.create_user(
            username='owner-checkout',
            email='owner-checkout@example.com',
            password='password',
        )
        self.owner_profile = OwnerProfile.objects.create(
            user=self.owner_user,
            business_name='Auth Owner Business',
        )
        self.sport = Sport.objects.create(name='Tennis', slug='tennis-checkout')
        self.field_type = FieldType.objects.create(
            sport=self.sport,
            name='Outdoor',
            slug='tennis-outdoor-checkout',
            player_count=2,
        )
        self.venue = Venue.objects.create(
            owner=self.owner_profile,
            name='Auth Venue',
            address='456 Test Street',
        )
        self.field = Field.objects.create(
            venue=self.venue,
            field_type=self.field_type,
            name='Court 1',
        )
        self.other_venue = Venue.objects.create(
            owner=self.owner_profile,
            name='Private Other Venue',
            address='789 Other Street',
        )
        self.other_field = Field.objects.create(
            venue=self.other_venue,
            field_type=self.field_type,
            name='Private Other Court',
        )
        
        package = BookingPackage.objects.create(
            user=self.customer,
            package_type=BookingPackage.SINGLE,
            start_date=future_date(31),
        )
        self.booking = Booking.objects.create(
            booking_package=package,
            venue=self.venue,
            field=self.field,
            booking_date=future_date(31),
            status=Booking.PENDING,
            booking_channel=Booking.WEB,
            total_amount=Decimal('100000.00'),
        )
        
        other_package = BookingPackage.objects.create(
            user=self.other_customer,
            package_type=BookingPackage.SINGLE,
            start_date=future_date(32),
        )
        self.other_booking = Booking.objects.create(
            booking_package=other_package,
            venue=self.other_venue,
            field=self.other_field,
            booking_date=future_date(32),
            status=Booking.PENDING,
            booking_channel=Booking.WEB,
            total_amount=Decimal('200000.00'),
        )

    def test_anonymous_user_is_redirected_to_login(self):
        url = reverse('bookings:booking_checkout', kwargs={'booking_pk': self.booking.pk})
        response = self.client.get(url)
        self.assertRedirects(response, _login_redirect_url(url))

    def test_customer_can_open_own_pending_checkout(self):
        self.client.force_login(self.customer)
        response = self.client.get(reverse('bookings:booking_checkout', kwargs={'booking_pk': self.booking.pk}))
        self.assertRedirects(
            response,
            reverse('payments:booking_checkout', kwargs={'booking_pk': self.booking.pk}),
            fetch_redirect_response=False,
        )

    def test_customer_cannot_open_other_customers_checkout(self):
        self.client.force_login(self.customer)
        response = self.client.get(
            reverse('bookings:booking_checkout', kwargs={'booking_pk': self.other_booking.pk}),
            follow=True,
        )
        self.assertEqual(response.status_code, 404)
        self.assertNotContains(response, 'Private Other Venue', status_code=404)

    def _checkout_url(self, booking=None):
        booking = booking or self.booking
        return reverse('payments:booking_checkout', kwargs={'booking_pk': booking.pk})

    def _pay_url(self, booking=None):
        booking = booking or self.booking
        return reverse('bookings:booking_pay', kwargs={'booking_pk': booking.pk})

    def _add_slot(self, booking, start, end, price):
        BookingSlot.objects.create(booking=booking, start_time=start, end_time=end, price=price)

    def test_pending_checkout_shows_wallet_pay_button(self):
        self.booking.payment_deadline = timezone.now() + timedelta(minutes=10)
        self.booking.save(update_fields=['payment_deadline', 'updated_at'])
        self.customer.wallet.balance = Decimal('200000.00')
        self.customer.wallet.save(update_fields=['balance'])
        self.client.force_login(self.customer)

        response = self.client.get(self._checkout_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Thanh toán bằng ví')
        self.assertContains(response, reverse('payments:booking_checkout', kwargs={'booking_pk': self.booking.pk}))
        self.assertContains(response, 'data-booking-countdown')

    def test_paid_checkout_hides_pay_button(self):
        self.booking.status = Booking.PAID
        self.booking.save(update_fields=['status', 'updated_at'])
        self.client.force_login(self.customer)

        response = self.client.get(self._checkout_url(), follow=True)

        self.assertRedirects(response, reverse('bookings:booking_detail', kwargs={'pk': self.booking.pk}))
        self.assertContains(response, 'Booking đã được thanh toán')
        self.assertNotContains(response, 'Thanh toán bằng ví')

    def test_cancelled_checkout_hides_pay_button(self):
        self.booking.status = Booking.CANCELLED
        self.booking.save(update_fields=['status', 'updated_at'])
        self.client.force_login(self.customer)

        response = self.client.get(self._checkout_url(), follow=True)

        self.assertRedirects(response, reverse('bookings:booking_detail', kwargs={'pk': self.booking.pk}))
        self.assertContains(response, 'Booking hiện không thể thanh toán')
        self.assertNotContains(response, 'Thanh toán bằng ví')

    def test_payment_deadline_not_reset_on_refresh(self):
        deadline = timezone.now() + timedelta(minutes=7)
        self.booking.payment_deadline = deadline
        self.booking.save(update_fields=['payment_deadline', 'updated_at'])
        self.client.force_login(self.customer)

        self.client.get(self._checkout_url())
        self.client.get(self._checkout_url())

        self.booking.refresh_from_db()
        self.assertEqual(self.booking.payment_deadline, deadline)

    def test_expired_pending_booking_is_cancelled_when_opening_checkout(self):
        self.booking.payment_deadline = timezone.now() - timedelta(minutes=1)
        self.booking.save(update_fields=['payment_deadline', 'updated_at'])
        self.client.force_login(self.customer)

        response = self.client.get(self._checkout_url(), follow=True)

        self.assertRedirects(response, reverse('bookings:booking_detail', kwargs={'pk': self.booking.pk}))
        self.assertContains(response, 'Đơn đặt sân đã quá hạn thanh toán và đã bị hủy.')
        self.assertNotContains(response, 'Thanh toán bằng ví')
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, Booking.CANCELLED)

    def test_multi_slot_checkout_shows_each_timeslot(self):
        self.booking.total_amount = Decimal('200000.00')
        self.booking.payment_deadline = timezone.now() + timedelta(minutes=10)
        self.booking.save(update_fields=['total_amount', 'payment_deadline', 'updated_at'])
        self._add_slot(self.booking, time(8, 0), time(9, 0), Decimal('100000.00'))
        self._add_slot(self.booking, time(9, 0), time(10, 0), Decimal('100000.00'))
        self.client.force_login(self.customer)

        response = self.client.get(self._checkout_url())

        self.assertContains(response, '08:00-09:00')
        self.assertContains(response, '09:00-10:00')
        self.assertContains(response, '200000đ')

    def test_legacy_post_pay_does_not_mark_booking_paid(self):
        self.booking.payment_deadline = timezone.now() + timedelta(minutes=10)
        self.booking.save(update_fields=['payment_deadline', 'updated_at'])
        self.client.force_login(self.customer)

        response = self.client.post(self._pay_url())

        self.assertRedirects(
            response,
            reverse('payments:booking_checkout', kwargs={'booking_pk': self.booking.pk}),
            fetch_redirect_response=False,
        )
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, Booking.PENDING)

    def test_legacy_post_pay_for_expired_booking_does_not_mark_paid(self):
        self.booking.payment_deadline = timezone.now() - timedelta(minutes=1)
        self.booking.save(update_fields=['payment_deadline', 'updated_at'])
        self.client.force_login(self.customer)

        response = self.client.post(
            self._pay_url(),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, Booking.CANCELLED)

    def test_pay_get_not_allowed(self):
        self.client.force_login(self.customer)
        response = self.client.get(self._pay_url())
        self.assertEqual(response.status_code, 405)

    def test_other_customer_cannot_pay_booking(self):
        self.client.force_login(self.other_customer)
        response = self.client.post(self._pay_url(), follow=True)
        self.assertEqual(response.status_code, 404)
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, Booking.PENDING)


class RealBookingTemplateCompileTests(SimpleTestCase):
    """Guard against multi-line template tags that crash the real templates.

    The other booking tests swap in stub templates, so a syntax error in the real
    ``booking_history.html`` / detail templates would otherwise go unnoticed. These
    use the project's real template engine (no ``override_settings``).
    """

    def test_real_booking_templates_compile(self):
        from django.template import TemplateSyntaxError
        from django.template.loader import get_template

        templates = [
            'bookings/booking_history.html',
            'bookings/booking_detail.html',
            'bookings/booking_list.html',
            'bookings/booking_form.html',
            'bookings/booking_checkout.html',
            'bookings/partials/_booking_detail_content.html',
            'payments/booking_checkout.html',
        ]
        for name in templates:
            with self.subTest(template=name):
                try:
                    get_template(name)
                except TemplateSyntaxError as exc:  # pragma: no cover - failure path
                    self.fail(f'{name} failed to compile: {exc}')


class BookingHistoryRealTemplateTests(TestCase):
    """Render the real history page (no stub templates) to verify it loads and
    that each booking's actions respect the booking status / permissions."""

    def setUp(self):
        User = get_user_model()
        self.customer = User.objects.create_user(
            username='hist-customer', email='hist-customer@example.com', password='password',
        )
        self.other_customer = User.objects.create_user(
            username='hist-other', email='hist-other@example.com', password='password',
        )
        self.owner_user = User.objects.create_user(
            username='hist-owner', email='hist-owner@example.com', password='password',
        )
        self.admin_user = User.objects.create_user(
            username='hist-admin', email='hist-admin@example.com', password='password',
        )
        self.staff_user = User.objects.create_user(
            username='hist-staff', email='hist-staff@example.com', password='password',
        )
        self.owner_profile = OwnerProfile.objects.create(
            user=self.owner_user, business_name='History Owner',
        )
        owner_role, _ = Role.objects.get_or_create(name=Role.OWNER)
        admin_role, _ = Role.objects.get_or_create(name=Role.ADMIN)
        staff_role, _ = Role.objects.get_or_create(name=Role.STAFF)
        UserRole.objects.update_or_create(user=self.owner_user, defaults={'role': owner_role})
        UserRole.objects.update_or_create(user=self.admin_user, defaults={'role': admin_role})
        UserRole.objects.update_or_create(user=self.staff_user, defaults={'role': staff_role})
        self.sport = Sport.objects.create(name='HistSport', slug='hist-sport')
        self.field_type = FieldType.objects.create(
            sport=self.sport, name='Hist Court', slug='hist-court', player_count=2,
        )
        self.venue = Venue.objects.create(
            owner=self.owner_profile, name='History Venue', address='1 History Street',
        )
        self.other_venue = Venue.objects.create(
            owner=self.owner_profile, name='Private Other Venue', address='2 History Street',
        )
        self.field = Field.objects.create(
            venue=self.venue, field_type=self.field_type, name='History Court', status='ACTIVE',
        )
        self.other_field = Field.objects.create(
            venue=self.other_venue, field_type=self.field_type, name='Private Other Court', status='ACTIVE',
        )
        StaffProfile.objects.create(user=self.staff_user, owner=self.owner_profile, venue=self.venue)

    def _make_booking(self, user, status, venue=None, field=None, days=10):
        venue = venue or self.venue
        field = field or self.field
        package = BookingPackage.objects.create(
            user=user, package_type=BookingPackage.SINGLE, start_date=future_date(days),
        )
        booking = Booking.objects.create(
            booking_package=package, venue=venue, field=field,
            booking_date=future_date(days), status=status,
            booking_channel=Booking.WEB, total_amount=Decimal('120000.00'),
        )
        BookingSlot.objects.create(
            booking=booking, start_time=time(9, 0), end_time=time(10, 0), price=Decimal('120000.00'),
        )
        return booking

    def _age_booking(self, booking, minutes):
        Booking.objects.filter(pk=booking.pk).update(
            created_at=timezone.now() - timedelta(minutes=minutes),
        )
        booking.refresh_from_db()
        return booking

    def test_history_page_loads_for_customer(self):
        self._make_booking(self.customer, Booking.PENDING)
        self.client.force_login(self.customer)
        response = self.client.get(reverse('bookings:booking_history'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'History Venue')
        self.assertContains(response, 'History Court')

    def test_pending_booking_shows_detail_pay_and_cancel(self):
        booking = self._make_booking(self.customer, Booking.PENDING)
        self.client.force_login(self.customer)
        response = self.client.get(reverse('bookings:booking_history'))

        detail_url = reverse('bookings:booking_detail', kwargs={'pk': booking.pk})
        checkout_url = reverse('payments:booking_checkout', kwargs={'booking_pk': booking.pk})
        cancel_url = reverse('bookings:booking_cancel', kwargs={'pk': booking.pk})
        self.assertContains(response, f'href="{detail_url}"')
        self.assertContains(response, f'href="{checkout_url}"')
        self.assertContains(response, f'action="{cancel_url}"')
        # Payable row: whole-row click targets the checkout, not the detail.
        self.assertContains(response, f'data-target-url="{checkout_url}"')

    def test_paid_booking_hides_pay_and_cancel(self):
        booking = self._make_booking(self.customer, Booking.PAID)
        self.client.force_login(self.customer)
        response = self.client.get(reverse('bookings:booking_history'))

        detail_url = reverse('bookings:booking_detail', kwargs={'pk': booking.pk})
        checkout_url = reverse('payments:booking_checkout', kwargs={'booking_pk': booking.pk})
        cancel_url = reverse('bookings:booking_cancel', kwargs={'pk': booking.pk})
        self.assertContains(response, f'href="{detail_url}"')
        self.assertNotContains(response, f'href="{checkout_url}"')
        self.assertNotContains(response, f'action="{cancel_url}"')

    def test_cancelled_booking_hides_pay_and_cancel(self):
        booking = self._make_booking(self.customer, Booking.CANCELLED)
        self.client.force_login(self.customer)
        response = self.client.get(reverse('bookings:booking_history'))

        checkout_url = reverse('payments:booking_checkout', kwargs={'booking_pk': booking.pk})
        cancel_url = reverse('bookings:booking_cancel', kwargs={'pk': booking.pk})
        self.assertNotContains(response, f'href="{checkout_url}"')
        self.assertNotContains(response, f'action="{cancel_url}"')

    def test_pending_booking_shows_continue_payment_label(self):
        self._make_booking(self.customer, Booking.PENDING)
        self.client.force_login(self.customer)
        response = self.client.get(reverse('bookings:booking_history'))
        self.assertContains(response, 'Tiếp tục thanh toán')

    def test_legacy_null_deadline_expired_pending_booking_hides_continue_payment(self):
        booking = self._age_booking(self._make_booking(self.customer, Booking.PENDING), 20)
        checkout_url = reverse('payments:booking_checkout', kwargs={'booking_pk': booking.pk})
        self.client.force_login(self.customer)

        response = self.client.get(reverse('bookings:booking_history'))

        self.assertEqual(response.status_code, 200)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.CANCELLED)
        self.assertContains(response, booking.get_status_display())
        self.assertNotContains(response, 'Tiếp tục thanh toán')
        self.assertNotContains(response, f'href="{checkout_url}"')

    def test_customer_paid_booking_shows_invoice_action(self):
        booking = self._make_booking(self.customer, Booking.PAID)
        self.client.force_login(self.customer)
        response = self.client.get(reverse('bookings:booking_history'))

        invoice_url = reverse('payments:booking_invoice', kwargs={'booking_pk': booking.pk})
        checkout_url = reverse('payments:booking_checkout', kwargs={'booking_pk': booking.pk})
        self.assertContains(response, f'href="{invoice_url}"')
        self.assertContains(response, 'Xem hóa đơn')
        self.assertContains(response, f'data-target-url="{invoice_url}"')
        self.assertNotContains(response, f'href="{checkout_url}"')

    def test_customer_booking_with_completed_payment_shows_invoice_action(self):
        # Booking still PENDING but a completed Payment exists -> treated as paid.
        booking = self._make_booking(self.customer, Booking.PENDING)
        Payment.objects.create(
            booking=booking,
            method=Payment.Method.WALLET,
            payment_type=Payment.PaymentType.FINAL,
            amount=booking.total_amount,
            status=Payment.Status.COMPLETED,
        )
        self.client.force_login(self.customer)
        response = self.client.get(reverse('bookings:booking_history'))

        invoice_url = reverse('payments:booking_invoice', kwargs={'booking_pk': booking.pk})
        checkout_url = reverse('payments:booking_checkout', kwargs={'booking_pk': booking.pk})
        self.assertContains(response, f'href="{invoice_url}"')
        self.assertNotContains(response, f'href="{checkout_url}"')

    def test_owner_sees_invoice_action_for_paid_booking_in_own_venue(self):
        booking = self._make_booking(self.customer, Booking.PAID)
        self.client.force_login(self.owner_user)
        response = self.client.get(reverse('bookings:booking_history'))

        invoice_url = reverse('payments:booking_invoice', kwargs={'booking_pk': booking.pk})
        self.assertContains(response, f'href="{invoice_url}"')
        self.assertContains(response, 'Xem hóa đơn')

    def test_admin_sees_invoice_action_for_paid_booking(self):
        booking = self._make_booking(self.customer, Booking.PAID)
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse('bookings:booking_history'))

        invoice_url = reverse('payments:booking_invoice', kwargs={'booking_pk': booking.pk})
        self.assertContains(response, f'href="{invoice_url}"')

    def test_history_does_not_leak_other_customers_booking(self):
        own = self._make_booking(self.customer, Booking.PENDING)
        other = self._make_booking(
            self.other_customer, Booking.PENDING, venue=self.other_venue, field=self.other_field,
        )
        self.client.force_login(self.customer)
        response = self.client.get(reverse('bookings:booking_history'))

        self.assertContains(response, str(own.pk))
        self.assertNotContains(response, str(other.pk))
        self.assertNotContains(response, 'Private Other Venue')

    def test_privileged_history_hides_customer_payment_link_for_managed_booking(self):
        booking = self._make_booking(self.customer, Booking.PENDING)
        checkout_url = reverse('payments:booking_checkout', kwargs={'booking_pk': booking.pk})

        for user in (self.owner_user, self.admin_user, self.staff_user):
            with self.subTest(user=user.email):
                self.client.force_login(user)
                response = self.client.get(reverse('bookings:booking_history'))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'History Venue')
                self.assertContains(response, 'History Court')
                self.assertNotContains(response, f'href="{checkout_url}"')
                self.client.logout()

    def test_owner_detail_hides_customer_payment_link_for_managed_booking(self):
        booking = self._make_booking(self.customer, Booking.PENDING)
        checkout_url = reverse('payments:booking_checkout', kwargs={'booking_pk': booking.pk})
        self.client.force_login(self.owner_user)

        response = self.client.get(reverse('bookings:owner_booking_detail', kwargs={'pk': booking.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'History Venue')
        self.assertNotContains(response, f'href="{checkout_url}"')

    def test_customer_cannot_open_other_customers_detail_real_template(self):
        other = self._make_booking(
            self.other_customer, Booking.PENDING, venue=self.other_venue, field=self.other_field,
        )
        self.client.force_login(self.customer)
        response = self.client.get(reverse('bookings:booking_detail', kwargs={'pk': other.pk}))
        self.assertEqual(response.status_code, 404)

    def test_customer_detail_page_loads_real_template(self):
        booking = self._make_booking(self.customer, Booking.PENDING)
        self.client.force_login(self.customer)
        response = self.client.get(reverse('bookings:booking_detail', kwargs={'pk': booking.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'History Venue')
        self.assertContains(response, booking.get_status_display())


class BookingPaymentTimeoutTests(ScopedBookingTestCase):
    """Feature #2 — the 10-minute hold is handled entirely inside bookings."""

    def setUp(self):
        User = get_user_model()
        self.customer = User.objects.create_user(
            username='timeout-customer', email='timeout-customer@example.com', password='password',
        )
        self.owner_user = User.objects.create_user(
            username='timeout-owner', email='timeout-owner@example.com', password='password',
        )
        self.owner_profile = OwnerProfile.objects.create(
            user=self.owner_user, business_name='Timeout Owner',
        )
        self.sport = Sport.objects.create(name='TimeoutSport', slug='timeout-sport')
        self.field_type = FieldType.objects.create(
            sport=self.sport, name='Timeout Court', slug='timeout-court', player_count=2,
        )
        self.venue = Venue.objects.create(
            owner=self.owner_profile, name='Timeout Venue', address='1 Timeout Street', status='ACTIVE',
        )
        self.field = Field.objects.create(
            venue=self.venue, field_type=self.field_type, name='Timeout Court 1', status='ACTIVE',
        )

    def _make_booking(self, status=Booking.PENDING, deadline_minutes=BOOKING_PAYMENT_TIMEOUT_MINUTES,
                      start=time(9, 0), end=time(10, 0), days=10, user=None):
        user = user or self.customer
        package = BookingPackage.objects.create(
            user=user, package_type=BookingPackage.SINGLE, start_date=future_date(days),
        )
        deadline = None
        if deadline_minutes is not None:
            deadline = timezone.now() + timedelta(minutes=deadline_minutes)
        booking = Booking.objects.create(
            booking_package=package, venue=self.venue, field=self.field,
            booking_date=future_date(days), status=status, booking_channel=Booking.WEB,
            total_amount=Decimal('120000.00'), payment_deadline=deadline,
        )
        BookingSlot.objects.create(
            booking=booking, start_time=start, end_time=end, price=Decimal('120000.00'),
        )
        return booking

    def _age_booking(self, booking, minutes):
        created_at = timezone.now() - timedelta(minutes=minutes)
        Booking.objects.filter(pk=booking.pk).update(created_at=created_at)
        booking.refresh_from_db()
        return booking

    def test_cancel_expired_pending_bookings_cancels_expired(self):
        booking = self._make_booking(deadline_minutes=-1)
        cancelled = cancel_expired_pending_bookings()
        self.assertEqual(cancelled, 1)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.CANCELLED)

    def test_legacy_null_deadline_pending_booking_older_than_timeout_cannot_pay(self):
        booking = self._age_booking(self._make_booking(deadline_minutes=None), 20)

        self.assertIsNone(booking.payment_deadline)
        self.assertFalse(booking.can_pay())

    def test_legacy_null_deadline_pending_booking_inside_timeout_can_pay(self):
        booking = self._age_booking(self._make_booking(deadline_minutes=None), 5)

        self.assertIsNone(booking.payment_deadline)
        self.assertTrue(booking.can_pay())
        cancelled = cancel_expired_pending_bookings()
        self.assertEqual(cancelled, 0)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.PENDING)

    def test_cancel_expired_pending_bookings_cancels_legacy_null_deadline(self):
        booking = self._age_booking(self._make_booking(deadline_minutes=None), 20)

        cancelled = cancel_expired_pending_bookings()

        self.assertEqual(cancelled, 1)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.CANCELLED)

    def test_non_expired_pending_booking_keeps_slot(self):
        booking = self._make_booking(deadline_minutes=5)
        cancelled = cancel_expired_pending_bookings()
        self.assertEqual(cancelled, 0)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.PENDING)

    def test_paid_booking_is_not_cancelled_by_timeout(self):
        booking = self._make_booking(status=Booking.PAID, deadline_minutes=-1)
        cancel_expired_pending_bookings()
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.PAID)

    def test_paid_legacy_null_deadline_booking_is_not_cancelled_by_timeout(self):
        booking = self._age_booking(self._make_booking(status=Booking.PAID, deadline_minutes=None), 20)

        cancelled = cancel_expired_pending_bookings()

        self.assertEqual(cancelled, 0)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.PAID)

    def test_expired_booking_frees_its_slot(self):
        booking = self._make_booking(deadline_minutes=-1)
        # Held while still pending.
        self.assertFalse(is_time_range_available(self.field, booking.booking_date, time(9, 0), time(10, 0)))
        cancel_expired_pending_bookings()
        # Freed once cancelled.
        self.assertTrue(is_time_range_available(self.field, booking.booking_date, time(9, 0), time(10, 0)))

    def test_cancel_expired_booking_if_needed_and_can_pay(self):
        booking = self._make_booking(deadline_minutes=-1)
        self.assertTrue(cancel_expired_booking_if_needed(booking))
        self.assertFalse(booking.can_pay())
        # Idempotent: a second call does nothing.
        self.assertFalse(cancel_expired_booking_if_needed(booking))

    def test_cancel_expired_booking_if_needed_cancels_legacy_null_deadline(self):
        booking = self._age_booking(self._make_booking(deadline_minutes=None), 20)

        self.assertTrue(cancel_expired_booking_if_needed(booking))
        self.assertFalse(booking.can_pay())
        self.assertEqual(booking.status, Booking.CANCELLED)

    def test_checkout_view_cancels_expired_and_redirects_to_detail(self):
        booking = self._make_booking(deadline_minutes=-1)
        self.client.force_login(self.customer)
        response = self.client.get(
            reverse('payments:booking_checkout', kwargs={'booking_pk': booking.pk}),
            follow=True,
        )
        # Redirects to detail so the user sees why it lapsed without rendering checkout.
        self.assertEqual(response.status_code, 200)
        self.assertRedirects(response, reverse('bookings:booking_detail', kwargs={'pk': booking.pk}))
        self.assertNotContains(
            response,
            'Thanh toán bằng ví',
        )
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.CANCELLED)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertTrue(any('quá hạn' in m for m in messages))

    def test_checkout_view_cancels_legacy_null_deadline_and_redirects_to_detail(self):
        booking = self._age_booking(self._make_booking(deadline_minutes=None), 20)
        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('payments:booking_checkout', kwargs={'booking_pk': booking.pk}),
            follow=True,
        )

        self.assertRedirects(response, reverse('bookings:booking_detail', kwargs={'pk': booking.pk}))
        self.assertNotContains(response, 'Thanh toán bằng ví')
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.CANCELLED)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertTrue(any('quá hạn' in m for m in messages))

    def test_compat_checkout_route_cancels_legacy_null_deadline(self):
        booking = self._age_booking(self._make_booking(deadline_minutes=None), 20)
        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('bookings:booking_checkout', kwargs={'booking_pk': booking.pk}),
            follow=True,
        )

        self.assertRedirects(response, reverse('bookings:booking_detail', kwargs={'pk': booking.pk}))
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.CANCELLED)

    def test_booking_status_endpoint_cancels_expired_pending_booking(self):
        booking = self._make_booking(deadline_minutes=-1)
        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('bookings:booking_status', kwargs={'pk': booking.pk}),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            HTTP_ACCEPT='application/json',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.CANCELLED)
        self.assertEqual(payload['status'], Booking.CANCELLED)
        self.assertFalse(payload['can_pay'])

    def test_history_view_cancels_expired_pending(self):
        booking = self._make_booking(deadline_minutes=-1)
        self.client.force_login(self.customer)
        response = self.client.get(reverse('bookings:booking_history'))
        self.assertEqual(response.status_code, 200)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.CANCELLED)

    def test_create_booking_sets_payment_deadline(self):
        before = timezone.now()
        booking = create_booking(
            user=self.customer,
            field=self.field,
            booking_date=future_date(12),
            start_time=time(9, 0),
            end_time=time(10, 0),
            price=Decimal('120000.00'),
        )
        self.assertIsNotNone(booking.payment_deadline)
        expected = before + timedelta(minutes=BOOKING_PAYMENT_TIMEOUT_MINUTES)
        # Allow a little execution slack.
        self.assertGreaterEqual(booking.payment_deadline, expected - timedelta(seconds=30))
        self.assertLessEqual(booking.payment_deadline, expected + timedelta(seconds=60))

    def test_management_command_cancels_expired_bookings(self):
        from django.core.management import call_command

        booking = self._make_booking(deadline_minutes=-1)
        call_command('cancel_expired_bookings')
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.CANCELLED)

    def test_management_command_cancels_legacy_null_deadline_bookings(self):
        from django.core.management import call_command

        booking = self._age_booking(self._make_booking(deadline_minutes=None), 20)
        call_command('cancel_expired_bookings')
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.CANCELLED)

    def test_get_payment_deadline_is_ten_minutes(self):
        now = timezone.now()
        self.assertEqual(get_payment_deadline(now), now + timedelta(minutes=10))


class BookingPromotionTests(TestCase):
    """Mã giảm giá trên trang chi tiết booking (real templates)."""

    def setUp(self):
        User = get_user_model()
        self.customer = User.objects.create_user(
            username='promo-customer', email='promo-customer@example.com', password='password',
        )
        self.other_customer = User.objects.create_user(
            username='promo-other', email='promo-other@example.com', password='password',
        )
        self.owner_user = User.objects.create_user(
            username='promo-owner', email='promo-owner@example.com', password='password',
        )
        self.owner_profile = OwnerProfile.objects.create(
            user=self.owner_user, business_name='Promo Owner',
        )
        self.sport = Sport.objects.create(name='PromoSport', slug='promo-sport')
        self.field_type = FieldType.objects.create(
            sport=self.sport, name='Promo Court', slug='promo-court', player_count=2,
        )
        self.venue = Venue.objects.create(
            owner=self.owner_profile, name='Promo Venue', address='1 Promo Street', status='ACTIVE',
        )
        self.other_venue = Venue.objects.create(
            owner=self.owner_profile, name='Other Promo Venue', address='2 Promo Street', status='ACTIVE',
        )
        self.field = Field.objects.create(
            venue=self.venue, field_type=self.field_type, name='Promo Field', status='ACTIVE',
        )
        self.other_field = Field.objects.create(
            venue=self.other_venue, field_type=self.field_type, name='Other Promo Field', status='ACTIVE',
        )

    def _make_booking(
        self,
        *,
        user=None,
        status=Booking.PENDING,
        court_price=Decimal('200000.00'),
        deadline_minutes=10,
        venue=None,
        field=None,
        days=14,
    ):
        user = user or self.customer
        venue = venue or self.venue
        field = field or self.field
        package = BookingPackage.objects.create(
            user=user, package_type=BookingPackage.SINGLE, start_date=future_date(days),
        )
        deadline = None
        if deadline_minutes is not None:
            deadline = timezone.now() + timedelta(minutes=deadline_minutes)
        booking = Booking.objects.create(
            booking_package=package, venue=venue, field=field,
            booking_date=future_date(days), status=status,
            booking_channel=Booking.WEB, total_amount=court_price,
            payment_deadline=deadline,
        )
        BookingSlot.objects.create(
            booking=booking, start_time=time(9, 0), end_time=time(10, 0), price=court_price,
        )
        return booking

    def _make_promotion(
        self,
        *,
        code='SAVE50',
        discount_type=Promotion.DiscountType.FIXED,
        discount_value=Decimal('50000'),
        max_discount_amount=None,
        min_order_value=Decimal('0'),
        venue='__default__',
        quantity=10,
        used_quantity=0,
        start_offset=-10,
        end_offset=10,
        is_active=True,
    ):
        if venue == '__default__':
            venue = self.venue
        today = timezone.localdate()
        return Promotion.objects.create(
            venue=venue,
            code=code,
            discount_type=discount_type,
            discount_value=discount_value,
            max_discount_amount=max_discount_amount,
            min_order_value=min_order_value,
            start_date=today + timedelta(days=start_offset),
            end_date=today + timedelta(days=end_offset),
            quantity=quantity,
            used_quantity=used_quantity,
            is_active=is_active,
        )

    def _make_multivenue_promotion(self, *, code='MULTIVENUE', venues=None, **kwargs):
        promotion = self._make_promotion(code=code, venue=None, **kwargs)
        for venue in venues or [self.venue]:
            PromotionVenue.objects.create(promotion=promotion, venue=venue)
        return promotion

    def _apply_url(self, booking):
        return reverse('bookings:booking_promotion_apply', kwargs={'pk': booking.pk})

    def _remove_url(self, booking):
        return reverse('bookings:booking_promotion_remove', kwargs={'pk': booking.pk})

    def _detail_url(self, booking):
        return reverse('bookings:booking_detail', kwargs={'pk': booking.pk})

    # 1. Ô nhập mã hiển thị khi booking PENDING chưa hết hạn.
    def test_customer_sees_promotion_input_for_pending_booking(self):
        booking = self._make_booking()
        self.client.force_login(self.customer)
        response = self.client.get(self._detail_url(booking))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Mã giảm giá')
        self.assertContains(response, 'Nhập mã giảm giá')
        self.assertContains(response, 'Áp dụng')

    # 2. Áp dụng mã hợp lệ thành công.
    def test_apply_valid_promotion(self):
        booking = self._make_booking(court_price=Decimal('200000.00'))
        promo = self._make_promotion(discount_value=Decimal('50000'), min_order_value=Decimal('100000'))
        self.client.force_login(self.customer)
        response = self.client.post(self._apply_url(booking), {'promotion_code': 'SAVE50'})
        self.assertRedirects(response, self._detail_url(booking))
        self.assertTrue(BookingPromotion.objects.filter(booking=booking, promotion=promo).exists())
        promo.refresh_from_db()
        booking.refresh_from_db()
        self.assertEqual(promo.used_quantity, 1)
        self.assertEqual(booking.total_amount, Decimal('150000.00'))

    def test_active_multivenue_promotion_applies_to_matching_venue(self):
        booking = self._make_booking(court_price=Decimal('200000.00'))
        promo = self._make_multivenue_promotion(
            code='MATCHVENUE',
            venues=[self.venue],
            discount_value=Decimal('40000'),
        )

        apply_promotion_to_booking(booking, 'MATCHVENUE', user=self.customer)

        booking.refresh_from_db()
        promo.refresh_from_db()
        self.assertEqual(booking.total_amount, Decimal('160000.00'))
        self.assertEqual(promo.used_quantity, 1)

    def test_inactive_promotion_rejected(self):
        booking = self._make_booking()
        self._make_multivenue_promotion(code='INACTIVE', venues=[self.venue], is_active=False)

        with self.assertRaises(ValidationError):
            validate_promotion_for_booking(booking, 'INACTIVE', user=self.customer)

    def test_multivenue_promotion_applies_to_any_linked_venue(self):
        other_booking = self._make_booking(
            venue=self.other_venue,
            field=self.other_field,
            court_price=Decimal('200000.00'),
        )
        self._make_multivenue_promotion(
            code='BOTHVENUES',
            venues=[self.venue, self.other_venue],
            discount_value=Decimal('30000'),
        )

        apply_promotion_to_booking(other_booking, 'BOTHVENUES', user=self.customer)

        other_booking.refresh_from_db()
        self.assertEqual(other_booking.total_amount, Decimal('170000.00'))

    def test_multivenue_promotion_rejects_unlinked_venue(self):
        booking = self._make_booking()
        self._make_multivenue_promotion(
            code='ONLYOTHER',
            venues=[self.other_venue],
            discount_value=Decimal('30000'),
        )

        with self.assertRaises(ValidationError):
            validate_promotion_for_booking(booking, 'ONLYOTHER', user=self.customer)

    def test_legacy_single_venue_promotion_still_applies(self):
        booking = self._make_booking(court_price=Decimal('200000.00'))
        self._make_promotion(code='LEGACY', venue=self.venue, discount_value=Decimal('25000'))

        apply_promotion_to_booking(booking, 'LEGACY', user=self.customer)

        booking.refresh_from_db()
        self.assertEqual(booking.total_amount, Decimal('175000.00'))

    # 3. Mã hết hạn bị từ chối.
    def test_expired_promotion_rejected(self):
        booking = self._make_booking()
        self._make_promotion(code='EXPIRED', start_offset=-30, end_offset=-1)
        with self.assertRaises(ValidationError):
            validate_promotion_for_booking(booking, 'EXPIRED', user=self.customer)

    # 4. Mã chưa tới ngày bắt đầu bị từ chối.
    def test_not_started_promotion_rejected(self):
        booking = self._make_booking()
        self._make_promotion(code='FUTURE', start_offset=1, end_offset=30)
        with self.assertRaises(ValidationError):
            validate_promotion_for_booking(booking, 'FUTURE', user=self.customer)

    # 5. Mã hết quantity bị từ chối.
    def test_exhausted_promotion_rejected(self):
        booking = self._make_booking()
        self._make_promotion(code='SOLDOUT', quantity=5, used_quantity=5)
        with self.assertRaises(ValidationError):
            validate_promotion_for_booking(booking, 'SOLDOUT', user=self.customer)

    # 6. Mã của venue khác bị từ chối.
    def test_other_venue_promotion_rejected(self):
        booking = self._make_booking()
        self._make_promotion(code='OTHERVENUE', venue=self.other_venue)
        with self.assertRaises(ValidationError):
            validate_promotion_for_booking(booking, 'OTHERVENUE', user=self.customer)

    # 7. Mã toàn hệ thống (venue=None) áp dụng được.
    def test_system_wide_promotion_applies(self):
        booking = self._make_booking(court_price=Decimal('200000.00'))
        self._make_promotion(code='GLOBAL', venue=None, discount_value=Decimal('40000'))
        apply_promotion_to_booking(booking, 'GLOBAL', user=self.customer)
        booking.refresh_from_db()
        self.assertEqual(booking.total_amount, Decimal('160000.00'))

    # 8. Không đạt min_order_value bị từ chối.
    def test_min_order_not_met_rejected(self):
        booking = self._make_booking(court_price=Decimal('50000.00'))
        self._make_promotion(code='BIGORDER', min_order_value=Decimal('100000'))
        with self.assertRaises(ValidationError):
            validate_promotion_for_booking(booking, 'BIGORDER', user=self.customer)

    # 9. Discount phần trăm có max_discount_amount tính đúng.
    def test_percentage_with_max_discount(self):
        booking = self._make_booking(court_price=Decimal('200000.00'))
        self._make_promotion(
            code='PCT20',
            discount_type=Promotion.DiscountType.PERCENTAGE,
            discount_value=Decimal('20'),
            max_discount_amount=Decimal('30000'),
        )
        booking_promotion = apply_promotion_to_booking(booking, 'PCT20', user=self.customer)
        # 20% của 200000 = 40000, bị cap còn 30000.
        self.assertEqual(booking_promotion.discount_amount_applied, Decimal('30000.00'))
        booking.refresh_from_db()
        self.assertEqual(booking.total_amount, Decimal('170000.00'))

    # 10. Discount cố định không vượt quá subtotal.
    def test_fixed_discount_capped_at_subtotal(self):
        booking = self._make_booking(court_price=Decimal('200000.00'))
        self._make_promotion(
            code='HUGE',
            discount_type=Promotion.DiscountType.FIXED,
            discount_value=Decimal('500000'),
        )
        booking_promotion = apply_promotion_to_booking(booking, 'HUGE', user=self.customer)
        self.assertEqual(booking_promotion.discount_amount_applied, Decimal('200000.00'))
        booking.refresh_from_db()
        self.assertEqual(booking.total_amount, Decimal('0.00'))

    # 11. Không cho apply vào booking PAID/CANCELLED.
    def test_cannot_apply_to_paid_or_cancelled(self):
        for status in (Booking.PAID, Booking.CANCELLED):
            with self.subTest(status=status):
                booking = self._make_booking(status=status)
                self._make_promotion(code=f'CODE{status}')
                with self.assertRaises(ValidationError):
                    validate_promotion_for_booking(booking, f'CODE{status}', user=self.customer)

    # 12. Không cho apply vào booking PENDING nhưng quá payment_deadline.
    def test_cannot_apply_when_past_deadline(self):
        booking = self._make_booking(deadline_minutes=-1)
        self._make_promotion(code='LATE')
        with self.assertRaises(ValidationError):
            validate_promotion_for_booking(booking, 'LATE', user=self.customer)

    # 13. User khác không apply/remove được: 404.
    def test_other_user_gets_404_on_apply_and_remove(self):
        booking = self._make_booking()
        self._make_promotion(code='SAVE50')
        self.client.force_login(self.other_customer)
        apply_response = self.client.post(self._apply_url(booking), {'promotion_code': 'SAVE50'})
        self.assertEqual(apply_response.status_code, 404)
        remove_response = self.client.post(self._remove_url(booking))
        self.assertEqual(remove_response.status_code, 404)

    # 14. Gỡ mã thành công.
    def test_remove_promotion_success(self):
        booking = self._make_booking(court_price=Decimal('200000.00'))
        promo = self._make_promotion(discount_value=Decimal('50000'))
        apply_promotion_to_booking(booking, 'SAVE50', user=self.customer)
        promo.refresh_from_db()
        self.assertEqual(promo.used_quantity, 1)

        self.client.force_login(self.customer)
        response = self.client.post(self._remove_url(booking))
        self.assertRedirects(response, self._detail_url(booking))

        booking.refresh_from_db()
        promo.refresh_from_db()
        self.assertFalse(BookingPromotion.objects.filter(booking=booking).exists())
        self.assertEqual(promo.used_quantity, 0)
        self.assertEqual(booking.total_amount, get_booking_subtotal(booking))
        self.assertEqual(booking.total_amount, Decimal('200000.00'))

    # 15. Không cho áp dụng mã thứ hai nếu booking đã có mã.
    def test_cannot_apply_second_promotion(self):
        booking = self._make_booking()
        self._make_promotion(code='FIRST', discount_value=Decimal('20000'))
        self._make_promotion(code='SECOND', discount_value=Decimal('30000'))
        apply_promotion_to_booking(booking, 'FIRST', user=self.customer)
        with self.assertRaises(ValidationError):
            validate_promotion_for_booking(booking, 'SECOND', user=self.customer)

    # 16. Template detail render không lỗi khi đã có mã.
    def test_detail_template_renders_with_applied_promotion(self):
        booking = self._make_booking(court_price=Decimal('200000.00'))
        apply_promotion_to_booking(
            booking,
            self._make_promotion(discount_value=Decimal('50000')).code,
            user=self.customer,
        )
        self.client.force_login(self.customer)
        response = self.client.get(self._detail_url(booking))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Đã áp dụng')
        self.assertContains(response, 'SAVE50')
        self.assertContains(response, 'Gỡ mã')

