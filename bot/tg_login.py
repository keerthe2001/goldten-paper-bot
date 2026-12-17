"""One-time Telegram login on YOUR OWN PC, to let the bot read the mentor's channel.

  pip install telethon
  python -m bot.tg_login            (or: python tg_login.py)

It asks for your API ID and hash (my.telegram.org -> API development tools), your phone number,
the code Telegram sends you and, if set, your 2-step password. It then prints:
  1. a list of your channels with their ids, to pick TG_LEVELS_CHANNEL
  2. the login string for TG_SESSION

KEEP THE LOGIN STRING SECRET: it can read your whole Telegram. Put it only in the host's secret
settings, never in chat, code or GitHub. To cancel it any time: Telegram -> Settings -> Devices
-> end the "paperbot" session.
"""
import asyncio
import getpass


async def main():
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    api_id = int(input("API ID: ").strip())
    api_hash = getpass.getpass("API hash (hidden): ").strip()
    client = TelegramClient(StringSession(), api_id, api_hash, device_model="paperbot")
    await client.start(phone=lambda: input("Phone (+91...): ").strip(),
                       code_callback=lambda: input("Code from Telegram: ").strip(),
                       password=lambda: getpass.getpass("2-step password (hidden, Enter if none): "))
    print("\nYour channels (id  title):")
    async for d in client.iter_dialogs():
        if d.is_channel:
            print(f"  {d.id}  {d.name}")
    print("\nTG_SESSION (secret, copy the whole line into the host's secrets):\n")
    print(client.session.save())
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
