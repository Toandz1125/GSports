from django.urls import path
from . import views

app_name = 'payments'

urlpatterns = [
    path('ma-giam-gia/', views.OwnerPromotionListView.as_view(), name='owner_promotion_list'),
    path('ma-giam-gia/tao/', views.OwnerPromotionCreateView.as_view(), name='owner_promotion_create'),
    path('ma-giam-gia/<int:pk>/sua/', views.OwnerPromotionUpdateView.as_view(), name='owner_promotion_update'),
    path('ma-giam-gia/<int:pk>/bat-tat/', views.OwnerPromotionToggleView.as_view(), name='owner_promotion_toggle'),
    path('ma-giam-gia/<int:pk>/xoa/', views.OwnerPromotionDeleteView.as_view(), name='owner_promotion_delete'),
    path('', views.wallet_page, name='wallet_page'),
    path('wallet/', views.wallet_page, name='wallet_page'),
    path('bookings/<uuid:booking_pk>/', views.BookingCheckoutView.as_view(), name='booking_checkout'),
    path('bookings/<uuid:booking_pk>/invoice/', views.BookingInvoiceView.as_view(), name='booking_invoice'),
    path('checkout/<uuid:booking_id>/', views.checkout_page, name='checkout'),
    path('process-payment/', views.process_payment, name='process_payment'),
    path('payment/success/', views.payment_success, name='payment_success'),
    path('deposit/', views.deposit_wallet, name='deposit'),
    path('apply-promo/', views.apply_promotion, name='apply_promo'),
]
