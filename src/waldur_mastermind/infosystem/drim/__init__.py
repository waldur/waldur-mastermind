"""DRIM (Disaster Recovery Infosystem Manifest): Waldur's side.

``manifest`` writes an infosystem as a ``drim/v1beta1`` manifest, ``preflight``
checks it against a target's capability descriptor, and ``protocol`` is
the §9 operation queue an external DR service (the site agent) talks to: it
captures, transfers, validates and recovers, while Waldur only plans and
records.

The schema and the capability descriptors under ``schema/`` and
``capability/`` are vendored from the DRIM specification.
"""
