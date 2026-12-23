"""Post SPX lifecycle notices to trades and incidents to shared errors plus critical Telegram."""
import argparse
import json
import sys
import urllib.request

from dotenv import dotenv_values

from butterfly_guy.notify import send as send_telegram


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("message")
    parser.add_argument("--error", action="store_true")
    parser.add_argument("--critical", action="store_true")
    args = parser.parse_args(argv)

    config = dotenv_values("/opt/butterflyguy/.env")
    key = (
        "DISCORD_ERROR_WEBHOOK_URL" if args.error or args.critical
        else "DISCORD_WEBHOOK_URL_SPX_LIVE"
    )
    url = config.get(key)
    discord_accepted = False
    if url:
        try:
            request = urllib.request.Request(
                url,
                data=json.dumps({
                    "content": args.message[:2000], "allowed_mentions": {"parse": []},
                }).encode(),
                headers={"Content-Type": "application/json", "User-Agent": "butterflyguy-spx-live"},
            )
            with urllib.request.urlopen(request, timeout=15) as response:
                discord_accepted = 200 <= response.status < 300
        except (OSError, ValueError) as exc:
            # A transport error can contain the webhook URL. Log the class only.
            print(f"discord post failed: {type(exc).__name__}", file=sys.stderr)
    else:
        print(f"{key} missing", file=sys.stderr)

    if args.critical and not send_telegram(
        args.message[:4000],
        bot_token=config.get("TELEGRAM_BOT_TOKEN") or "",
        chat_id=config.get("TELEGRAM_CHAT_ID") or "",
    ):
        print("critical Telegram copy failed", file=sys.stderr)

    # Preserve the Discord acceptance contract used by the session scripts for
    # retries and deduplication. Telegram is an independent secondary copy.
    return 0 if discord_accepted else 1


if __name__ == "__main__":
    sys.exit(main())
