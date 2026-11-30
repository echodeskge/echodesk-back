"""Email attachments survive a short object-storage outage.

Sentry ECHODESK-BACKEND-8W..90 (2026-11-30): storage answered five uploads in
eight seconds with ``SlowDown`` / "Connection was closed", and each email was
saved for good without its attachment. Now a transient failure is retried,
and when storage stays down the message is deferred to the next sync.
"""
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import format_datetime
from unittest import mock

from botocore.exceptions import ClientError, ConnectionClosedError
from django.core.cache import cache
from django.utils import timezone

from social_integrations import email_utils
from social_integrations.email_utils import (
    AttachmentStorageUnavailable,
    extract_attachments,
    sync_imap_messages,
)
from social_integrations.models import EmailMessage
from social_integrations.tests.conftest import SocialIntegrationTestCase
from social_integrations.tests.fake_imap import FakeFolder, FakeIMAP

CONNECT = 'social_integrations.email_utils._connect_imap'


def slow_down():
    return ClientError(
        {'Error': {'Code': 'SlowDown', 'Message': 'slow'}, 'ResponseMetadata': {'HTTPStatusCode': 503}},
        'PutObject',
    )


def connection_closed():
    return ConnectionClosedError(endpoint_url='https://storage.example/bucket/key')


def message_with_attachment(message_id='<att@x>'):
    msg = MIMEMultipart()
    msg['Message-ID'] = message_id
    msg['From'] = 'Client <client@example.com>'
    msg['To'] = 'info@example.com'
    msg['Subject'] = 'invoice'
    msg['Date'] = format_datetime(timezone.now())
    msg.attach(MIMEText('see attached'))
    part = MIMEApplication(b'%PDF-1.4 test', _subtype='pdf')
    part['Content-Disposition'] = 'attachment; filename="invoice.pdf"'
    msg.attach(part)
    return msg


class StorageRetryTestCase(SocialIntegrationTestCase):

    def setUp(self):
        super().setUp()
        cache.clear()
        self.conn = self.create_email_connection(email_address='info@example.com')
        sleeper = mock.patch.object(email_utils.time, 'sleep')
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    def storage(self, side_effect):
        patcher = mock.patch('social_integrations.email_utils.default_storage')
        storage = patcher.start()
        self.addCleanup(patcher.stop)
        storage.save.side_effect = side_effect
        storage.url.side_effect = lambda path: f'https://cdn.example/{path}'
        return storage


class TestTransientUploadRetry(StorageRetryTestCase):

    def test_transient_failures_are_retried_and_the_attachment_is_kept(self):
        storage = self.storage([slow_down(), connection_closed(), 'email_attachments/1/invoice.pdf'])
        atts = extract_attachments(message_with_attachment(), self.conn)
        self.assertEqual([a['filename'] for a in atts], ['invoice.pdf'])
        self.assertEqual(storage.save.call_count, 3)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [1, 3])

    def test_persistent_outage_is_skipped_by_default_and_raised_on_request(self):
        self.storage(lambda *a, **k: (_ for _ in ()).throw(slow_down()))
        self.assertEqual(extract_attachments(message_with_attachment(), self.conn), [])
        cache.clear()
        with self.assertRaises(AttachmentStorageUnavailable):
            extract_attachments(message_with_attachment(), self.conn, defer_on_storage_outage=True)

    def test_while_storage_is_marked_down_there_is_one_attempt_and_no_sleep(self):
        storage = self.storage(lambda *a, **k: (_ for _ in ()).throw(connection_closed()))
        with self.assertRaises(AttachmentStorageUnavailable):
            extract_attachments(message_with_attachment(), self.conn, defer_on_storage_outage=True)
        self.assertEqual(storage.save.call_count, len(email_utils.ATTACHMENT_SAVE_RETRY_DELAYS) + 1)
        storage.save.reset_mock()
        self.sleep.reset_mock()
        with self.assertRaises(AttachmentStorageUnavailable):
            extract_attachments(message_with_attachment(), self.conn, defer_on_storage_outage=True)
        self.assertEqual(storage.save.call_count, 1)
        self.sleep.assert_not_called()

    def test_permanent_errors_are_not_retried(self):
        denied = ClientError(
            {'Error': {'Code': 'AccessDenied'}, 'ResponseMetadata': {'HTTPStatusCode': 403}}, 'PutObject',
        )
        storage = self.storage([denied])
        atts = extract_attachments(message_with_attachment(), self.conn, defer_on_storage_outage=True)
        self.assertEqual(atts, [])
        self.assertEqual(storage.save.call_count, 1)
        self.sleep.assert_not_called()


class TestSyncDefersDuringOutage(StorageRetryTestCase):

    def server(self):
        server = FakeIMAP([FakeFolder('INBOX', uidvalidity='100')])
        server.folder('INBOX').add(message_with_attachment().as_bytes())
        return server

    def sync(self, server):
        with mock.patch(CONNECT, return_value=server):
            return sync_imap_messages(self.conn)

    def test_message_is_deferred_then_arrives_with_its_attachment(self):
        server = self.server()
        storage = self.storage(lambda *a, **k: (_ for _ in ()).throw(slow_down()))
        self.sync(server)
        self.assertEqual(EmailMessage.objects.count(), 0)

        cache.delete(email_utils._storage_down_key())
        storage.save.side_effect = lambda path, content: path
        self.sync(server)
        message = EmailMessage.objects.get()
        self.assertEqual([a['filename'] for a in message.attachments], ['invoice.pdf'])

    def test_after_too_many_deferrals_the_email_is_delivered_without_the_file(self):
        server = self.server()
        self.storage(lambda *a, **k: (_ for _ in ()).throw(slow_down()))
        for _ in range(email_utils.ATTACHMENT_MAX_DEFERRALS):
            self.sync(server)
            self.assertEqual(EmailMessage.objects.count(), 0)
        self.sync(server)
        message = EmailMessage.objects.get()
        self.assertEqual(message.attachments, [])
        self.assertEqual(message.subject, 'invoice')
