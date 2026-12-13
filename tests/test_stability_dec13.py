import unittest
from bot import extract_shared_url, download_failure_message, subscription_keyboard

class StabilityTests(unittest.TestCase):
    def test_tiktok_share_caption(self):
        self.assertEqual(extract_shared_url("شاهد هذا https://vt.tiktok.com/example/"), "https://vt.tiktok.com/example/")

    def test_instagram_share_caption(self):
        self.assertEqual(extract_shared_url("رابط https://www.instagram.com/reel/example/?igsh=abc"), "https://www.instagram.com/reel/example/?igsh=abc")

    def test_reject_ambiguous(self):
        self.assertEqual(extract_shared_url("https://vt.tiktok.com/a/ https://vt.tiktok.com/b/"), "")

    def test_reject_untrusted(self):
        self.assertEqual(extract_shared_url("https://tiktok.com.evil.example/a"), "")

    def test_blocked_and_unsupported_messages(self):
        self.assertIn("الخادم", download_failure_message(RuntimeError("Your IP address is blocked")))
        self.assertIn("مدعوم", download_failure_message(RuntimeError("Unsupported URL")))

    def test_no_snapchat_activation_button(self):
        markup = subscription_keyboard("examplebot")
        self.assertFalse(any("Khsnapchat_bot" in (button.url or "") for row in markup.inline_keyboard for button in row))
