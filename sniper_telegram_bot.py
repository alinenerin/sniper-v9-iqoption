"""Bot Telegram do Sniper.

Token somente via ambiente: TELEGRAM_BOT_TOKEN (nunca no código).
"""
import os

import telebot
from telebot import types

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
bot = telebot.TeleBot(TOKEN) if TOKEN else None


def _register_handlers(active_bot):
    @active_bot.message_handler(commands=["start", "menu"])
    def send_welcome(message):
        markup = types.ReplyKeyboardMarkup(row_width=2, resize_keyboard=True)
        markup.add("📊 Verificar", "🔍 Filtrar")
        active_bot.reply_to(
            message,
            "💎 *SNIPER ONLINE* 💎\n\nAgora vai, amiga! Escolha abaixo:",
            parse_mode="Markdown",
            reply_markup=markup,
        )

    @active_bot.message_handler(func=lambda message: True)
    def echo_all(message):
        active_bot.reply_to(message, "Use /menu para ver as opções.")


def main():
    if not TOKEN:
        raise SystemExit("Defina TELEGRAM_BOT_TOKEN no ambiente (nunca no código).")
    _register_handlers(bot)
    bot.infinity_polling()


if __name__ == "__main__":
    main()
