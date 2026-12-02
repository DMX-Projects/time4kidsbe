"""Enquiry / campaign-lead signal handlers."""

from __future__ import annotations

import logging

from django.db.models.signals import post_save, pre_delete, pre_save
from django.dispatch import receiver

from .models import CrmLead, KidsEnquiry

logger = logging.getLogger(__name__)


@receiver(pre_save, sender=CrmLead)
def capture_crm_status_before_save(sender, instance: CrmLead, **kwargs) -> None:
    """Remember previous status so CAPI only fires on real stage changes."""
    if not instance.pk:
        instance._meta_capi_prev_status = None  # type: ignore[attr-defined]
        return
    try:
        instance._meta_capi_prev_status = sender.objects.filter(pk=instance.pk).values_list(  # type: ignore[attr-defined]
            "status", flat=True
        ).first()
    except Exception:
        instance._meta_capi_prev_status = None  # type: ignore[attr-defined]


@receiver(post_save, sender=CrmLead)
def send_meta_capi_on_crm_stage_change(sender, instance: CrmLead, created: bool, raw: bool = False, **kwargs) -> None:
    """Upload Conversion Leads events: Lead on Instant Form import, then every CRM stage."""
    if raw:
        return
    try:
        from .meta_capi import (
            event_name_for_status,
            is_capi_eligible_lead,
            schedule_crm_stage_event,
        )

        if not is_capi_eligible_lead(instance):
            return
        if created:
            # New Instant Form → always send Lead so Meta can match coverage.
            # (Landing-page leads skip this; the thank-you page Pixel sends Lead.)
            schedule_crm_stage_event(instance, event_name="Lead")
            return
        prev = getattr(instance, "_meta_capi_prev_status", None)
        if prev is None or prev == instance.status:
            return
        schedule_crm_stage_event(instance, event_name=event_name_for_status(instance.status))
    except Exception:
        logger.exception(
            "Failed to schedule Meta CAPI event for CRM lead id=%s",
            getattr(instance, "pk", None),
        )


@receiver(pre_save, sender=KidsEnquiry)
def capture_admission_landing_status_before_save(sender, instance: KidsEnquiry, **kwargs) -> None:
    """Remember previous raw_payload.crm_status so CAPI only fires on real stage changes."""
    instance._meta_capi_prev_status = None  # type: ignore[attr-defined]
    if not instance.pk:
        return
    try:
        prev_payload = sender.objects.filter(pk=instance.pk).values_list("raw_payload", flat=True).first()
        if isinstance(prev_payload, dict):
            instance._meta_capi_prev_status = (  # type: ignore[attr-defined]
                str(prev_payload.get("crm_status") or "").strip() or "untouched"
            )
    except Exception:
        instance._meta_capi_prev_status = None  # type: ignore[attr-defined]


@receiver(post_save, sender=KidsEnquiry)
def send_meta_capi_on_admission_stage_change(
    sender, instance: KidsEnquiry, created: bool, raw: bool = False, **kwargs
) -> None:
    """Admission landing leads → admission Pixel dataset on qualified stage change."""
    if raw or created:
        return
    try:
        from .meta_capi import admission_landing_status, schedule_admission_landing_stage_event

        prev = getattr(instance, "_meta_capi_prev_status", None)
        if prev is None or prev == admission_landing_status(instance):
            return
        schedule_admission_landing_stage_event(instance)
    except Exception:
        logger.exception("Failed to schedule Meta CAPI event for kids_enquiry id=%s", getattr(instance, "pk", None))


@receiver(pre_delete, sender=CrmLead)
def suppress_meta_lead_on_crm_delete(sender, instance: CrmLead, **kwargs) -> None:
    """Deleting a Meta Instant Form lead in CRM must not allow auto-sync to restore it."""
    try:
        from .meta_leads import suppress_meta_lead_from_crm_lead

        suppress_meta_lead_from_crm_lead(instance)
    except Exception:
        logger.exception(
            "Failed to suppress Meta leadgen on CRM delete id=%s",
            getattr(instance, "pk", None),
        )
