"""Channel adapters (LINE, Telegram) and the neutral transport boundary.

Modules here define the channel-neutral ``ChatTransport`` port, the
``Recipient``/``InboundEvent`` identity shapes, and the ``TransportRouter``
facade, plus one adapter per channel (``line.py``, ``telegram.py``). The
pipeline (``service.py``/``criteria.py``/``pricing.py``) depends only on
``base.py``/``message.py``, never on a concrete channel.
"""
