from __future__ import annotations

from telegram import Update, Message
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

from config import SYSTEM_PROMPT, logger
from storage.base import BaseContextStore
from telegram_bot.utils import convert_to_md_v2, split_md_v2
from telegram_bot.message_adapter import parse_message, to_chat_message
from llm.base import (
    LLMClient,
    LLMError,
    LLMOverloadedError,
    LLMQuotaExceededError,
)


async def send_reply(message: Message, text: str) -> None:
    if not text or not text.strip():
        logger.warning("send_reply called with empty text")
        await message.reply_text("Ответ получился пустым 😔 Попробуй спросить иначе.")
        return

    try:
        md_text = convert_to_md_v2(text)
        chunks = split_md_v2(md_text)
    except Exception:
        logger.exception("MarkdownV2 conversion/split failed")
        await message.reply_text(
            "Я сгенерировал ответ, но не смог корректно его отформатировать для Telegram. "
            "Попробуй переформулировать запрос или сократить его 🙂"
        )
        return

    if not chunks:
        logger.warning("split_md_v2 returned no chunks for non-empty text")
        await message.reply_text("Ответ получился пустым 😔 Попробуй спросить иначе.")
        return

    for chunk in chunks:
        try:
            await message.reply_text(chunk, parse_mode=ParseMode.MARKDOWN_V2)
        except TelegramError as e:
            logger.exception(
                "TelegramError while sending MarkdownV2.\n"
                "Error: %r\n"
                "Chunk preview: %r",
                e, chunk,
            )
            await message.reply_text(
                "Я подготовил ответ, но Telegram не смог его принять из-за форматирования. "
                "Попробуй задать вопрос ещё раз 🙂"
            )
            break


def create_handlers(llm_client: LLMClient, context_store: BaseContextStore):
    """
    Фабрика хендлеров.
    Внутренние функции-обработчики видят llm_client и context_store через замыкание.
    """

    async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        if message:
            await message.reply_text("Привет! Чем могу помочь?")

    async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        message = update.message

        if not chat or not message:
            logger.warning("Reset called without proper chat/message: %s", update)
            return

        chat_id = chat.id
        context_store.reset(chat_id)

        logger.info("Context reset for chat %s", chat_id)
        await message.reply_text("Контекст чата очищен 🧹")

    async def process_chat_turn(
        chat_id: int,
        message: Message,
    ) -> None:
        """Общая логика работы с контекстом и LLM."""
        history = context_store.get_history(chat_id)

        messages_for_llm = [
            {"role": "system", "content": SYSTEM_PROMPT}
        ] + history

        # Запрос к LLM
        try:
            assistant_response = await llm_client.generate(messages_for_llm)
            if not assistant_response:
                logger.error("LLM returned empty text for chat %s", chat_id)
                await message.reply_text("Не смог получить ответ от модели 😔")
                return

            # Сохраняем ответ ассистента в контекст
            context_store.append_message(
                chat_id,
                {"role": "assistant", "content": assistant_response},
            )

            await send_reply(message, assistant_response)

        except LLMQuotaExceededError:
            logger.warning("LLM quota exceeded (Gemini 429) for chat %s", chat_id)
            await message.reply_text(
                "Исчерпан доступный лимит запросов к модели. "
                "Лимит скоро обновится. Пожалуйста, попробуй ещё раз чуть позже 🙂"
            )

        except LLMOverloadedError:
            logger.warning("LLM overloaded (Gemini 503) for chat %s", chat_id)
            await message.reply_text(
                "Сейчас модель перегружена и временно недоступна. "
                "Пожалуйста, попробуй ещё раз чуть позже 🙂"
            )

        except LLMError:
            logger.exception(
                "LLMError while getting response from LLM for chat %s", chat_id
            )
            await message.reply_text(
                "Возникла ошибка при обращении к модели. "
                "Скорее всего проблема на стороне сервиса LLM. "
                "Пожалуйста, попробуй ещё раз чуть позже 🙂"
            )

        except Exception:
            logger.exception(
                "Unexpected error while processing message for chat %s", chat_id
            )
            await message.reply_text("Произошла непредвиденная ошибка, попробуйте позже.")

    async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.message
        user = update.effective_user
        if message is None or user is None:
            logger.warning("Update without message or user: %s", update)
            return

        chat = message.chat
        chat_id = chat.id
        bot = context.bot

        bot_username = bot.username or ""
        bot_mention = f"@{bot_username}".lower() if bot_username else ""

        # Сначала парсим сообщение
        parsed = await parse_message(message)
        if parsed is None:
            logger.warning("parse_message returned None")
            await message.reply_text("Пока я понимаю только текст, изображения, файлы и аудио 🙂")
            return

        user_message = to_chat_message(parsed)
        if user_message is None:
            logger.warning("No text or supported media found, exiting")
            await message.reply_text(
                "Пока я понимаю только текст, изображения, файлы и аудио 🙂"
            )
            return

        # В группах удаляем @ask_arty_bot из начала текста, чтобы он не засорял контекст
        if chat.type in ("group", "supergroup") and bot_mention:
            content = user_message.get("content")
            if isinstance(content, str):
                lowered = content.lower()
                if lowered.startswith(bot_mention):
                    cleaned = content[len(bot_mention):].lstrip(" \t,:;-")
                    if cleaned:
                        logger.info("Stripped bot mention from content: %r -> %r", content, cleaned)
                        user_message["content"] = cleaned

        # Помечаем автора сообщения
        if chat.type in ("group", "supergroup"):
            content = user_message.get("content")
            if isinstance(content, str) and content.strip():
                if user.username:
                    display_name = f"@{user.username}"
                else:
                    display_name = user.full_name or f"user_{user.id}"
                labeled = f"{display_name}: {content}"
                logger.info("Labeled group message for context: %r -> %r", content, labeled)
                user_message["content"] = labeled

        # Сохраняем пользовательское сообщение в контекст чата
        context_store.append_message(chat_id, user_message)

        # Решаем, нужно ли боту отвечать
        should_respond = True

        if chat.type in ("group", "supergroup"):
            should_respond = False

            # Если это ответ на сообщение бота - считаем, что адресовано боту
            if (
                message.reply_to_message
                and message.reply_to_message.from_user
                and message.reply_to_message.from_user.id == bot.id
            ):
                should_respond = True
            else:
                # Ищем явное упоминание @bot_username в entities/caption_entities
                text = message.text or message.caption or ""
                entities = list(message.entities or ()) + list(message.caption_entities or ())

                if bot_mention and text:
                    for ent in entities:
                        if ent.type == "mention":
                            mention_text = text[ent.offset: ent.offset + ent.length]
                            if mention_text.lower() == bot_mention:
                                should_respond = True
                                break

            if not should_respond:
                logger.info(
                    "Ignoring group message not addressed to bot (but stored in context): "
                    "chat_id=%s message_id=%s",
                    chat.id,
                    message.message_id,
                )
                return

        logger.info("Processing message in chat %s", chat_id)
        await process_chat_turn(chat_id, message)

    async def ask(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        Обработчик команды /ask для работы в группах и личке.
        Примеры:
            - /ask почему не работает редирект?
            - /ask@ask_arty_bot почему не работает редирект?
            - ответом на сообщение: /ask
        """
        message = update.message
        chat = update.effective_chat
        user = update.effective_user

        if message is None or user is None or chat is None:
            logger.warning("Ask called without message/user/chat: %s", update)
            return

        chat_id = chat.id
        logger.info("User %s called /ask in chat %s", user.id, chat_id)

        # Берём сырой текст (команда + вопрос)
        full_text = message.text or message.caption or ""
        full_text = full_text.strip()

        # Вырезаем саму команду /ask или /ask@botname по данным из entities
        question_text = ""
        if full_text:
            entities = message.entities or []
            command_end = 0
            for ent in entities:
                # Команда должна идти с самого начала сообщения
                if ent.type == "bot_command" and ent.offset == 0:
                    command_end = ent.offset + ent.length
                    break

            if command_end > 0 and command_end <= len(full_text):
                question_text = full_text[command_end:].strip()
            else:
                if full_text.startswith("/ask"):
                    parts = full_text.split(maxsplit=1)
                    question_text = parts[1].strip() if len(parts) > 1 else ""

        # Если после /ask текста нет — попробуем взять текст из reply
        if not question_text:
            if message.reply_to_message and (message.reply_to_message.text or message.reply_to_message.caption):
                question_text = (message.reply_to_message.text
                                 or message.reply_to_message.caption
                                 or "").strip()

        if not question_text:
            await message.reply_text(
                "После команды /ask нужно написать вопрос 🙂\n"
                "Например:\n"
                "/ask объясни, что означает этот термин"
            )
            return

        user_message = {
            "role": "user",
            "content": question_text,
        }

        # Помечаем, кто задал вопрос через /ask
        if chat.type in ("group", "supergroup"):
            content = user_message.get("content")
            if isinstance(content, str) and content.strip():
                if user.username:
                    display_name = f"@{user.username}"
                else:
                    display_name = user.full_name or f"user_{user.id}"
                labeled = f"{display_name}: {content}"
                logger.info("Labeled /ask message for context: %r -> %r", content, labeled)
                user_message["content"] = labeled

        context_store.append_message(chat_id, user_message)

        await process_chat_turn(chat_id, message)

    return [
        CommandHandler("start", start),
        CommandHandler("ask", ask),
        CommandHandler("reset", reset),
        MessageHandler(
            (filters.TEXT & ~filters.COMMAND)
            | filters.PHOTO
            | filters.Document.ALL
            | filters.VOICE
            | filters.AUDIO
            | filters.VIDEO
            | filters.VIDEO_NOTE,
            handle_message,
        ),
    ]
