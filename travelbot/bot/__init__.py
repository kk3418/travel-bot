"""Channel adapters (LINE, Telegram) and the neutral transport boundary.

Modules here define the channel-neutral ``ChatTransport`` port, the
``Recipient``/``InboundEvent`` identity shapes, and the ``TransportRouter``
facade, plus one adapter per channel (``line.py``, ``telegram.py``).
``commands.py`` parses the shared ``/query`` and ``/help`` commands,
``texts.py`` holds the channel-neutral message templates, and the pipeline
(``service.py``) dispatches events, tokens and delivery.
"""
