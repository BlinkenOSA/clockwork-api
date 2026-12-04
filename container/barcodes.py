"""Allocate low-range barcodes and protect them until the container is saved."""

from contextlib import contextmanager

from django.db import transaction
from django.db.models import Min
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

from container.models import BARCODE_RESERVATION_TTL, BarcodeReservation, BarcodeSequence, Container


MAX_BARCODE_NUMBER = 99999999


def lock_sequence():
    # The migration seeds this row. get_or_create also supports flushed test DBs.
    BarcodeSequence.objects.get_or_create(pk=1)
    return BarcodeSequence.objects.select_for_update().get(pk=1)


@transaction.atomic
def reserve_barcode(user, token=None):
    sequence = lock_sequence()
    cutoff = timezone.now() - BARCODE_RESERVATION_TTL
    if token is not None:
        reservation = BarcodeReservation.objects.filter(
            token=token, user=user, date_claimed__isnull=True, date_created__gt=cutoff,
        ).first()
        if reservation is not None:
            # Repeated clicks reuse the reservation without extending its life.
            return reservation

    expired = BarcodeReservation.objects.filter(
        date_claimed__isnull=True, date_created__lte=cutoff,
    )
    first_expired = expired.aggregate(barcode=Min('barcode'))['barcode']
    if first_expired is not None:
        sequence.next_number = min(sequence.next_number, int(first_expired[-8:]))
        expired.delete()

    number = sequence.next_number
    # Only the contiguous occupied range matters; a high imported barcode must
    # not advance the sequence past the first available value.
    existing = Container.objects.filter(
        barcode__regex=r'^HU_OSA_[0-9]{8}$',
        barcode__gte=f'HU_OSA_{number:08d}',
    ).values_list('barcode', flat=True)
    reserved = BarcodeReservation.objects.filter(
        barcode__gte=f'HU_OSA_{number:08d}',
    ).values_list('barcode', flat=True)
    # Rewinding to expired numbers must still skip other live reservations.
    occupied = existing.union(reserved).order_by('barcode')
    for barcode in occupied.iterator():
        if barcode != f'HU_OSA_{number:08d}':
            break
        number += 1
    if number > MAX_BARCODE_NUMBER:
        error = APIException('No barcodes are available in the HU_OSA eight-digit range.')
        error.status_code = 503
        raise error
    reservation = BarcodeReservation.objects.create(
        barcode=f'HU_OSA_{number:08d}', user=user,
    )
    sequence.next_number = number + 1
    sequence.save(update_fields=['next_number'])
    return reservation


@contextmanager
def claim_barcode(validated_data, user, instance=None):
    token = validated_data.pop('barcode_reservation_token', None)
    barcode = validated_data.get('barcode')
    if not barcode or (instance is not None and barcode == instance.barcode):
        yield
        return
    with transaction.atomic():
        # Share the allocator lock with manual API assignments, closing the
        # window between checking availability and writing the container.
        lock_sequence()
        used = Container.objects.filter(barcode=barcode)
        if instance is not None:
            used = used.exclude(pk=instance.pk)
        if used.exists():
            raise ValidationError({'barcode': 'This barcode is already in use.'})
        reservation = BarcodeReservation.objects.filter(barcode=barcode).first()
        if token is not None and (reservation is None or reservation.token != token):
            raise ValidationError({
                'barcode': 'This barcode reservation is no longer valid. Generate a barcode again.'
            })
        if (reservation is not None and reservation.date_claimed is None
                and reservation.expires_at <= timezone.now()):
            if token is not None:
                raise ValidationError({
                    'barcode': 'This barcode reservation has expired. Generate a barcode again.'
                })
            # Manual assignments may use an expired value. The next allocation
            # removes the expired reservation and sees the assigned container.
            reservation = None
        if reservation is not None:
            if (reservation.user_id != user.pk or reservation.token != token
                    or reservation.date_claimed is not None):
                raise ValidationError({
                    'barcode': 'This barcode is reserved. Generate a new barcode or use your reserved value.'
                })
        yield
        if reservation is not None:
            reservation.date_claimed = timezone.now()
            reservation.save(update_fields=['date_claimed'])
