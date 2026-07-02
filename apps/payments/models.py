from django.db import models
from django.conf import settings
import uuid

class Wallet(models.Model):
    """Ví điện tử của người dùng"""
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='payment_wallet'
    )
    balance = models.DecimalField(max_digits=12, decimal_places=0, default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    def __str__(self):
        return f"Wallet of {self.user.username} - {self.balance}đ"
    
    def deposit(self, amount):
        self.balance += amount
        self.save()
        return self.balance
    
    def withdraw(self, amount):
        if self.balance < amount:
            raise ValueError("Số dư không đủ")
        self.balance -= amount
        self.save()
        return self.balance

class WalletTransaction(models.Model):
    """Lịch sử giao dịch ví"""
    class TransactionType(models.TextChoices):
        DEPOSIT = 'DEPOSIT', 'Nạp tiền'
        WITHDRAWAL = 'WITHDRAWAL', 'Rút tiền'
        PAYMENT = 'PAYMENT', 'Thanh toán'
        REFUND = 'REFUND', 'Hoàn tiền'
    
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Đang xử lý'
        COMPLETED = 'COMPLETED', 'Hoàn thành'
        FAILED = 'FAILED', 'Thất bại'
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    wallet = models.ForeignKey(Wallet, on_delete=models.CASCADE, related_name='transactions')
    amount = models.DecimalField(max_digits=12, decimal_places=0)
    transaction_type = models.CharField(max_length=20, choices=TransactionType.choices)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    description = models.TextField(blank=True, default="")
    reference_id = models.CharField(max_length=255, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    
    def __str__(self):
        return f"{self.get_transaction_type_display()} - {self.amount}đ"

class Payment(models.Model):
    """Thanh toán"""
    class Method(models.TextChoices):
        WALLET = 'WALLET', 'Ví điện tử'
        CASH = 'CASH', 'Tiền mặt'
        VIETQR = 'VIETQR', 'VietQR'
    
    class PaymentType(models.TextChoices):
        DEPOSIT = 'DEPOSIT', 'Đặt cọc'
        FINAL = 'FINAL', 'Thanh toán cuối'
        REFUND = 'REFUND', 'Hoàn tiền'
    
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Chờ xử lý'
        PAID = 'PAID', 'Đã thanh toán'
        COMPLETED = 'COMPLETED', 'Hoàn thành'
        FAILED = 'FAILED', 'Thất bại'
        CANCELLED = 'CANCELLED', 'Đã hủy'
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    booking = models.ForeignKey('bookings.Booking', on_delete=models.CASCADE, related_name='payments')
    booking = models.ForeignKey('bookings.Booking', on_delete=models.CASCADE, related_name='payments')
    method = models.CharField(max_length=20, choices=Method.choices)
    payment_type = models.CharField(max_length=20, choices=PaymentType.choices)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    transaction_code = models.CharField(max_length=100, blank=True, null=True, unique=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    def __str__(self):
        return f"Payment {self.id} - {self.get_method_display()} - {self.amount}đ"

    class Meta:
        db_table = 'payment'


class Invoice(models.Model):
    """Hóa đơn cho payment đã hoàn tất."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    payment = models.OneToOneField(Payment, on_delete=models.CASCADE, related_name='invoice')
    invoice_code = models.CharField(max_length=50, unique=True)
    subtotal_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    issued_at = models.DateTimeField(auto_now_add=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Invoice {self.invoice_code} - {self.total_amount}đ"

    class Meta:
        db_table = 'invoice'

class Promotion(models.Model):
    """Mã khuyến mãi"""
    class DiscountType(models.TextChoices):
        PERCENTAGE = 'PERCENTAGE', 'Phần trăm'
        FIXED = 'FIXED', 'Cố định'
    
    venue = models.ForeignKey(
        'venues.Venue',
        on_delete=models.CASCADE,
        related_name='promotions',
        null=True,
        blank=True,
        help_text='Cơ sở áp dụng. Bỏ trống = áp dụng toàn hệ thống.',
    )
    code = models.CharField(max_length=50, unique=True)
    discount_type = models.CharField(max_length=20, choices=DiscountType.choices)
    discount_value = models.DecimalField(max_digits=10, decimal_places=2)
    max_discount_amount = models.DecimalField(max_digits=12, decimal_places=0, null=True, blank=True)
    min_order_value = models.DecimalField(max_digits=12, decimal_places=0, default=0)
    start_date = models.DateField()
    end_date = models.DateField()
    quantity = models.PositiveIntegerField()
    used_quantity = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    
    def __str__(self):
        return f"{self.code} - {self.discount_value}{'%' if self.discount_type == 'PERCENTAGE' else 'đ'}"

    class Meta:
        db_table = 'promotion'

    @property
    def remaining_quantity(self):
        return max((self.quantity or 0) - (self.used_quantity or 0), 0)

    def is_currently_valid(self, today=None):
        from django.utils import timezone

        today = today or timezone.localdate()
        return (
            self.is_active
            and self.start_date <= today <= self.end_date
            and self.remaining_quantity > 0
        )

    def applies_to_venue(self, venue):
        venue_id = getattr(venue, 'pk', venue)
        if venue_id is None:
            return False

        prefetched = getattr(self, '_prefetched_objects_cache', {}).get('promotion_venues')
        if prefetched is not None:
            linked_venue_ids = {link.venue_id for link in prefetched}
            if linked_venue_ids:
                return venue_id in linked_venue_ids
        elif self.pk and self.promotion_venues.exists():
            return self.promotion_venues.filter(venue_id=venue_id).exists()

        # Backward compatibility:
        # - no PromotionVenue + venue null = legacy/admin global promotion
        # - no PromotionVenue + venue set = legacy single-venue promotion
        if self.venue_id is None:
            return True
        return self.venue_id == venue_id

    def is_valid(self):
        return self.is_currently_valid()


class PromotionVenue(models.Model):
    promotion = models.ForeignKey(
        Promotion,
        on_delete=models.CASCADE,
        related_name='promotion_venues',
    )
    venue = models.ForeignKey(
        'venues.Venue',
        on_delete=models.CASCADE,
        related_name='promotion_links',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'promotion_venue'
        constraints = [
            models.UniqueConstraint(
                fields=['promotion', 'venue'],
                name='unique_promotion_venue',
            ),
        ]

    def __str__(self):
        return f'{self.promotion.code} - {self.venue.name}'
