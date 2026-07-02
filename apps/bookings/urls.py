from django.urls import path

from .views import (
    BookingAvailabilityView,
    BookingCheckoutView,
    BookingPayView,
    BookingCreateView,
    BookingDetailView,
    BookingFieldServicesView,
    BookingVenueFieldsView,
    BookingHistoryListView,
    BookingListView,
    BookingStatusView,
    CancelBookingView,
    ApplyBookingPromotionView,
    RemoveBookingPromotionView,
    OwnerBookingFieldOptionsView,
    OwnerBookingDetailView,
    OwnerBookingListView,
    StaffBookingListView,
    OwnerVenueRegisterView,
    OwnerVenueRemovalRequestView,
    FieldDetailJSONView,
    CreateBookingReviewView,
)

app_name = 'bookings'

urlpatterns = [
    path('lich-su/', BookingHistoryListView.as_view(), name='booking_history'),
    path('', BookingListView.as_view(), name='booking_list'),
    path('create/', BookingCreateView.as_view(), name='booking_create'),
    path('fields/<int:field_id>/create/', BookingCreateView.as_view(), name='booking_create_for_field'),
    path('availability/', BookingAvailabilityView.as_view(), name='booking_availability'),
    path('venues/<int:venue_id>/fields/', BookingVenueFieldsView.as_view(), name='venue_fields'),
    path('fields/<int:field_id>/services/', BookingFieldServicesView.as_view(), name='field_services'),
    path('fields/<int:field_id>/detail/', FieldDetailJSONView.as_view(), name='field_detail'),
    # Role-based management dashboards (non-/admin)
    path('manage/staff/', StaffBookingListView.as_view(), name='staff_booking_list'),
    path('manage/owner/', OwnerBookingListView.as_view(), name='owner_booking_list'),
    path('manage/owner/fields/', OwnerBookingFieldOptionsView.as_view(), name='owner_booking_fields'),
    path('owner/bookings/', OwnerBookingListView.as_view(), name='owner_booking_list_v2'),
    path('owner/bookings/<uuid:pk>/', OwnerBookingDetailView.as_view(), name='owner_booking_detail'),
    path('manage/owner/venues/register/', OwnerVenueRegisterView.as_view(), name='owner_venue_register'),
    path('manage/owner/venues/removal/', OwnerVenueRemovalRequestView.as_view(), name='owner_venue_removal'),
    path('<uuid:pk>/status/', BookingStatusView.as_view(), name='booking_status'),
    path('<uuid:pk>/', BookingDetailView.as_view(), name='booking_detail'),
    path('<uuid:booking_pk>/review/', CreateBookingReviewView.as_view(), name='booking_review'),
    path('<uuid:pk>/cancel/', CancelBookingView.as_view(), name='booking_cancel'),
    path('<uuid:pk>/promotion/apply/', ApplyBookingPromotionView.as_view(), name='booking_promotion_apply'),
    path('<uuid:pk>/promotion/remove/', RemoveBookingPromotionView.as_view(), name='booking_promotion_remove'),
    path('<uuid:booking_pk>/checkout/', BookingCheckoutView.as_view(), name='booking_checkout'),
    path('<uuid:booking_pk>/pay/', BookingPayView.as_view(), name='booking_pay'),
]
