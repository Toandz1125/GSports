"""Promotion helpers for bookings.

Tách riêng khỏi ``services.py`` để giữ logic khuyến mãi trên booking gọn gàng.
Toàn bộ tính toán tiền dùng ``Decimal`` (không dùng ``float``) và mọi thay đổi
số lượng mã / tổng tiền được bọc trong ``transaction.atomic()`` với
``select_for_update()`` để tránh vượt quá ``quantity`` khi nhiều người áp cùng lúc.
"""

from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.payments.models import Promotion
from .models import BookingPromotion


MONEY_QUANTIZER = Decimal('0.01')

PROMOTION_NOT_FOUND_ERROR = 'Mã không hợp lệ hoặc đã hết hạn'
PROMOTION_INACTIVE_ERROR = 'Mã không hợp lệ hoặc đã hết hạn'
PROMOTION_EXPIRED_ERROR = 'Mã không hợp lệ hoặc đã hết hạn'
PROMOTION_EXHAUSTED_ERROR = 'Mã giảm giá đã hết lượt sử dụng.'
PROMOTION_WRONG_VENUE_ERROR = 'Mã giảm giá không áp dụng cho cơ sở này.'
PROMOTION_MIN_ORDER_ERROR = 'Đơn chưa đạt giá trị tối thiểu để áp dụng mã'
PROMOTION_BOOKING_NOT_PAYABLE_ERROR = 'Booking hiện không thể áp dụng mã giảm giá.'
PROMOTION_ALREADY_APPLIED_ERROR = 'Booking đã có mã giảm giá, hãy gỡ mã hiện tại trước.'
PROMOTION_REMOVE_BLOCKED_ERROR = 'Booking hiện không thể gỡ mã giảm giá.'


def _quantize_money(value):
    return Decimal(value).quantize(MONEY_QUANTIZER, rounding=ROUND_HALF_UP)


def get_booking_subtotal(booking):
    """Tổng tiền gốc = tiền sân (BookingSlot.price) + tiền dịch vụ.

    Cố tình KHÔNG dùng ``booking.total_amount`` để tránh giảm chồng nhiều lần khi
    tính lại discount.
    """
    court_total = sum(
        (slot.price for slot in booking.slots.all()),
        Decimal('0.00'),
    )
    service_total = sum(
        (
            (bs.quantity or 0) * (bs.unit_price or Decimal('0.00'))
            for bs in booking.services_ordered.all()
        ),
        Decimal('0.00'),
    )
    return _quantize_money(court_total + service_total)


def get_booking_discount(booking):
    """Tổng số tiền được giảm từ các BookingPromotion đã áp cho booking."""
    total = sum(
        (bp.discount_amount_applied for bp in booking.promotions_applied.all()),
        Decimal('0.00'),
    )
    return _quantize_money(total)


def recalculate_booking_total(booking, *, save=True):
    """Cập nhật ``booking.total_amount = max(0, subtotal - discount)``."""
    subtotal = get_booking_subtotal(booking)
    discount = get_booking_discount(booking)
    new_total = subtotal - discount
    if new_total < Decimal('0.00'):
        new_total = Decimal('0.00')
    new_total = _quantize_money(new_total)
    booking.total_amount = new_total
    if save:
        booking.save(update_fields=['total_amount', 'updated_at'])
    return new_total


def calculate_promotion_discount(promotion, subtotal):
    """Tính số tiền giảm cho ``promotion`` trên ``subtotal`` (Decimal)."""
    subtotal = Decimal(subtotal)
    if promotion.discount_type == Promotion.DiscountType.PERCENTAGE:
        discount = subtotal * Decimal(promotion.discount_value) / Decimal('100')
    else:
        discount = Decimal(promotion.discount_value)

    if promotion.max_discount_amount is not None:
        discount = min(discount, Decimal(promotion.max_discount_amount))

    # Discount không được vượt quá subtotal.
    discount = min(discount, subtotal)
    if discount < Decimal('0.00'):
        discount = Decimal('0.00')
    return _quantize_money(discount)


def _validate_promotion_state_for_booking(promotion, booking, *, today=None):
    today = today or timezone.localdate()

    if not promotion.is_active:
        raise ValidationError(PROMOTION_INACTIVE_ERROR)

    if not (promotion.start_date <= today <= promotion.end_date):
        raise ValidationError(PROMOTION_EXPIRED_ERROR)

    if promotion.used_quantity >= promotion.quantity:
        raise ValidationError(PROMOTION_EXHAUSTED_ERROR)

    if not promotion.applies_to_venue(booking.venue_id):
        raise ValidationError(PROMOTION_WRONG_VENUE_ERROR)


def validate_promotion_for_booking(booking, code, *, user=None):
    """Kiểm tra mã ``code`` có áp được cho ``booking`` không.

    Trả về ``(promotion, discount_amount)`` khi hợp lệ, ngược lại raise
    ``ValidationError`` với thông điệp tiếng Việt.
    """
    code = (code or '').strip()
    if not code:
        raise ValidationError(PROMOTION_NOT_FOUND_ERROR)

    # Không cho áp mã cho booking không thuộc user hiện tại.
    if user is not None and booking.booking_package.user_id != getattr(user, 'id', None):
        raise ValidationError(PROMOTION_BOOKING_NOT_PAYABLE_ERROR)

    # Booking phải còn thanh toán được (PENDING, chưa quá hạn).
    if not booking.can_pay():
        raise ValidationError(PROMOTION_BOOKING_NOT_PAYABLE_ERROR)

    # Mỗi booking chỉ 1 mã tại một thời điểm.
    if booking.promotions_applied.exists():
        raise ValidationError(PROMOTION_ALREADY_APPLIED_ERROR)

    try:
        promotion = Promotion.objects.prefetch_related('promotion_venues').get(code__iexact=code)
    except Promotion.DoesNotExist as exc:
        raise ValidationError(PROMOTION_NOT_FOUND_ERROR) from exc

    _validate_promotion_state_for_booking(promotion, booking)

    subtotal = get_booking_subtotal(booking)
    if subtotal < Decimal(promotion.min_order_value):
        raise ValidationError(PROMOTION_MIN_ORDER_ERROR)

    discount = calculate_promotion_discount(promotion, subtotal)
    return promotion, discount


def apply_promotion_to_booking(booking, code, user=None):
    """Áp mã ``code`` cho ``booking`` một cách an toàn.

    Khoá row promotion bằng ``select_for_update()`` và re-check số lượng bên trong
    transaction để không vượt quá ``quantity`` khi nhiều người áp cùng lúc.
    Trả về ``BookingPromotion`` vừa tạo.
    """
    with transaction.atomic():
        # Validate ngoài để lấy đúng promotion + thông điệp lỗi.
        promotion, _ = validate_promotion_for_booking(booking, code, user=user)

        # Lock lại row promotion và re-check lượt dùng trong transaction.
        promotion = (
            Promotion.objects
            .select_for_update()
            .prefetch_related('promotion_venues')
            .get(pk=promotion.pk)
        )
        _validate_promotion_state_for_booking(promotion, booking)

        subtotal = get_booking_subtotal(booking)
        if subtotal < Decimal(promotion.min_order_value):
            raise ValidationError(PROMOTION_MIN_ORDER_ERROR)
        discount = calculate_promotion_discount(promotion, subtotal)

        booking_promotion = BookingPromotion.objects.create(
            booking=booking,
            promotion=promotion,
            discount_amount_applied=discount,
        )
        promotion.used_quantity = promotion.used_quantity + 1
        promotion.save(update_fields=['used_quantity'])

        recalculate_booking_total(booking)
    return booking_promotion


def remove_promotion_from_booking(booking):
    """Gỡ mã khỏi ``booking`` (chỉ khi còn PENDING và can_pay)."""
    if not (booking.status == booking.PENDING and booking.can_pay()):
        raise ValidationError(PROMOTION_REMOVE_BLOCKED_ERROR)

    with transaction.atomic():
        applications = list(
            booking.promotions_applied.select_related('promotion')
        )
        for application in applications:
            promotion = Promotion.objects.select_for_update().get(
                pk=application.promotion_id,
            )
            application.delete()
            if promotion.used_quantity > 0:
                promotion.used_quantity = promotion.used_quantity - 1
                promotion.save(update_fields=['used_quantity'])

        recalculate_booking_total(booking)
    return booking
