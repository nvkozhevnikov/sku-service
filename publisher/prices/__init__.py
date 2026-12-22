"""Stage E2.1: prices of matched products to the site over REST (ADR-030, docs/PUBLISHER_PRICES.md).

``sources`` read SKU, ``builder`` makes an immutable dry-run plan, ``executor`` writes approved items one by one.
The panel (``publisher.web.prices``) only queues work; ``worker`` is a separate process and the only one that writes.
"""
