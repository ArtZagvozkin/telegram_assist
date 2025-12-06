#!/usr/bin/env python3

import asyncio
from telegram.ext import ApplicationBuilder
from telegram_bot.handlers import create_handlers

from config import TELEGRAM_TOKEN, MAX_HISTORY, LLM_PROVIDER, logger
from llm.gemini_client import GeminiClient
from storage.memory import MemoryContextStore


def build_llm_client():
    if LLM_PROVIDER == "gemini":
        logger.info("Using Gemini LLM provider")
        return GeminiClient()
    else:
        raise ValueError(f"Unsupported LLM_PROVIDER: {LLM_PROVIDER}")


async def async_main() -> None:
    llm_client = build_llm_client()
    context_store = MemoryContextStore(max_history=MAX_HISTORY)

    application = ApplicationBuilder().token(TELEGRAM_TOKEN).build()

    handlers = create_handlers(llm_client, context_store)
    for h in handlers:
        application.add_handler(h)

    await application.initialize()
    try:
        await application.start()
        await application.updater.start_polling()

        stop_event = asyncio.Event()
        await stop_event.wait()

    finally:
        if application.updater:
            await application.updater.stop()
        await application.stop()
        await application.shutdown()


def main() -> None:
    asyncio.run(async_main())


if __name__ == "__main__":
    main()
