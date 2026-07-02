from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import Wallet, WalletTransaction


MAX_WALLET_TRANSACTION_AMOUNT = Decimal('100000000')
MIN_WALLET_AMOUNT = Decimal('1000')
WALLET_AMOUNT_STEP = Decimal('1000')
TWO_DECIMAL_PLACES = Decimal('0.01')
WHOLE_VND = Decimal('1')


class WalletServiceError(ValidationError):
    """Business validation error raised by wallet services."""


class InsufficientWalletBalance(WalletServiceError):
    """Raised when a withdrawal would overdraw the wallet."""


@dataclass(frozen=True)
class WalletOperationResult:
    wallet: Wallet
    transaction: WalletTransaction


def _error(message):
    raise WalletServiceError(message)


def _ensure_authenticated_user(user):
    if not user or not getattr(user, 'is_authenticated', False):
        _error('Bạn cần đăng nhập để sử dụng ví.')
    return user


def validate_wallet_amount(raw_amount):
    if isinstance(raw_amount, str):
        raw_amount = raw_amount.strip()
        if not raw_amount:
            _error('Vui lòng nhập số tiền.')

    try:
        amount = Decimal(str(raw_amount))
    except (InvalidOperation, TypeError, ValueError):
        _error('Số tiền không hợp lệ.')

    if not amount.is_finite():
        _error('Số tiền không hợp lệ.')
    if amount <= 0:
        _error('Số tiền phải lớn hơn 0.')
    if amount < MIN_WALLET_AMOUNT:
        _error('Số tiền tối thiểu là 1.000 ₫.')
    if amount > MAX_WALLET_TRANSACTION_AMOUNT:
        _error('Mỗi giao dịch tối đa 100.000.000 ₫.')
    if amount % WALLET_AMOUNT_STEP != 0:
        _error('Số tiền phải là bội số của 1.000 ₫.')
    if amount.as_tuple().exponent < -2:
        _error('Số tiền chỉ được có tối đa 2 chữ số thập phân.')

    return amount.quantize(TWO_DECIMAL_PLACES)


def get_or_create_wallet(user):
    user = _ensure_authenticated_user(user)
    wallet, _ = Wallet.objects.get_or_create(
        user=user,
        defaults={'balance': Decimal('0.00')},
    )
    return wallet


def _reference_id(prefix):
    timestamp = timezone.now().strftime('%Y%m%d%H%M%S%f')
    return f'{prefix}-{timestamp}'


def top_up_wallet(user, amount):
    user = _ensure_authenticated_user(user)
    amount = validate_wallet_amount(amount)
    with transaction.atomic():
        wallet, _ = Wallet.objects.select_for_update().get_or_create(
            user=user,
            defaults={'balance': Decimal('0.00')},
        )
        wallet.balance = Decimal(wallet.balance or Decimal('0.00')) + amount
        wallet.save(update_fields=['balance'])

        wallet_transaction = WalletTransaction.objects.create(
            wallet=wallet,
            transaction_type=WalletTransaction.CREDIT,
            sub_total=amount,
            final_amount=amount,
            balance_after=wallet.balance,
            reference_type=WalletTransaction.TOPUP,
            reference_id=_reference_id('TOPUP'),
            status='COMPLETED',
            description='Nạp tiền vào ví',
        )
        return WalletOperationResult(wallet=wallet, transaction=wallet_transaction)


def withdraw_wallet(user, amount):
    user = _ensure_authenticated_user(user)
    amount = validate_wallet_amount(amount)
    with transaction.atomic():
        wallet, _ = Wallet.objects.select_for_update().get_or_create(
            user=user,
            defaults={'balance': Decimal('0.00')},
        )
        current_balance = Decimal(wallet.balance or Decimal('0.00'))
        if amount > current_balance:
            raise InsufficientWalletBalance('Số dư ví không đủ để rút số tiền này.')

        new_balance = current_balance - amount
        if new_balance < Decimal('0.00'):
            raise InsufficientWalletBalance('Số dư ví không được âm.')

        wallet.balance = new_balance
        wallet.save(update_fields=['balance'])

        wallet_transaction = WalletTransaction.objects.create(
            wallet=wallet,
            transaction_type=WalletTransaction.DEBIT,
            sub_total=amount,
            final_amount=amount,
            balance_after=wallet.balance,
            reference_type=WalletTransaction.WITHDRAW,
            reference_id=_reference_id('WITHDRAW'),
            status='COMPLETED',
            description='Rút tiền khỏi ví',
        )
        return WalletOperationResult(wallet=wallet, transaction=wallet_transaction)


def format_vnd(value):
    amount = Decimal(value or Decimal('0.00'))
    sign = '-' if amount < 0 else ''
    rounded = amount.copy_abs().quantize(WHOLE_VND, rounding=ROUND_HALF_UP)
    digits = f'{int(rounded):,}'.replace(',', '.')
    return f'{sign}{digits} ₫'


def _transaction_type_label(wallet_transaction):
    if wallet_transaction.transaction_type == WalletTransaction.CREDIT:
        return 'Nạp tiền' if wallet_transaction.reference_type == WalletTransaction.TOPUP else 'Cộng tiền'
    if wallet_transaction.reference_type == WalletTransaction.WITHDRAW:
        return 'Rút tiền'
    if wallet_transaction.reference_type == WalletTransaction.BOOKING:
        return 'Thanh toán'
    return 'Trừ tiền'


def _status_label(status):
    return {
        'COMPLETED': 'Hoàn thành',
        'PENDING': 'Đang xử lý',
        'FAILED': 'Thất bại',
        'CANCELLED': 'Đã huỷ',
    }.get(status, status or 'Không rõ')


def build_wallet_transaction_rows(transactions):
    rows = []
    for wallet_transaction in transactions:
        is_credit = wallet_transaction.transaction_type == WalletTransaction.CREDIT
        amount_prefix = '+' if is_credit else '-'
        balance_after = wallet_transaction.balance_after
        rows.append({
            'created_at': wallet_transaction.created_at,
            'transaction_type': wallet_transaction.transaction_type,
            'transaction_type_label': _transaction_type_label(wallet_transaction),
            'amount_display': f'{amount_prefix}{format_vnd(wallet_transaction.final_amount)}',
            'balance_after_display': format_vnd(balance_after) if balance_after is not None else '—',
            'description': wallet_transaction.description or '—',
            'status': wallet_transaction.status,
            'status_label': _status_label(wallet_transaction.status),
            'row_class': 'wallet-history__row--credit' if is_credit else 'wallet-history__row--debit',
        })
    return rows
