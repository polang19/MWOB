"""mwob - a from-scratch replica of Microsoft's *Mouse Without Borders*.

The package is split the same way the original is:

  layout.py      screen geometry + "which machine is behind this edge"
  controller.py  local input -> remote input (the *sending* half)
  executor.py    remote input -> local injection (the *receiving* half)
  net.py         discovery + authenticated TCP session (the transport)
  protocol.py    frame format + message schema
  crypto.py      pre-shared-key handshake and authenticated cipher
  platform/      OS glue: low level hooks, SendInput, clipboard, monitors

Only stdlib + ctypes is used so it runs on a clean Windows Python.
"""

__version__ = "1.2.0"
