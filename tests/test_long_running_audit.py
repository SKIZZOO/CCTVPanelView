import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch
from PyQt6 import sip
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtCore import QPointF, QEvent
from PyQt6.QtWidgets import QApplication
from core.notification_dispatcher import NotificationDispatcher
from ui.components.sleek_alert_notification import SleekAlertNotification


class ToastLifetimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_action_receiver_can_delete_toast_without_returning_into_deleted_widget(self):
        toast = SleekAlertNotification({"label": "PERSON"})
        delivered = []
        def action(entry):
            delivered.append(entry)
            sip.delete(toast)
        toast.action_clicked.connect(action)
        event = QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(1, 1), QPointF(1, 1),
                            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        toast.mousePressEvent(event)
        self.assertTrue(sip.isdeleted(toast))
        self.assertEqual(delivered, [{"label": "PERSON"}])

    def test_closing_toast_does_not_dispatch_action_twice(self):
        toast = SleekAlertNotification({"label": "PERSON"})
        delivered = []
        toast.action_clicked.connect(delivered.append)
        toast._on_action_clicked()
        toast._on_action_clicked()
        self.assertEqual(len(delivered), 1)
        sip.delete(toast)


class NotificationAdmissionTests(unittest.TestCase):
    def setUp(self):
        with patch("core.notification_dispatcher.get_local_lan_ip", return_value="127.0.0.1"):
            self.dispatcher = NotificationDispatcher({})

    def test_outage_cannot_create_unbounded_threads_and_capacity_recovers(self):
        gate = threading.Event()
        started = []
        def blocked(entry):
            started.append(entry)
            gate.wait(3)
        try:
            for _ in range(4):
                self.assertTrue(self.dispatcher._start_delivery(blocked, {}, "AuditDelivery"))
            with patch("core.notification_dispatcher.threading.Thread") as constructor:
                self.assertFalse(self.dispatcher._start_delivery(blocked, {}, "AuditOverflow"))
                constructor.assert_not_called()
        finally:
            gate.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if self.dispatcher._delivery_slots.acquire(blocking=False):
                self.dispatcher._delivery_slots.release()
                break
            time.sleep(.005)
        else:
            self.fail("Delivery slots were leaked")

    def test_video_backlog_and_rejected_snapshot_do_not_suppress_next_alert(self):
        d = self.dispatcher
        d.settings.update(phone_notifications_enabled=True, phone_alert_cooldown_sec=120)
        entry = {"label": "PERSON", "stream_id": "test"}
        for _ in range(2):
            self.assertTrue(d._video_slots.acquire(blocking=False))
        self.assertFalse(d.send_video_alert(entry))
        for _ in range(4):
            self.assertTrue(d._delivery_slots.acquire(blocking=False))
        self.assertFalse(d.send_alert(entry))
        d._delivery_slots.release()
        received = threading.Event()
        with patch.object(d, "_dispatch_worker", side_effect=lambda entry: received.set()):
            self.assertTrue(d.send_alert(entry))
            self.assertTrue(received.wait(2))
            self.assertFalse(d.send_alert(entry))

    def test_thread_start_failure_does_not_leak_slot(self):
        with patch("core.notification_dispatcher.threading.Thread.start", side_effect=RuntimeError("fixture")):
            with self.assertRaises(RuntimeError):
                self.dispatcher._start_delivery(lambda entry: None, {}, "AuditFailure")
        for _ in range(4):
            self.assertTrue(self.dispatcher._delivery_slots.acquire(blocking=False))

    def test_rate_limit_respects_retry_after_without_repeating_http_requests(self):
        self.dispatcher.settings.update(ntfy_topic="audit-fixture", ntfy_enabled=True)
        error = urllib.error.HTTPError("https://ntfy.sh/audit-fixture", 429, "quota", {"Retry-After": "120"}, None)
        with patch("core.notification_dispatcher.time.monotonic", return_value=100), \
             patch("core.notification_dispatcher.urllib.request.urlopen", side_effect=error) as request:
            with self.assertRaises(urllib.error.HTTPError):
                self.dispatcher._publish_ntfy("Fixture", "Fixture", "camera")
            self.assertEqual(self.dispatcher._ntfy_retry_at, 220)
            with self.assertRaises(ValueError):
                self.dispatcher._publish_ntfy("Fixture", "Fixture", "camera")
            self.assertEqual(request.call_count, 1)

    def test_rate_limited_video_does_not_send_a_failure_notification(self):
        import tempfile
        from pathlib import Path
        self.dispatcher.settings.update(ntfy_topic="audit-fixture", ntfy_enabled=True,
                                        phone_notifications_enabled=True, phone_notify_video=True)
        with tempfile.TemporaryDirectory() as folder:
            clip = Path(folder, "fixture.mp4")
            clip.write_bytes(b"x" * 4096)
            entry = {"label": "PERSON", "video_path": str(clip)}
            def limited(*args):
                self.dispatcher._ntfy_retry_at = time.monotonic() + 120
                raise urllib.error.HTTPError("https://ntfy.sh/audit-fixture", 429, "quota", {}, None)
            with patch("core.notification_dispatcher.prepare_phone_video", return_value=b"preview") as prepare, \
                 patch.object(self.dispatcher, "_send_ntfy_video", side_effect=limited), \
                 patch.object(self.dispatcher, "_publish_ntfy") as fallback:
                self.dispatcher._dispatch_video_worker(entry)
                fallback.assert_not_called()
                self.dispatcher._dispatch_video_worker(entry)
                prepare.assert_called_once()
