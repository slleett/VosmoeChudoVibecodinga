# Запустите ОДИН РАЗ на своём компьютере: python gen_session.py
# Спросит номер телефона и код из Telegram, потом выведет строку TG_SESSION.
from telethon.sync import TelegramClient
from telethon.sessions import StringSession

api_id = int(input("api_id: "))
api_hash = input("api_hash: ").strip()
with TelegramClient(StringSession(), api_id, api_hash) as c:
    print("\nTG_SESSION =\n" + c.session.save())
