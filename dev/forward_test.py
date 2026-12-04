"""Explicitly enabled DEV forward runner; never imports raw inspection probes."""
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as worker
from telegram.ext import Application, MessageHandler, filters

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEST_DB = PROJECT_ROOT / "data" / "forward_test.sqlite3"
PRODUCTION_DB = PROJECT_ROOT / "data" / "messages.sqlite3"


def load_config():
    # Only this exact opt-in enables the runner. No .env file is parsed.
    if os.environ.get("FORWARD_TEST_MODE") != "1":
        raise ValueError("DEV mode requires explicit opt-in")
    cfg = dict(forward_test_mode=True,
               test_chat_id=int(os.environ["TEST_CHAT_ID"]),
               test_thread_id=int(os.environ["TEST_THREAD_ID"]),
               test_user_id=int(os.environ["TEST_USER_ID"]),
               api_key=os.environ.get("GEMINI_API_KEY", "").strip())
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if (cfg["test_chat_id"] >= 0 or cfg["test_thread_id"] <= 0
            or cfg["test_user_id"] <= 0 or not token or not cfg["api_key"]):
        raise ValueError("Invalid DEV config")
    production_chat = os.environ.get("TARGET_CHAT_ID", "").strip()
    if production_chat and cfg["test_chat_id"] == int(production_chat):
        raise ValueError("Test chat must be separate")
    return token, cfg


def open_test_store():
    return worker.open_forward_store(TEST_DB, PRODUCTION_DB)


async def handle_forward(update, context):
    cfg = context.application.bot_data
    message = update.message
    if not worker.forward_message_allowed(message, cfg):
        return
    skipped = await worker.process_message(message, cfg)
    if skipped is not None:
        log_skip(message.message_id, skipped)


# Shared gate, ledger guard and log vocabularies are also used by app.py's optional route.
SKIP_REASONS = worker.FORWARD_SKIP_REASONS
ENTITY_TYPES = worker.FORWARD_ENTITY_TYPES


def log_skip(source_id, skipped):
    worker.log_forward_skip(source_id, skipped)


def main():
    os.umask(0o077)
    store = None
    try:
        worker.configure_logging(os.environ.get("LOG_LEVEL", "INFO").strip() or "INFO")
        token, cfg = load_config()
        cfg["labels"] = worker.load_labels(os.environ.get("PRIVATE_LABELS_FILE", ""))
        application = (Application.builder().token(token).concurrent_updates(False)
                       .post_shutdown(worker.close_store).build())
        store = open_test_store()
        cfg.update(store=store, rate_limit=worker.RateLimit())
        application.bot_data.update(cfg)
        application.add_handler(MessageHandler(filters.ALL, handle_forward))
        application.add_error_handler(worker.on_error)
        worker.log_status("dev_started")
        application.run_polling(allowed_updates=["message"], drop_pending_updates=False)
    except Exception as exc:
        worker.log_status("startup_failure", failure=exc)
        raise SystemExit(1) from None
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    main()
