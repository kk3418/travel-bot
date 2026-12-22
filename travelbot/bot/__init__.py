"""Channel adapters (LINE, Telegram) and the neutral transport boundary.

Modules here define the channel-neutral ``ChatTransport`` port, the
``Recipient``/``InboundEvent`` identity shapes, and the ``TransportRouter``
facade, plus one adapter per channel (``line.py``, ``telegram.py``).
``interactive.py`` merges the two per-channel interactive ("pending")
setting state machines into one channel-neutral flow, ``texts.py`` holds
the shared message templates, and the pipeline (``service.py``) keeps
only each channel's delivery hooks and payload choices.
"""
