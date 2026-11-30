import json
import logging
import time

import requests
from typing import Dict, List, Optional
from pywebpush import webpush, WebPushException
from django.conf import settings
from .models import PushSubscription, NotificationLog

logger = logging.getLogger(__name__)


def get_vapid_keys():
    """Get VAPID keys from settings.

    Returns None if VAPID keys are not configured, so callers can skip
    push notifications gracefully rather than generating ephemeral keys
    that won't match existing browser subscriptions.
    """
    private_key = getattr(settings, 'VAPID_PRIVATE_KEY', None)
    public_key = getattr(settings, 'VAPID_PUBLIC_KEY', None)

    if not private_key or not public_key:
        logger.warning(
            "VAPID_PRIVATE_KEY and/or VAPID_PUBLIC_KEY are not set in settings. "
            "Push notifications will be skipped until these are configured. "
            "Generate keys with: python -c \"from py_vapid import Vapid; v = Vapid(); v.generate_keys(); "
            "print('VAPID_PRIVATE_KEY =', repr(v.private_pem().decode())); "
            "print('VAPID_PUBLIC_KEY =', repr(v.public_key))\""
        )
        return None

    return {
        'private_key': private_key,
        'public_key': public_key,
        'admin_email': getattr(settings, 'VAPID_ADMIN_EMAIL', 'mailto:admin@echodesk.ge')
    }


# Seconds to wait before each retry of a push that failed to connect.
TRANSIENT_RETRY_DELAYS = (1, 3)
WEBPUSH_TIMEOUT_SECONDS = 10

# 404 = subscription not found, 410 = unsubscribed/expired, 403 = endpoint
# refuses our VAPID identity (key rotated or wrong project). All three are
# permanent for THIS subscription.
PERMANENT_PUSH_STATUSES = (403, 404, 410)


def _is_permanent_push_failure(status_code, response) -> bool:
    """True when the push service will never deliver to this endpoint again.

    Besides the 4xx statuses, FCM answers ``500 "permanent internal error
    encountered, do not retry the request."`` for a registration it has given
    up on; retrying it on every event just repeats the same 500.
    """
    if status_code in PERMANENT_PUSH_STATUSES:
        return True
    if status_code and status_code >= 500 and response is not None:
        text = getattr(response, 'text', None)
        if isinstance(text, str) and 'do not retry' in text.lower():
            return True
    return False


def send_push_notification(
    subscription: PushSubscription,
    title: str,
    body: str,
    data: Optional[Dict] = None,
    icon: Optional[str] = None,
    url: Optional[str] = None,
    tag: Optional[str] = None
) -> bool:
    """
    Send a push notification to a single subscription.

    Args:
        subscription: PushSubscription model instance
        title: Notification title
        body: Notification body text
        data: Additional data to send
        icon: URL to notification icon
        url: URL to open when notification is clicked
        tag: Notification tag for grouping

    Returns:
        bool: True if sent successfully, False otherwise
    """
    if not subscription.is_active:
        logger.warning(f"Subscription {subscription.id} is inactive")
        return False

    # Get VAPID keys
    vapid_keys = get_vapid_keys()
    if vapid_keys is None:
        logger.warning("VAPID keys not configured — skipping push notification")
        return False

    # Prepare subscription info
    subscription_info = {
        "endpoint": subscription.endpoint,
        "keys": {
            "p256dh": subscription.p256dh,
            "auth": subscription.auth
        }
    }

    # Prepare notification data
    notification_data = {
        "title": title,
        "body": body,
        "icon": icon or "/logo-svg.svg",
        "data": data or {},
    }

    if url:
        notification_data["data"]["url"] = url
    if tag:
        notification_data["tag"] = tag

    # Create log entry
    log = NotificationLog.objects.create(
        user=subscription.user,
        subscription=subscription,
        title=title,
        body=body,
        data=notification_data.get("data", {})
    )

    try:
        # A network blip (e.g. "Network is unreachable" for a fraction of a
        # second) used to drop the notification for good; retry it briefly.
        for attempt in range(len(TRANSIENT_RETRY_DELAYS) + 1):
            try:
                webpush(
                    subscription_info=subscription_info,
                    data=json.dumps(notification_data),
                    vapid_private_key=vapid_keys['private_key'],
                    vapid_claims={
                        "sub": vapid_keys['admin_email']
                    },
                    # Without it a stalled push service holds the task until
                    # its 60 s soft limit and the user's other devices get
                    # nothing (Sentry ECHODESK-BACKEND-8E).
                    timeout=WEBPUSH_TIMEOUT_SECONDS,
                )
                break
            except (requests.ConnectionError, requests.Timeout) as e:
                if attempt == len(TRANSIENT_RETRY_DELAYS):
                    raise
                logger.warning(
                    f"WebPush network error for subscription {subscription.id}, retrying: {e}"
                )
                time.sleep(TRANSIENT_RETRY_DELAYS[attempt])

        # Update log
        log.status = 'sent'
        log.save()

        logger.info(f"Push notification sent to user {subscription.user.email}: {title}")
        return True

    except WebPushException as e:
        # 4xx from the push service is per-subscription (expired / revoked /
        # VAPID-key mismatch), NOT a code bug — log it at warning level so
        # Sentry doesn't get flooded by every dead subscription. 5xx is the
        # push service misbehaving, so keep that at error.
        # NB: compare against None — a requests.Response with a 4xx/5xx status
        # is falsy, so `if e.response` skipped exactly the cases handled here.
        status_code = getattr(e.response, 'status_code', None) if e.response is not None else None
        permanent = _is_permanent_push_failure(status_code, e.response)
        if permanent or (status_code and 400 <= status_code < 500):
            logger.warning(
                f"WebPush {status_code} for subscription {subscription.id}: {str(e)}"
            )
        else:
            logger.error(
                f"WebPush error for subscription {subscription.id}: {str(e)}"
            )

        # Update log
        log.status = 'failed'
        log.error_message = str(e)
        log.save()

        # Deactivate a dead subscription so it stops being retried on every
        # event (was generating 9k+ Sentry events/14d before this guard).
        if permanent:
            subscription.is_active = False
            subscription.save()
            logger.info(f"Marked subscription {subscription.id} as inactive ({status_code})")

        return False

    except (requests.ConnectionError, requests.Timeout) as e:
        # Every attempt failed to reach the push service: the network is down
        # (e.g. "Network is unreachable" during a host move), not the code.
        # The log row records the miss; a traceback has nothing to add.
        logger.warning(
            f"Push service unreachable for subscription {subscription.id} "
            f"after {len(TRANSIENT_RETRY_DELAYS) + 1} attempts: {str(e)}"
        )

        log.status = 'failed'
        log.error_message = str(e)
        log.save()

        return False

    except Exception as e:
        logger.error(f"Error sending push notification: {str(e)}")

        # Update log
        log.status = 'failed'
        log.error_message = str(e)
        log.save()

        return False


def send_notification_to_user(
    user,
    title: str,
    body: str,
    data: Optional[Dict] = None,
    icon: Optional[str] = None,
    url: Optional[str] = None,
    tag: Optional[str] = None
) -> int:
    """
    Send push notification to all active subscriptions of a user.

    Returns:
        int: Number of notifications sent successfully
    """
    subscriptions = PushSubscription.objects.filter(
        user=user,
        is_active=True
    )

    sent_count = 0
    for subscription in subscriptions:
        # Reuse the user we already hold: send_push_notification reads
        # subscription.user, which otherwise re-queries users_user once per
        # subscription (Sentry N+1, ECHODESK-BACKEND-8T).
        subscription.user = user
        if send_push_notification(subscription, title, body, data, icon, url, tag):
            sent_count += 1

    return sent_count


def send_notification_to_users(
    users: List,
    title: str,
    body: str,
    data: Optional[Dict] = None,
    icon: Optional[str] = None,
    url: Optional[str] = None,
    tag: Optional[str] = None
) -> int:
    """
    Send push notification to multiple users.

    Returns:
        int: Total number of notifications sent successfully
    """
    sent_count = 0
    for user in users:
        sent_count += send_notification_to_user(user, title, body, data, icon, url, tag)

    return sent_count
