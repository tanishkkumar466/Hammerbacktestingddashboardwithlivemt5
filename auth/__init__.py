"""Hammer login + license system (app side).

  auth/device.py          this computer's identity (name, machine id, hardware id, MAC, IPs)
  auth/tokens.py          signed license tokens (Ed25519: server signs, app only verifies)
  auth/license_config.py  license server URL + the server's public key
  auth/client.py          login, heartbeat, works while the server is off, offline usage log
  auth/gate.py            login screen in the Hammer window + lock screen when the license is refused

The license server (auth/server/) stays on the owner's PC and is never committed (.gitignore).
"""
