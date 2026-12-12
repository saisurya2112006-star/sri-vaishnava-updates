import json
import os
import urllib.error
import urllib.request

token = os.environ["DISCORD_BOT_TOKEN"]
channel_id = os.environ["DISCORD_CHANNEL_ID"]

payload = {
    "embeds": [{
        "title": "Sri Vaishnava Updates — Connection Test",
        "description": "Jai Srimannarayana! 🙏\nThe bot successfully connected to this announcements channel. This is a one-time test message.",
        "color": 0xD4AF37,
        "footer": {"text": "Sri Vaishnava Updates • Śrīraṅgapādukāśrīḥ"}
    }]
}

request = urllib.request.Request(
    f"https://discord.com/api/v10/channels/{channel_id}/messages",
    data=json.dumps(payload).encode("utf-8"),
    headers={
        "Authorization": f"Bot {token}",
        "Content-Type": "application/json",
        "User-Agent": "SriVaishnavaUpdates/1.0"
    },
    method="POST"
)

try:
    with urllib.request.urlopen(request, timeout=20) as response:
        print(f"Discord test message sent. HTTP {response.status}")
except urllib.error.HTTPError as error:
    details = error.read().decode("utf-8", errors="replace")
    raise SystemExit(f"Discord API error {error.code}: {details}")
