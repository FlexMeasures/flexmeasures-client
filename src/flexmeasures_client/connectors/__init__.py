"""Shared building blocks for connector daemons, which bridge devices to FlexMeasures over its API.

A connector daemon runs on a box next to the devices, not on the FlexMeasures server,
so it depends on this client rather than on FlexMeasures itself.
See :mod:`flexmeasures_client.connectors.daemon`.
"""
