import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from bot import BotStore, send_download_followups, LAST_PROMOTION

class GrowthTests(unittest.TestCase):
    def test_metrics_and_referrals(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = BotStore(str(Path(tmp) / "growth.sqlite"))
            store.register_user(100)
            store.register_user(200, 100)
            store.register_user(200, 100)
            stats = store.statistics()
            self.assertEqual(stats["new_24h"], 2)
            self.assertEqual(stats["active_24h"], 2)
            self.assertEqual(stats["active_7d"], 2)
            self.assertEqual(stats["referrals"], 1)

class PromotionTests(unittest.IsolatedAsyncioTestCase):
    async def test_promotions_throttled(self):
        LAST_PROMOTION.clear()
        try:
            msg = AsyncMock()
            with patch("bot.time.monotonic", return_value=10000):
                await send_download_followups(msg, "examplebot", 123)
                await send_download_followups(msg, "examplebot", 123)
            self.assertEqual(msg.reply_text.await_count, 2)
        finally:
            LAST_PROMOTION.clear()
