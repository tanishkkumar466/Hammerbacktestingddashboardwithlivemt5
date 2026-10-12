"""Where the app finds the license server, and the server's public signing key.

`python3.11 -m auth.server init` writes PUBLIC_KEY_B64 below. Set SERVER_URL to your
deployed server (must be https:// — plain http is only accepted for localhost testing).
HAMMER_AUTH_URL in the environment overrides SERVER_URL.
"""

SERVER_URL = "https://tanishks-macbook-air.tail5b629b.ts.net"

PUBLIC_KEY_B64 = "GdAIuSmqySo3F3dqM1oxxa-chhiCreHUp_kGoAQdlzk"
