"""Keeps the pinned submodules importable with the current clabe.

The submodules were written for the clabe they were released with. This module aliases the clabe modules that were
moved, so they import unchanged. It runs when ``experiments`` is first imported, before the submodules:

- ``clabe.xml_rpc`` (the Open Ephys app's ``RemoteRepository``) is now ``clabe.remote``, with the methods the app uses
  (``mkdir``, ``write_file``, ``to_unc``).
- ``clabe.data_mapper.aind_data_schema`` (every data mapper package) is now ``clabe.aind.data_schema``.

Remove it once those repositories import the new locations themselves.
"""

import sys

import clabe.aind.data_schema
import clabe.data_mapper
import clabe.remote

sys.modules.setdefault("clabe.xml_rpc", clabe.remote)
sys.modules.setdefault("clabe.data_mapper.aind_data_schema", clabe.aind.data_schema)
clabe.data_mapper.aind_data_schema = clabe.aind.data_schema  # type: ignore[attr-defined]
