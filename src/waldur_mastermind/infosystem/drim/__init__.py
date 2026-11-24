"""DRIM (Disaster Recovery Infosystem Manifest): Waldur's side.

``manifest`` writes an infosystem as a ``drim/v1beta1`` manifest, ``preflight``
checks it against a target's capability descriptor, ``protocol`` is the
§9 operation queue a DR service talks to, and ``builtin`` is the DR service
that runs in Waldur's own workers through that same protocol.

The schema and the capability descriptors under ``schema/`` and
``capability/`` are vendored from the DRIM specification.
"""
