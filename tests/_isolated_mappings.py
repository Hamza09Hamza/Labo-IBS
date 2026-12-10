"""Imported first by every test module: tests never touch the real mappings DB.

On the production server the default mapping store is the live Postgres, so
without this the suite would read (and seed) real mappings and its results
would depend on what the lab has configured.
"""
from labo_bridge import mapping_store, mappings as file_mappings

mapping_store.set_backend(mapping_store.MemoryBackend(seed=file_mappings.MAPS))
