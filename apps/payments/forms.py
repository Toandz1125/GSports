from decimal import Decimal

from django import forms

from apps.venues.models import Venue
from .models import Promotion


class OwnerPromotionForm(forms.ModelForm):
    venues = forms.ModelMultipleChoiceField(
        label='Cơ sở áp dụng',
        queryset=Venue.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        required=True,
        error_messages={
            'required': 'Vui lòng chọn ít nhất một cơ sở.',
        },
    )

    IMMUTABLE_AFTER_USE_FIELDS = (
        'code',
        'discount_type',
        'discount_value',
        'min_order_value',
        'start_date',
        'venues',
    )

    class Meta:
        model = Promotion
        fields = [
            'code',
            'discount_type',
            'discount_value',
            'max_discount_amount',
            'min_order_value',
            'start_date',
            'end_date',
            'quantity',
            'is_active',
            'venues',
        ]
        labels = {
            'code': 'Mã giảm giá',
            'discount_type': 'Loại giảm',
            'discount_value': 'Giá trị giảm',
            'max_discount_amount': 'Giảm tối đa',
            'min_order_value': 'Đơn tối thiểu',
            'start_date': 'Ngày bắt đầu',
            'end_date': 'Ngày kết thúc',
            'quantity': 'Số lượng',
            'is_active': 'Đang bật',
        }
        widgets = {
            'code': forms.TextInput(attrs={'autocomplete': 'off'}),
            'discount_type': forms.Select(),
            'discount_value': forms.NumberInput(attrs={'min': '0.01', 'step': '0.01'}),
            'max_discount_amount': forms.NumberInput(attrs={'min': '0', 'step': '1'}),
            'min_order_value': forms.NumberInput(attrs={'min': '0', 'step': '1'}),
            'start_date': forms.DateInput(attrs={'type': 'date'}),
            'end_date': forms.DateInput(attrs={'type': 'date'}),
            'quantity': forms.NumberInput(attrs={'min': '1', 'step': '1'}),
        }

    def __init__(self, *args, owner_profile=None, **kwargs):
        self.owner_profile = owner_profile
        super().__init__(*args, **kwargs)

        owner_venues = Venue.objects.none()
        if owner_profile is not None:
            owner_venues = Venue.objects.filter(
                owner=owner_profile,
                is_deleted=False,
            ).order_by('name')
        self.fields['venues'].queryset = owner_venues

        if self.instance and self.instance.pk:
            linked_venues = Venue.objects.filter(
                promotion_links__promotion=self.instance,
            ).order_by('name')
            if not linked_venues.exists() and self.instance.venue_id:
                linked_venues = Venue.objects.filter(pk=self.instance.venue_id)
            self.fields['venues'].initial = linked_venues

            if self.instance.used_quantity > 0:
                for field_name in self.IMMUTABLE_AFTER_USE_FIELDS:
                    self.fields[field_name].disabled = True

        for field_name, field in self.fields.items():
            css_class = 'owner-promo-input'
            if field_name == 'is_active':
                css_class = 'owner-promo-checkbox'
            elif field_name == 'venues':
                css_class = 'owner-promo-venue-list'
            existing = field.widget.attrs.get('class', '')
            field.widget.attrs['class'] = f'{existing} {css_class}'.strip()

    def clean_code(self):
        code = (self.cleaned_data.get('code') or '').strip().upper()
        if not code:
            raise forms.ValidationError('Vui lòng nhập mã giảm giá.')

        duplicate_qs = Promotion.objects.filter(code__iexact=code)
        if self.instance and self.instance.pk:
            duplicate_qs = duplicate_qs.exclude(pk=self.instance.pk)
        if duplicate_qs.exists():
            raise forms.ValidationError('Mã giảm giá đã tồn tại.')
        return code

    def clean_venues(self):
        venues = self.cleaned_data.get('venues')
        if not venues:
            raise forms.ValidationError('Vui lòng chọn ít nhất một cơ sở.')
        if self.owner_profile is None:
            raise forms.ValidationError('Tài khoản chủ sân chưa có hồ sơ OwnerProfile.')

        selected_ids = set(venues.values_list('pk', flat=True))
        owned_ids = set(
            Venue.objects.filter(
                owner=self.owner_profile,
                is_deleted=False,
                pk__in=selected_ids,
            ).values_list('pk', flat=True)
        )
        if selected_ids != owned_ids:
            raise forms.ValidationError('Chỉ được chọn cơ sở thuộc quyền quản lý của bạn.')
        return venues

    def clean(self):
        cleaned_data = super().clean()

        discount_type = cleaned_data.get('discount_type')
        discount_value = cleaned_data.get('discount_value')
        max_discount_amount = cleaned_data.get('max_discount_amount')
        min_order_value = cleaned_data.get('min_order_value')
        start_date = cleaned_data.get('start_date')
        end_date = cleaned_data.get('end_date')
        quantity = cleaned_data.get('quantity')

        if discount_value is not None:
            if discount_value <= Decimal('0'):
                self.add_error('discount_value', 'Giá trị giảm phải lớn hơn 0.')
            if (
                discount_type == Promotion.DiscountType.PERCENTAGE
                and discount_value > Decimal('100')
            ):
                self.add_error('discount_value', 'Giảm theo phần trăm không được vượt quá 100%.')

        if max_discount_amount is not None and max_discount_amount < Decimal('0'):
            self.add_error('max_discount_amount', 'Giảm tối đa phải lớn hơn hoặc bằng 0.')

        if min_order_value is not None and min_order_value < Decimal('0'):
            self.add_error('min_order_value', 'Đơn tối thiểu phải lớn hơn hoặc bằng 0.')

        if quantity is not None and quantity <= 0:
            self.add_error('quantity', 'Số lượng phải lớn hơn 0.')

        used_quantity = self.instance.used_quantity if self.instance and self.instance.pk else 0
        if quantity is not None and used_quantity > quantity:
            self.add_error('quantity', 'Số lượng không được nhỏ hơn số lượt đã dùng.')

        if start_date and end_date and end_date < start_date:
            self.add_error('end_date', 'Ngày kết thúc phải sau hoặc bằng ngày bắt đầu.')

        if self.instance and self.instance.pk and used_quantity > 0:
            self._validate_immutable_fields_after_use(cleaned_data)

        return cleaned_data

    def _validate_immutable_fields_after_use(self, cleaned_data):
        current = Promotion.objects.prefetch_related('promotion_venues').get(pk=self.instance.pk)
        comparisons = {
            'code': current.code,
            'discount_type': current.discount_type,
            'discount_value': current.discount_value,
            'min_order_value': current.min_order_value,
            'start_date': current.start_date,
        }
        for field_name, current_value in comparisons.items():
            if field_name in cleaned_data and cleaned_data[field_name] != current_value:
                self.add_error(
                    field_name,
                    'Mã đã có lượt sử dụng nên không thể sửa trường này.',
                )

        selected_venues = cleaned_data.get('venues')
        if selected_venues is not None:
            current_venue_ids = set(
                current.promotion_venues.values_list('venue_id', flat=True)
            )
            if not current_venue_ids and current.venue_id:
                current_venue_ids = {current.venue_id}
            selected_venue_ids = set(selected_venues.values_list('pk', flat=True))
            if selected_venue_ids != current_venue_ids:
                self.add_error(
                    'venues',
                    'Mã đã có lượt sử dụng nên không thể đổi cơ sở áp dụng.',
                )
