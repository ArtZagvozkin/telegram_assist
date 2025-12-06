from __future__ import annotations

from telegram import Update, Message
from telegram.constants import ParseMode
from telegram.error import TimedOut, TelegramError
from telegram.ext import (
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

from config import SYSTEM_PROMPT, EMPTY_TRIGGER_FALLBACK_PROMPT, logger
from storage.base import BaseContextStore
from telegram_bot.utils.markdown import convert_to_md_v2, split_md_v2
from telegram_bot.utils.chat import (
    is_group_chat,
    get_bot_mention,
    label_group_content,
    should_respond_to_message,
    prepare_content_for_context,
    extract_ask_question,
)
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

        has_history = context_store.has_history(chat_id)
        question_text = extract_ask_question(message)
        if not has_history and not question_text:
            await message.reply_text(
                "Привет! Напиши, пожалуйста, вопрос или расскажи, что тебя интересует 🙂"
            )
            return

        if not question_text.strip():
            question_text = EMPTY_TRIGGER_FALLBACK_PROMPT

        user_message = {
            "role": "user",
            "content": question_text,
        }

        # В группах помечаем, кто задал вопрос
        if is_group_chat(chat):
            user_message["content"] = label_group_content(
                user_message["content"],
                user,
                chat,
            )

        context_store.append_message(chat_id, user_message)

        await process_chat_turn(chat_id, message)

    async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """
        В личке отвечает на любые.
        В группе сохраняет всё в контекст, но отвечает на reply боту или упоминания @botname.
        """

        message = update.message
        user = update.effective_user
        if message is None or user is None:
            logger.warning("Update without message or user: %s", update)
            return

        chat = message.chat
        chat_id = chat.id
        bot = context.bot
        bot_mention = get_bot_mention(bot)
        has_history = context_store.has_history(chat_id)

        # Парсим входящее сообщение (текст / медиа → внутренний формат)
        try:
            parsed = await parse_message(message)
        except TimedOut:
            logger.warning(
                "Timed out while downloading media for chat %s, message_id=%s",
                chat_id,
                message.message_id,
                exc_info=True,
            )
            await message.reply_text(
                "Не успел скачать голосовое/видео из Telegram 😔\n"
                "Попробуй, пожалуйста, отправить его ещё раз."
            )
            return
        except TelegramError:
            logger.exception(
                "TelegramError while parsing message for chat %s, message_id=%s",
                chat_id,
                message.message_id,
            )
            await message.reply_text(
                "Возникла ошибка при обработке файла 😔\n"
                "Попробуй отправить его ещё раз или пришли текстом."
            )
            return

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

        # Готовим content для сохранения в контекст
        content = user_message.get("content")

        if isinstance(content, str):
            # В группах убираем @botname в начале
            content = prepare_content_for_context(
                content,
                user=user,
                chat=chat,
                bot_mention=bot_mention,
            )

            if not has_history and not content.strip():
                await message.reply_text(
                    "Привет! Напиши, пожалуйста, вопрос или расскажи, что тебя интересует 🙂"
                )
                return

            # Если текст пустой - подставляем fallback-промпт (уже при НЕпустом контексте)
            if not content.strip():
                content = EMPTY_TRIGGER_FALLBACK_PROMPT

            # В группах помечаем автора
            if is_group_chat(chat):
                content = label_group_content(content, user, chat)

            user_message["content"] = content

        # Сохраняем пользовательское сообщение в контекст чата
        context_store.append_message(chat_id, user_message)

        # Нужно ли боту отвечать?
        if not should_respond_to_message(message, bot, bot_mention):
            logger.info(
                "Ignoring message not addressed to bot (but stored in context): "
                "chat_id=%s message_id=%s",
                chat.id,
                message.message_id,
            )
            return

        logger.info("Processing message in chat %s", chat_id)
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
